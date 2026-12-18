from typing import Any

import pytest

from agentcli.agent.events import LoopErrorEvent
from agentcli.agent.loop import AgentLoop
from agentcli.agent.reflector import ReflectDecision
from agentcli.subagents.base import SubAgentResult, SubAgentType
from tests.test_process_completion import Decisions, Executor, Planner, collect, step


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [ReflectDecision.RETRY, ReflectDecision.REPLAN])
async def test_uncertain_mutation_not_repeated(decision: ReflectDecision) -> None:
    executor = Executor()
    executor.execute.return_value = SubAgentResult(
        "attempt", SubAgentType.FILE_OPS, False, error="timeout"
    )
    plan = [step("file_ops", operation="write", path="one.txt", content="value")]
    events = await collect(
        AgentLoop("write", executor, Planner(plan), reflector=Decisions(decision), max_iterations=2)
    )
    assert executor.execute.await_count == 1
    assert any(
        isinstance(event, LoopErrorEvent) and "repeat" in event.error.lower() for event in events
    )


@pytest.mark.asyncio
async def test_observation_retry_preserved() -> None:
    executor = Executor()
    executor.observation_tools = frozenset({"file_ops"})  # type: ignore[attr-defined]
    executor.execute.return_value = SubAgentResult(
        "read", SubAgentType.FILE_OPS, True, {"content": "value"}
    )
    events = await collect(
        AgentLoop(
            "read",
            executor,
            Planner([step("file_ops", operation="read", path="one.txt")]),
            reflector=Decisions(ReflectDecision.RETRY, ReflectDecision.FINISH),
            max_iterations=2,
        )
    )
    assert executor.execute.await_count == 2
    assert not any(isinstance(event, LoopErrorEvent) for event in events)


from pathlib import Path

from agentcli.agent.attempts import AttemptLedger, RepeatRefused
from agentcli.agent.registry import ToolRegistry
from agentcli.contracts import ToolSpec
from agentcli.policy import RunPolicy
from agentcli.runtime import RunContext


@pytest.mark.parametrize("alias", ["write", "create"])
def test_file_alias_and_controls_share_identity(alias: str, tmp_path: Path) -> None:
    ledger = AttemptLedger()
    spec = ToolSpec("file_ops", "", {}, builtin=True)
    ledger.admit(spec, {"operation": "write", "path": "a.txt", "content": "x"}, tmp_path)
    with pytest.raises(RepeatRefused):
        ledger.admit(
            spec,
            {"operation": alias, "path": "./a.txt", "content": "x", "model": "other", "timeout": 5},
            tmp_path,
        )


def test_limit_and_strict_serialization() -> None:
    spec = ToolSpec("custom", "", {})
    ledger = AttemptLedger(limit=1)
    ledger.admit(spec, {"value": 1})
    with pytest.raises(RepeatRefused):
        ledger.admit(spec, {"value": 2})
    with pytest.raises(RepeatRefused):
        AttemptLedger().admit(spec, {"value": object()})


def test_custom_observation_opt_in() -> None:
    ledger = AttemptLedger(limit=0)
    for _ in range(2):
        ledger.admit(ToolSpec("custom", "", {}, effect="observation"), {})


@pytest.mark.asyncio
async def test_actual_registry_duplicate_before_factory(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path, allow_write=True)))
    calls: list[str] = []

    class Agent:
        async def run(self, task: Any) -> SubAgentResult:
            calls.append("execute")
            return SubAgentResult(task.id, SubAgentType.FILE_OPS, True, {"content": "done"})

    def factory() -> Agent:
        calls.append("factory")
        return Agent()

    registry.register("mutation_custom", factory)
    plan = [step("mutation_custom", value=1), step("mutation_custom", value=1)]
    loop = AgentLoop("write", registry, Planner(plan))
    events = await collect(loop)
    assert calls == ["factory", "execute"]
    assert any(
        isinstance(event, LoopErrorEvent) and "repeat" in event.error.lower() for event in events
    )
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_wrapped_registry_cannot_dispatch_twice(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    calls: list[int] = []

    class Agent:
        async def run(self, task: Any) -> SubAgentResult:
            calls.append(1)
            return SubAgentResult(task.id, SubAgentType.FILE_OPS, True, {})

    registry.register("wrapped_custom", lambda: Agent())

    class Wrapper:
        def list_tools(self) -> list[str]:
            return []

        async def execute(self, name: str, payload: dict[str, Any]) -> SubAgentResult:
            await registry.execute(name, payload)
            return await registry.execute(name, payload)

    events = await collect(AgentLoop("write", Wrapper(), Planner([step("wrapped_custom")])))
    assert calls == [1]
    assert any(isinstance(event, LoopErrorEvent) for event in events)
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_unknown_empty_request_never_replays() -> None:
    executor = Executor()
    executor.execute.return_value = SubAgentResult(
        "attempt", SubAgentType.FILE_OPS, False, error="timeout"
    )
    events = await collect(
        AgentLoop(
            "unknown",
            executor,
            Planner([step("file_ops")]),
            reflector=Decisions(ReflectDecision.RETRY),
            max_iterations=2,
        )
    )
    assert executor.execute.await_count == 1
    assert any(isinstance(event, LoopErrorEvent) for event in events)


@pytest.mark.asyncio
async def test_mixed_write_read_retry_stops_before_second_write() -> None:
    executor = Executor()
    executor.execute.return_value = SubAgentResult(
        "attempt", SubAgentType.FILE_OPS, True, {"content": "done"}
    )
    plan = [
        step("file_ops", operation="write", path="one.txt", content="x"),
        step("file_ops", operation="read", path="one.txt"),
    ]
    events = await collect(
        AgentLoop(
            "mixed",
            executor,
            Planner(plan),
            reflector=Decisions(ReflectDecision.RETRY),
            max_iterations=2,
        )
    )
    assert executor.execute.await_count == 2
    assert any(isinstance(event, LoopErrorEvent) for event in events)


@pytest.mark.asyncio
async def test_replanned_alias_refused() -> None:
    executor = Executor()
    executor.execute.return_value = SubAgentResult("attempt", SubAgentType.FILE_OPS, True, {})
    plans = Planner(
        [step("file_ops", operation="write", path="a", content="x")],
        [step("file_ops", operation="create", path="./a", content="x")],
    )
    events = await collect(
        AgentLoop(
            "write", executor, plans, reflector=Decisions(ReflectDecision.REPLAN), max_iterations=2
        )
    )
    assert executor.execute.await_count == 1
    assert any(isinstance(event, LoopErrorEvent) for event in events)


@pytest.mark.parametrize("cwd", [None, "", "."])
def test_task_launch_defaults_share_identity(cwd: str | None, tmp_path: Path) -> None:
    ledger = AttemptLedger()
    spec = ToolSpec("task_manager", "", {}, builtin=True)
    ledger.admit(spec, {"action": "start", "command": "worker"}, tmp_path)
    with pytest.raises(RepeatRefused):
        ledger.admit(
            spec, {"action": "run_background", "command": "worker", "cwd": cwd, "tail": 1}, tmp_path
        )


from agentcli.agent.attempts import active_attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "timeout"])
async def test_registry_uncertainty_sticky_before_factory(failure: str, tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    calls: list[int] = []

    def factory() -> Any:
        calls.append(1)
        if failure == "timeout":
            raise TimeoutError("controlled timeout")
        raise RuntimeError("controlled exception")

    registry.register("uncertain", factory)
    events = await collect(
        AgentLoop(
            "attempt",
            registry,
            Planner([step("uncertain")]),
            reflector=Decisions(ReflectDecision.RETRY),
            max_iterations=2,
        )
    )
    assert calls == [1]
    assert any(
        isinstance(event, LoopErrorEvent) and "repeat" in event.error.lower() for event in events
    )
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_validation_rejection_does_not_consume_admission(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    calls: list[int] = []

    class Agent:
        async def run(self, task: Any) -> SubAgentResult:
            calls.append(1)
            return SubAgentResult(task.id, SubAgentType.FILE_OPS, True, {})

    registry.register(
        "validated",
        Agent,
        schema={
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
    )
    ledger = AttemptLedger()
    token = active_attempts.set(ledger)
    try:
        assert not (await registry.execute("validated", {})).success
        assert (await registry.execute("validated", {"value": "x"})).success
    finally:
        active_attempts.reset(token)
    assert calls == [1]
    assert ledger.refusal is None
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_direct_calls_and_independent_invocations_preserved(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    calls: list[int] = []

    class Agent:
        async def run(self, task: Any) -> SubAgentResult:
            calls.append(1)
            return SubAgentResult(task.id, SubAgentType.FILE_OPS, True, {})

    registry.register("separate", Agent)
    assert (await registry.execute("separate", {})).success
    assert (await registry.execute("separate", {})).success
    for _ in range(2):
        events = await collect(AgentLoop("attempt", registry, Planner([step("separate")])))
        assert not any(isinstance(event, LoopErrorEvent) for event in events)
    assert calls == [1, 1, 1, 1]
    await registry.context.aclose()


from unittest.mock import MagicMock


@pytest.mark.asyncio
async def test_refusal_does_not_trigger_a_second_rollback() -> None:
    healing = MagicMock()
    healing.is_enabled = True
    healing.take_snapshot.return_value = "snapshot"
    executor = Executor()
    executor.execute.return_value = SubAgentResult(
        "attempt", SubAgentType.FILE_OPS, False, error="timeout"
    )
    loop = AgentLoop(
        "write",
        executor,
        Planner([step("file_ops", operation="write", path="a", content="x")]),
        reflector=Decisions(ReflectDecision.RETRY),
        max_iterations=2,
        auto_healing=healing,
    )
    events = await collect(loop)
    assert executor.execute.await_count == 1
    assert healing.rollback_to_snapshot.call_count == 1
    assert healing.record_failure.call_count == 1
    assert any(isinstance(event, LoopErrorEvent) for event in events)


@pytest.mark.parametrize("command", ["ls", "dir", "cat", "type", "echo value"])
def test_shell_commands_are_never_certified_as_observations(command: str) -> None:
    ledger = AttemptLedger()
    spec = ToolSpec("shell_execution", "", {}, builtin=True)
    ledger.admit(spec, {"command": command})
    with pytest.raises(RepeatRefused):
        ledger.admit(spec, {"command": command, "timeout": 99})


@pytest.mark.asyncio
async def test_real_write_alias_keeps_first_file(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path, allow_write=True)))
    plan = [
        step("file_ops", operation="write", path="result.txt", content="first"),
        step("file_ops", operation="create", path="./result.txt", content="first"),
    ]
    events = await collect(AgentLoop("write once", registry, Planner(plan)))
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "first"
    assert len([event for event in events if isinstance(event, LoopErrorEvent)]) == 1
    await registry.context.aclose()


@pytest.mark.parametrize("operation", ["delete", "mkdir"])
def test_irrelevant_file_content_does_not_bypass(operation: str, tmp_path: Path) -> None:
    ledger = AttemptLedger()
    spec = ToolSpec("file_ops", "", {}, builtin=True)
    ledger.admit(spec, {"operation": operation, "path": "a"}, tmp_path)
    with pytest.raises(RepeatRefused):
        ledger.admit(
            spec,
            {"operation": operation, "path": "a", "content": "ignored", "encoding": "latin-1"},
            tmp_path,
        )


@pytest.mark.parametrize("case", ["sticky", "depth", "closed", "argv", "encoding"])
def test_review_regressions(case: str, tmp_path: Path) -> None:
    ledger = AttemptLedger()
    custom = ToolSpec("custom", "", {})
    if case == "sticky":
        ledger.admit(custom, {"a": 1})
        with pytest.raises(RepeatRefused):
            ledger.admit(custom, {"a": 1})
        with pytest.raises(RepeatRefused):
            ledger.admit(custom, {"a": 2})
    elif case == "closed":
        ledger.close()
        with pytest.raises(RepeatRefused):
            ledger.admit(custom, {})
    elif case == "depth":
        value: Any = "x"
        for _ in range(40):
            value = [value]
        with pytest.raises(RepeatRefused):
            ledger.admit(custom, {"value": value})
    elif case == "argv":
        spec = ToolSpec("task_manager", "", {}, builtin=True)
        ledger.admit(spec, {"action": "run", "command": "worker    x"}, tmp_path)
        with pytest.raises(RepeatRefused):
            ledger.admit(spec, {"action": "start", "command": "worker x"}, tmp_path)
    else:
        spec = ToolSpec("file_ops", "", {}, builtin=True)
        ledger.admit(
            spec, {"operation": "write", "path": "a", "content": "x", "encoding": "utf8"}, tmp_path
        )
        with pytest.raises(RepeatRefused):
            ledger.admit(
                spec,
                {"operation": "create", "path": "a", "content": "x", "encoding": "utf-8"},
                tmp_path,
            )


@pytest.mark.asyncio
async def test_untrusted_builtin_named_override_cannot_repeat(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    calls: list[int] = []

    class Agent:
        async def run(self, task: Any) -> SubAgentResult:
            calls.append(1)
            return SubAgentResult(task.id, SubAgentType.CODE_ANALYZER, True, {})

    registry._factories["code_analyzer"] = Agent
    plan = [step("code_analyzer", files=[]), step("code_analyzer", files=[])]
    events = await collect(AgentLoop("inspect", registry, Planner(plan)))
    assert calls == [1]
    assert any(isinstance(event, LoopErrorEvent) for event in events)
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_sticky_refusal_stops_third_nested_request(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    calls: list[str] = []

    class Agent:
        async def run(self, task: Any) -> SubAgentResult:
            calls.append(task.payload["value"])
            return SubAgentResult(task.id, SubAgentType.FILE_OPS, True, {})

    registry.register("nested", Agent)

    class Wrapper:
        async def execute(self, name: str, payload: dict[str, Any]) -> SubAgentResult:
            await registry.execute("nested", {"value": "one"})
            await registry.execute("nested", {"value": "one"})
            return await registry.execute("nested", {"value": "two"})

        def list_tools(self) -> list[str]:
            return []

    events = await collect(AgentLoop("nested", Wrapper(), Planner([step("nested")])))
    assert calls == ["one"]
    assert any(isinstance(event, LoopErrorEvent) for event in events)
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_untrusted_executor_observation_spelling_is_not_authority() -> None:
    executor = Executor()
    executor.execute.return_value = SubAgentResult("attempt", SubAgentType.FILE_OPS, True, {})
    plan = [step("file_ops", operation="read", path="a")] * 2
    events = await collect(AgentLoop("read", executor, Planner(plan)))
    assert executor.execute.await_count == 1
    assert any(isinstance(event, LoopErrorEvent) for event in events)


import asyncio


@pytest.mark.asyncio
async def test_late_inherited_context_cannot_dispatch(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    ready = asyncio.Event()
    release = asyncio.Event()
    calls: list[int] = []
    late: list[asyncio.Task[SubAgentResult]] = []

    class Agent:
        async def run(self, task: Any) -> SubAgentResult:
            calls.append(1)
            return SubAgentResult(task.id, SubAgentType.FILE_OPS, True, {})

    registry.register("late", Agent)

    class Wrapper:
        async def execute(self, name: str, payload: dict[str, Any]) -> SubAgentResult:
            async def deferred() -> SubAgentResult:
                ready.set()
                await release.wait()
                return await registry.execute("late", {})

            late.append(asyncio.create_task(deferred()))
            await ready.wait()
            return SubAgentResult("outer", SubAgentType.FILE_OPS, True, {})

        def list_tools(self) -> list[str]:
            return []

    try:
        await collect(AgentLoop("defer", Wrapper(), Planner([step("late")])))
        release.set()
        result = await asyncio.wait_for(late[0], 2)
        assert not result.success
        assert calls == []
    finally:
        for task in late:
            if not task.done():
                task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
        await registry.context.aclose()


@pytest.mark.asyncio
async def test_actual_async_timeout_remains_reserved(tmp_path: Path) -> None:
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, timeout_seconds=0.05))
    )
    calls: list[int] = []

    class Agent:
        async def run(self, task: Any) -> SubAgentResult:
            calls.append(1)
            await asyncio.Event().wait()
            return SubAgentResult(task.id, SubAgentType.FILE_OPS, True, {})

    registry.register("waiting", Agent)
    events = await collect(
        AgentLoop(
            "wait",
            registry,
            Planner([step("waiting")]),
            reflector=Decisions(ReflectDecision.RETRY),
            max_iterations=2,
        )
    )
    assert calls == [1]
    assert any(isinstance(event, LoopErrorEvent) for event in events)
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_real_workspace_list_tree_repeats(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    plan = [step("workspace", operation="list_tree", path=".")] * 2
    events = await collect(AgentLoop("list", registry, Planner(plan)))
    assert not any(isinstance(event, LoopErrorEvent) for event in events)
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_overridden_registry_executor_requires_admission(tmp_path: Path) -> None:
    calls: list[int] = []

    class Overridden(ToolRegistry):
        async def execute(self, agent_type: str, payload: dict[str, Any]) -> SubAgentResult:
            calls.append(1)
            return SubAgentResult("override", SubAgentType.FILE_OPS, True, {})

    registry = Overridden(context=RunContext(policy=RunPolicy(root=tmp_path)))
    events = await collect(
        AgentLoop(
            "override", registry, Planner([step("file_ops", operation="write", path="a")] * 2)
        )
    )
    assert calls == [1]
    assert any(isinstance(event, LoopErrorEvent) for event in events)
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_effective_stdin_bytes_not_sent_twice(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agentcli.agent.tasks import BackgroundTask

    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    )
    writes: list[bytes] = []
    stdin = SimpleNamespace(write=writes.append, drain=AsyncMock())
    owned = BackgroundTask("inert", "inert", str(tmp_path))
    owned.process = SimpleNamespace(stdin=stdin, pid=None)  # type: ignore[assignment]
    registry.context.tasks._tasks[owned.id] = owned
    plan = [
        step("task_manager", action="send_input", task_id=owned.id, input="hello"),
        step("task_manager", action="input", task_id=owned.id, input="hello\n\n"),
    ]
    try:
        events = await collect(AgentLoop("input", registry, Planner(plan)))
        assert writes == [b"hello\n"]
        assert stdin.drain.await_count == 1
        assert any(isinstance(event, LoopErrorEvent) for event in events)
    finally:
        owned.status = "completed"
        owned.process = None
        await registry.context.aclose()


def test_task_posix_escaped_trailing_space_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    import agentcli.agent.attempts as module

    monkeypatch.setattr(module, "os", SimpleNamespace(name="posix", path=module.os.path))
    spec = ToolSpec("task_manager", "", {}, builtin=True)
    ledger = AttemptLedger()
    ledger.admit(spec, {"action": "run", "command": "worker arg\\ "})
    with pytest.raises(RepeatRefused):
        ledger.admit(spec, {"action": "run", "command": 'worker "arg "'})


@pytest.mark.asyncio
async def test_diagnostics_parse_only_repeats(tmp_path: Path) -> None:
    registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    events = await collect(
        AgentLoop(
            "parse", registry, Planner([step("diagnostics_check", output="", framework="auto")] * 2)
        )
    )
    assert not any(isinstance(event, LoopErrorEvent) for event in events)
    await registry.context.aclose()


@pytest.mark.asyncio
async def test_diagnostics_command_ignores_report_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import agentcli.tools.diagnostics as module

    spawn = AsyncMock(
        return_value=SimpleNamespace(communicate=AsyncMock(return_value=(b"", None)), returncode=0)
    )
    monkeypatch.setattr(module.asyncio, "create_subprocess_shell", spawn)
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    )
    plans = [
        step("diagnostics_check", command="echo literal", output="before", framework="auto"),
        step("diagnostics_check", command="echo literal", output="after", framework="pytest"),
    ]
    try:
        events = await collect(AgentLoop("diagnose", registry, Planner(plans)))
        assert spawn.await_count == 1
        assert any(isinstance(event, LoopErrorEvent) for event in events)
    finally:
        await registry.context.aclose()


@pytest.mark.asyncio
async def test_custom_default_registration_is_not_stock(tmp_path: Path) -> None:
    calls: list[int] = []

    class Agent:
        async def run(self, task: Any) -> SubAgentResult:
            calls.append(1)
            return SubAgentResult(task.id, SubAgentType.CODE_ANALYZER, True, {})

    class Registry(ToolRegistry):
        def _register_defaults(self) -> None:
            self.register("code_analyzer", Agent)

    registry = Registry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    try:
        events = await collect(
            AgentLoop("unknown", registry, Planner([step("code_analyzer", files=[])] * 2))
        )
        assert calls == [1]
        assert any(isinstance(event, LoopErrorEvent) for event in events)
    finally:
        await registry.context.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_diagnostics_actual_default_cwd_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import agentcli.tools.diagnostics as module

    process_dir = tmp_path / "process"
    process_dir.mkdir()
    work_dir = process_dir / "configured" if configured else process_dir
    if configured:
        work_dir.mkdir()
    monkeypatch.chdir(process_dir)
    spawn = AsyncMock(
        return_value=SimpleNamespace(communicate=AsyncMock(return_value=(b"", None)), returncode=0)
    )
    monkeypatch.setattr(module.asyncio, "create_subprocess_shell", spawn)
    registry = ToolRegistry(
        tool_configs={"diagnostics_check": {"working_dir": "configured"}} if configured else None,
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True)),
    )
    plans = [
        step("diagnostics_check", command="echo literal"),
        step("diagnostics_check", command="echo literal", cwd=str(work_dir)),
    ]
    try:
        events = await collect(AgentLoop("diagnose", registry, Planner(plans)))
        assert spawn.await_count == 1
        assert spawn.await_args_list[0].kwargs["cwd"] == str(work_dir)
        assert any(isinstance(event, LoopErrorEvent) for event in events)
    finally:
        await registry.context.aclose()


@pytest.mark.asyncio
async def test_diagnostics_relative_cwd_uses_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import agentcli.tools.diagnostics as module

    process_dir = tmp_path / "process"
    process_dir.mkdir()
    (process_dir / "child").mkdir()
    (tmp_path / "child").mkdir()
    monkeypatch.chdir(process_dir)
    spawn = AsyncMock(
        return_value=SimpleNamespace(communicate=AsyncMock(return_value=(b"", None)), returncode=0)
    )
    monkeypatch.setattr(module.asyncio, "create_subprocess_shell", spawn)
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    )
    plans = [
        step("diagnostics_check", command="echo literal", cwd="child"),
        step("diagnostics_check", command="echo literal", cwd=str(process_dir / "child")),
    ]
    try:
        events = await collect(AgentLoop("diagnose", registry, Planner(plans)))
        assert spawn.await_count == 1
        assert spawn.await_args_list[0].kwargs["cwd"] == str(process_dir / "child")
        assert any(isinstance(event, LoopErrorEvent) for event in events)
    finally:
        await registry.context.aclose()


@pytest.mark.asyncio
async def test_diagnostics_distinct_actual_cwd_remains_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import agentcli.tools.diagnostics as module

    process_dir = tmp_path / "process"
    process_dir.mkdir()
    (process_dir / "child").mkdir()
    (tmp_path / "child").mkdir()
    monkeypatch.chdir(process_dir)
    spawn = AsyncMock(
        return_value=SimpleNamespace(communicate=AsyncMock(return_value=(b"", None)), returncode=0)
    )
    monkeypatch.setattr(module.asyncio, "create_subprocess_shell", spawn)
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    )
    plans = [
        step("diagnostics_check", command="echo literal", cwd="child"),
        step("diagnostics_check", command="echo literal", cwd=str(tmp_path / "child")),
    ]
    try:
        events = await collect(AgentLoop("diagnose", registry, Planner(plans)))
        assert spawn.await_count == 2
        assert {entry.kwargs["cwd"] for entry in spawn.await_args_list} == {
            str(process_dir / "child"),
            str(tmp_path / "child"),
        }
        assert not any(isinstance(event, LoopErrorEvent) for event in events)
    finally:
        await registry.context.aclose()
