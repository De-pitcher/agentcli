"""Legacy invocation cancellation contracts, using injected local dependencies."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agentcli.agent._invocation import InvocationLifecycle
from agentcli.agent.events import FinishEvent, LoopEvent, PlanEvent, StepStartEvent
from agentcli.agent.loop import AgentLoop
from agentcli.agent.reflector import DefaultReflector
from agentcli.runtime import active_run_id
from agentcli.subagents.base import SubAgentResult, SubAgentTask, SubAgentType


@pytest.fixture(autouse=True, params=["0", "1"])
def lifecycle_route(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", str(request.param))


class LocalPlanner:
    async def run(self, task: SubAgentTask) -> SubAgentResult:
        return SubAgentResult(
            task_id="plan",
            agent_type=SubAgentType.PLANNER,
            success=True,
            output={"plan": [{"agent_type": "file_ops", "payload": {"action": "read"}}]},
        )


class BlockingExecutor:
    observation_tools = frozenset({"file_ops"})

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.cleaned = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0
        self.owner_id: str | None = None

    def list_tools(self) -> list[str]:
        return ["file_ops"]

    async def execute(self, agent_type: str, payload: dict[str, Any]) -> SubAgentResult:
        self.calls += 1
        self.owner_id = active_run_id.get()
        self.entered.set()
        try:
            await self.release.wait()
            return SubAgentResult("read", SubAgentType.FILE_OPS, True, {"content": "done"})
        finally:
            self.cleaned.set()


async def collect(loop: AgentLoop, events: list[LoopEvent]) -> None:
    async for event in loop.run():
        events.append(event)


async def drain(task: asyncio.Task[None]) -> None:
    if not task.done():
        task.cancel()
    try:
        await asyncio.wait_for(task, timeout=2)
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [False, True], ids=["explicit-cancel", "consumer-cancel"])
async def test_execution_cancellation_cleans_stage_and_allows_reuse(external: bool) -> None:
    executor = BlockingExecutor()
    loop = AgentLoop(
        "read a file", registry=executor, planner=LocalPlanner(), reflector=DefaultReflector()
    )
    events: list[LoopEvent] = []
    consumer = asyncio.create_task(collect(loop, events))
    try:
        await asyncio.wait_for(executor.entered.wait(), timeout=2)
        if external:
            consumer.cancel()
        else:
            loop.cancel()
        done, pending = await asyncio.wait({consumer}, timeout=2)
        assert done == {consumer}
        assert not pending
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert executor.cleaned.is_set()
        assert [type(event) for event in events] == [PlanEvent, StepStartEvent]
        assert executor.calls == 1
    finally:
        await drain(consumer)

    # Borrowed executor remains usable, and invocation state resets after cancellation.
    executor.release.set()
    resumed: list[LoopEvent] = []
    await asyncio.wait_for(collect(loop, resumed), timeout=2)
    assert isinstance(resumed[-1], FinishEvent)
    assert executor.calls == 2


@pytest.mark.asyncio
async def test_idle_cancel_does_not_poison_next_invocation() -> None:
    executor = BlockingExecutor()
    executor.release.set()
    loop = AgentLoop(
        "read a file", registry=executor, planner=LocalPlanner(), reflector=DefaultReflector()
    )
    loop.cancel()
    events: list[LoopEvent] = []
    await asyncio.wait_for(collect(loop, events), timeout=2)
    assert isinstance(events[-1], FinishEvent)
    loop.cancel()
    assert executor.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_lifecycle_selection_is_per_invocation(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1" if enabled else "0")
    executor = BlockingExecutor()
    loop = AgentLoop(
        "read", registry=executor, planner=LocalPlanner(), reflector=DefaultReflector()
    )
    events: list[LoopEvent] = []
    consumer = asyncio.create_task(collect(loop, events))
    try:
        await asyncio.wait_for(executor.entered.wait(), 2)
        lifecycle = loop._invocation_lifecycle
        assert (lifecycle is not None) == enabled
        if lifecycle is not None:
            assert lifecycle.owner_id == executor.owner_id
            assert len(lifecycle.tasks) == 1
        monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "0" if enabled else "1")
        assert loop._invocation_lifecycle is lifecycle
        loop.cancel()
        done, _ = await asyncio.wait({consumer}, timeout=2)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert executor.cleaned.is_set()
        assert loop._invocation_lifecycle is None
        if lifecycle is not None:
            assert not lifecycle.tasks
    finally:
        await drain(consumer)
    executor.entered.clear()
    resumed: list[LoopEvent] = []
    next_consumer = asyncio.create_task(collect(loop, resumed))
    try:
        await asyncio.wait_for(executor.entered.wait(), 2)
        assert (loop._invocation_lifecycle is not None) == (not enabled)
        executor.release.set()
        await asyncio.wait_for(next_consumer, 2)
        assert isinstance(resumed[-1], FinishEvent)
        assert loop._invocation_lifecycle is None
    finally:
        await drain(next_consumer)


@pytest.mark.asyncio
async def test_lifecycle_setup_failure_allows_next_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentcli.agent.loop as loop_module

    original = loop_module.InvocationLifecycle
    calls = 0

    def fail_once(owner_id: str) -> InvocationLifecycle:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("setup failed")
        return original(owner_id)

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    monkeypatch.setattr(loop_module, "InvocationLifecycle", fail_once)
    executor = BlockingExecutor()
    executor.release.set()
    loop = AgentLoop(
        "read", registry=executor, planner=LocalPlanner(), reflector=DefaultReflector()
    )
    with pytest.raises(RuntimeError, match="setup failed"):
        await collect(loop, [])
    events: list[LoopEvent] = []
    await asyncio.wait_for(collect(loop, events), 2)
    assert isinstance(events[-1], FinishEvent)
    assert calls == 2
    assert loop._invocation_lifecycle is None


@pytest.mark.asyncio
async def test_lifecycle_drain_does_not_log_exception_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    lifecycle = InvocationLifecycle("local-owner")
    entered = asyncio.Event()

    async def worker() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("synthetic-private-marker-95") from None

    task = asyncio.create_task(worker())
    lifecycle.register(task)
    await asyncio.wait_for(entered.wait(), 2)
    with caplog.at_level("DEBUG", logger="agentcli.agent._invocation"):
        await lifecycle.drain()
    assert "synthetic-private-marker-95" not in caplog.text
    assert "Unexpected error cancelling loop task" in caplog.text
    assert task.done()
    assert not lifecycle.tasks


@pytest.mark.asyncio
async def test_legacy_drain_does_not_log_exception_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    loop = AgentLoop(
        "read", registry=BlockingExecutor(), planner=LocalPlanner(), reflector=DefaultReflector()
    )
    entered = asyncio.Event()

    async def worker() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("synthetic-private-marker-legacy-95") from None

    task = asyncio.create_task(worker())
    loop._running_tasks.append(task)
    await asyncio.wait_for(entered.wait(), 2)
    with caplog.at_level("DEBUG", logger="agentcli.agent.loop"):
        await loop._cancel_running_tasks()
    # Existing cleanup swallows the worker failure and clears owned task references.
    assert task.done()
    assert not loop._running_tasks
    assert "synthetic-private-marker-legacy-95" not in caplog.text
    assert "Unexpected error cancelling loop task" in caplog.text
