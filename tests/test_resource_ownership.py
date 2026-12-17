"""TDD tests for Step 2: RunContext/ToolRegistry.aclose() ownership & TUI cancellation."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agentcli.agent.events import FinishEvent, LoopEvent, PlanEvent
from agentcli.agent.registry import ToolRegistry
from agentcli.config import Config
from agentcli.policy import RunPolicy
from agentcli.runtime import RunContext
from agentcli.session import AgentSession


@pytest.mark.asyncio
async def test_tool_registry_aclose_preserves_borrowed_context(tmp_path: Path) -> None:
    """Borrowed RunContext (_owns_context=False) must NOT be closed by ToolRegistry.aclose()."""
    closed = False
    context = RunContext(policy=RunPolicy(root=tmp_path, allow_execution=False))
    original_aclose = context.aclose

    async def tracked_aclose() -> None:
        nonlocal closed
        closed = True
        await original_aclose()

    context.aclose = tracked_aclose  # type: ignore[method-assign]
    registry = ToolRegistry(context=context)
    try:
        await registry.aclose()
        assert not closed
    finally:
        await original_aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["normal", "exception", "cancel"])
async def test_session_run_loop_closes_owned_registry(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """AgentSession.run_loop() must call registry.aclose() on normal, error, and cancel."""
    import agentcli.session as session_mod

    closed_count = 0

    class FakeRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.closed = False

        def load_plugin_file(self, path: str) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal closed_count
            self.closed = True
            closed_count += 1

    class FakeLoop:
        cumulative_cost_usd = 0.0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield PlanEvent(iteration=1, plan=[], is_replan=False)
            if outcome == "exception":
                raise RuntimeError("boom")
            if outcome == "cancel":
                await asyncio.Event().wait()
            yield FinishEvent(iteration=1, summary="done")

    monkeypatch.setattr(session_mod, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(session_mod, "AgentLoop", FakeLoop)

    session = AgentSession(config=Config())
    session.mcp_manager = MagicMock()
    session.mcp_manager.register_tools = MagicMock()
    session.mcp_manager.aclose = AsyncMock()

    stream = session.run_loop("test goal")
    if outcome == "normal":
        events = [e async for e in stream]
        assert any(isinstance(e, FinishEvent) for e in events)
    elif outcome == "exception":
        with pytest.raises(RuntimeError, match="boom"):
            async for _ in stream:
                pass
    else:
        async with aclosing(stream):  # type: ignore[type-var]
            first = await anext(stream)
            assert isinstance(first, PlanEvent)

    assert closed_count == 1
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["normal", "error", "interrupt"])
async def test_cli_run_goal_closes_registry_and_session(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """cli.run_goal() must close both ToolRegistry and AgentSession on all exit paths."""
    import agentcli.agent.loop as loop_mod
    import agentcli.agent.registry as reg_mod
    import agentcli.cli as cli_mod

    registry_closed = 0
    session_closed = 0

    class FakeSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.mcp_manager = MagicMock()
            self.mcp_manager.register_tools = MagicMock()

        async def initialize_mcp(self) -> None:
            pass

        async def auto_ground_workspace(self) -> str | None:
            return None

        async def aclose(self) -> None:
            nonlocal session_closed
            session_closed += 1

    class FakeRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def load_plugin_file(self, path: str) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal registry_closed
            registry_closed += 1

    class FakeLoop:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            if outcome == "error":
                raise RuntimeError("goal failed")
            if outcome == "interrupt":
                raise KeyboardInterrupt
            yield FinishEvent(iteration=1, summary="done")

    monkeypatch.setattr(cli_mod, "AgentSession", FakeSession)
    monkeypatch.setattr(reg_mod, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(loop_mod, "AgentLoop", FakeLoop)

    cfg = Config()
    cfg.routing.enabled = False
    args = argparse.Namespace(
        goal="build something",
        file=[],
        model=None,
        max_iterations=2,
        max_cost=None,
        no_rich=True,
    )
    code = await cli_mod.run_goal(args, cfg)
    if outcome == "normal":
        assert code == cli_mod.ExitCode.SUCCESS
    elif outcome == "interrupt":
        assert code == cli_mod.ExitCode.USER_INTERRUPT
    else:
        assert code == cli_mod.ExitCode.GENERAL_ERROR

    assert registry_closed == 1
    assert session_closed == 1


@pytest.mark.asyncio
async def test_tui_ctrl_c_cancels_active_loop_and_current_task() -> None:
    """TUI Ctrl+C handler must call loop.cancel() when an active loop is tracked."""
    from agentcli.ui.tui_app import TUIApplication

    cfg = Config()
    session = AgentSession(config=cfg)
    tui = TUIApplication(session=session, config=cfg)
    try:
        dummy_task = asyncio.create_task(asyncio.Event().wait())
        loop_mock = MagicMock()
        tui._is_processing = True
        tui._current_task = dummy_task
        session._active_loop = loop_mock

        # Find the c-c keybinding handler
        cc_bindings = [b for b in tui.kb.bindings if b.keys == ("c-c",)]
        assert cc_bindings
        event = MagicMock()
        cc_bindings[0].handler(event)

        loop_mock.cancel.assert_called_once()
        assert dummy_task.cancelling() > 0 or dummy_task.cancelled()

        dummy_task.cancel()
        await asyncio.gather(dummy_task, return_exceptions=True)
    finally:
        await session.aclose()
