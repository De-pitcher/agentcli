# Cancellation safety and resource ownership

Each `AgentLoop.run()` invocation tracks in-flight stage tasks and admitted `LaunchScope` background-process launches started during that invocation. Explicit or task cancellation (including invocation-level timeouts that raise `asyncio.CancelledError`) triggers `InvocationLifecycle` cancellation and bounded `LaunchScope` teardown before control returns. Tool-level timeouts settle that tool's admitted launches via `ToolRegistry.execute()`. By contrast, invocation exceptions drain in-flight stage tasks and ordinary non-cancelled early stream breaks (for example, breaking out of `async for event in loop.run()`) close the event generator without cancelling `InvocationLifecycle`, leaving background processes admitted on a borrowed `ToolRegistry` alive until their owner or registry is torn down.

## Invocation-scoped cancellation

- `InvocationLifecycle` tracks in-flight stage tasks and admitted `LaunchScope` records per invocation. Cancelling an invocation cancels in-flight tasks, closes launch admission, terminates owned subprocess trees within a bounded settlement deadline, and propagates `asyncio.CancelledError` after bounded cleanup completes.
- `AgentSession.run_loop()` registers each active loop under a per-invocation token bound to `asyncio.current_task()`, removing only its own token on exit. Overlapping invocations on the same session cannot overwrite or clear each other's cancellation handles.
- `TUIApplication` resolves Ctrl+C against the loop bound to its own `_current_task` (or an explicit `self._active_loop`), avoiding cross-cancellation of unrelated overlapping loops.

## Bounded process finalization and watcher worktree safety

- Process termination in `TaskManager` enforces a bounded aggregate settlement deadline (`10s` default) across owned records and handles natural-exit races without leaving unawaited tasks or unhandled tracebacks. If a subprocess or tree does not settle within that deadline, bounded teardown may return while `TaskManager` retains asynchronous `late_cleanup` tracking (`TaskManager.has_pending_cleanup()`).
- `ContinuousTDDRunner.attempt_repair()` binds its repair `ToolRegistry` to a worktree-rooted `RunContext` and tears down the repair loop, registry, and context before running verification tests or applying patches. If teardown fails or `TaskManager.has_pending_cleanup()` reports pending cleanup, verification and patch application are skipped and the temporary worktree is retained with a sanitized warning rather than removed.

## Exact-reference ownership and sanitized diagnostics

- Resources follow exact-reference ownership: components record the exact instances they constructed (`_owned_context`, `_owned_registry`, `_owned_planner`, `_owned_reflector`, `_owned_client`) and clear each reference before closing it, making `aclose()` idempotent. Caller-injected, borrowed, or post-construction swapped attributes are never closed by `AgentLoop.aclose()`, `ToolRegistry.aclose()`, or `LLMReflector.aclose()`.
- `AgentSession.aclose()` isolates all four teardown steps (`client.aclose()`, `mcp_manager.aclose()`, `task_manager.cleanup_all()`, and `close()`), attempting every step even if an earlier step raises and re-raising the highest-priority failure (`KeyboardInterrupt`/`CancelledError`/`SystemExit` over ordinary `Exception`; first failure wins within each tier).
- `close_resource_safely()` guards `await aclose()` in `finally` blocks across `AgentSession.run_loop()`, `cli.run_goal()`, `cli.run_mesh()`, `AgentLoop.aclose()`, `BenchmarkRunner._drive_agent_in_workspace()`, `ContinuousTDDRunner.attempt_repair()`, and `run_tui()`. Cleanup `Exception`s never mask an active return value, `ExitCode`, exception, `KeyboardInterrupt`, or `asyncio.CancelledError`; `close_resource_safely()` returns a boolean status and logs only the resource label and exception type name (never exception messages or tracebacks). Nested `try/finally` blocks ensure remaining resources still close if an earlier cleanup is cancelled.

## Instant rollback flag

Invocation-scoped lifecycle ownership, bounded process finalization, invocation-level `aclose()` teardown, and TUI active-loop cancellation are enabled by default. Set `AGENTCLI_INVOCATION_LIFECYCLE=0` in the environment to revert to legacy pre-Phase-3D invocation behavior without code changes. Each entry point samples `AGENTCLI_INVOCATION_LIFECYCLE` once per invocation and binds that decision to the invocation's `AgentLoop` so mid-run environment flips do not split an active run's start, Ctrl+C, and teardown semantics. Note that `run_tui` (and `run_chat`'s main loop) always close their owned `AgentSession` on exit regardless of this flag.
