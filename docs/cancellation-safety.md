# Cancellation safety and resource ownership

Each `AgentLoop.run()` invocation owns the background tasks, tool executions, and process launches started during that invocation. When an invocation is cancelled, times out, fails, or closes its event stream early, its owned tasks and subprocess trees are terminated within a bounded settlement deadline before control returns.

## Invocation-scoped cancellation

- `InvocationLifecycle` tracks in-flight stage tasks and admitted `LaunchScope` records per invocation. Cancelling an invocation cancels in-flight tasks, closes launch admission, terminates owned subprocess trees, and propagates `asyncio.CancelledError` after bounded cleanup completes.
- `AgentSession.run_loop()` registers each active loop under a per-invocation token bound to `asyncio.current_task()`, removing only its own token on exit. Overlapping invocations on the same session cannot overwrite or clear each other's cancellation handles.
- `TUIApplication` resolves Ctrl+C against the loop bound to its own `_current_task` (or an explicit `self._active_loop`), avoiding cross-cancellation of unrelated overlapping loops.

## Resource ownership and safe disposal

- Resources follow strict matched ownership: a component closes only resources it created (`_owns_context`, `_owns_registry`, `_owns_planner`, `_owns_reflector`, `_owns_client`). Caller-injected or borrowed `RunContext`, `ToolRegistry`, `OpenRouterClient`, planner, or reflector instances are never closed by `AgentLoop.aclose()` or consumer teardown.
- `close_resource_safely()` guards `await aclose()` in `finally` blocks across `AgentSession.run_loop()`, `cli.run_goal()`, `cli.run_mesh()`, `AgentLoop.aclose()`, `BenchmarkRunner._drive_agent_in_workspace()`, and `ContinuousTDDRunner.attempt_repair()`. Cleanup `Exception`s are logged and never mask an active return value, `ExitCode`, exception, `KeyboardInterrupt`, or `asyncio.CancelledError`. Nested `try/finally` blocks ensure remaining resources still close if an earlier cleanup is cancelled.
- Process termination in `TaskManager` enforces a bounded aggregate deadline across owned records and handles natural-exit races without leaving unawaited tasks or orphan processes.

## Instant rollback flag

Invocation-scoped lifecycle ownership, bounded process finalization, consumer `aclose()` teardown, and TUI loop cancellation are enabled by default. Set `AGENTCLI_INVOCATION_LIFECYCLE=0` in the environment to revert immediately to legacy pre-Phase-3D behavior across all consumers without code changes.
