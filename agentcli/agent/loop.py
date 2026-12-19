"""AgentLoop — Plan → Act → Reflect engine for agentcli Phase 4.

Relationship to Phase 3:
  Phase 3's PlannerAgent produces the initial task decomposition (a flat
  list of step dicts).  AgentLoop wraps that decomposition with an
  act/reflect cycle, and can re-invoke PlannerAgent for re-planning when
  a step fails or the reflector signals REPLAN.

Design principles:
  - Every stage (planner, executor, reflector) is injected via Protocols —
    swappable without touching this file.
  - The loop yields LoopEvent objects; callers consume them for display.
  - Simple single-turn chat NEVER passes through this loop (guarded in
    session.py and cli.py).
  - A hard max_iterations ceiling prevents runaway cycles.
  - Model selection and overrides integrate with the Phase 2 router for
    fallback candidate chains.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import aclosing
from functools import partial
from typing import Any, cast

from ..openrouter_client import OpenRouterError, RateLimitedError
from ..routing.router import Router
from ..subagents.base import SubAgentResult, SubAgentTask, SubAgentType
from ..subagents.planner import PlannerAgent
from ._invocation import (
    InvocationLifecycle,
    invocation_lifecycle_enabled,
    invocation_lifecycle_override,
)
from ._launch import LaunchScope, invocation_launch
from .attempts import AttemptLedger
from .drift_detector import DriftSeverity, PlanDriftDetector
from .events import (
    AutoHealingRollbackEvent,
    DriftDetectedEvent,
    FinishEvent,
    LoopErrorEvent,
    LoopEvent,
    PlanEvent,
    ReflectEvent,
    StepResultEvent,
    StepStartEvent,
    StrategyRecoveryEvent,
)
from .evidence import CompletionTracker, DispatchCapture, active_capture
from .outcome import close_resource_safely
from .protocols import ExecutorProtocol, PlannerProtocol, ReflectorProtocol
from .reflector import DefaultReflector, LLMReflector, ReflectDecision, ReflectOutcome
from .registry import ToolRegistry
from .rollback import AutoHealingManager

logger = logging.getLogger(__name__)


class LoopIterationLimitError(Exception):
    """Raised when the loop hits its max_iterations ceiling."""


class AgentLoop:
    """Orchestrates the Plan → Act → Reflect agentic cycle.

    Args:
        goal:           The user's multi-step goal string.
        registry:       ExecutorProtocol providing access to tools (default: ToolRegistry).
        planner:        PlannerProtocol decomposing tasks (default: PlannerAgent).
        reflector:      ReflectorProtocol evaluating outcomes (default: DefaultReflector).
        router:         Optional Phase 2 Router for model-selection overrides.
        max_iterations: Hard ceiling on plan/act/reflect cycles.
        plan_model:     Optional model ID override for the planning step.
        reflect_model:  Optional model ID override for the reflection step.
        config:         Optional resolved application configuration.
        run_id:         Optional correlation run identifier for observability.
    """

    def __init__(
        self,
        goal: str,
        registry: ExecutorProtocol | None = None,
        planner: PlannerProtocol | None = None,
        reflector: ReflectorProtocol | None = None,
        router: Router | None = None,
        max_iterations: int = 5,
        plan_model: str | None = None,
        reflect_model: str | None = None,
        config: Any | None = None,
        run_id: str | None = None,
        initial_context: str | None = None,
        max_cost_usd: float | None = None,
        drift_detector: PlanDriftDetector | None = None,
        auto_healing: AutoHealingManager | None = None,
    ) -> None:
        from ..files import expand_file_references

        try:
            self.goal = expand_file_references(goal) if "@" in goal else goal
        except Exception:  # noqa: BLE001
            self.goal = goal
        self._owns_registry = registry is None
        self.registry: ExecutorProtocol = registry if registry is not None else ToolRegistry()
        self._owned_registry: ExecutorProtocol | None = (
            self.registry if self._owns_registry else None
        )
        self._owns_planner = planner is None
        self.planner: PlannerProtocol = planner if planner is not None else PlannerAgent()
        self._owned_planner: PlannerProtocol | None = self.planner if self._owns_planner else None
        self._config = config
        self._owns_reflector = reflector is None
        self._owned_reflector: object | None = None
        if reflector is not None:
            self.reflector: ReflectorProtocol = reflector
        elif config is not None:
            client: Any | None = None
            try:
                from ..openrouter_client import OpenRouterClient

                client = OpenRouterClient(config.openrouter)
                self.reflector = LLMReflector(
                    client=client, model=reflect_model, config=config, owns_client=True
                )
            except Exception:  # noqa: BLE001
                self.reflector = DefaultReflector()
                self._owned_reflector = client if client is not None else self.reflector
            else:
                self._owned_reflector = self.reflector
        else:
            self.reflector = DefaultReflector()
            self._owned_reflector = self.reflector

        self.router = router
        self.max_iterations = max_iterations
        self.plan_model = plan_model
        self.reflect_model = reflect_model
        self.run_id: str = run_id or uuid.uuid4().hex[:8]
        self.initial_context = initial_context
        self.max_cost_usd = max_cost_usd
        self.cumulative_cost_usd: float = 0.0

        self.drift_detector = drift_detector if drift_detector is not None else PlanDriftDetector()
        self.auto_healing = auto_healing if auto_healing is not None else AutoHealingManager()
        self._recovery_guidance: str | None = None

        # If using default PlannerAgent, pass config for LLM-based planning
        if self._config is not None and isinstance(self.planner, PlannerAgent):
            self.planner._set_config(self._config)

        self._all_results: list[SubAgentResult] = []
        self._running_tasks: list[asyncio.Task[Any]] = []
        self._start_time: float | None = None
        self._active_invocation = False
        self._invocation_lifecycle: InvocationLifecycle | None = None
        self._lifecycle_enabled: bool | None = None

    def cancel(self) -> None:
        """Explicitly cancel in-flight tasks in this loop run."""
        if self._invocation_lifecycle is not None:
            self._invocation_lifecycle.cancel()
            return
        for task in list(self._running_tasks):
            if not task.done():
                task.cancel()

    async def aclose(self) -> bool:
        """Close only resources constructed and owned by this AgentLoop instance."""
        reflector_ok = True
        planner_ok = True
        registry_ok = True
        try:
            try:
                reflector = self._owned_reflector
                self._owned_reflector = None
                if reflector is not None:
                    reflector_ok = await close_resource_safely(reflector, "loop reflector", logger)
            finally:
                planner = self._owned_planner
                self._owned_planner = None
                if planner is not None:
                    planner_ok = await close_resource_safely(planner, "loop planner", logger)
        finally:
            registry = self._owned_registry
            self._owned_registry = None
            if registry is not None:
                registry_ok = await close_resource_safely(registry, "loop registry", logger)
        return reflector_ok and planner_ok and registry_ok

    async def run(self) -> AsyncGenerator[LoopEvent, None]:
        """Drive the loop and yield LoopEvent objects.

        Usage::

            async for event in loop.run():
                if isinstance(event, FinishEvent):
                    print("Done:", event.summary)
        """
        if self._active_invocation:
            yield LoopErrorEvent(
                run_id=self.run_id,
                error="Task completion is unverified: this loop already has an active invocation.",
            )
            return
        self._active_invocation = True
        try:
            lifecycle_enabled = (
                self._lifecycle_enabled
                if self._lifecycle_enabled is not None
                else invocation_lifecycle_enabled()
            )
            if lifecycle_enabled:
                self._invocation_lifecycle = InvocationLifecycle(uuid.uuid4().hex)
                if type(self.registry) is ToolRegistry:
                    manager = self.registry.context.tasks
                    factory = self.registry._factories.get("task_manager")
                    if (
                        manager is not None
                        and self.registry._builtin_factories.get("task_manager") is factory
                    ):
                        self._invocation_lifecycle.launch_scope = LaunchScope(
                            manager, self._invocation_lifecycle.owner_id
                        )
            async with aclosing(self._run_impl()) as events:
                try:
                    while True:
                        if self._invocation_lifecycle is not None:
                            self._invocation_lifecycle.check_cancelled()
                        try:
                            event = await anext(events)
                        except StopAsyncIteration:
                            break
                        if self._invocation_lifecycle is not None:
                            self._invocation_lifecycle.check_cancelled()
                        yield event
                except asyncio.CancelledError:
                    if self._invocation_lifecycle is not None:
                        self._invocation_lifecycle.cancel()
                    raise
        finally:
            try:
                if self._invocation_lifecycle is not None:
                    await self._invocation_lifecycle.close_launches()
            finally:
                self._invocation_lifecycle = None
                self._active_invocation = False

    async def _run_impl(self) -> AsyncGenerator[LoopEvent, None]:
        """Internal generator-based implementation."""
        current_plan: list[dict[str, Any]] = []
        needs_plan = True
        is_replan = False
        outcome: ReflectOutcome | None = None
        self._start_time = time.monotonic()
        attempts = AttemptLedger()
        completion = CompletionTracker()
        lifecycle = self._invocation_lifecycle
        owner_id = lifecycle.owner_id if lifecycle is not None else uuid.uuid4().hex

        try:
            for iteration in range(1, self.max_iterations + 1):
                logger.debug(
                    "AgentLoop [%s]: iteration %d / %d",
                    self.run_id,
                    iteration,
                    self.max_iterations,
                )

                # ── PLAN ────────────────────────────────────────────────
                if needs_plan:
                    try:
                        if self._invocation_lifecycle is not None:
                            current_plan = await self._invocation_lifecycle.run_stage(
                                partial(self._plan, current_plan if is_replan else None)
                            )
                        else:
                            current_plan = await self._plan(current_plan if is_replan else None)
                    except Exception as exc:  # noqa: BLE001
                        yield LoopErrorEvent(
                            iteration=iteration,
                            run_id=self.run_id,
                            error=f"Planning failed: {exc}",
                        )
                        return

                    yield PlanEvent(
                        iteration=iteration,
                        run_id=self.run_id,
                        plan=current_plan,
                        is_replan=is_replan,
                    )

                    if not current_plan:
                        yield LoopErrorEvent(
                            iteration=iteration,
                            run_id=self.run_id,
                            error="Planner returned an empty plan.",
                        )
                        return

                # ── ACT ─────────────────────────────────────────────────
                step_results: list[SubAgentResult] = []
                for step_index, step in enumerate(current_plan):
                    agent_type = step.get("agent_type", SubAgentType.CODE_ANALYZER.value)
                    payload = dict(step.get("payload", {}))

                    # Auto-healing snapshot capture before mutation
                    step_snapshot_id = ""
                    path_to_snapshot = (
                        payload.get("path") or payload.get("file") or payload.get("target")
                    )
                    if path_to_snapshot and self.auto_healing.is_enabled:
                        step_snapshot_id = self.auto_healing.take_snapshot(
                            description=f"Pre-step {step_index + 1} ({agent_type})",
                            iteration=iteration,
                            paths=[str(path_to_snapshot)],
                            metadata={"agent_type": agent_type, "payload": payload},
                        )

                    yield StepStartEvent(
                        iteration=iteration,
                        run_id=self.run_id,
                        step_index=step_index,
                        agent_type=agent_type,
                        payload=payload,
                    )

                    t0 = time.monotonic()
                    result = await self._execute_step(
                        agent_type, payload, iteration, completion, owner_id, attempts
                    )
                    if attempts.refusal is not None:
                        yield LoopErrorEvent(
                            iteration=iteration, run_id=self.run_id, error=attempts.refusal
                        )
                        return
                    step_duration = time.monotonic() - t0
                    step_results.append(result)
                    self._all_results.append(result)

                    # Record action in drift detector
                    self.drift_detector.record_action(
                        iteration=iteration,
                        step_index=step_index,
                        agent_type=agent_type,
                        payload=payload,
                        success=result.success,
                        error=result.error,
                    )

                    if not result.success:
                        self.auto_healing.record_failure(
                            result.error or "Step failed",
                            step_info={"agent_type": agent_type, "payload": payload},
                        )
                        if step_snapshot_id:
                            self.auto_healing.rollback_to_snapshot(step_snapshot_id)
                    else:
                        self.auto_healing.reset_consecutive_failures()

                    # Accumulate estimated step cost if model specified
                    model_used = payload.get("model", "")
                    if model_used:
                        from ..memory.budget import calculate_cost, estimate_tokens

                        prompt_tok = estimate_tokens(str(payload))
                        comp_tok = estimate_tokens(str(result.output or ""))
                        self.cumulative_cost_usd += calculate_cost(model_used, prompt_tok, comp_tok)

                    logger.info(
                        "AgentLoop [%s] step %d (%s) finished in %.3fs (success=%s)",
                        self.run_id,
                        step_index + 1,
                        agent_type,
                        step_duration,
                        result.success,
                    )

                    yield StepResultEvent(
                        iteration=iteration,
                        run_id=self.run_id,
                        step_index=step_index,
                        result=result,
                        duration_seconds=round(step_duration, 4),
                    )

                    # Evaluate drift and check for loops / consecutive failures
                    drift_report = self.drift_detector.evaluate_drift(current_plan=current_plan)
                    if (
                        drift_report.severity in (DriftSeverity.MODERATE, DriftSeverity.CRITICAL)
                        or drift_report.is_loop_detected
                    ):
                        yield DriftDetectedEvent(
                            iteration=iteration,
                            run_id=self.run_id,
                            drift_score=drift_report.drift_score,
                            severity=drift_report.severity.value,
                            is_loop_detected=drift_report.is_loop_detected,
                            cycle_signature=drift_report.cycle_signature,
                            reasons=drift_report.reasons,
                        )

                        if (
                            drift_report.severity == DriftSeverity.CRITICAL
                            or drift_report.is_loop_detected
                            or drift_report.consecutive_failures >= 2
                        ):
                            trigger_name = (
                                "cycle_detected"
                                if drift_report.is_loop_detected
                                else (
                                    "consecutive_errors"
                                    if drift_report.consecutive_failures >= 2
                                    else "critical_drift"
                                )
                            )
                            rollback_res = self.auto_healing.rollback_last()
                            yield AutoHealingRollbackEvent(
                                iteration=iteration,
                                run_id=self.run_id,
                                snapshot_id=rollback_res.get("snapshot_id", ""),
                                trigger=trigger_name,
                                reverted_files=rollback_res.get("reverted_files", []),
                                error=rollback_res.get("error"),
                            )

                            recovery_prompt = self.auto_healing.synthesize_recovery_prompt(
                                drift_report=drift_report,
                                goal=self.goal,
                            )
                            self._recovery_guidance = recovery_prompt
                            yield StrategyRecoveryEvent(
                                iteration=iteration,
                                run_id=self.run_id,
                                strategy_prompt=recovery_prompt,
                                alternative_actions=drift_report.reasons,
                                diagnostics=f"Score: {drift_report.drift_score}, Cycle: {drift_report.cycle_signature}",
                            )

                    if (
                        self.max_cost_usd is not None
                        and self.cumulative_cost_usd >= self.max_cost_usd
                    ):
                        yield LoopErrorEvent(
                            iteration=iteration,
                            run_id=self.run_id,
                            error=f"Budget limit of ${self.max_cost_usd:.4f} reached (total spent: ${self.cumulative_cost_usd:.4f})",
                        )
                        return

                # ── REFLECT ─────────────────────────────────────────────
                outcome = None
                if hasattr(self.reflector, "areflect"):
                    try:
                        if self._invocation_lifecycle is not None:
                            reflect_async = self.reflector.areflect

                            async def reflect_owned(
                                plan: list[dict[str, Any]] = current_plan,
                                results: list[SubAgentResult] = step_results,
                                callback: Any = reflect_async,
                                lifecycle: InvocationLifecycle = self._invocation_lifecycle,
                            ) -> ReflectOutcome | None:
                                value = callback(
                                    self.goal,
                                    plan,
                                    results,
                                )
                                if inspect.isawaitable(value):
                                    return cast(
                                        ReflectOutcome,
                                        await lifecycle.await_value(value),
                                    )
                                return value if isinstance(value, ReflectOutcome) else None

                            outcome = await self._invocation_lifecycle.run_stage(reflect_owned)
                        else:
                            res = self.reflector.areflect(self.goal, current_plan, step_results)
                            if inspect.isawaitable(res):
                                outcome = await res
                            elif isinstance(res, ReflectOutcome):
                                outcome = res
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Async reflector error, falling back to sync: %s", exc)
                        outcome = None

                if outcome is None:
                    outcome = self.reflector.reflect(self.goal, current_plan, step_results)

                if outcome.decision == ReflectDecision.FINISH:
                    completion_error = completion.error()
                    if completion_error is None and any(
                        not result.success for result in step_results
                    ):
                        completion_error = "Task completion is unverified: a step did not succeed."
                    if completion_error is not None:
                        yield ReflectEvent(
                            iteration=iteration,
                            run_id=self.run_id,
                            decision=ReflectDecision.FAIL.value,
                            reason=completion_error,
                        )
                        yield LoopErrorEvent(
                            iteration=iteration, run_id=self.run_id, error=completion_error
                        )
                        return

                yield ReflectEvent(
                    iteration=iteration,
                    run_id=self.run_id,
                    decision=outcome.decision.value,
                    reason=outcome.reason,
                )

                if outcome.decision == ReflectDecision.FINISH:
                    total_duration = (
                        time.monotonic() - self._start_time if self._start_time else 0.0
                    )
                    summary = self._build_summary(step_results)
                    output = self._extract_finish_output(step_results)
                    logger.info(
                        "AgentLoop [%s] finished in %.3fs: %s",
                        self.run_id,
                        total_duration,
                        summary,
                    )
                    yield FinishEvent(
                        iteration=iteration,
                        run_id=self.run_id,
                        summary=summary,
                        output=output,
                        duration_seconds=round(total_duration, 4),
                    )
                    return

                if outcome.decision == ReflectDecision.FAIL:
                    yield LoopErrorEvent(
                        iteration=iteration,
                        run_id=self.run_id,
                        error=f"Reflector declared failure: {outcome.reason}",
                    )
                    return

                # RETRY or REPLAN — loop again.
                if outcome.decision == ReflectDecision.REPLAN:
                    needs_plan = True
                    is_replan = True
                elif outcome.decision == ReflectDecision.RETRY:
                    needs_plan = False
                    is_replan = False

            # Exhausted max_iterations without finishing.
            last_reason = outcome.reason if outcome else "No reflection outcome"
            raise LoopIterationLimitError(
                f"AgentLoop [{self.run_id}] reached max_iterations={self.max_iterations} "
                f"without finishing. Last reflect reason: {last_reason}"
            )

        finally:
            attempts.close()
            await self._cancel_running_tasks()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _plan(self, previous_plan: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        """Invoke Planner and return the plan step list."""
        available_tools: list[str] = []
        if hasattr(self.registry, "registered_types"):
            res = self.registry.registered_types()
            if isinstance(res, list):
                available_tools = [str(x) for x in res]
        elif hasattr(self.registry, "list_tools"):
            res = self.registry.list_tools()
            if isinstance(res, list):
                available_tools = [str(x) for x in res]
        if not available_tools:
            available_tools = [t.value for t in SubAgentType]

        payload: dict[str, Any] = {
            "query": self.goal,
            "available_agents": available_tools,
        }

        if self.plan_model:
            payload["model"] = self.plan_model
        elif self.router is not None:
            decision = self.router.decide("reasoning") or self.router.decide("chat")
            if decision is not None:
                payload["model"] = decision.primary
                payload["models"] = decision.models

        context_parts: list[str] = []
        if self.initial_context:
            context_parts.append(self.initial_context)

        if previous_plan or self._all_results:
            # Provide rich execution feedback so the planner knows exactly what succeeded/failed
            feedback_lines = [
                f"Previous execution attempt had {len(previous_plan or [])} planned step(s) and {len(self._all_results)} executed step(s).",
                "Execution History & Outcomes:",
            ]
            for idx, res in enumerate(self._all_results, 1):
                agent_name = (
                    res.agent_type.value
                    if hasattr(res.agent_type, "value")
                    else str(res.agent_type)
                )
                status = "SUCCESS" if res.success else "FAILED"
                detail = ""
                if res.output and isinstance(res.output, dict):
                    if res.output.get("stdout"):
                        detail = f"stdout: {str(res.output['stdout'])[:300]}"
                    elif res.output.get("analysis"):
                        detail = f"analysis: {str(res.output['analysis'])[:300]}"
                    elif res.output.get("findings"):
                        detail = f"findings: {str(res.output['findings'])[:300]}"
                    elif "items" in res.output:
                        detail = f"found {len(res.output['items'])} items"
                    elif res.output.get("content"):
                        detail = f"content ({len(str(res.output['content']))} chars)"
                if res.error:
                    detail = f"error: {res.error}"
                feedback_lines.append(f"  Step {idx} [{agent_name}] ({status}): {detail}")

            feedback_lines.append(
                "Please formulate a revised plan that builds on successful results and fixes the underlying root cause of any failures."
            )
            context_parts.append("\n".join(feedback_lines))

        if self._recovery_guidance:
            context_parts.append(self._recovery_guidance)
            self._recovery_guidance = None

        if context_parts:
            payload["context"] = "\n\n".join(context_parts)

        task = SubAgentTask(
            agent_type=SubAgentType.PLANNER,
            payload=payload,
        )
        planned = self.planner.run(task)
        if self._invocation_lifecycle is not None:
            result = await self._invocation_lifecycle.await_value(planned)
        else:
            result = await planned
        if not result.success:
            raise RuntimeError(result.error or "Planner returned failure with no error message.")
        output: dict[str, Any] = result.output or {}
        plan: list[dict[str, Any]] = output.get("plan", [])
        return plan

    async def _execute_step(
        self,
        agent_type: str,
        payload: dict[str, Any],
        iteration: int,
        completion: CompletionTracker,
        owner_id: str,
        attempts: AttemptLedger,
    ) -> SubAgentResult:
        """Execute a single step via the Executor registry.

        Passes routing fallback decision if payload does not have an explicit model.
        Handles OpenRouterError or task exceptions cleanly.
        """
        if "model" not in payload and self.router is not None:
            decision = self.router.decide("code") or self.router.decide("chat")
            if decision is not None:
                payload["model"] = decision.primary
                payload["models"] = decision.models

        try:

            async def dispatch() -> SubAgentResult:
                from ..contracts import ToolSpec
                from ..runtime import active_run_id
                from .attempts import active_attempts
                from .registry import ToolRegistry

                attempt_token = active_attempts.set(attempts)
                capture = DispatchCapture(owner_id)
                capture_token = active_capture.set(capture)
                owner_token = active_run_id.set(owner_id)
                try:
                    try:
                        if not (
                            isinstance(self.registry, ToolRegistry)
                            and getattr(type(self.registry), "execute", None)
                            is ToolRegistry.execute
                        ):
                            from ..tools_schema import TOOL_DEFINITIONS

                            observations: Any = getattr(
                                self.registry, "observation_tools", frozenset()
                            )
                            observation = (
                                type(observations) is frozenset and agent_type in observations
                            )
                            attempts.admit(
                                ToolSpec(
                                    agent_type,
                                    "",
                                    {},
                                    builtin=agent_type in TOOL_DEFINITIONS,
                                    effect="observation" if observation else "unknown",
                                ),
                                payload,
                                injected=True,
                                trusted_builtin=False,
                            )
                        scope = (
                            self._invocation_lifecycle.launch_scope
                            if self._invocation_lifecycle
                            else None
                        )
                        launch_token = invocation_launch.set(scope)
                        lifecycle_token = invocation_lifecycle_override.set(
                            self._invocation_lifecycle is not None
                        )
                        try:
                            result = await self.registry.execute(agent_type, payload)
                        finally:
                            invocation_lifecycle_override.reset(lifecycle_token)
                            invocation_launch.reset(launch_token)
                    except Exception:
                        failed = SubAgentResult(
                            "loop-error", self._safe_subagent_type(agent_type), False
                        )
                        completion.observe(agent_type, payload, failed, capture)
                        raise
                    completion.observe(agent_type, payload, result, capture)
                    return result
                finally:
                    active_attempts.reset(attempt_token)
                    active_run_id.reset(owner_token)
                    active_capture.reset(capture_token)

            if self._invocation_lifecycle is not None:
                self._invocation_lifecycle.check_cancelled()
            coro = dispatch()
            task: asyncio.Task[SubAgentResult] = asyncio.ensure_future(coro)
            lifecycle = self._invocation_lifecycle
            if lifecycle is not None:
                lifecycle.register(task)
            else:
                self._running_tasks.append(task)
            consumer = asyncio.current_task()
            before = consumer.cancelling() if consumer is not None else 0
            try:
                try:
                    result = await task
                except Exception:
                    if lifecycle is not None:
                        lifecycle.check_completion(before)
                    raise
                if lifecycle is not None:
                    lifecycle.check_completion(before)
            finally:
                if lifecycle is not None:
                    lifecycle.unregister(task)
                elif task in self._running_tasks:
                    self._running_tasks.remove(task)
            return result
        except (OpenRouterError, RateLimitedError) as exc:
            logger.warning(
                "AgentLoop iteration %d: OpenRouter error on step '%s': %s",
                iteration,
                agent_type,
                exc,
            )
            return SubAgentResult(
                task_id="loop-error",
                agent_type=self._safe_subagent_type(agent_type),
                success=False,
                error=f"Model error: {exc}",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return SubAgentResult(
                task_id="loop-error",
                agent_type=self._safe_subagent_type(agent_type),
                success=False,
                error=str(exc),
            )

    async def _cancel_running_tasks(self) -> None:
        """Cancel any in-flight asyncio tasks on loop exit."""
        if self._invocation_lifecycle is not None:
            await self._invocation_lifecycle.drain()
            return
        for task in list(self._running_tasks):
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass  # Expected — task was successfully cancelled.
                except BaseException:  # noqa: BLE001
                    logger.debug("Unexpected error cancelling loop task")
        self._running_tasks.clear()

    @staticmethod
    def _safe_subagent_type(agent_type: str) -> SubAgentType:
        try:
            return SubAgentType(agent_type)
        except ValueError:
            return SubAgentType.CODE_ANALYZER

    @staticmethod
    def _build_summary(results: list[SubAgentResult]) -> str:
        successes = sum(1 for r in results if r.success)
        return f"{successes}/{len(results)} step(s) completed successfully."

    @staticmethod
    def _extract_finish_output(results: list[SubAgentResult]) -> str | None:
        """Extract user-facing output from the completed steps."""
        extracted: list[str] = []
        for r in results:
            if not r.success or r.output is None:
                continue
            if isinstance(r.output, str) and r.output.strip():
                extracted.append(r.output.strip())
            elif isinstance(r.output, dict):
                # Check for stdout (shell_execution)
                if (
                    "stdout" in r.output
                    and isinstance(r.output["stdout"], str)
                    and r.output["stdout"].strip()
                ):
                    extracted.append(r.output["stdout"].strip())
                    continue
                # Check for items list (file_ops list / workspace)
                if "items" in r.output and isinstance(r.output["items"], list):
                    items_str = "\n".join(
                        f"- {it.get('name', str(it))}" if isinstance(it, dict) else f"- {it}"
                        for it in r.output["items"]
                    )
                    path_header = (
                        f"Directory contents of {r.output.get('path', '.')}:\n"
                        if r.output.get("path")
                        else ""
                    )
                    extracted.append(f"{path_header}{items_str}".strip())
                    continue
                # Check for directory tree list (workspace list_tree)
                if "tree" in r.output and isinstance(r.output["tree"], list):
                    extracted.append("\n".join(str(line) for line in r.output["tree"]))
                    continue
                # Check for search matches (workspace search_files / search_code)
                if "matches" in r.output and isinstance(r.output["matches"], list):
                    matches_lines = [
                        f"- {it.get('file', '')}:{it.get('line', '')} {it.get('content', '')}".strip()
                        if isinstance(it, dict)
                        else f"- {it}"
                        for it in r.output["matches"]
                    ]
                    query_hdr = (
                        f"Matches for '{r.output.get('query') or r.output.get('pattern', '')}':\n"
                        if (r.output.get("query") or r.output.get("pattern"))
                        else ""
                    )
                    extracted.append(f"{query_hdr}" + "\n".join(matches_lines))
                    continue
                # Check for search results (web_search)
                if "results" in r.output and isinstance(r.output["results"], list):
                    res_lines = [
                        f"- [{it.get('title', '')}]({it.get('url', '')}): {it.get('snippet', '')}".strip()
                        if isinstance(it, dict)
                        else f"- {it}"
                        for it in r.output["results"]
                    ]
                    extracted.append("\n".join(res_lines))
                    continue
                # Check for code diffs
                if (
                    "diff" in r.output
                    and isinstance(r.output["diff"], str)
                    and r.output["diff"].strip()
                ):
                    extracted.append(r.output["diff"].strip())
                    continue
                # Common sub-agent output fields (prioritize substantive findings before generic status summary)
                for key in (
                    "analysis",
                    "findings",
                    "content",
                    "result",
                    "output",
                    "summary",
                    "message",
                ):
                    val = r.output.get(key)
                    if isinstance(val, str) and val.strip():
                        extracted.append(val.strip())
                        break
        return "\n\n".join(extracted) if extracted else None


# ------------------------------------------------------------------
# Task-intent heuristic (used by AgentSession / cli.py)
# ------------------------------------------------------------------

_AGENTIC_KEYWORDS: tuple[str, ...] = (
    "and then",
    "after that",
    "next,",
    "first,",
    "second,",
    "finally,",
    "run and",
    "analyze and",
    "analyze it",
    "analyze the",
    "list and",
    "write and",
    "create and then",
    "also read",
    "also check",
    "also list",
    "also run",
    "execute the",
    "execute command",
    "do the following",
    "read and",
    "read then",
    "and analyze",
    "then analyze",
)

_ACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Directory & Workspace inspection & navigation
    re.compile(
        r"\b(print|show|get|what\s+is|display)\b.*\b(current\s+directory|working\s+directory|pwd|cwd|folder)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(list|show|what\s+of|print)\b.*\b(contents?|files?|directories|folders?|dir|ls)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(cd|change\s+directory|navigate\s+to|switch\s+directory|go\s+to\s+folder|go\s+to\s+directory)\b(\s+.*)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(cd|pwd|cwd|ls|dir|whoami|echo|which|where|cat|type|head|tail|git|python|pytest|node|npm|cargo|find|grep)(\s+.*)?$",
        re.IGNORECASE,
    ),
    # File operations
    re.compile(
        r"\b(read|open|inspect|check|view|cat|examine)\b.*\b(file|code|script|module|\.[a-z0-9]+)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(create|write|edit|modify|delete|remove|patch)\b.*\b(file|directory|folder|script|\.[a-z0-9]+)\b",
        re.IGNORECASE,
    ),
    # Shell execution & testing
    re.compile(
        r"\b(run|execute)\b.*\b(test|tests|pytest|command|script|suite|bench|build|lint|typecheck|mypy|ruff)\b",
        re.IGNORECASE,
    ),
    # Git & code search
    re.compile(
        r"\b(git\s+(status|diff|log|branch|commit|checkout|add|show|pull|push)|grep|search\s+code|find\s+symbol)\b",
        re.IGNORECASE,
    ),
)


def is_agentic_task(text: str) -> bool:
    """Return True if *text* represents an action, tool execution, or multi-step task."""
    lower = text.lower().strip()
    return (
        any(kw in lower for kw in _AGENTIC_KEYWORDS)
        or any(bool(pat.search(lower)) for pat in _ACTION_PATTERNS)
        or bool(re.search(r"\bstep\s*\d+\b", lower))
        or bool(re.search(r"\b1[.)]\s+.*?\b2[.)]\s+", lower, re.DOTALL))
        or bool(re.search(r"\bfirst\b.*?\bthen\b", lower, re.DOTALL))
    )


__all__ = ["AgentLoop", "LoopIterationLimitError", "is_agentic_task"]
