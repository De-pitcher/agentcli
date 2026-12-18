"""TDD tests for Step 2: RunContext/ToolRegistry.aclose() ownership & TUI cancellation."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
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


@pytest.fixture(autouse=True)
def _hermetic_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")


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


@pytest.mark.asyncio
async def test_session_overlapping_run_loops_track_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exiting a second overlapping run_loop must not clear the first invocation's active loop."""
    import agentcli.session as session_mod

    created_loops: list[Any] = []

    class FakeRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def load_plugin_file(self, path: str) -> None:
            pass

        async def aclose(self) -> None:
            pass

    class FakeLoop:
        cumulative_cost_usd = 0.0

        def __init__(self, goal: str, *args: Any, **kwargs: Any) -> None:
            self.goal = goal
            self.cancelled = False
            created_loops.append(self)

        def cancel(self) -> None:
            self.cancelled = True

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield PlanEvent(iteration=1, plan=[], is_replan=False)
            yield FinishEvent(iteration=1, summary=self.goal)

    monkeypatch.setattr(session_mod, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(session_mod, "AgentLoop", FakeLoop)

    session = AgentSession(config=Config())
    session.mcp_manager = MagicMock()
    session.mcp_manager.register_tools = MagicMock()
    session.mcp_manager.aclose = AsyncMock()

    stream1 = session.run_loop("first")
    stream2 = session.run_loop("second")
    try:
        ev1 = await anext(stream1)
        assert isinstance(ev1, PlanEvent)
        ev2 = await anext(stream2)
        assert isinstance(ev2, PlanEvent)
        assert len(created_loops) == 2
        loop1, loop2 = created_loops

        # Drain and close second invocation while first is still active
        remaining2 = [e async for e in stream2]
        assert any(isinstance(e, FinishEvent) and e.summary == "second" for e in remaining2)

        # First invocation's loop must still be tracked (not cleared by second's finally)
        assert session._active_loop is loop1
        assert loop2 is not loop1

        # Drain first invocation; active loop should now be cleared
        remaining1 = [e async for e in stream1]
        assert any(isinstance(e, FinishEvent) and e.summary == "first" for e in remaining1)
        assert session._active_loop is None
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_tui_ctrl_c_cancels_only_own_task_loop_when_overlapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI Ctrl+C must cancel only the loop bound to its own _current_task, not overlapping loops."""
    import agentcli.session as session_mod
    from agentcli.ui.tui_app import TUIApplication

    started: dict[str, asyncio.Event] = {
        "tui-goal": asyncio.Event(),
        "other-goal": asyncio.Event(),
    }
    loops_by_goal: dict[str, Any] = {}

    class FakeRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def load_plugin_file(self, path: str) -> None:
            pass

        async def aclose(self) -> None:
            pass

    class FakeLoop:
        cumulative_cost_usd = 0.0

        def __init__(self, goal: str, *args: Any, **kwargs: Any) -> None:
            self.goal = goal
            self.cancel = MagicMock()
            loops_by_goal[goal] = self

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield PlanEvent(iteration=1, plan=[], is_replan=False)
            started[self.goal].set()
            await asyncio.Event().wait()

    monkeypatch.setattr(session_mod, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(session_mod, "AgentLoop", FakeLoop)

    cfg = Config()
    session = AgentSession(config=cfg)
    session.mcp_manager = MagicMock()
    session.mcp_manager.register_tools = MagicMock()
    session.mcp_manager.aclose = AsyncMock()
    tui = TUIApplication(session=session, config=cfg)

    async def _drive(goal: str) -> None:
        async for _ in session.run_loop(goal):
            pass

    tui_task = asyncio.create_task(_drive("tui-goal"))
    other_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(started["tui-goal"].wait(), timeout=2.0)
        # Start an unrelated overlapping loop AFTER tui_task so shared _active_loop would be overwritten
        other_task = asyncio.create_task(_drive("other-goal"))
        await asyncio.wait_for(started["other-goal"].wait(), timeout=2.0)

        tui._is_processing = True
        tui._current_task = tui_task

        cc_bindings = [b for b in tui.kb.bindings if b.keys == ("c-c",)]
        assert cc_bindings
        cc_bindings[0].handler(MagicMock())

        loops_by_goal["tui-goal"].cancel.assert_called_once()
        loops_by_goal["other-goal"].cancel.assert_not_called()

        done, _ = await asyncio.wait({tui_task}, timeout=2.0)
        assert tui_task in done and tui_task.cancelled()
        assert not other_task.done() and other_task.cancelling() == 0

        # Backward compatibility: explicit tui._active_loop is still honored
        explicit_loop = MagicMock()
        dummy_task = asyncio.create_task(asyncio.Event().wait())
        try:
            tui._is_processing = True
            tui._current_task = dummy_task
            tui._active_loop = explicit_loop  # type: ignore[attr-defined]
            cc_bindings[0].handler(MagicMock())
            explicit_loop.cancel.assert_called_once()
            loops_by_goal["other-goal"].cancel.assert_not_called()
        finally:
            delattr(tui, "_active_loop")
            dummy_task.cancel()
            await asyncio.gather(dummy_task, return_exceptions=True)
    finally:
        tui_task.cancel()
        if other_task is not None:
            other_task.cancel()
            await asyncio.gather(tui_task, other_task, return_exceptions=True)
        else:
            await asyncio.gather(tui_task, return_exceptions=True)
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["normal", "exception", "cancel"])
async def test_session_run_loop_cleanup_error_does_not_mask_primary_outcome(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
) -> None:
    """Cleanup failure in registry.aclose() must be logged and never mask primary outcome."""
    import logging

    import agentcli.session as session_mod

    close_attempts = 0

    class FailingRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def load_plugin_file(self, path: str) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal close_attempts
            close_attempts += 1
            raise RuntimeError("close boom")

    started = asyncio.Event()

    class FakeLoop:
        cumulative_cost_usd = 0.0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield PlanEvent(iteration=1, plan=[], is_replan=False)
            if outcome == "exception":
                raise ValueError("primary")
            if outcome == "cancel":
                started.set()
                await asyncio.Event().wait()
            yield FinishEvent(iteration=1, summary="done")

    monkeypatch.setattr(session_mod, "ToolRegistry", FailingRegistry)
    monkeypatch.setattr(session_mod, "AgentLoop", FakeLoop)

    session = AgentSession(config=Config())
    session.mcp_manager = MagicMock()
    session.mcp_manager.register_tools = MagicMock()
    session.mcp_manager.aclose = AsyncMock()

    try:
        with caplog.at_level(logging.WARNING, logger="agentcli.session"):
            if outcome == "normal":
                events = [e async for e in session.run_loop("test goal")]
                assert any(isinstance(e, FinishEvent) for e in events)
            elif outcome == "exception":
                with pytest.raises(ValueError, match="primary"):
                    async for _ in session.run_loop("test goal"):
                        pass
            else:

                async def _consume() -> None:
                    async for _ in session.run_loop("test goal"):
                        pass

                task = asyncio.create_task(_consume())
                await asyncio.wait_for(started.wait(), timeout=2.0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        assert close_attempts == 1
        assert any("tool registry" in rec.message for rec in caplog.records)
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["normal", "error", "interrupt"])
async def test_cli_run_goal_cleanup_error_does_not_mask_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
) -> None:
    """Cleanup failures in cli.run_goal() must be logged, still close session, and preserve ExitCode."""
    import logging

    import agentcli.agent.loop as loop_mod
    import agentcli.agent.registry as reg_mod
    import agentcli.cli as cli_mod

    registry_attempts = 0
    session_attempts = 0

    class FailingSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.mcp_manager = MagicMock()
            self.mcp_manager.register_tools = MagicMock()

        async def initialize_mcp(self) -> None:
            pass

        async def auto_ground_workspace(self) -> str | None:
            return None

        async def aclose(self) -> None:
            nonlocal session_attempts
            session_attempts += 1
            raise RuntimeError("session close boom")

    class FailingRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def load_plugin_file(self, path: str) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal registry_attempts
            registry_attempts += 1
            raise RuntimeError("registry close boom")

    class FakeLoop:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            if outcome == "error":
                raise RuntimeError("goal failed")
            if outcome == "interrupt":
                raise KeyboardInterrupt
            yield FinishEvent(iteration=1, summary="done")

    monkeypatch.setattr(cli_mod, "AgentSession", FailingSession)
    monkeypatch.setattr(reg_mod, "ToolRegistry", FailingRegistry)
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
    with caplog.at_level(logging.WARNING, logger="agentcli.cli"):
        code = await cli_mod.run_goal(args, cfg)

    if outcome == "normal":
        assert code == cli_mod.ExitCode.SUCCESS
    elif outcome == "interrupt":
        assert code == cli_mod.ExitCode.USER_INTERRUPT
    else:
        assert code == cli_mod.ExitCode.GENERAL_ERROR

    assert registry_attempts == 1
    assert session_attempts == 1
    assert any("tool registry" in rec.message for rec in caplog.records)
    assert any("session" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_agent_loop_aclose_disposes_only_owned_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AgentLoop.aclose() must close owned client/planner/registry and never close borrowed ones."""
    import agentcli.agent.loop as loop_mod
    import agentcli.openrouter_client as or_mod
    import agentcli.subagents.planner as planner_mod
    from agentcli.agent.reflector import LLMReflector

    created_clients: list[Any] = []
    registry_closed = 0

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.closed = 0
            created_clients.append(self)

        async def aclose(self) -> None:
            self.closed += 1

    class FakeRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal registry_closed
            registry_closed += 1

    monkeypatch.setattr(or_mod, "OpenRouterClient", FakeClient)
    monkeypatch.setattr(planner_mod, "OpenRouterClient", FakeClient)
    monkeypatch.setattr(loop_mod, "ToolRegistry", FakeRegistry)

    cfg = Config()
    owned_loop = loop_mod.AgentLoop(goal="owned test", config=cfg)
    # Trigger lazy client creation in owned default PlannerAgent
    assert isinstance(owned_loop.planner, planner_mod.PlannerAgent)
    await owned_loop.planner._get_client(cfg)
    assert len(created_clients) == 2  # reflector client + planner client

    await owned_loop.aclose()
    assert all(c.closed == 1 for c in created_clients)
    assert registry_closed == 1

    # Borrowed/injected resources must NEVER be closed by AgentLoop.aclose()
    borrowed_client: Any = FakeClient()
    borrowed_reflector = LLMReflector(client=borrowed_client)
    borrowed_planner = MagicMock()
    borrowed_planner.aclose = AsyncMock()
    borrowed_registry = MagicMock()
    borrowed_registry.aclose = AsyncMock()

    borrowed_loop = loop_mod.AgentLoop(
        goal="borrowed test",
        registry=borrowed_registry,
        planner=borrowed_planner,
        reflector=borrowed_reflector,
        config=cfg,
    )
    await borrowed_loop.aclose()
    assert borrowed_client.closed == 0
    borrowed_planner.aclose.assert_not_awaited()
    borrowed_registry.aclose.assert_not_awaited()


@pytest.mark.asyncio
async def test_invocation_lifecycle_disabled_restores_legacy_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AGENTCLI_INVOCATION_LIFECYCLE=0 must disable new #95 cleanup and Ctrl+C loop cancel hooks."""
    import agentcli.agent.loop as loop_mod
    import agentcli.agent.registry as reg_mod
    import agentcli.cli as cli_mod
    import agentcli.session as session_mod
    from agentcli.ui.tui_app import TUIApplication

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "0")

    # 1. AgentSession.run_loop() skips active-loop tracking and registry/loop aclose()
    session_reg_closed = 0
    session_loop_closed = 0
    observed_active_loop: list[Any] = []

    class FakeSessionRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def load_plugin_file(self, path: str) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal session_reg_closed
            session_reg_closed += 1

    class FakeSessionLoop:
        cumulative_cost_usd = 0.0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            observed_active_loop.append(session._active_loop)
            yield FinishEvent(iteration=1, summary="done")

        async def aclose(self) -> None:
            nonlocal session_loop_closed
            session_loop_closed += 1

    monkeypatch.setattr(session_mod, "ToolRegistry", FakeSessionRegistry)
    monkeypatch.setattr(session_mod, "AgentLoop", FakeSessionLoop)

    session = AgentSession(config=Config())
    session.mcp_manager = MagicMock()
    session.mcp_manager.register_tools = MagicMock()
    session.mcp_manager.aclose = AsyncMock()
    try:
        events = [e async for e in session.run_loop("legacy goal")]
        assert any(isinstance(e, FinishEvent) for e in events)
        assert observed_active_loop == [None]
        assert session_reg_closed == 0
        assert session_loop_closed == 0
    finally:
        await session.aclose()

    # 2. cli.run_goal() skips loop/registry/session aclose()
    cli_reg_closed = 0
    cli_session_closed = 0
    cli_loop_closed = 0

    class FakeCliSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.mcp_manager = MagicMock()
            self.mcp_manager.register_tools = MagicMock()

        async def initialize_mcp(self) -> None:
            pass

        async def auto_ground_workspace(self) -> str | None:
            return None

        async def aclose(self) -> None:
            nonlocal cli_session_closed
            cli_session_closed += 1

    class FakeCliRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def load_plugin_file(self, path: str) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal cli_reg_closed
            cli_reg_closed += 1

    class FakeCliLoop:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield FinishEvent(iteration=1, summary="done")

        async def aclose(self) -> None:
            nonlocal cli_loop_closed
            cli_loop_closed += 1

    monkeypatch.setattr(cli_mod, "AgentSession", FakeCliSession)
    monkeypatch.setattr(reg_mod, "ToolRegistry", FakeCliRegistry)
    monkeypatch.setattr(loop_mod, "AgentLoop", FakeCliLoop)

    cfg = Config()
    cfg.routing.enabled = False
    args = argparse.Namespace(
        goal="legacy cli goal",
        file=[],
        model=None,
        max_iterations=2,
        max_cost=None,
        no_rich=True,
    )
    code = await cli_mod.run_goal(args, cfg)
    assert code == cli_mod.ExitCode.SUCCESS
    assert cli_loop_closed == 0
    assert cli_reg_closed == 0
    assert cli_session_closed == 0

    # 3. TUIApplication._handle_ctrl_c cancels _current_task without calling active_loop.cancel()
    tui_session = AgentSession(config=cfg)
    tui = TUIApplication(session=tui_session, config=cfg)
    dummy_task = asyncio.create_task(asyncio.Event().wait())
    try:
        loop_mock = MagicMock()
        tui._is_processing = True
        tui._current_task = dummy_task
        tui_session._active_loop = loop_mock

        cc_bindings = [b for b in tui.kb.bindings if b.keys == ("c-c",)]
        assert cc_bindings
        cc_bindings[0].handler(MagicMock())

        loop_mock.cancel.assert_not_called()
        assert dummy_task.cancelling() > 0 or dummy_task.cancelled()
    finally:
        dummy_task.cancel()
        await asyncio.gather(dummy_task, return_exceptions=True)
        await tui_session.aclose()


@pytest.mark.asyncio
async def test_agent_loop_aclose_runs_remaining_cleanups_on_cancelled_error() -> None:
    """F1: If reflector.aclose raises CancelledError, planner and registry aclose must still run."""
    import agentcli.agent.loop as loop_mod

    loop = loop_mod.AgentLoop(goal="cancel during aclose")
    real_reg_aclose = loop.registry.aclose  # type: ignore[attr-defined]
    real_planner_aclose = loop.planner.aclose  # type: ignore[attr-defined]
    reflector_aclose = AsyncMock(side_effect=asyncio.CancelledError)
    planner_aclose = AsyncMock(side_effect=real_planner_aclose)
    registry_aclose = AsyncMock(side_effect=real_reg_aclose)

    loop.reflector.aclose = reflector_aclose  # type: ignore[attr-defined]
    loop.planner.aclose = planner_aclose  # type: ignore[attr-defined]
    loop.registry.aclose = registry_aclose  # type: ignore[attr-defined]

    with pytest.raises(asyncio.CancelledError):
        await loop.aclose()

    assert reflector_aclose.await_count == 1
    assert planner_aclose.await_count == 1
    assert registry_aclose.await_count == 1


@pytest.mark.asyncio
async def test_invocation_lifecycle_close_launches_reraises_cancelled_error_after_finish() -> None:
    """F3: close_launches() must let launch_scope.close() finish and then re-raise CancelledError."""
    from agentcli.agent._invocation import InvocationLifecycle

    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    class FakeLaunchScope:
        closed = False

        async def close(self) -> None:
            started.set()
            await release.wait()
            finished.set()

    lifecycle = InvocationLifecycle("f3-owner")
    lifecycle.launch_scope = FakeLaunchScope()  # type: ignore[assignment]
    lifecycle.cancel()

    task = asyncio.create_task(lifecycle.close_launches())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2.0)
    assert finished.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["normal", "error"])
@pytest.mark.parametrize("lifecycle_flag", ["1", "0"])
async def test_cli_run_mesh_closes_session_and_honors_rollback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    outcome: str,
    lifecycle_flag: str,
) -> None:
    """F2: run_mesh must close AgentSession on normal/error exits and honor =0 rollback."""
    import agentcli.cli as cli_mod
    import agentcli.mesh as mesh_mod
    import agentcli.session as session_mod
    from agentcli.agent.events import LoopErrorEvent

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", lifecycle_flag)
    session_closed = 0

    class FakeSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run_loop(self, goal: str) -> AsyncIterator[LoopEvent]:
            if outcome == "error":
                yield LoopErrorEvent(error="mesh boom")
                return
            yield FinishEvent(iteration=1, summary="mesh done")

        async def aclose(self) -> None:
            nonlocal session_closed
            session_closed += 1

    class FakeWorkspace:
        def __init__(self) -> None:
            self.resolved_path = tmp_path

    class FakeWorkspaceRegistry:
        def load_from_config(self, *args: Any, **kwargs: Any) -> None:
            pass

        def list_workspaces(self) -> list[Any]:
            return [FakeWorkspace()]

        def auto_discover(self, *args: Any, **kwargs: Any) -> None:
            pass

        def get(self, name: str) -> Any:
            return FakeWorkspace()

    class FakeGraph:
        def __init__(self, registry: Any) -> None:
            pass

        def topological_sort(self, target_workspaces: Any = None) -> list[str]:
            return ["pkg-a"]

    monkeypatch.setattr(session_mod, "AgentSession", FakeSession)
    monkeypatch.setattr(mesh_mod, "WorkspaceRegistry", FakeWorkspaceRegistry)
    monkeypatch.setattr(mesh_mod, "ProjectDependencyGraph", FakeGraph)

    cfg = Config()
    args = argparse.Namespace(mesh_command="run", task="check", repos=None)
    code = await cli_mod.run_mesh(args, cfg)

    expected_code = (
        cli_mod.ExitCode.SUCCESS if outcome == "normal" else cli_mod.ExitCode.GENERAL_ERROR
    )
    assert code == expected_code
    expected_closed = 1 if lifecycle_flag == "1" else 0
    assert session_closed == expected_closed


@pytest.mark.parametrize("outcome", ["normal", "error"])
@pytest.mark.parametrize("borrowed_registry", [False, True])
@pytest.mark.parametrize("lifecycle_flag", ["1", "0"])
def test_arena_runner_closes_owned_resources_preserves_borrowed_and_honors_rollback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    outcome: str,
    borrowed_registry: bool,
    lifecycle_flag: str,
) -> None:
    """F2: BenchmarkRunner closes owned loop/registry, preserves borrowed registry, honors =0."""
    import agentcli.arena.runner as runner_mod
    from agentcli.arena.task import BenchmarkTask, TaskCategory

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", lifecycle_flag)

    owned_registry_closed = 0
    loop_closed = 0

    class FakeRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal owned_registry_closed
            owned_registry_closed += 1

    class FakeLoop:
        cumulative_cost_usd = 0.01

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield PlanEvent(iteration=1, plan=[], is_replan=False)
            if outcome == "error":
                raise RuntimeError("arena boom")
            yield FinishEvent(iteration=1, summary="arena done")

        async def aclose(self) -> None:
            nonlocal loop_closed
            loop_closed += 1

    monkeypatch.setattr(runner_mod, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(runner_mod, "AgentLoop", FakeLoop)

    borrowed_reg = MagicMock()
    borrowed_reg.aclose = AsyncMock()
    runner = runner_mod.BenchmarkRunner(
        config=Config(),
        registry=borrowed_reg if borrowed_registry else None,
    )
    task = BenchmarkTask(
        id="t1",
        title="t1",
        category=TaskCategory.BUG_FIX,
        description="fix bug",
        prompt="fix it",
        max_iterations=1,
        timeout_seconds=10,
    )
    _, _, _, err = runner._drive_agent_in_workspace(task, tmp_path)
    if outcome == "error":
        assert err == "arena boom"
    else:
        assert err is None

    if lifecycle_flag == "1":
        assert loop_closed == 1
        assert owned_registry_closed == (0 if borrowed_registry else 1)
    else:
        assert loop_closed == 0
        assert owned_registry_closed == 0
    borrowed_reg.aclose.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["normal", "error"])
@pytest.mark.parametrize("lifecycle_flag", ["1", "0"])
async def test_watcher_attempt_repair_closes_loop_and_registry_and_honors_rollback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    outcome: str,
    lifecycle_flag: str,
) -> None:
    """F2: ContinuousTDDRunner.attempt_repair closes loop & registry and honors =0 rollback."""
    import agentcli.watcher as watcher_mod

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", lifecycle_flag)

    registry_closed = 0
    loop_closed = 0

    class FakeRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal registry_closed
            registry_closed += 1

    class FakeLoop:
        cumulative_cost_usd = 0.0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield PlanEvent(iteration=1, plan=[], is_replan=False)
            if outcome == "error":
                raise RuntimeError("watcher boom")
            yield FinishEvent(iteration=1, summary="repaired")

        async def aclose(self) -> None:
            nonlocal loop_closed
            loop_closed += 1

    monkeypatch.setattr(watcher_mod, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(watcher_mod, "AgentLoop", FakeLoop)

    cfg = Config()
    cfg.routing.enabled = False
    tdd_runner = watcher_mod.ContinuousTDDRunner(config=cfg, root_dir=tmp_path)
    tdd_runner.worktree_manager = MagicMock()
    tdd_runner.worktree_manager.is_git_repo.return_value = True
    tdd_runner.worktree_manager.create_worktree = AsyncMock(
        return_value=(tmp_path, "repair-branch")
    )
    tdd_runner.worktree_manager.get_patch = AsyncMock(return_value="")
    tdd_runner.worktree_manager.remove_worktree = AsyncMock()
    tdd_runner.run_tests = AsyncMock(  # type: ignore[method-assign]
        return_value=watcher_mod.TestExecutionResult(
            passed=True,
            return_code=0,
            stdout="ok",
            stderr="",
            duration_seconds=0.1,
            failure_summary="",
        )
    )

    failure = watcher_mod.TestExecutionResult(
        passed=False,
        return_code=1,
        stdout="FAILED",
        stderr="",
        duration_seconds=0.1,
        failure_summary="1 failed",
    )
    ok = await tdd_runner.attempt_repair(failure)
    assert ok is (outcome == "normal")
    expected_closed = 1 if lifecycle_flag == "1" else 0
    assert loop_closed == expected_closed
    assert registry_closed == expected_closed
    tdd_runner.worktree_manager.remove_worktree.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_resource_safely_sanitizes_diagnostics_and_returns_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F01: close_resource_safely returns bool status and never leaks exception message/traceback."""
    import logging

    from agentcli.agent.outcome import close_resource_safely

    log = logging.getLogger("test.close_resource_safely")

    class GoodResource:
        async def aclose(self) -> None:
            return None

    class SecretFailingResource:
        async def aclose(self) -> None:
            raise RuntimeError("SYNTHETIC_SECRET_95")

    assert await close_resource_safely(None, "test resource", log) is True
    assert await close_resource_safely(GoodResource(), "test resource", log) is True

    with caplog.at_level(logging.WARNING, logger="test.close_resource_safely"):
        result = await close_resource_safely(SecretFailingResource(), "test resource", log)

    assert result is False
    formatter = logging.Formatter("%(levelname)s:%(name)s:%(message)s")
    formatted = "\n".join(formatter.format(rec) for rec in caplog.records)
    assert "SYNTHETIC_SECRET_95" not in formatted
    assert "Traceback" not in formatted
    assert "test resource" in formatted
    assert "RuntimeError" in formatted


@pytest.mark.asyncio
async def test_agent_loop_aclose_tracks_exact_owned_references_and_is_idempotent() -> None:
    """F02: AgentLoop.aclose() must close only originally owned instances once, never swapped-in doubles."""
    import agentcli.agent.loop as loop_mod

    loop = loop_mod.AgentLoop(goal="g")
    orig_registry = loop.registry
    orig_planner = loop.planner
    orig_reflector = loop.reflector

    real_reg_aclose = orig_registry.aclose  # type: ignore[attr-defined]
    real_planner_aclose = orig_planner.aclose  # type: ignore[attr-defined]
    orig_reg_calls = 0
    orig_planner_calls = 0

    async def tracked_reg_aclose() -> None:
        nonlocal orig_reg_calls
        orig_reg_calls += 1
        await real_reg_aclose()

    async def tracked_planner_aclose() -> None:
        nonlocal orig_planner_calls
        orig_planner_calls += 1
        await real_planner_aclose()

    orig_reflector_aclose = AsyncMock()
    orig_registry.aclose = tracked_reg_aclose  # type: ignore[attr-defined]
    orig_planner.aclose = tracked_planner_aclose  # type: ignore[attr-defined]
    orig_reflector.aclose = orig_reflector_aclose  # type: ignore[attr-defined]

    borrowed_registry = MagicMock(aclose=AsyncMock())
    borrowed_planner = MagicMock(aclose=AsyncMock())
    borrowed_reflector = MagicMock(aclose=AsyncMock())
    loop.registry = borrowed_registry
    loop.planner = borrowed_planner
    loop.reflector = borrowed_reflector

    try:
        await loop.aclose()
        await loop.aclose()
        assert orig_reg_calls == 1
        assert orig_planner_calls == 1
        assert orig_reflector_aclose.await_count == 1
        assert borrowed_registry.aclose.await_count == 0
        assert borrowed_planner.aclose.await_count == 0
        assert borrowed_reflector.aclose.await_count == 0
    finally:
        if orig_reg_calls == 0:
            await real_reg_aclose()
        if orig_planner_calls == 0:
            await real_planner_aclose()


@pytest.mark.asyncio
async def test_tool_registry_aclose_tracks_exact_owned_context_and_is_idempotent() -> None:
    """F02: ToolRegistry.aclose() must close only originally owned context once, never swapped-in double."""
    reg = ToolRegistry()
    orig_context = reg.context
    real_ctx_aclose = orig_context.aclose
    orig_ctx_calls = 0

    async def tracked_ctx_aclose() -> None:
        nonlocal orig_ctx_calls
        orig_ctx_calls += 1
        await real_ctx_aclose()

    orig_context.aclose = tracked_ctx_aclose  # type: ignore[method-assign]
    borrowed_context = MagicMock(aclose=AsyncMock())
    reg.context = borrowed_context

    try:
        await reg.aclose()
        await reg.aclose()
        assert orig_ctx_calls == 1
        assert borrowed_context.aclose.await_count == 0
    finally:
        if orig_ctx_calls == 0:
            await real_ctx_aclose()


@pytest.mark.asyncio
async def test_llm_reflector_aclose_tracks_exact_owned_client_and_is_idempotent() -> None:
    """F02: LLMReflector.aclose() must close only originally owned client once, never swapped-in double."""
    from agentcli.agent.reflector import LLMReflector

    owned_client = MagicMock(aclose=AsyncMock())
    borrowed_client = MagicMock(aclose=AsyncMock())
    reflector = LLMReflector(client=owned_client, owns_client=True)
    reflector.client = borrowed_client

    await reflector.aclose()
    await reflector.aclose()
    assert owned_client.aclose.await_count == 1
    assert borrowed_client.aclose.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["runtime_error", "cancelled_error"])
async def test_agent_session_aclose_isolates_failures_and_runs_all_teardown_steps(
    failure_kind: str,
) -> None:
    """F03: AgentSession.aclose() must run all teardown steps even when client.aclose() fails."""
    session = AgentSession(config=Config())
    real_client = session.client
    real_store = session.memory_store

    exc: BaseException = (
        RuntimeError("client boom") if failure_kind == "runtime_error" else asyncio.CancelledError()
    )
    mock_client = MagicMock(aclose=AsyncMock(side_effect=exc))
    mock_mcp = MagicMock(aclose=AsyncMock())
    mock_tasks = MagicMock(cleanup_all=AsyncMock())
    mock_store = MagicMock(close=MagicMock())

    session.client = mock_client
    session.mcp_manager = mock_mcp
    session.task_manager = mock_tasks
    session.memory_store = mock_store

    try:
        if failure_kind == "runtime_error":
            with pytest.raises(RuntimeError, match="client boom"):
                await session.aclose()
        else:
            with pytest.raises(asyncio.CancelledError):
                await session.aclose()

        assert mock_mcp.aclose.await_count == 1
        assert mock_tasks.cleanup_all.await_count == 1
        assert mock_store.close.call_count == 1
    finally:
        await real_client.aclose()
        if real_store is not None:
            real_store.close()


@pytest.mark.asyncio
async def test_watcher_attempt_repair_binds_tool_registry_to_worktree_run_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """F04: attempt_repair must bind ToolRegistry and its TaskManager to worktree_dir, not cwd."""
    import agentcli.watcher as watcher_mod

    caller_cwd = tmp_path / "caller_cwd"
    worktree_dir = tmp_path / "repair_worktree"
    caller_cwd.mkdir()
    worktree_dir.mkdir()
    monkeypatch.chdir(caller_cwd)

    captured_registries: list[ToolRegistry] = []
    real_tool_registry = watcher_mod.ToolRegistry

    def _capture_registry(*args: Any, **kwargs: Any) -> ToolRegistry:
        reg = real_tool_registry(*args, **kwargs)
        captured_registries.append(reg)
        return reg

    async def _fake_loop_run(self: Any) -> AsyncIterator[LoopEvent]:
        yield FinishEvent(iteration=1, summary="repaired")

    monkeypatch.setattr(watcher_mod, "ToolRegistry", _capture_registry)
    monkeypatch.setattr(watcher_mod.AgentLoop, "run", _fake_loop_run)

    cfg = Config()
    cfg.routing.enabled = False
    tdd_runner = watcher_mod.ContinuousTDDRunner(config=cfg, root_dir=caller_cwd)
    tdd_runner.worktree_manager = MagicMock()
    tdd_runner.worktree_manager.is_git_repo.return_value = True
    tdd_runner.worktree_manager.create_worktree = AsyncMock(
        return_value=(worktree_dir, "repair-branch")
    )
    tdd_runner.worktree_manager.get_patch = AsyncMock(return_value="")
    tdd_runner.worktree_manager.remove_worktree = AsyncMock(return_value=True)
    tdd_runner.run_tests = AsyncMock(  # type: ignore[method-assign]
        return_value=watcher_mod.TestExecutionResult(
            passed=True,
            return_code=0,
            stdout="ok",
            stderr="",
            duration_seconds=0.1,
            failure_summary="",
        )
    )

    failure = watcher_mod.TestExecutionResult(
        passed=False,
        return_code=1,
        stdout="FAILED",
        stderr="",
        duration_seconds=0.1,
        failure_summary="1 failed",
    )
    ok = await tdd_runner.attempt_repair(failure)
    assert ok is True
    assert len(captured_registries) == 1
    reg = captured_registries[0]
    assert reg.context.policy.root == worktree_dir.resolve()
    assert reg.context.tasks.policy.root == worktree_dir.resolve()
    assert reg.context.policy.root != caller_cwd.resolve()


@pytest.mark.asyncio
async def test_watcher_attempt_repair_closes_resources_before_verification_and_only_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """F05: loop, registry, and repair_context must close once BEFORE run_tests/apply_patch."""
    import agentcli.watcher as watcher_mod

    worktree_dir = tmp_path / "repair_worktree"
    worktree_dir.mkdir()
    events: list[str] = []

    real_run_context = RunContext

    def _tracked_run_context(*args: Any, **kwargs: Any) -> RunContext:
        ctx = real_run_context(*args, **kwargs)
        orig_aclose = ctx.aclose

        async def _aclose() -> None:
            events.append("context.aclose")
            await orig_aclose()

        ctx.aclose = _aclose  # type: ignore[method-assign]
        return ctx

    class TrackedRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.context = kwargs.get("context")

        async def aclose(self) -> None:
            events.append("registry.aclose")

    class TrackedLoop:
        cumulative_cost_usd = 0.0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield FinishEvent(iteration=1, summary="repaired")

        async def aclose(self) -> None:
            events.append("loop.aclose")

    monkeypatch.setattr(watcher_mod, "RunContext", _tracked_run_context, raising=False)
    monkeypatch.setattr(watcher_mod, "ToolRegistry", TrackedRegistry)
    monkeypatch.setattr(watcher_mod, "AgentLoop", TrackedLoop)

    cfg = Config()
    cfg.routing.enabled = False
    cfg.watcher.auto_apply = True
    tdd_runner = watcher_mod.ContinuousTDDRunner(config=cfg, root_dir=tmp_path)
    tdd_runner.worktree_manager = MagicMock()
    tdd_runner.worktree_manager.is_git_repo.return_value = True
    tdd_runner.worktree_manager.create_worktree = AsyncMock(
        return_value=(worktree_dir, "repair-branch")
    )
    tdd_runner.worktree_manager.get_patch = AsyncMock(return_value="diff --git a/x b/x\n")

    async def _apply_patch(patch: str) -> bool:
        events.append("apply_patch")
        return True

    async def _remove_worktree(wt: Path, branch: str | None = None) -> bool:
        events.append("remove_worktree")
        return True

    async def _run_tests(
        cwd: Path | None = None, timeout: float = 120.0
    ) -> watcher_mod.TestExecutionResult:
        events.append("run_tests")
        return watcher_mod.TestExecutionResult(
            passed=True,
            return_code=0,
            stdout="ok",
            stderr="",
            duration_seconds=0.1,
            failure_summary="",
        )

    tdd_runner.worktree_manager.apply_patch = AsyncMock(side_effect=_apply_patch)
    tdd_runner.worktree_manager.remove_worktree = AsyncMock(side_effect=_remove_worktree)
    tdd_runner.run_tests = AsyncMock(side_effect=_run_tests)  # type: ignore[method-assign]

    failure = watcher_mod.TestExecutionResult(
        passed=False,
        return_code=1,
        stdout="FAILED",
        stderr="",
        duration_seconds=0.1,
        failure_summary="1 failed",
    )
    ok = await tdd_runner.attempt_repair(failure)
    assert ok is True
    assert events.count("loop.aclose") == 1
    assert events.count("registry.aclose") == 1
    assert events.count("context.aclose") == 1
    assert events.index("loop.aclose") < events.index("run_tests")
    assert events.index("registry.aclose") < events.index("run_tests")
    assert events.index("context.aclose") < events.index("run_tests")
    assert events.index("run_tests") < events.index("apply_patch")
    assert events.index("apply_patch") < events.index("remove_worktree")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["registry_aclose_fails", "pending_task_cleanup"])
async def test_watcher_attempt_repair_skips_verification_and_retains_worktree_on_unconfirmed_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    failure_mode: str,
) -> None:
    """F05: Unconfirmed cleanup must skip run_tests/apply_patch and retain worktree with warning."""
    import logging

    import agentcli.watcher as watcher_mod
    from agentcli.agent.tasks import BackgroundTask, _Finalization

    worktree_dir = tmp_path / "repair_worktree"
    worktree_dir.mkdir()
    real_run_context = RunContext

    def _custom_run_context(*args: Any, **kwargs: Any) -> RunContext:
        ctx = real_run_context(*args, **kwargs)
        if failure_mode == "pending_task_cleanup":
            stale = BackgroundTask(id="t-stale", command="sleep 60", cwd=str(worktree_dir))
            ctx.tasks._tasks[stale.id] = stale
            ctx.tasks._finalizers[id(stale)] = _Finalization(record=stale, failed=True)
        return ctx

    class FakeRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.context = kwargs.get("context")

        async def aclose(self) -> None:
            if failure_mode == "registry_aclose_fails":
                raise RuntimeError("SYNTHETIC_WATCHER_SECRET")

    class FakeLoop:
        cumulative_cost_usd = 0.0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield FinishEvent(iteration=1, summary="repaired")

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(watcher_mod, "RunContext", _custom_run_context, raising=False)
    monkeypatch.setattr(watcher_mod, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(watcher_mod, "AgentLoop", FakeLoop)

    cfg = Config()
    cfg.routing.enabled = False
    cfg.watcher.auto_apply = True
    tdd_runner = watcher_mod.ContinuousTDDRunner(config=cfg, root_dir=tmp_path)
    tdd_runner.worktree_manager = MagicMock()
    tdd_runner.worktree_manager.is_git_repo.return_value = True
    tdd_runner.worktree_manager.create_worktree = AsyncMock(
        return_value=(worktree_dir, "repair-branch")
    )
    tdd_runner.worktree_manager.get_patch = AsyncMock(return_value="diff --git a/x b/x\n")
    tdd_runner.worktree_manager.apply_patch = AsyncMock(return_value=True)
    tdd_runner.worktree_manager.remove_worktree = AsyncMock(return_value=True)
    tdd_runner.run_tests = AsyncMock(  # type: ignore[method-assign]
        return_value=watcher_mod.TestExecutionResult(
            passed=True,
            return_code=0,
            stdout="ok",
            stderr="",
            duration_seconds=0.1,
            failure_summary="",
        )
    )

    failure = watcher_mod.TestExecutionResult(
        passed=False,
        return_code=1,
        stdout="FAILED",
        stderr="",
        duration_seconds=0.1,
        failure_summary="1 failed",
    )
    with caplog.at_level(logging.WARNING, logger="agentcli.watcher"):
        ok = await tdd_runner.attempt_repair(failure)

    assert ok is False
    tdd_runner.run_tests.assert_not_awaited()
    tdd_runner.worktree_manager.apply_patch.assert_not_awaited()
    tdd_runner.worktree_manager.remove_worktree.assert_not_awaited()
    formatted = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "SYNTHETIC_WATCHER_SECRET" not in formatted
    assert caplog.records


@pytest.mark.asyncio
async def test_run_tui_closes_session_on_init_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F07a: run_tui() must close session if initialize_mcp() raises before run_async()."""
    import agentcli.session as session_mod
    import agentcli.ui.tui_app as tui_mod

    session_instance = MagicMock()
    session_instance.initialize_mcp = AsyncMock(side_effect=RuntimeError("mcp init fail"))
    session_instance.aclose = AsyncMock()

    monkeypatch.setattr(session_mod, "AgentSession", MagicMock(return_value=session_instance))

    args = argparse.Namespace(budget=None, max_cost=None, resume=None, model=None)
    with pytest.raises(RuntimeError, match="mcp init fail"):
        await tui_mod.run_tui(args, Config())

    session_instance.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_tui_close_error_does_not_mask_run_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F07a: session.aclose() failure in run_tui() must not mask app.run_async() error."""
    import logging

    import agentcli.session as session_mod
    import agentcli.ui.tui_app as tui_mod

    session_instance = MagicMock()
    session_instance.initialize_mcp = AsyncMock()
    session_instance.aclose = AsyncMock(side_effect=RuntimeError("SYNTHETIC_TUI_CLOSE_BOOM"))

    fake_app = MagicMock()
    fake_app.run_async = AsyncMock(side_effect=RuntimeError("ui boom"))
    fake_tui = MagicMock()
    fake_tui.create_application.return_value = fake_app

    monkeypatch.setattr(session_mod, "AgentSession", MagicMock(return_value=session_instance))
    monkeypatch.setattr(tui_mod, "TUIApplication", MagicMock(return_value=fake_tui))

    args = argparse.Namespace(budget=None, max_cost=None, resume=None, model=None)
    with (
        caplog.at_level(logging.WARNING, logger="agentcli.ui.tui_app"),
        pytest.raises(RuntimeError, match="ui boom"),
    ):
        await tui_mod.run_tui(args, Config())

    session_instance.aclose.assert_awaited_once()
    formatted = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "tui session" in formatted
    assert "RuntimeError" in formatted
    assert "SYNTHETIC_TUI_CLOSE_BOOM" not in formatted


@pytest.mark.parametrize("borrowed_registry", [False, True])
def test_arena_runner_closes_owned_registry_when_loop_init_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    borrowed_registry: bool,
) -> None:
    """F07b: BenchmarkRunner must close owned ToolRegistry if AgentLoop.__init__ raises."""
    import agentcli.arena.runner as runner_mod
    from agentcli.arena.task import BenchmarkTask, TaskCategory

    owned_registry_closed = 0

    class FakeRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal owned_registry_closed
            owned_registry_closed += 1

    class FailingLoop:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("loop init boom")

    monkeypatch.setattr(runner_mod, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(runner_mod, "AgentLoop", FailingLoop)

    borrowed_reg = MagicMock(aclose=AsyncMock())
    runner = runner_mod.BenchmarkRunner(
        config=Config(),
        registry=borrowed_reg if borrowed_registry else None,
    )
    task = BenchmarkTask(
        id="t-init-fail",
        title="t-init-fail",
        category=TaskCategory.BUG_FIX,
        description="fix bug",
        prompt="fix it",
        max_iterations=1,
        timeout_seconds=10,
    )
    _, _, _, err = runner._drive_agent_in_workspace(task, tmp_path)
    assert err == "loop init boom"
    assert owned_registry_closed == (0 if borrowed_registry else 1)
    borrowed_reg.aclose.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial_flag", "flipped_flag"), [("1", "0"), ("0", "1")])
async def test_invocation_lifecycle_flag_sampled_once_across_mid_run_flip(
    monkeypatch: pytest.MonkeyPatch,
    initial_flag: str,
    flipped_flag: str,
) -> None:
    """F08: Flipping AGENTCLI_INVOCATION_LIFECYCLE mid-run must not change an active invocation."""
    import agentcli.agent.loop as loop_mod
    import agentcli.session as session_mod
    from agentcli.ui.tui_app import TUIApplication

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", initial_flag)

    registry_closed = 0
    loop_closed = 0
    observed_lifecycles: list[bool] = []
    loop_cancel_calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    class TrackedRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def load_plugin_file(self, path: str) -> None:
            pass

        async def aclose(self) -> None:
            nonlocal registry_closed
            registry_closed += 1

    class SpyAgentLoop(loop_mod.AgentLoop):
        def cancel(self) -> None:
            nonlocal loop_cancel_calls
            loop_cancel_calls += 1
            super().cancel()

        async def aclose(self) -> bool:
            nonlocal loop_closed
            loop_closed += 1
            return await super().aclose()

        async def _run_impl(self) -> AsyncGenerator[LoopEvent, None]:
            observed_lifecycles.append(self._invocation_lifecycle is not None)
            started.set()
            if initial_flag == "1":
                await release.wait()
            yield FinishEvent(iteration=1, summary="done")

    monkeypatch.setattr(session_mod, "ToolRegistry", TrackedRegistry)
    monkeypatch.setattr(session_mod, "AgentLoop", SpyAgentLoop)

    cfg = Config()
    session = AgentSession(config=cfg)
    session.mcp_manager = MagicMock()

    def _flip_env_on_register(_reg: Any) -> None:
        monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", flipped_flag)

    session.mcp_manager.register_tools = MagicMock(side_effect=_flip_env_on_register)
    session.mcp_manager.aclose = AsyncMock()
    tui = TUIApplication(session=session, config=cfg)

    async def _drive() -> None:
        async for _ in session.run_loop("flip goal"):
            pass

    task = asyncio.create_task(_drive())
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        if initial_flag == "1":
            tui._is_processing = True
            tui._current_task = task
            cc_bindings = [b for b in tui.kb.bindings if b.keys == ("c-c",)]
            assert cc_bindings
            cc_bindings[0].handler(MagicMock())
            assert loop_cancel_calls == 1
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2.0)
        else:
            await asyncio.wait_for(task, timeout=2.0)

        expected_enabled = initial_flag == "1"
        assert observed_lifecycles == [expected_enabled]
        assert loop_closed == (1 if expected_enabled else 0)
        assert registry_closed == (1 if expected_enabled else 0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await session.aclose()


@pytest.mark.asyncio
async def test_watcher_attempt_repair_retains_worktree_when_teardown_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """F05: If registry.aclose() raises CancelledError during teardown, retain worktree and re-raise."""
    import agentcli.watcher as watcher_mod

    worktree_dir = tmp_path / "repair_worktree"
    worktree_dir.mkdir()

    class CancelledRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.context = kwargs.get("context")

        async def aclose(self) -> None:
            raise asyncio.CancelledError

    class FakeLoop:
        cumulative_cost_usd = 0.0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> AsyncIterator[LoopEvent]:
            yield FinishEvent(iteration=1, summary="repaired")

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(watcher_mod, "ToolRegistry", CancelledRegistry)
    monkeypatch.setattr(watcher_mod, "AgentLoop", FakeLoop)

    cfg = Config()
    cfg.routing.enabled = False
    tdd_runner = watcher_mod.ContinuousTDDRunner(config=cfg, root_dir=tmp_path)
    tdd_runner.worktree_manager = MagicMock()
    tdd_runner.worktree_manager.is_git_repo.return_value = True
    tdd_runner.worktree_manager.create_worktree = AsyncMock(
        return_value=(worktree_dir, "repair-branch")
    )
    tdd_runner.worktree_manager.get_patch = AsyncMock(return_value="diff --git a/x b/x\n")
    tdd_runner.worktree_manager.apply_patch = AsyncMock(return_value=True)
    tdd_runner.worktree_manager.remove_worktree = AsyncMock(return_value=True)
    tdd_runner.run_tests = AsyncMock()  # type: ignore[method-assign]

    failure = watcher_mod.TestExecutionResult(
        passed=False,
        return_code=1,
        stdout="FAILED",
        stderr="",
        duration_seconds=0.1,
        failure_summary="1 failed",
    )
    with pytest.raises(asyncio.CancelledError):
        await tdd_runner.attempt_repair(failure)

    tdd_runner.run_tests.assert_not_awaited()
    tdd_runner.worktree_manager.remove_worktree.assert_not_awaited()


@pytest.mark.asyncio
async def test_task_manager_has_pending_cleanup_detects_cancelled_or_errored_stop_task(
    tmp_path: Path,
) -> None:
    """TaskManager.has_pending_cleanup() must treat done-but-cancelled/errored stop/late tasks as unconfirmed."""
    from agentcli.agent.tasks import BackgroundTask, TaskManager, _Finalization

    mgr = TaskManager(root_dir=tmp_path)
    rec = BackgroundTask(
        id="t-cancelled-stop", command="echo hi", cwd=str(tmp_path), status="killed"
    )

    cancelled_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(10))
    cancelled_task.cancel()
    await asyncio.gather(cancelled_task, return_exceptions=True)

    mgr._tasks[rec.id] = rec
    mgr._finalizers[id(rec)] = _Finalization(record=rec, stop_task=cancelled_task)
    assert mgr.has_pending_cleanup() is True

    async def _boom() -> None:
        raise RuntimeError("stop failed")

    errored_task: asyncio.Task[None] = asyncio.create_task(_boom())
    await asyncio.gather(errored_task, return_exceptions=True)
    mgr._finalizers[id(rec)] = _Finalization(record=rec, late_cleanup=errored_task)
    assert mgr.has_pending_cleanup() is True


@pytest.mark.asyncio
async def test_start_task_tree_attachment_failure_marks_pending_cleanup_and_retains_watcher_worktree(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """R02: ProcessTree attachment failure must reap root, mark root_only/pending cleanup, and retain watcher worktree."""
    import sys

    import agentcli.agent.tasks as tasks_mod
    import agentcli.watcher as watcher_mod

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original_process_tree = tasks_mod.ProcessTree

    def _fail_process_tree(_pid: int) -> Any:
        raise OSError("simulated attach failure")

    monkeypatch.setattr(tasks_mod, "ProcessTree", _fail_process_tree)

    cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'
    policy = RunPolicy(root=tmp_path, allow_execution=True)
    manager = tasks_mod.TaskManager(policy=policy)
    try:
        task = await manager.start_task(cmd, cwd=tmp_path)
        assert task.status == "failed"

        assert len(manager._tasks) == 1
        state = manager._finalizers[id(task)]
        assert task.process is not None and task.process.returncode is not None
        assert state.tree_attach_failed is True
        assert state.cleanup_status == "root_only"
        assert manager.has_pending_cleanup() is True
        assert manager._can_evict(task) is False
        kill_res = await manager.kill_task(task.id)
        assert kill_res["success"] is False

        # Drive ContinuousTDDRunner.attempt_repair() with a RunContext whose tasks has this attachment-failure state
        worktree_dir = tmp_path / "repair_worktree_r02"
        worktree_dir.mkdir()

        def _custom_run_context(*args: Any, **kwargs: Any) -> RunContext:
            ctx = RunContext(*args, **kwargs)
            ctx.tasks = manager
            return ctx

        class FakeRegistry:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.context = kwargs.get("context")

            async def aclose(self) -> None:
                pass

        class FakeLoop:
            cumulative_cost_usd = 0.0

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def run(self) -> AsyncIterator[LoopEvent]:
                yield FinishEvent(iteration=1, summary="repaired")

            async def aclose(self) -> bool:
                return True

        monkeypatch.setattr(watcher_mod, "RunContext", _custom_run_context, raising=False)
        monkeypatch.setattr(watcher_mod, "ToolRegistry", FakeRegistry)
        monkeypatch.setattr(watcher_mod, "AgentLoop", FakeLoop)

        cfg = Config()
        cfg.routing.enabled = False
        cfg.watcher.auto_apply = True
        tdd_runner = watcher_mod.ContinuousTDDRunner(config=cfg, root_dir=tmp_path)
        tdd_runner.worktree_manager = MagicMock()
        tdd_runner.worktree_manager.is_git_repo.return_value = True
        tdd_runner.worktree_manager.create_worktree = AsyncMock(
            return_value=(worktree_dir, "repair-branch")
        )
        tdd_runner.worktree_manager.get_patch = AsyncMock(return_value="diff --git a/x b/x\n")
        tdd_runner.worktree_manager.apply_patch = AsyncMock(return_value=True)
        tdd_runner.worktree_manager.remove_worktree = AsyncMock(return_value=True)
        tdd_runner.run_tests = AsyncMock()  # type: ignore[method-assign]

        failure = watcher_mod.TestExecutionResult(
            passed=False,
            return_code=1,
            stdout="FAILED",
            stderr="",
            duration_seconds=0.1,
            failure_summary="1 failed",
        )
        ok = await tdd_runner.attempt_repair(failure)
        assert ok is False
        tdd_runner.run_tests.assert_not_awaited()
        tdd_runner.worktree_manager.apply_patch.assert_not_awaited()
        tdd_runner.worktree_manager.remove_worktree.assert_not_awaited()
    finally:
        await manager.cleanup_all()

    # Normal start_task + kill_task must record verified cleanup and no pending cleanup
    monkeypatch.setattr(tasks_mod, "ProcessTree", original_process_tree)
    normal_manager = tasks_mod.TaskManager(policy=policy)
    try:
        normal_task = await normal_manager.start_task(cmd, cwd=tmp_path)
        normal_kill = await normal_manager.kill_task(normal_task.id)
        assert normal_kill["success"] is True
        normal_state = normal_manager._finalizers[id(normal_task)]
        assert normal_state.tree_attach_failed is False
        assert normal_state.cleanup_status == "verified"
        assert normal_manager.has_pending_cleanup() is False
    finally:
        await normal_manager.cleanup_all()


@pytest.mark.asyncio
async def test_agent_loop_aclose_reports_owned_resource_failure_to_watcher(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """R01: AgentLoop.aclose() must return bool, propagate failure via close_resource_safely, and fail watcher teardown."""
    import logging

    import agentcli.agent.loop as loop_mod
    import agentcli.watcher as watcher_mod
    from agentcli.agent.outcome import close_resource_safely

    # 1. Failing owned reflector: planner and registry still closed, returns False, no secret/traceback in logs
    loop1 = loop_mod.AgentLoop(goal="g")
    real_planner_aclose = loop1.planner.aclose  # type: ignore[attr-defined]
    real_registry_aclose = loop1.registry.aclose  # type: ignore[attr-defined]
    planner_aclose = AsyncMock(side_effect=real_planner_aclose)
    registry_aclose = AsyncMock(side_effect=real_registry_aclose)
    loop1.reflector.aclose = AsyncMock(  # type: ignore[attr-defined]
        side_effect=RuntimeError("SYNTHETIC_R01_SECRET")
    )
    loop1.planner.aclose = planner_aclose  # type: ignore[attr-defined]
    loop1.registry.aclose = registry_aclose  # type: ignore[attr-defined]

    with caplog.at_level(logging.WARNING, logger="agentcli.agent.loop"):
        closed1 = await loop1.aclose()

    assert closed1 is False
    assert planner_aclose.await_count == 1
    assert registry_aclose.await_count == 1
    formatted = "\n".join(rec.getMessage() for rec in caplog.records) + "\n" + caplog.text
    assert "SYNTHETIC_R01_SECRET" not in formatted
    assert "Traceback" not in formatted

    # 2. close_resource_safely propagates False from a failing AgentLoop.aclose()
    loop2 = loop_mod.AgentLoop(goal="g")
    loop2.reflector.aclose = AsyncMock(  # type: ignore[attr-defined]
        side_effect=RuntimeError("SYNTHETIC_R01_SECRET")
    )
    test_logger = logging.getLogger("agentcli.test.r01")
    assert await close_resource_safely(loop2, "loop", test_logger) is False

    # 3. Clean AgentLoop returns True from both aclose() and close_resource_safely()
    loop3 = loop_mod.AgentLoop(goal="g")
    assert await loop3.aclose() is True
    loop4 = loop_mod.AgentLoop(goal="g")
    assert await close_resource_safely(loop4, "loop", test_logger) is True

    # 4. ContinuousTDDRunner.attempt_repair() with an AgentLoop whose owned reflector fails aclose()
    worktree_dir = tmp_path / "repair_worktree_r01"
    worktree_dir.mkdir()

    class FailingReflectorAgentLoop(loop_mod.AgentLoop):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.pop("config", None)
            super().__init__(*args, **kwargs)
            self.reflector.aclose = AsyncMock(  # type: ignore[attr-defined]
                side_effect=RuntimeError("SYNTHETIC_R01_SECRET")
            )

        async def run(self) -> AsyncGenerator[LoopEvent, None]:
            yield FinishEvent(iteration=1, summary="repaired")

    monkeypatch.setattr(watcher_mod, "AgentLoop", FailingReflectorAgentLoop)

    cfg = Config()
    cfg.routing.enabled = False
    cfg.watcher.auto_apply = True
    tdd_runner = watcher_mod.ContinuousTDDRunner(config=cfg, root_dir=tmp_path)
    tdd_runner.worktree_manager = MagicMock()
    tdd_runner.worktree_manager.is_git_repo.return_value = True
    tdd_runner.worktree_manager.create_worktree = AsyncMock(
        return_value=(worktree_dir, "repair-branch")
    )
    tdd_runner.worktree_manager.get_patch = AsyncMock(return_value="diff --git a/x b/x\n")
    tdd_runner.worktree_manager.apply_patch = AsyncMock(return_value=True)
    tdd_runner.worktree_manager.remove_worktree = AsyncMock(return_value=True)
    tdd_runner.run_tests = AsyncMock()  # type: ignore[method-assign]

    failure = watcher_mod.TestExecutionResult(
        passed=False,
        return_code=1,
        stdout="FAILED",
        stderr="",
        duration_seconds=0.1,
        failure_summary="1 failed",
    )
    ok = await tdd_runner.attempt_repair(failure)
    assert ok is False
    tdd_runner.run_tests.assert_not_awaited()
    tdd_runner.worktree_manager.apply_patch.assert_not_awaited()
    tdd_runner.worktree_manager.remove_worktree.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial_flag", "flipped_flag"), [("0", "1"), ("1", "0")])
async def test_task_manager_start_task_honors_loop_sampled_lifecycle_across_mid_run_flip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    initial_flag: str,
    flipped_flag: str,
) -> None:
    """R04: TaskManager.start_task() must honor the loop-sampled lifecycle flag across a mid-run env flip."""
    import sys

    import agentcli.agent.loop as loop_mod
    from agentcli.agent.events import StepResultEvent
    from agentcli.agent.reflector import DefaultReflector
    from agentcli.subagents.base import SubAgentResult, SubAgentTask, SubAgentType

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", initial_flag)

    cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'
    context = RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    registry = ToolRegistry(context=context)

    class FlippingPlanner:
        async def run(self, task: SubAgentTask) -> SubAgentResult:
            monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", flipped_flag)
            return SubAgentResult(
                task_id=task.id,
                agent_type=SubAgentType.PLANNER,
                success=True,
                output={
                    "plan": [
                        {
                            "agent_type": "task_manager",
                            "payload": {
                                "action": "start",
                                "command": cmd,
                                "cwd": str(tmp_path),
                            },
                        }
                    ]
                },
            )

    loop = loop_mod.AgentLoop(
        goal="start background task",
        registry=registry,
        planner=FlippingPlanner(),
        reflector=DefaultReflector(),
        max_iterations=1,
    )
    try:
        events = [event async for event in loop.run()]
        step_events = [e for e in events if isinstance(e, StepResultEvent)]
        assert (
            len(step_events) == 1
            and step_events[0].result is not None
            and step_events[0].result.success is True
        )
        assert len(registry.context.tasks._tasks) == 1
        spawned_task = next(iter(registry.context.tasks._tasks.values()))
        assert (id(spawned_task) in registry.context.tasks._finalizers) is (initial_flag == "1")
    finally:
        await loop.aclose()
        await registry.aclose()
        await context.aclose()
