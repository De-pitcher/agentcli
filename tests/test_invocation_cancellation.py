"""Legacy invocation cancellation contracts, using injected local dependencies."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from agentcli.agent._invocation import InvocationLifecycle
from agentcli.agent.events import FinishEvent, LoopEvent, PlanEvent, ReflectEvent, StepStartEvent
from agentcli.agent.loop import AgentLoop
from agentcli.agent.reflector import DefaultReflector, ReflectDecision, ReflectOutcome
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


class StagePlanner(LocalPlanner):
    def __init__(self, block_call: int) -> None:
        self.calls = 0
        self.block_call = block_call
        self.entered = asyncio.Event()
        self.cleaned = asyncio.Event()

    async def run(self, task: SubAgentTask) -> SubAgentResult:
        self.calls += 1
        if self.calls == self.block_call:
            self.entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.cleaned.set()
        return await super().run(task)


class StageReflector(DefaultReflector):
    def __init__(self, replan: bool) -> None:
        self.replan = replan
        self.entered = asyncio.Event()
        self.cleaned = asyncio.Event()

    async def areflect(
        self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
    ) -> ReflectOutcome:
        if self.replan:
            return ReflectOutcome(ReflectDecision.REPLAN, "replan")
        self.entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.cleaned.set()
        return ReflectOutcome(ReflectDecision.FINISH, "done")


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["plan", "replan", "reflect"])
async def test_enabled_cancel_owns_async_stages(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    planner = StagePlanner(2 if stage == "replan" else (1 if stage == "plan" else 0))
    reflector = StageReflector(stage == "replan")
    executor = BlockingExecutor()
    executor.release.set()
    loop = AgentLoop("read", registry=executor, planner=planner, reflector=reflector)
    events: list[LoopEvent] = []
    consumer = asyncio.create_task(collect(loop, events))
    boundary = reflector if stage == "reflect" else planner
    try:
        await asyncio.wait_for(boundary.entered.wait(), 2)
        loop.cancel()
        loop.cancel()
        done, _ = await asyncio.wait({consumer}, timeout=0.5)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert boundary.cleaned.is_set()
        assert not any(isinstance(event, FinishEvent) for event in events)
    finally:
        await drain(consumer)
    loop.reflector = DefaultReflector()
    planner.block_call = 0
    await asyncio.wait_for(collect(loop, []), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [StepStartEvent, ReflectEvent])
async def test_enabled_cancel_at_yield(
    monkeypatch: pytest.MonkeyPatch, boundary: type[LoopEvent]
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    executor = BlockingExecutor()
    executor.release.set()
    loop = AgentLoop(
        "read", registry=executor, planner=LocalPlanner(), reflector=DefaultReflector()
    )
    stream = loop.run()
    try:
        async for event in stream:
            if isinstance(event, boundary):
                break
        calls = executor.calls
        loop.cancel()
        # Explicit cancellation must not cancel this consumer's unrelated await.
        await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await anext(stream)
        assert executor.calls == calls
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_enabled_repeated_cancel_preserves_executor_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    cleaning = asyncio.Event()
    release = asyncio.Event()

    class CleanupExecutor(BlockingExecutor):
        async def execute(self, agent_type: str, payload: dict[str, Any]) -> SubAgentResult:
            try:
                return await super().execute(agent_type, payload)
            finally:
                cleaning.set()
                await release.wait()

    executor = CleanupExecutor()
    loop = AgentLoop(
        "read", registry=executor, planner=LocalPlanner(), reflector=DefaultReflector()
    )
    consumer = asyncio.create_task(collect(loop, []))
    try:
        await asyncio.wait_for(executor.entered.wait(), 2)
        loop.cancel()
        await asyncio.wait_for(cleaning.wait(), 2)
        loop.cancel()
        done_before_release, _ = await asyncio.wait({consumer}, timeout=0.05)
        assert not done_before_release
        release.set()
        done, _ = await asyncio.wait({consumer}, timeout=0.5)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
    finally:
        release.set()
        await drain(consumer)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [False, True])
@pytest.mark.parametrize("external", [False, True])
async def test_cancelled_stage_cannot_suppress_cancellation(
    monkeypatch: pytest.MonkeyPatch, error: bool, external: bool
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    entered = asyncio.Event()

    class SuppressingPlanner(LocalPlanner):
        async def run(self, task: SubAgentTask) -> SubAgentResult:
            entered.set()
            try:
                await asyncio.Event().wait()
                raise AssertionError("unreachable")
            except asyncio.CancelledError:
                if error:
                    raise RuntimeError("cleanup failed") from None
                return await super().run(task)

    executor = BlockingExecutor()
    executor.release.set()
    loop = AgentLoop(
        "read", registry=executor, planner=SuppressingPlanner(), reflector=DefaultReflector()
    )
    events: list[LoopEvent] = []
    consumer = asyncio.create_task(collect(loop, events))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if external:
            consumer.cancel()
        else:
            loop.cancel()
        done, _ = await asyncio.wait({consumer}, timeout=0.5)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert not events
        assert executor.calls == 0
    finally:
        await drain(consumer)


@pytest.mark.asyncio
async def test_reflection_factory_not_called_before_owned_stage_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = InvocationLifecycle.run_stage
    calls = 0

    async def cancel_second(
        self: InvocationLifecycle, factory: Callable[[], Awaitable[Any]]
    ) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            self.cancel()
        return await original(self, factory)

    class Reflector(DefaultReflector):
        calls = 0

        def areflect(
            self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
        ) -> Awaitable[ReflectOutcome]:
            self.calls += 1

            async def reflect() -> ReflectOutcome:
                return ReflectOutcome(ReflectDecision.FINISH, "done")

            return reflect()

    monkeypatch.setattr(InvocationLifecycle, "run_stage", cancel_second)
    executor = BlockingExecutor()
    executor.release.set()
    reflector = Reflector()
    loop = AgentLoop("read", registry=executor, planner=LocalPlanner(), reflector=reflector)
    with pytest.raises(asyncio.CancelledError):
        await collect(loop, [])
    assert reflector.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [False, True])
async def test_cancelled_reflection_does_not_fallback(
    monkeypatch: pytest.MonkeyPatch, error: bool
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    entered = asyncio.Event()

    class SuppressingReflector(DefaultReflector):
        sync_calls = 0

        async def areflect(
            self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
        ) -> ReflectOutcome:
            entered.set()
            try:
                await asyncio.Event().wait()
                raise AssertionError("unreachable")
            except asyncio.CancelledError:
                if error:
                    raise RuntimeError("reflect cleanup failed") from None
                return ReflectOutcome(ReflectDecision.FINISH, "suppressed")

        def reflect(
            self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
        ) -> ReflectOutcome:
            self.sync_calls += 1
            return super().reflect(goal, plan, results)

    executor = BlockingExecutor()
    executor.release.set()
    reflector = SuppressingReflector()
    loop = AgentLoop("read", registry=executor, planner=LocalPlanner(), reflector=reflector)
    events: list[LoopEvent] = []
    consumer = asyncio.create_task(collect(loop, events))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        loop.cancel()
        done, _ = await asyncio.wait({consumer}, timeout=0.5)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert reflector.sync_calls == 0
        assert not any(isinstance(event, (ReflectEvent, FinishEvent)) for event in events)
    finally:
        await drain(consumer)


@pytest.mark.asyncio
async def test_inline_stages_preserve_context_tokens_and_writes() -> None:
    from contextvars import ContextVar

    marker: ContextVar[str] = ContextVar("stage-marker", default="unset")
    token = marker.set("caller")

    class ContextPlanner(LocalPlanner):
        async def run(self, task: SubAgentTask) -> SubAgentResult:
            marker.reset(token)
            marker.set("planned")
            return await super().run(task)

    class ContextReflector(DefaultReflector):
        async def areflect(
            self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
        ) -> ReflectOutcome:
            assert marker.get() == "planned"
            marker.set("reflected")
            return ReflectOutcome(ReflectDecision.FINISH, "done")

    executor = BlockingExecutor()
    executor.release.set()
    loop = AgentLoop(
        "read", registry=executor, planner=ContextPlanner(), reflector=ContextReflector()
    )
    events: list[LoopEvent] = []
    await collect(loop, events)
    assert isinstance(events[-1], FinishEvent)
    assert marker.get() == "reflected"


@pytest.mark.asyncio
async def test_enabled_stale_cancellation_count_is_not_new_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")

    async def consumer() -> None:
        current = asyncio.current_task()
        assert current is not None
        current.cancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            pass
        before = current.cancelling()
        executor = BlockingExecutor()
        executor.release.set()
        loop = AgentLoop(
            "read", registry=executor, planner=LocalPlanner(), reflector=DefaultReflector()
        )
        events: list[LoopEvent] = []
        await collect(loop, events)
        assert isinstance(events[-1], FinishEvent)
        assert current.cancelling() == before

    await asyncio.wait_for(asyncio.create_task(consumer()), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [False, True])
async def test_sync_stage_cancel_does_not_leak_into_consumer(
    monkeypatch: pytest.MonkeyPatch, error: bool
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    executor = BlockingExecutor()
    loop: AgentLoop

    class CancellingPlanner(LocalPlanner):
        async def run(self, task: SubAgentTask) -> SubAgentResult:
            loop.cancel()
            if error:
                raise RuntimeError("cancelled synchronously")
            return await super().run(task)

    loop = AgentLoop(
        "read", registry=executor, planner=CancellingPlanner(), reflector=DefaultReflector()
    )
    current = asyncio.current_task()
    assert current is not None
    before = current.cancelling()
    with pytest.raises(asyncio.CancelledError):
        await collect(loop, [])
    await asyncio.sleep(0)
    assert current.cancelling() == before
    assert executor.calls == 0


@pytest.mark.asyncio
async def test_simultaneous_owned_and_external_cancel_preserves_external_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    planner = StagePlanner(1)
    loop = AgentLoop(
        "read", registry=BlockingExecutor(), planner=planner, reflector=DefaultReflector()
    )
    consumer = asyncio.create_task(collect(loop, []))
    try:
        await asyncio.wait_for(planner.entered.wait(), 2)
        loop.cancel()
        consumer.cancel()
        done, _ = await asyncio.wait({consumer}, timeout=0.5)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert consumer.cancelling() == 1
        assert planner.cleaned.is_set()
    finally:
        await drain(consumer)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [False, True])
async def test_executor_cannot_suppress_external_cancellation(
    monkeypatch: pytest.MonkeyPatch, error: bool
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    entered = asyncio.Event()

    class SuppressingExecutor(BlockingExecutor):
        async def execute(self, agent_type: str, payload: dict[str, Any]) -> SubAgentResult:
            if entered.is_set():
                return SubAgentResult("read", SubAgentType.FILE_OPS, True, {"content": "done"})
            entered.set()
            try:
                await asyncio.Event().wait()
                raise AssertionError("unreachable")
            except asyncio.CancelledError:
                if error:
                    raise RuntimeError("executor cleanup failed") from None
                return SubAgentResult("read", SubAgentType.FILE_OPS, True, {"content": "done"})

    loop = AgentLoop(
        "read", registry=SuppressingExecutor(), planner=LocalPlanner(), reflector=DefaultReflector()
    )
    events: list[LoopEvent] = []
    consumer = asyncio.create_task(collect(loop, events))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        consumer.cancel()
        done, _ = await asyncio.wait({consumer}, timeout=0.5)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert [type(event) for event in events] == [PlanEvent, StepStartEvent]
    finally:
        await drain(consumer)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["planner", "reflector"])
@pytest.mark.parametrize("as_future", [False, True])
async def test_direct_borrowed_stage_task_survives_invocation_cancel(
    monkeypatch: pytest.MonkeyPatch, stage: str, as_future: bool
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    release = asyncio.Event()
    boundary = asyncio.Event()
    expected: Any = (
        SubAgentResult(
            "plan",
            SubAgentType.PLANNER,
            True,
            {"plan": [{"agent_type": "file_ops", "payload": {"action": "read"}}]},
        )
        if stage == "planner"
        else ReflectOutcome(ReflectDecision.FINISH, "done")
    )

    async def shared_work() -> Any:
        await release.wait()
        return expected

    producer = asyncio.create_task(shared_work())
    shared: asyncio.Future[Any] = producer
    if as_future:
        shared = asyncio.get_running_loop().create_future()

        def complete(done: asyncio.Task[Any]) -> None:
            if not shared.done():
                shared.set_result(done.result())

        producer.add_done_callback(complete)

    async def other_consumer() -> Any:
        return await shared

    other = asyncio.create_task(other_consumer())

    class BorrowedPlanner:
        def run(self, task: SubAgentTask) -> asyncio.Future[Any]:
            boundary.set()
            return shared

    class BorrowedReflector(DefaultReflector):
        def areflect(
            self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
        ) -> asyncio.Future[Any]:
            boundary.set()
            return shared

    executor = BlockingExecutor()
    executor.release.set()
    planner: Any = BorrowedPlanner() if stage == "planner" else LocalPlanner()
    reflector = BorrowedReflector() if stage == "reflector" else DefaultReflector()
    loop = AgentLoop("read", registry=executor, planner=planner, reflector=reflector)
    consumer = asyncio.create_task(collect(loop, []))
    try:
        await asyncio.wait_for(boundary.wait(), 2)
        loop.cancel()
        done, _ = await asyncio.wait({consumer}, timeout=0.5)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert not shared.done()
        release.set()
        assert await asyncio.wait_for(other, 2) is expected
    finally:
        release.set()
        await drain(consumer)
        try:
            await asyncio.wait_for(other, 2)
        except asyncio.CancelledError:
            pass
