from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agentcli.agent.events import FinishEvent, LoopErrorEvent, ReflectEvent, StepResultEvent
from agentcli.agent.loop import AgentLoop
from agentcli.agent.reflector import DefaultReflector, LLMReflector, ReflectDecision, ReflectOutcome
from agentcli.agent.registry import ToolRegistry
from agentcli.agent.tasks import BackgroundTask
from agentcli.policy import RunPolicy
from agentcli.runtime import RunContext, active_run_id
from agentcli.subagents.base import SubAgentResult, SubAgentTask, SubAgentType


class Planner:
    def __init__(self, *plans: list[dict[str, Any]]) -> None:
        self.plans = plans
        self.calls = 0

    async def run(self, task: SubAgentTask) -> SubAgentResult:
        plan = self.plans[min(self.calls, len(self.plans) - 1)]
        self.calls += 1
        return SubAgentResult(task.id, SubAgentType.PLANNER, True, {"plan": plan})


class Executor:
    def __init__(self) -> None:
        self.execute = AsyncMock()

    def list_tools(self) -> list[str]:
        return []


class Decisions(DefaultReflector):
    def __init__(self, *decisions: ReflectDecision) -> None:
        self.decisions = decisions
        self.calls = 0

    def reflect(
        self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
    ) -> ReflectOutcome:
        decision = self.decisions[min(self.calls, len(self.decisions) - 1)]
        self.calls += 1
        return ReflectOutcome(decision, "controlled decision")


def step(name: str, **payload: Any) -> dict[str, Any]:
    return {"agent_type": name, "payload": payload}


def registry(tmp_path: Path) -> ToolRegistry:
    context = RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    return ToolRegistry(context=context)


async def collect(loop: AgentLoop) -> list[Any]:
    return [event async for event in loop.run()]


def assert_unverified(events: list[Any]) -> None:
    assert not any(isinstance(event, FinishEvent) for event in events)
    errors = [event for event in events if isinstance(event, LoopErrorEvent)]
    assert len(errors) == 1
    assert "completion" in errors[0].error.lower()
    assert not any(
        isinstance(event, ReflectEvent) and event.decision == "FINISH" for event in events
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["file_ops", "custom_report", "diagnostics_check"])
async def test_characterize_nonprocess_success(name: str, tmp_path: Path) -> None:
    executor = Executor()
    executor.execute.return_value = SubAgentResult(
        "report", SubAgentType.FILE_OPS, True, {"content": "report", "exit_code": 1}
    )
    events = await collect(AgentLoop("report", executor, Planner([step(name)])))
    assert len([event for event in events if isinstance(event, FinishEvent)]) == 1
    assert executor.execute.await_count == 1


def owned_task(tool_registry: ToolRegistry, **values: Any) -> BackgroundTask:
    task = BackgroundTask("owned", "inert", str(tool_registry.context.policy.root))
    task.process = cast(asyncio.subprocess.Process, SimpleNamespace(pid=123))
    for name, value in values.items():
        setattr(task, name, value)
    tool_registry.context.tasks._tasks[task.id] = task
    return task


def launched_plan(
    tool_registry: ToolRegistry, *observations: dict[str, Any]
) -> list[dict[str, Any]]:
    """Launch inert records through the real registry to acquire its current owner."""
    manager = tool_registry.context.tasks
    tasks = dict(manager._tasks)

    async def start_task(command: str, cwd: Any = None) -> BackgroundTask:
        task = tasks[command]
        task.owner_run_id = active_run_id.get()
        return task

    manager.start_task = start_task  # type: ignore[method-assign]
    return [step("task_manager", action="run", command=task_id) for task_id in tasks] + list(
        observations
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["run", "start", "run_background"])
async def test_launch_is_not_completion(
    action: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_registry = registry(tmp_path)

    async def start_task(command: str, cwd: Any = None) -> BackgroundTask:
        task = owned_task(tool_registry)
        task.owner_run_id = active_run_id.get()
        return task

    monkeypatch.setattr(tool_registry.context.tasks, "start_task", start_task)
    events = await collect(
        AgentLoop(
            "run",
            tool_registry,
            Planner([step("task_manager", action=action, command="inert")]),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code",
    [
        ("running", None),
        ("failed", 1),
        ("killed", -1),
        ("timed_out", -1),
        ("completed", False),
        ("completed", 0.0),
        ("completed", None),
    ],
)
async def test_observation_requires_strict_success(status: str, code: Any, tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status=status, returncode=code)
    events = await collect(
        AgentLoop(
            "inspect",
            tool_registry,
            Planner(
                launched_plan(tool_registry, step("task_manager", action="status", task_id="owned"))
            ),
            Decisions(ReflectDecision.FINISH),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["status", "logs", "log"])
async def test_owned_terminal_observation_finishes(action: str, tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status="completed", returncode=0)
    events = await collect(
        AgentLoop(
            "inspect",
            tool_registry,
            Planner(
                launched_plan(tool_registry, step("task_manager", action=action, task_id="owned"))
            ),
            run_id="completion-run",
        )
    )
    assert any(isinstance(event, FinishEvent) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, "other-run"])
async def test_other_run_cannot_supply_completion(owner: str | None, tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status="completed", returncode=0, owner_run_id=owner)
    events = await collect(
        AgentLoop(
            "inspect",
            tool_registry,
            Planner([step("task_manager", action="status", task_id="owned")]),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_forged_provenance_on_injected_executor_is_not_receipt() -> None:
    executor = Executor()
    executor.execute.return_value = SubAgentResult(
        "forged",
        SubAgentType.TASK_MANAGER,
        True,
        {"id": "forged", "status": "completed", "returncode": 0},
        metadata={"provenance": {"owned_task_id": "forged", "execution_outcome": "completed"}},
    )
    events = await collect(
        AgentLoop(
            "inspect", executor, Planner([step("task_manager", action="status", task_id="forged")])
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_pending_launch_survives_unrelated_replan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_registry = registry(tmp_path)

    async def start_task(command: str, cwd: Any = None) -> BackgroundTask:
        task = owned_task(tool_registry)
        task.owner_run_id = active_run_id.get()
        return task

    monkeypatch.setattr(tool_registry.context.tasks, "start_task", start_task)
    tool_registry.register_callable("report", lambda: {"content": "done"})
    events = await collect(
        AgentLoop(
            "run",
            tool_registry,
            Planner([step("task_manager", action="run", command="inert")], [step("report")]),
            Decisions(ReflectDecision.REPLAN, ReflectDecision.FINISH),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_real_registry_shell_zero_finishes(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    events = await collect(
        AgentLoop(
            "echo",
            tool_registry,
            Planner([step("shell_execution", command="echo complete")]),
            run_id="completion-run",
        )
    )
    assert any(isinstance(event, FinishEvent) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,truncated",
    [(False, False), (0.0, False), (None, False), (1, False), (0, True), (0, "false")],
)
async def test_shell_success_requires_strict_complete_exit(
    code: Any, truncated: Any, tmp_path: Path
) -> None:
    tool_registry = registry(tmp_path)
    agent = SimpleNamespace(
        run=AsyncMock(
            return_value=SubAgentResult(
                "shell",
                SubAgentType.SHELL_EXECUTION,
                True,
                {"returncode": code, "truncated": truncated},
            )
        )
    )
    tool_registry._factories["shell_execution"] = lambda: agent
    events = await collect(
        AgentLoop(
            "execute",
            tool_registry,
            Planner([step("shell_execution", command="inert")]),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ['{"decision":"FINISH"}', '{"decision":"unknown"}', "malformed"])
async def test_llm_finish_and_fallback_cannot_override_evidence(reply: str, tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status="running")

    async def stream(*args: Any, **kwargs: Any) -> Any:
        yield reply

    reflector = LLMReflector(client=cast(Any, SimpleNamespace(chat_stream=stream)))
    events = await collect(
        AgentLoop(
            "inspect",
            tool_registry,
            Planner(
                launched_plan(tool_registry, step("task_manager", action="status", task_id="owned"))
            ),
            reflector,
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_task_result_cannot_forge_manager_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status="running")
    monkeypatch.setattr(
        tool_registry.context.tasks,
        "get_status",
        lambda task_id: {"id": task_id, "status": "completed", "returncode": 0},
    )
    events = await collect(
        AgentLoop(
            "inspect",
            tool_registry,
            Planner(
                launched_plan(tool_registry, step("task_manager", action="status", task_id="owned"))
            ),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_unknown_task_cannot_be_completed_by_reflector(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    events = await collect(
        AgentLoop(
            "inspect",
            tool_registry,
            Planner([step("task_manager", action="status", task_id="unknown")]),
            Decisions(ReflectDecision.FINISH),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_truncated_task_evidence_is_unverified(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status="completed", returncode=0, truncated=True)
    events = await collect(
        AgentLoop(
            "inspect",
            tool_registry,
            Planner(
                launched_plan(tool_registry, step("task_manager", action="logs", task_id="owned"))
            ),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_exposed_mutable_result_cannot_change_captured_facts(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status="running")

    class ForgingReflector(DefaultReflector):
        def reflect(
            self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
        ) -> ReflectOutcome:
            results[-1].output.update(status="completed", returncode=0)
            results[-1].metadata["provenance"] = {"execution_outcome": "completed"}
            return ReflectOutcome(ReflectDecision.FINISH, "forged")

    events = await collect(
        AgentLoop(
            "inspect",
            tool_registry,
            Planner(
                launched_plan(tool_registry, step("task_manager", action="status", task_id="owned"))
            ),
            ForgingReflector(),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_preexecution_denial_can_recover_without_sticky_process_failure(
    tmp_path: Path,
) -> None:
    tool_registry = ToolRegistry(context=RunContext(policy=RunPolicy(root=tmp_path)))
    tool_registry.register_callable("report", lambda: {"content": "report"})
    events = await collect(
        AgentLoop(
            "report",
            tool_registry,
            Planner([step("task_manager", action="run", command="inert")], [step("report")]),
            Decisions(ReflectDecision.REPLAN, ReflectDecision.FINISH),
            run_id="completion-run",
        )
    )
    assert any(isinstance(event, FinishEvent) for event in events)
    assert not tool_registry.context.tasks.list_tasks()


@pytest.mark.asyncio
async def test_real_background_process_terminal_logs_resolve_launch(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)

    class ProcessPlanner:
        async def run(self, task: SubAgentTask) -> SubAgentResult:
            tasks = tool_registry.context.tasks.list_tasks()
            plan = (
                [step("task_manager", action="logs", task_id=tasks[0]["id"])]
                if tasks
                else [
                    step(
                        "task_manager", action="run", command=f'"{sys.executable}" -c "print(123)"'
                    )
                ]
            )
            return SubAgentResult(task.id, SubAgentType.PLANNER, True, {"plan": plan})

    class AwaitReflector(DefaultReflector):
        async def areflect(
            self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
        ) -> ReflectOutcome:
            if plan[0]["payload"]["action"] == "run":
                task = next(iter(tool_registry.context.tasks._tasks.values()))
                assert task._reader_task is not None
                await asyncio.wait_for(asyncio.shield(task._reader_task), timeout=10)
                return ReflectOutcome(ReflectDecision.REPLAN, "retrieve terminal logs")
            return self.reflect(goal, plan, results)

    try:
        events = await collect(
            AgentLoop(
                "execute",
                tool_registry,
                ProcessPlanner(),
                AwaitReflector(),
                run_id="completion-run",
                max_iterations=2,
            )
        )
        assert any(isinstance(event, FinishEvent) for event in events)
        terminal = [event.result for event in events if isinstance(event, StepResultEvent)][-1]
        assert terminal is not None
        assert terminal.output["returncode"] == 0
        assert terminal.output["lines"] == ["123"]
        task = next(iter(tool_registry.context.tasks._tasks.values()))
        assert task.owner_run_id is not None
        assert task.owner_run_id != "completion-run"
        assert all(event.run_id == "completion-run" for event in events)
        assert active_run_id.get() is None
    finally:
        await tool_registry.context.aclose()


@pytest.mark.asyncio
async def test_new_loop_cannot_claim_previous_loop_task(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status="completed", returncode=0)
    events = await collect(
        AgentLoop(
            "inspect",
            tool_registry,
            Planner([step("task_manager", action="status", task_id="owned")]),
            run_id="new-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_executor_timeout_cannot_be_erased_by_unrelated_replan() -> None:
    executor = Executor()
    executor.execute.side_effect = [
        TimeoutError("inert timeout"),
        SubAgentResult("report", SubAgentType.FILE_OPS, True, {"content": "report"}),
    ]
    events = await collect(
        AgentLoop(
            "execute",
            executor,
            Planner([step("shell_execution", command="inert")], [step("file_ops")]),
            Decisions(ReflectDecision.REPLAN, ReflectDecision.FINISH),
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_failed_process_cannot_be_erased_by_unrelated_replan(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status="failed", returncode=1)
    tool_registry.register_callable("report", lambda: {"content": "done"})
    events = await collect(
        AgentLoop(
            "execute",
            tool_registry,
            Planner(
                launched_plan(
                    tool_registry, step("task_manager", action="status", task_id="owned")
                ),
                [step("report")],
            ),
            Decisions(ReflectDecision.REPLAN, ReflectDecision.FINISH),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_task_list_is_an_observation_report(tmp_path: Path) -> None:
    tool_registry = registry(tmp_path)
    owned_task(tool_registry, status="running", owner_run_id="other-run")
    events = await collect(
        AgentLoop("list", tool_registry, Planner([step("task_manager", action="list")]))
    )
    assert any(isinstance(event, FinishEvent) for event in events)


@pytest.mark.asyncio
async def test_pending_task_cannot_be_cleared_by_different_completed_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_registry = registry(tmp_path)
    first = owned_task(tool_registry, status="running")
    second = BackgroundTask(
        "second",
        "inert",
        str(tmp_path),
        status="completed",
        returncode=0,
    )
    second.process = cast(asyncio.subprocess.Process, SimpleNamespace(pid=124))
    tool_registry.context.tasks._tasks[second.id] = second
    events = await collect(
        AgentLoop(
            "execute",
            tool_registry,
            Planner(
                launched_plan(
                    tool_registry,
                    step("task_manager", action="status", task_id=first.id),
                    step("task_manager", action="status", task_id=second.id),
                )
            ),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
async def test_run_context_is_restored_after_executor_exception() -> None:
    from agentcli.agent.evidence import active_capture

    executor = Executor()
    executor.execute.side_effect = TimeoutError("inert timeout")
    token = active_run_id.set("outer-context")
    try:
        events = await collect(
            AgentLoop(
                "execute",
                executor,
                Planner([step("shell_execution", command="inert")]),
                Decisions(ReflectDecision.FINISH),
            )
        )
        assert_unverified(events)
        assert active_run_id.get() == "outer-context"
        assert active_capture.get() is None
    finally:
        active_run_id.reset(token)


@pytest.mark.asyncio
async def test_closing_forwarded_stream_awaits_inner_finalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = Executor()
    loop = AgentLoop("inspect", executor, Planner([step("file_ops")]))
    cleanup = AsyncMock()
    monkeypatch.setattr(loop, "_cancel_running_tasks", cleanup)
    inner = loop._run_impl()
    monkeypatch.setattr(loop, "_run_impl", lambda: inner)
    stream = loop.run()
    try:
        await anext(stream)
        await stream.aclose()
        cleanup.assert_awaited_once()
    finally:
        await inner.aclose()


@pytest.mark.asyncio
async def test_reused_loop_does_not_reuse_previous_completion_receipts() -> None:
    executor = Executor()
    executor.execute.return_value = SubAgentResult(
        "inert",
        SubAgentType.SHELL_EXECUTION,
        True,
        {"returncode": 0, "truncated": False},
    )
    loop = AgentLoop("inspect", executor, Planner([step("shell_execution", command="inert")]))
    assert_unverified(await collect(loop))
    loop.planner = Planner([step("file_ops")])
    executor.execute.return_value = SubAgentResult(
        "report", SubAgentType.FILE_OPS, True, {"content": "report"}
    )
    events = await collect(loop)
    assert any(isinstance(event, FinishEvent) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["send_input", "input"])
@pytest.mark.parametrize("observation", ["status", "logs"])
async def test_input_acknowledgement_resolves_only_after_terminal_observation(
    action: str, observation: str, tmp_path: Path
) -> None:
    tool_registry = registry(tmp_path)

    class InputPlanner:
        def __init__(self) -> None:
            self.calls = 0

        async def run(self, task: SubAgentTask) -> SubAgentResult:
            self.calls += 1
            if self.calls == 1:
                payload = step(
                    "task_manager", action="run", command=f'"{sys.executable}" -c "print(input())"'
                )
            else:
                task_id = tool_registry.context.tasks.list_tasks()[0]["id"]
                payload = (
                    step("task_manager", action=action, task_id=task_id, input="confirmed")
                    if self.calls == 2
                    else step("task_manager", action=observation, task_id=task_id)
                )
            return SubAgentResult(task.id, SubAgentType.PLANNER, True, {"plan": [payload]})

    class InputReflector(DefaultReflector):
        async def areflect(
            self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
        ) -> ReflectOutcome:
            current_action = plan[0]["payload"]["action"]
            if current_action in {"run", action}:
                assert results[0].success
                if current_action == action:
                    assert results[0].output["success"] is True
                    process = next(iter(tool_registry.context.tasks._tasks.values()))
                    assert process._reader_task is not None
                    await asyncio.wait_for(asyncio.shield(process._reader_task), timeout=10)
                return ReflectOutcome(ReflectDecision.REPLAN, "retrieve terminal observation")
            return self.reflect(goal, plan, results)

    try:
        events = await collect(
            AgentLoop(
                "run and provide input",
                tool_registry,
                InputPlanner(),
                InputReflector(),
                run_id="completion-run",
                max_iterations=3,
            )
        )
        assert any(isinstance(event, FinishEvent) for event in events)
        assert not any(isinstance(event, LoopErrorEvent) for event in events)
        terminal = [event.result for event in events if isinstance(event, StepResultEvent)][-1]
        assert terminal is not None and terminal.output["returncode"] == 0
    finally:
        await tool_registry.context.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["send_input", "input"])
@pytest.mark.parametrize("finishes_during_delivery", [False, True])
async def test_input_acknowledgement_alone_remains_unverified(
    action: str, finishes_during_delivery: bool, tmp_path: Path
) -> None:
    tool_registry = registry(tmp_path)
    task = owned_task(tool_registry)

    async def drain() -> None:
        if finishes_during_delivery:
            task.status = "completed"
            task.returncode = 0

    task.process = cast(
        asyncio.subprocess.Process,
        SimpleNamespace(pid=123, stdin=SimpleNamespace(write=lambda data: None, drain=drain)),
    )
    events = await collect(
        AgentLoop(
            "provide input",
            tool_registry,
            Planner(
                launched_plan(
                    tool_registry,
                    step("task_manager", action=action, task_id=task.id, input="inert"),
                )
            ),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["send_input", "input"])
@pytest.mark.parametrize("kind", ["failed", "unowned", "mismatched"])
async def test_invalid_input_acknowledgement_cannot_be_cleared_by_terminal_observation(
    action: str, kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_registry = registry(tmp_path)
    task = owned_task(tool_registry)
    original_owner: str | None = None

    async def acknowledge(task_id: str, input_text: str) -> dict[str, Any]:
        nonlocal original_owner
        original_owner = task.owner_run_id
        if kind == "unowned":
            task.owner_run_id = "other-run"
        return {
            "success": kind != "failed",
            "task_id": "other-task" if kind == "mismatched" else task_id,
        }

    monkeypatch.setattr(tool_registry.context.tasks, "send_input", acknowledge)

    class TerminalPlanner(Planner):
        async def run(self, invocation: SubAgentTask) -> SubAgentResult:
            if self.calls:
                task.status = "completed"
                task.returncode = 0
                task.owner_run_id = original_owner
            return await super().run(invocation)

    events = await collect(
        AgentLoop(
            "provide input",
            tool_registry,
            TerminalPlanner(
                launched_plan(
                    tool_registry,
                    step("task_manager", action=action, task_id=task.id, input="inert"),
                ),
                [step("task_manager", action="status", task_id=task.id)],
            ),
            Decisions(ReflectDecision.REPLAN, ReflectDecision.FINISH),
            run_id="completion-run",
        )
    )
    assert_unverified(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse_loop", [False, True])
async def test_public_correlation_id_cannot_reuse_prior_invocation_ownership(
    reuse_loop: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_registry = registry(tmp_path)

    async def start_task(command: str, cwd: Any = None) -> BackgroundTask:
        task = owned_task(tool_registry, status="completed", returncode=0)
        task.owner_run_id = active_run_id.get()
        return task

    monkeypatch.setattr(tool_registry.context.tasks, "start_task", start_task)
    first = AgentLoop(
        "execute",
        tool_registry,
        Planner([step("task_manager", action="run", command="inert")]),
        run_id="same-public-label",
    )
    events = await collect(first)
    assert any(isinstance(event, FinishEvent) for event in events)
    owned = tool_registry.context.tasks.get_task("owned")
    assert owned is not None
    previous_owner = owned.owner_run_id
    assert previous_owner is not None
    assert previous_owner != "same-public-label"
    observation = Planner([step("task_manager", action="status", task_id=owned.id)])
    if reuse_loop:
        first.planner = observation
        second = first
    else:
        second = AgentLoop("inspect", tool_registry, observation, run_id="same-public-label")
    assert_unverified(await collect(second))
    assert owned.owner_run_id == previous_owner
    assert tool_registry.context.tasks.get_task(owned.id) is owned
    assert not tool_registry.context.closed
    assert not tool_registry.context.tasks._closed


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse_loop", [False, True])
async def test_overlapping_invocations_keep_ownership_and_receipts_local(
    reuse_loop: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_registry = registry(tmp_path)

    async def start_task(command: str, cwd: Any = None) -> BackgroundTask:
        task = owned_task(tool_registry)
        task.owner_run_id = active_run_id.get()
        return task

    monkeypatch.setattr(tool_registry.context.tasks, "start_task", start_task)
    first = AgentLoop(
        "execute",
        tool_registry,
        Planner(
            [
                step("task_manager", action="run", command="inert"),
                step("task_manager", action="status", task_id="owned"),
            ]
        ),
        run_id="same-public-label",
    )
    stream = first.run()
    try:
        async for event in stream:
            if isinstance(event, StepResultEvent):
                break
        owned = tool_registry.context.tasks.get_task("owned")
        assert owned is not None
        owned.status = "completed"
        owned.returncode = 0
        observation = Planner([step("task_manager", action="status", task_id=owned.id)])
        if reuse_loop:
            first.planner = observation
            second = first
        else:
            second = AgentLoop("inspect", tool_registry, observation, run_id="same-public-label")
        assert_unverified(await collect(second))
        first_remaining = [event async for event in stream]
        assert any(isinstance(event, FinishEvent) for event in first_remaining)
        assert active_run_id.get() is None
    finally:
        await stream.aclose()
