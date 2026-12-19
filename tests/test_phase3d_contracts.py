"""Passing boundary contracts before Phase 3D follow-up corrections."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from agentcli.agent.events import FinishEvent, LoopEvent, PlanEvent
from agentcli.agent.loop import AgentLoop
from agentcli.agent.reflector import DefaultReflector
from agentcli.config import Config
from agentcli.session import AgentSession
from agentcli.subagents.base import SubAgentResult, SubAgentTask, SubAgentType


@pytest.fixture(autouse=True)
def _hermetic_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")


@pytest.mark.asyncio
async def test_tui_cancels_current_task_with_no_active_loop() -> None:
    from agentcli.ui.tui_app import TUIApplication

    session = AgentSession(config=Config())
    current = asyncio.create_task(asyncio.Event().wait())
    unrelated = asyncio.create_task(asyncio.Event().wait())
    try:
        tui = TUIApplication(session=session, config=session.config)
        tui._is_processing = True
        tui._current_task = current
        binding = next(b for b in tui.kb.bindings if b.keys == ("c-c",))
        binding.handler(MagicMock())
        done, _ = await asyncio.wait({current}, timeout=2)
        assert current in done and current.cancelled()
        assert not unrelated.done() and unrelated.cancelling() == 0
    finally:
        current.cancel()
        unrelated.cancel()
        await asyncio.gather(current, unrelated, return_exceptions=True)
        await session.aclose()


@pytest.mark.asyncio
async def test_normal_overlapping_session_streams_finish_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentcli.session as module

    closed: list[str] = []

    class Registry:
        async def aclose(self) -> None:
            closed.append("registry")

        def __init__(self, **kwargs: Any) -> None:
            pass

    class Loop:
        cumulative_cost_usd = 0.0

        def __init__(self, goal: str, **kwargs: Any) -> None:
            self.goal = goal

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield PlanEvent(plan=[], is_replan=False)
            yield FinishEvent(summary=self.goal)

    monkeypatch.setattr(module, "ToolRegistry", Registry)
    monkeypatch.setattr(module, "AgentLoop", Loop)
    session = AgentSession(config=Config())
    session.mcp_manager.register_tools = MagicMock()  # type: ignore[method-assign]
    first = cast(AsyncGenerator[LoopEvent, None], session.run_loop("first"))
    second = cast(AsyncGenerator[LoopEvent, None], session.run_loop("second"))
    try:
        assert isinstance(await anext(first), PlanEvent)
        assert isinstance(await anext(second), PlanEvent)
        event = await anext(first)
        assert isinstance(event, FinishEvent) and event.summary == "first"
        event = await anext(second)
        assert isinstance(event, FinishEvent) and event.summary == "second"
        assert [e async for e in first] == []
        assert [e async for e in second] == []
        assert closed == ["registry", "registry"]
    finally:
        await first.aclose()
        await second.aclose()
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [None, "0", "1"])
async def test_injected_stage_resources_remain_borrowed_on_reuse(
    monkeypatch: pytest.MonkeyPatch, flag: str | None
) -> None:
    if flag is None:
        monkeypatch.delenv("AGENTCLI_INVOCATION_LIFECYCLE", raising=False)
    else:
        monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", flag)

    class Planner:
        aclose = AsyncMock()

        async def run(self, task: SubAgentTask) -> SubAgentResult:
            return SubAgentResult(
                task.id,
                SubAgentType.PLANNER,
                True,
                {
                    "plan": [
                        {"agent_type": "file_ops", "payload": {"action": "read"}},
                    ]
                },
            )

    class Executor:
        observation_tools = frozenset({"file_ops"})
        aclose = AsyncMock()

        def list_tools(self) -> list[str]:
            return ["file_ops"]

        async def execute(self, name: str, payload: dict[str, Any]) -> SubAgentResult:
            return SubAgentResult("read", SubAgentType.FILE_OPS, True, {"content": "done"})

    class Reflector(DefaultReflector):
        aclose = AsyncMock()

    planner, executor, reflector = Planner(), Executor(), Reflector()
    loop = AgentLoop("read", executor, planner, reflector)
    for _ in range(2):
        async with asyncio.timeout(2):
            events = [event async for event in loop.run()]
        assert isinstance(events[-1], FinishEvent)
    planner.aclose.assert_not_awaited()
    executor.aclose.assert_not_awaited()
    reflector.aclose.assert_not_awaited()
