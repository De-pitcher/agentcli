"""Deterministic execution facts, separate from successful tool transport."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..subagents.base import SubAgentResult

if TYPE_CHECKING:
    from .tasks import TaskManager

NEGATIVE = {"failed", "killed", "timed_out", "cancelled", "unverified"}


@dataclass(frozen=True)
class ExecutionFact:
    """A registry-captured fact, never reconstructed from tool metadata."""

    result_id: int
    task_key: tuple[int, str] | None
    outcome: str


@dataclass
class DispatchCapture:
    """Bound evidence retained only during one owned executor invocation."""

    owner_id: str
    facts: list[ExecutionFact] = field(default_factory=list)
    overflow: bool = False

    def add(self, fact: ExecutionFact) -> None:
        if len(self.facts) >= 128:
            self.overflow = True
        else:
            self.facts.append(fact)


active_capture: ContextVar[DispatchCapture | None] = ContextVar(
    "agentcli_completion_capture", default=None
)


def capture_rejection(result: SubAgentResult) -> None:
    """Record that registry validation rejected a call before execution."""
    capture = active_capture.get()
    if capture is not None:
        capture.add(ExecutionFact(id(result), None, "not_executed"))


def capture_execution(
    result: SubAgentResult,
    name: str,
    operation: str,
    payload: dict[str, Any],
    manager: TaskManager,
) -> None:
    """Copy process facts before exposing the result to loop consumers."""
    capture = active_capture.get()
    if capture is None:
        return
    output = result.output if isinstance(result.output, dict) else {}
    if name == "shell_execution" and payload.get("command"):
        code = output.get("returncode")
        if result.success is not True or (type(code) is int and code != 0):
            outcome = "failed"
        elif output.get("truncated", False) is not False:
            outcome = "incomplete"
        elif type(code) is int and code == 0:
            outcome = "completed"
        else:
            outcome = "unverified"
        capture.add(ExecutionFact(id(result), None, outcome))
    elif name == "task_manager" and operation != "list":
        identity = output.get("id", output.get("task_id", payload.get("task_id")))
        task = manager.get_task(identity) if isinstance(identity, str) else None
        key = (id(manager), identity) if isinstance(identity, str) else None
        outcome = "unverified"
        if (
            task is not None
            and task.id == identity
            and task.owner_run_id == capture.owner_id
            and task.process is not None
            and (operation == "run" or payload.get("task_id") == identity)
        ):
            code = output.get("returncode")
            state = output.get("status")
            consistent = (
                result.success is True
                and state == task.status
                and type(code) is type(task.returncode)
                and code == task.returncode
            )
            if task.status in {"failed", "killed", "timed_out", "cancelled"}:
                outcome = "failed"
            elif task.truncated or output.get("truncated", False) is not False:
                outcome = "incomplete"
            elif operation == "send_input":
                # Stdin delivery acknowledges transport, not process completion.
                # Even if the child exits during drain, require a terminal observation.
                if (
                    result.success is True
                    and output.get("success") is True
                    and output.get("task_id") == task.id
                    and task.status in {"running", "completed"}
                ):
                    outcome = "running"
            elif consistent and state == "completed" and type(code) is int and code == 0:
                outcome = "completed"
            elif consistent and state == "running" and code is None:
                outcome = "running"
        capture.add(ExecutionFact(id(result), key, outcome))


class CompletionTracker:
    """Keep process obligations across replans without retaining tool output."""

    def __init__(self) -> None:
        self._pending: set[tuple[int, str]] = set()
        self._error: str | None = None

    def observe(
        self,
        name: str,
        payload: dict[str, Any],
        result: SubAgentResult,
        capture: DispatchCapture,
    ) -> None:
        known_process = (name == "shell_execution" and bool(payload.get("command"))) or (
            name == "task_manager" and str(payload.get("action", "list")).lower() != "list"
        )
        if capture.overflow or (
            known_process and not any(fact.result_id == id(result) for fact in capture.facts)
        ):
            self._error = "Task completion is unverified: trusted execution evidence is missing."
        for fact in capture.facts:
            if fact.outcome == "not_executed":
                continue
            if fact.outcome == "completed":
                if fact.task_key is not None:
                    self._pending.discard(fact.task_key)
            elif fact.outcome == "running" and fact.task_key is not None:
                if len(self._pending) >= 128:
                    self._error = "Task completion is unverified: execution evidence limit reached."
                else:
                    self._pending.add(fact.task_key)
            elif fact.outcome == "failed":
                self._error = "Task completion was not successful: execution failed or was stopped."
            elif fact.outcome == "incomplete":
                self._error = "Task completion is unverified: execution evidence is incomplete."
            else:
                self._error = (
                    "Task completion is unverified: execution ownership or outcome is unconfirmed."
                )

    def error(self) -> str | None:
        if self._error is not None:
            return self._error
        if self._pending:
            return "The job started, but I couldn't verify that it finished. Task completion is unverified."
        return None


def annotate(
    result: SubAgentResult, name: str, operation: str, payload: dict[str, Any], manager: Any = None
) -> None:
    provenance: dict[str, Any] = {"tool": name, "operation": operation}
    output = result.output if isinstance(result.output, dict) else {}
    if name == "task_manager":
        identity = output.get("id", output.get("task_id", payload.get("task_id")))
        if isinstance(identity, str):
            provenance["owned_task_id"] = identity
            state, code = output.get("status"), output.get("returncode")
            owned = manager.get_task(identity) if manager is not None else None
            if owned is None:
                outcome = "unverified"
            elif output.get("truncated"):
                outcome = "incomplete"
            elif state == "completed" and code == 0 and not isinstance(code, bool):
                outcome = "completed"
            elif state in NEGATIVE:
                outcome = state
            elif operation == "run" and result.success and owned.process is not None:
                outcome = "started"
            elif state == "running":
                outcome = "running"
            else:
                outcome = "incomplete"
            provenance.update(execution_outcome=outcome, returncode=code)
    elif name in {"shell_execution", "diagnostics_check"} and payload.get("command"):
        code = output.get("returncode", output.get("return_code", output.get("exit_code")))
        provenance["execution_outcome"] = (
            "completed"
            if result.success and code == 0 and not output.get("truncated")
            else "failed"
        )
    result.metadata["provenance"] = provenance


def negative(result: SubAgentResult) -> bool:
    return (
        not result.success
        or result.metadata.get("provenance", {}).get("execution_outcome") in NEGATIVE
    )


def completion_error(
    results: list[SubAgentResult], mode: str = "completed", context: Any = None
) -> str | None:
    """Never accept launch/retrieval as terminal zero-exit execution evidence."""
    latest: dict[str, SubAgentResult] = {}
    launched: set[str] = set()
    for result in results:
        provenance = result.metadata.get("provenance", {})
        identity = provenance.get("owned_task_id")
        if identity:
            latest[identity] = result
            if provenance.get("operation") == "run" and provenance.get("execution_outcome") in {
                "started",
                "completed",
            }:
                launched.add(identity)
        if provenance.get("execution_outcome") in NEGATIVE and mode != "observed":
            return "Execution outcome is failed, killed, timed-out or unverified"
    for identity, result in latest.items():
        provenance = result.metadata["provenance"]
        output = result.output if isinstance(result.output, dict) else {}
        if (
            not result.success
            or output.get("truncated")
            or provenance.get("execution_outcome") == "incomplete"
        ):
            return "Task execution evidence is incomplete or truncated"
        if context is None or context.tasks.get_task(identity) is None:
            return "Task execution ownership is unverified"
        status = context.tasks.get_status(identity)
        if mode == "completed" and (
            provenance.get("execution_outcome") != "completed"
            or status.get("status") != "completed"
            or status.get("returncode") != 0
            or status.get("truncated")
        ):
            return "Task completion requires terminal successful execution evidence (completed, returncode=0)"
        if mode == "started" and (
            provenance.get("execution_outcome") not in {"started", "running", "completed"}
            or status.get("status") not in {"running", "completed"}
        ):
            return "Task launch is not successful start-only evidence"
    if mode == "observed" and not latest:
        return "Observation-mode completion requires actual owned task evidence"
    if mode == "started" and (not launched or set(latest) - launched):
        return "Start-only completion requires actual owned task launch evidence"
    return None


def narrow_completion_text(results: list[SubAgentResult], mode: str, context: Any) -> str | None:
    """Render validated narrow outcomes consistently for every loop driver."""
    if mode not in {"started", "observed"}:
        return None
    identities = sorted(
        {
            result.metadata["provenance"]["owned_task_id"]
            for result in results
            if result.metadata.get("provenance", {}).get("owned_task_id")
        }
    )
    if mode == "started":
        return (
            "Started owned task(s): "
            + ", ".join(identities)
            + ". Execution completion has not been verified."
        )
    facts = []
    for identity in identities:
        status = context.tasks.get_status(identity)
        facts.append(
            identity
            + "="
            + str(status.get("status"))
            + " (returncode="
            + str(status.get("returncode"))
            + ")"
        )
    return "Observed owned task(s): " + "; ".join(facts) + ". Execution success is not certified."
