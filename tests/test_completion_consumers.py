"""Public loop consumers preserve success and report missing completion honestly."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agentcli.agent.events import FinishEvent, LoopErrorEvent, LoopEvent, PlanEvent
from agentcli.agent.outcome import UNVERIFIED_COMPLETION
from agentcli.cli import run_chat, run_goal
from agentcli.config import Config
from agentcli.exit_codes import ExitCode
from agentcli.session import AgentSession
from agentcli.ui.tui_app import TUIApplication

ERROR = "The job started, but completion could not be verified."


def _session(monkeypatch: pytest.MonkeyPatch) -> AgentSession:
    monkeypatch.setenv("OPENROUTER_API_KEY", "offline-test")
    monkeypatch.setattr("agentcli.session.WorktreeManager", MagicMock())
    config = Config()
    config.memory.enabled = False
    config.routing.enabled = False
    config.app.load_agents_md = False
    session = AgentSession(config)
    monkeypatch.setattr(session, "should_use_loop", lambda text: True)
    return session


def _stream(events: list[LoopEvent]) -> Callable[[str], AsyncIterator[LoopEvent]]:
    async def run(goal: str) -> AsyncIterator[LoopEvent]:
        for event in events:
            yield event

    return run


@pytest.mark.asyncio
async def test_session_completion_success_characterization(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _session(monkeypatch)
    monkeypatch.setattr(
        session, "run_loop", _stream([FinishEvent(summary="done", output="result")])
    )
    try:
        assert await session.step("goal") == "result"
        assert session.history[-1].content == "result"
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events",
    [
        [],
        [LoopErrorEvent(error=ERROR)],
        [LoopErrorEvent(error=ERROR), FinishEvent(summary="false success", output="wrong")],
    ],
)
async def test_session_requires_terminal_success(
    monkeypatch: pytest.MonkeyPatch, events: list[LoopEvent]
) -> None:
    session = _session(monkeypatch)
    monkeypatch.setattr(session, "run_loop", _stream(events))
    try:
        reply = await session.step("goal")
        assert "completed)" not in reply
        assert "false success" not in reply
        assert "wrong" not in reply
        assert "verif" in reply.lower()
        assert session.history[-1].content == reply
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_run_goal_empty_stream_is_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "offline-test")
    loop = MagicMock()

    async def empty() -> AsyncIterator[LoopEvent]:
        if False:
            yield LoopEvent()

    loop.run = empty
    monkeypatch.setattr("agentcli.agent.loop.AgentLoop", lambda **kwargs: loop)
    args = argparse.Namespace(
        goal="goal",
        model=None,
        file=[],
        max_iterations=2,
        no_agents_md=True,
        allow_write=False,
        plain=True,
        no_color=True,
    )
    assert await run_goal(args, Config()) == ExitCode.GENERAL_ERROR


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events",
    [
        [],
        [LoopErrorEvent(error=ERROR)],
        [LoopErrorEvent(error=ERROR), FinishEvent(summary="false success")],
    ],
)
async def test_tui_reports_unverified_completion(events: list[LoopEvent]) -> None:
    session = MagicMock()
    session.run_loop = _stream(events)
    session.get_session_stats = AsyncMock(return_value={})
    session.cumulative_cost_usd = 0.0
    tui = TUIApplication(config=Config(), session=session)
    await tui._process_goal_query("goal")
    messages = "\n".join(message[1] for message in tui.state.messages)
    assert "Goal Accomplished" not in messages
    assert "verif" in messages.lower()
    assert tui._is_processing is False


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/goal goal", "do a multi step goal", "/skill run test"])
@pytest.mark.parametrize(
    "events",
    [
        [],
        [PlanEvent(plan=[])],
        [LoopErrorEvent(error=ERROR), FinishEvent(summary="false success")],
        [FinishEvent(summary="Verified goal")],
    ],
)
async def test_chat_goal_consumers_do_not_synthesize_success(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    events: list[LoopEvent],
    capsys: pytest.CaptureFixture[str],
) -> None:
    session = _session(monkeypatch)
    monkeypatch.setattr(session, "run_loop", _stream(events))
    monkeypatch.setattr(session, "initialize_mcp", AsyncMock())
    monkeypatch.setattr(session, "auto_ground_workspace", AsyncMock(return_value=""))
    monkeypatch.setattr(
        session.skill_engine,
        "prepare_skill",
        lambda **kwargs: (SimpleNamespace(name="test", execution_mode="loop"), "goal"),
    )
    monkeypatch.setattr("agentcli.cli.AgentSession", lambda *args, **kwargs: session)
    lines = iter([command, "/exit"])
    prompt = MagicMock()
    prompt.get_input_async = AsyncMock(side_effect=lambda *args: next(lines))
    monkeypatch.setattr("agentcli.cli.InteractivePrompt", lambda **kwargs: prompt)
    args = argparse.Namespace(
        model=None,
        file=[],
        no_agents_md=True,
        show_model=False,
        resume=None,
        allow_write=False,
        plain=True,
        no_color=True,
        budget=None,
        max_cost=None,
    )
    assert await run_chat(args, session.config) == ExitCode.SUCCESS
    text = session.history[-1].content
    assert text is not None
    output = capsys.readouterr().out
    assert "completed)" not in text
    assert "false success" not in text
    if events and isinstance(events[0], FinishEvent):
        assert "Verified goal" in text
        assert output.count("Verified goal") == 1
        assert UNVERIFIED_COMPLETION not in output
    else:
        assert "verif" in text.lower()
        expected = (
            ERROR
            if any(isinstance(event, LoopErrorEvent) for event in events)
            else UNVERIFIED_COMPLETION
        )
        assert expected in text
        assert output.count(expected) == 1


@pytest.mark.parametrize("outcome, expected_code", [("empty", 1), ("error", 1), ("finish", 0)])
def test_cli_entry_in_separate_python_process(
    outcome: str, expected_code: int, tmp_path: Path
) -> None:
    """Exercise main and the OS exit code with a controlled event source."""
    code = """
import sys
from unittest.mock import AsyncMock, MagicMock
import agentcli.cli as cli
import agentcli.agent.loop as loops
from agentcli.agent.events import FinishEvent, LoopErrorEvent
from agentcli.config import Config
config = Config()
config.memory.enabled = False
config.routing.enabled = False
config.app.load_agents_md = False
cli.load_config = lambda *args, **kwargs: config
session = MagicMock()
session.initialize_mcp = AsyncMock()
session.auto_ground_workspace = AsyncMock(return_value='')
session.aclose = AsyncMock()
cli.AgentSession = lambda **kwargs: session
class ControlledLoop:
    def __init__(self, **kwargs):
        pass
    async def run(self):
        if sys.argv[1] == 'error':
            yield LoopErrorEvent(error='Completion unverified: process is still running.')
        elif sys.argv[1] == 'finish':
            yield FinishEvent(summary='Verified result')
loops.AgentLoop = ControlledLoop
raise SystemExit(cli.main(['run', 'offline goal', '--plain', '--no-agents-md']))
"""
    env = {
        key: value
        for key, value in os.environ.items()
        if not any(secret in key.upper() for secret in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))
    }
    env["OPENROUTER_API_KEY"] = "offline-test"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, outcome],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert result.returncode == expected_code, result.stderr
    if outcome == "finish":
        assert "Verified result" in result.stdout
    else:
        assert "verif" in (result.stdout + result.stderr).lower()
        assert "[done]" not in result.stdout


@pytest.mark.asyncio
async def test_unverified_result_is_persisted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from agentcli.memory.store import MemoryStore

    session = _session(monkeypatch)
    store = MemoryStore(db_path=tmp_path / "conversation.sqlite")
    session.memory_store = store
    session.session_id = store.create_session(title="offline completion").id
    monkeypatch.setattr(session, "run_loop", _stream([LoopErrorEvent(error=ERROR)]))
    try:
        reply = await session.step("goal")
        records = store.get_messages(session.session_id)
        assert records[-1].role == "assistant"
        assert records[-1].content == reply == f"[loop error] {ERROR}"
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_public_goal_propagates_real_registry_launch_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from typing import Any

    from agentcli.agent.loop import AgentLoop
    from agentcli.agent.registry import ToolRegistry
    from agentcli.policy import RunPolicy
    from agentcli.runtime import RunContext
    from agentcli.subagents.base import SubAgentResult, SubAgentTask, SubAgentType

    session = _session(monkeypatch)
    monkeypatch.setattr(session, "initialize_mcp", AsyncMock())
    monkeypatch.setattr(session, "auto_ground_workspace", AsyncMock(return_value=""))
    monkeypatch.setattr("agentcli.cli.AgentSession", lambda **kwargs: session)
    # The library context explicitly authorizes this one finite local process.
    context = RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    registry = ToolRegistry(context=context)

    class LaunchPlanner:
        async def run(self, task: SubAgentTask) -> SubAgentResult:
            plan = [
                {
                    "agent_type": "task_manager",
                    "payload": {"action": "run", "command": f'"{sys.executable}" -c "print(123)"'},
                }
            ]
            return SubAgentResult(task.id, SubAgentType.PLANNER, True, {"plan": plan})

    def controlled_loop(**kwargs: Any) -> AgentLoop:
        kwargs["registry"] = registry
        kwargs["planner"] = LaunchPlanner()
        kwargs["config"] = None  # deterministic reflection, with no provider call
        return AgentLoop(**kwargs)

    monkeypatch.setattr("agentcli.agent.loop.AgentLoop", controlled_loop)
    args = argparse.Namespace(
        goal="execute finite process",
        model=None,
        file=[],
        max_iterations=1,
        no_agents_md=True,
        allow_write=False,
        plain=True,
        no_color=True,
    )
    try:
        assert await run_goal(args, session.config) == ExitCode.GENERAL_ERROR
        tasks = context.tasks.list_tasks()
        assert len(tasks) == 1
        task = next(iter(context.tasks._tasks.values()))
        assert task.owner_run_id is not None
    finally:
        await context.aclose()
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["session", "tui", "goal", "chat", "skill", "auto"])
async def test_terminal_stream_closed_before_consumer_returns(
    monkeypatch: pytest.MonkeyPatch, consumer: str
) -> None:
    closed: list[bool] = []

    async def events(*args: object) -> AsyncIterator[LoopEvent]:
        try:
            yield LoopErrorEvent(error=ERROR)
            yield FinishEvent(summary="false success")
        finally:
            closed.append(True)

    session = _session(monkeypatch)
    monkeypatch.setattr(session, "run_loop", events)
    if consumer == "session":
        try:
            await session.step("goal")
            assert closed == [True]
        finally:
            await session.aclose()
    elif consumer == "tui":
        tui = TUIApplication(config=session.config, session=session)

        async def telemetry() -> None:
            assert closed == [True]

        monkeypatch.setattr(tui, "_sync_telemetry", telemetry)
        try:
            await tui._process_goal_query("goal")
            assert closed == [True]
            assert not any("Goal Accomplished" in text for _, text, _ in tui.state.messages)
        finally:
            await session.aclose()
    elif consumer == "goal":
        loop = MagicMock()
        loop.run = events
        monkeypatch.setattr("agentcli.agent.loop.AgentLoop", lambda **kwargs: loop)
        args = argparse.Namespace(
            goal="goal", model=None, file=[], no_agents_md=True, plain=True, no_color=True
        )
        try:
            assert await run_goal(args, session.config) == ExitCode.GENERAL_ERROR
            assert closed == [True]
        finally:
            await session.aclose()
    else:
        monkeypatch.setattr(session, "initialize_mcp", AsyncMock())
        monkeypatch.setattr(session, "auto_ground_workspace", AsyncMock(return_value=""))
        monkeypatch.setattr(
            session.skill_engine,
            "prepare_skill",
            lambda **kwargs: (SimpleNamespace(name="test", execution_mode="loop"), "goal"),
        )
        monkeypatch.setattr("agentcli.cli.AgentSession", lambda *args, **kwargs: session)
        command = (
            "/skill run test"
            if consumer == "skill"
            else ("goal task" if consumer == "auto" else "/goal goal")
        )
        lines = iter([command, "/exit"])
        prompt = MagicMock()
        prompt.get_input_async = AsyncMock(side_effect=lambda *args: next(lines))
        monkeypatch.setattr("agentcli.cli.InteractivePrompt", lambda **kwargs: prompt)
        original_append = session.async_add_assistant_message

        async def append(text: str, token_count: int | None = None) -> None:
            assert closed == [True]
            await original_append(text, token_count)

        monkeypatch.setattr(session, "async_add_assistant_message", append)
        args = argparse.Namespace(model=None, file=[], no_agents_md=True, plain=True, no_color=True)
        assert await run_chat(args, session.config) == ExitCode.SUCCESS
        assert closed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events",
    [
        [],
        [LoopErrorEvent(error=ERROR)],
        [LoopErrorEvent(error=ERROR), FinishEvent(summary="false success")],
        [FinishEvent(summary="done"), LoopErrorEvent(error="late error")],
    ],
)
async def test_mesh_requires_each_workspace_completion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    events: list[LoopEvent],
) -> None:
    from agentcli.cli import run_mesh
    from agentcli.config import WorkspaceConfig

    session = _session(monkeypatch)
    closed: list[bool] = []

    async def stream(goal: str) -> AsyncIterator[LoopEvent]:
        try:
            for event in events:
                yield event
        finally:
            closed.append(True)

    monkeypatch.setattr(session, "run_loop", stream)
    monkeypatch.setattr("agentcli.session.AgentSession", lambda **kwargs: session)
    config = session.config
    config.mesh.auto_discover = False
    config.mesh.workspaces = [WorkspaceConfig(name="first", path=str(tmp_path))]
    args = argparse.Namespace(mesh_command="run", task="goal", repos="first")
    try:
        result = await run_mesh(args, config)
        success = bool(events and isinstance(events[0], FinishEvent))
        assert result == (ExitCode.SUCCESS if success else ExitCode.GENERAL_ERROR)
        assert ("Completed workspace: [first]" in capsys.readouterr().out) is success
        assert closed == [True]
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_session_final_cost_is_settled_before_step_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session(monkeypatch)

    class ControlledLoop:
        cumulative_cost_usd = 0.0

        async def run(self) -> AsyncIterator[LoopEvent]:
            try:
                yield LoopErrorEvent(error=ERROR)
            finally:
                self.cumulative_cost_usd = 0.25

    loop = ControlledLoop()
    monkeypatch.setattr("agentcli.session.AgentLoop", lambda **kwargs: loop)
    try:
        reply = await session.step("goal")
        assert "verif" in reply.lower()
        assert session.cumulative_cost_usd == 0.25
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_mesh_empty_schedule_is_a_truthful_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentcli.cli import run_mesh

    config = Config()
    config.mesh.auto_discover = False
    config.mesh.workspaces = []
    factory = MagicMock(side_effect=AssertionError("no session needed"))
    monkeypatch.setattr("agentcli.session.AgentSession", factory)
    assert (
        await run_mesh(argparse.Namespace(mesh_command="run", repos=None, task="goal"), config)
        == ExitCode.SUCCESS
    )
    factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_index", [0, 1])
async def test_mesh_stops_after_unverified_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    failure_index: int,
) -> None:
    from agentcli.cli import run_mesh
    from agentcli.config import WorkspaceConfig

    session = _session(monkeypatch)
    visited: list[str] = []
    closed: list[int] = []

    async def stream(goal: str) -> AsyncIterator[LoopEvent]:
        index = len(visited)
        visited.append(goal)
        try:
            if index == failure_index:
                yield LoopErrorEvent(error=ERROR)
                yield FinishEvent(summary="false success")
            else:
                yield FinishEvent(summary="done")
        finally:
            closed.append(index)

    monkeypatch.setattr(session, "run_loop", stream)
    monkeypatch.setattr("agentcli.session.AgentSession", lambda **kwargs: session)
    config = session.config
    config.mesh.auto_discover = False
    config.mesh.workspaces = [
        WorkspaceConfig(name="first", path=str(tmp_path)),
        WorkspaceConfig(name="second", path=str(tmp_path), dependencies=["first"]),
    ]
    try:
        code = await run_mesh(
            argparse.Namespace(mesh_command="run", repos=None, task="goal"), config
        )
        assert code == ExitCode.GENERAL_ERROR
        output = capsys.readouterr().out
        assert ("Completed workspace: [first]" in output) is (failure_index == 1)
        assert "Completed workspace: [second]" not in output
        assert len(visited) == failure_index + 1
        assert closed == list(range(failure_index + 1))
    finally:
        await session.aclose()
