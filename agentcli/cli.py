"""agentcli command-line entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .agent._invocation import invocation_lifecycle_enabled
from .agent.events import (
    FinishEvent,
    LoopErrorEvent,
    PlanEvent,
    ReflectEvent,
    StepResultEvent,
    StepStartEvent,
)
from .agent.loop import LoopIterationLimitError
from .agent.outcome import UNVERIFIED_COMPLETION, close_resource_safely, closing_loop_stream
from .config import Config, ConfigError, init_config, load_config
from .exit_codes import ExitCode
from .files import FileReadError, expand_file_references, load_agents_md
from .memory.budget import estimate_tokens
from .openrouter_client import (
    ChatMessage,
    OpenRouterError,
    RateLimitedError,
)
from .routing.classifier import classify
from .routing.router import NoAvailableModelError, Router
from .session import AgentSession
from .ui.prompt import InteractivePrompt, resolve_slash_command
from .ui.render import ConsoleRenderer
from .ui.theme import draw_box
from .unicode import safe_print

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    common_parser = argparse.ArgumentParser(add_help=False)
    common_parser.add_argument(
        "--verbose", action="store_true", help="Enable verbose (DEBUG) logging"
    )
    common_parser.add_argument(
        "--plain",
        action="store_true",
        help="Disable rich formatting and interactive prompts",
    )
    common_parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color output",
    )
    common_parser.add_argument(
        "--preset",
        choices=["coding", "chat", "minimal"],
        help="Apply a workflow preset (e.g. coding, chat, minimal)",
    )
    common_parser.add_argument(
        "--plugin",
        action="append",
        default=[],
        help="Load a custom tool plugin Python file (repeatable)",
    )

    sub_common_parser = argparse.ArgumentParser(add_help=False)
    sub_common_parser.add_argument(
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable verbose (DEBUG) logging",
    )
    sub_common_parser.add_argument(
        "--plain",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable rich formatting and interactive prompts",
    )
    sub_common_parser.add_argument(
        "--no-color",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable ANSI color output",
    )
    sub_common_parser.add_argument(
        "--preset",
        choices=["coding", "chat", "minimal"],
        default=argparse.SUPPRESS,
        help="Apply a workflow preset (e.g. coding, chat, minimal)",
    )
    sub_common_parser.add_argument(
        "--plugin",
        action="append",
        default=argparse.SUPPRESS,
        help="Load a custom tool plugin Python file (repeatable)",
    )

    parser = argparse.ArgumentParser(
        prog="agentcli",
        description="Budget-conscious, model-agnostic AI agent CLI (OpenRouter-backed).",
        parents=[common_parser],
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    chat_p = sub.add_parser(
        "chat", help="Start an interactive chat session", parents=[sub_common_parser]
    )
    chat_p.add_argument("--model", help="Force a specific model, bypassing automatic routing")
    chat_p.add_argument(
        "--file",
        action="append",
        default=[],
        help="Include a file's contents as context (repeatable)",
    )
    chat_p.add_argument(
        "--no-agents-md",
        action="store_true",
        help="Disable automatic loading of project AGENTS.md instructions",
    )
    chat_p.add_argument(
        "--show-model",
        action="store_true",
        help="Print the model that actually served each reply",
    )
    chat_p.add_argument(
        "--resume",
        metavar="SESSION_ID",
        help="Resume a prior conversation session by its ID",
    )
    chat_p.add_argument(
        "--allow-write",
        action="store_true",
        help="Permit mutating file operations (write, create, delete, mkdir)",
    )
    chat_p.add_argument(
        "--budget",
        choices=["low", "medium", "high"],
        default=None,
        help="Budget tier for model selection (low=free/fast, medium=balanced, high=frontier)",
    )
    chat_p.add_argument(
        "--max-cost",
        type=float,
        default=None,
        help="Maximum cumulative session cost budget in USD",
    )

    run_p = sub.add_parser(
        "run", help="Autonomously execute a multi-turn goal", parents=[sub_common_parser]
    )
    run_p.add_argument("goal", help="The goal or task description to accomplish")
    run_p.add_argument("--model", help="Force a specific model, bypassing automatic routing")
    run_p.add_argument(
        "--file",
        action="append",
        default=[],
        help="Include a file's contents as context (repeatable)",
    )
    run_p.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Maximum agent loop iterations (default: 5 or config)",
    )
    run_p.add_argument(
        "--no-agents-md",
        action="store_true",
        help="Disable automatic loading of project AGENTS.md instructions",
    )
    run_p.add_argument(
        "--allow-write",
        action="store_true",
        help="Permit mutating file operations (write, create, delete, mkdir)",
    )
    run_p.add_argument(
        "--budget",
        choices=["low", "medium", "high"],
        default=None,
        help="Budget tier for model selection (low=free/fast, medium=balanced, high=frontier)",
    )
    run_p.add_argument(
        "--max-cost",
        type=float,
        default=None,
        help="Maximum cumulative execution cost budget in USD",
    )

    tui_p = sub.add_parser(
        "tui",
        help="Launch full-screen interactive multi-pane TUI dashboard",
        parents=[sub_common_parser],
    )
    tui_p.add_argument("--model", help="Force a specific model, bypassing automatic routing")
    tui_p.add_argument(
        "--file",
        action="append",
        default=[],
        help="Include a file's contents as context (repeatable)",
    )
    tui_p.add_argument(
        "--allow-write",
        action="store_true",
        help="Permit mutating file operations (write, create, delete, mkdir)",
    )
    tui_p.add_argument(
        "--budget",
        choices=["low", "medium", "high"],
        default=None,
        help="Budget tier for model selection (low=free/fast, medium=balanced, high=frontier)",
    )
    tui_p.add_argument(
        "--resume",
        help="Resume a saved conversation session by ID in full-screen TUI mode",
    )
    tui_p.add_argument(
        "--max-cost",
        type=float,
        default=None,
        help="Maximum cumulative session cost budget in USD",
    )

    watch_p = sub.add_parser(
        "watch",
        help="Run autonomous project watcher and continuous TDD repair daemon",
        parents=[sub_common_parser],
    )
    watch_p.add_argument(
        "--test-cmd",
        default=None,
        help="Test command to execute on change (default: 'python -m pytest')",
    )
    watch_p.add_argument(
        "--debounce",
        type=float,
        default=None,
        help="Debounce interval in seconds to coalesce rapid file saves (default: 1.5)",
    )
    watch_p.add_argument(
        "--cooldown",
        type=float,
        default=None,
        help="Thermal and rate-limit cooldown period in seconds between runs (default: 5.0)",
    )
    watch_p.add_argument(
        "--auto-apply",
        action="store_true",
        help="Automatically apply verified repair patches to working tree",
    )
    watch_p.add_argument(
        "--max-cost",
        type=float,
        default=None,
        help="Maximum cumulative session cost budget in USD",
    )
    watch_p.add_argument(
        "--budget",
        choices=["low", "medium", "high"],
        default=None,
        help="Budget tier for model selection during repair (low=free/fast, medium=balanced, high=frontier)",
    )
    watch_p.add_argument(
        "--model",
        help="Force a specific model for repair, bypassing automatic routing",
    )
    watch_p.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Maximum repair agent loop iterations (default: 5)",
    )
    watch_p.add_argument(
        "--paths",
        action="append",
        default=None,
        help="Directories or files to watch (repeatable, default: current directory)",
    )
    watch_p.add_argument(
        "--no-initial",
        action="store_true",
        help="Skip initial test execution on startup",
    )

    search_p = sub.add_parser(
        "search",
        help="Perform semantic vector code search across the workspace (Phase 24)",
        parents=[sub_common_parser],
    )
    search_p.add_argument("query", help="Natural language query or symbol description")
    search_p.add_argument(
        "--top-k",
        type=int,
        default=None,
        help="Maximum number of search results to return",
    )
    search_p.add_argument(
        "--threshold",
        type=float,
        default=None,
        help="Minimum cosine similarity threshold (0.0 to 1.0)",
    )
    search_p.add_argument(
        "--filter",
        default=None,
        help="Filter search results by file path or extension (e.g. .py, src/)",
    )
    search_p.add_argument(
        "--index",
        action="store_true",
        help="Force re-indexing of workspace code chunks before searching",
    )

    mesh_p = sub.add_parser(
        "mesh",
        help="Manage and orchestrate monorepo mesh and multi-repository workspaces (Phase 25)",
        parents=[sub_common_parser],
    )
    mesh_sub = mesh_p.add_subparsers(dest="mesh_command", required=True)

    mesh_sub.add_parser(
        "list",
        help="List all discovered and configured workspace roots in the mesh",
        parents=[sub_common_parser],
    )

    mesh_sub.add_parser(
        "graph",
        help="Display dependency DAG and topological build order for monorepo workspaces",
        parents=[sub_common_parser],
    )

    mesh_search_p = mesh_sub.add_parser(
        "search",
        help="Perform cross-repository semantic vector search across the mesh",
        parents=[sub_common_parser],
    )
    mesh_search_p.add_argument("query", help="Natural language query or symbol description")
    mesh_search_p.add_argument(
        "--repo", default=None, help="Scope search to a specific repository/workspace name"
    )
    mesh_search_p.add_argument(
        "--top-k", type=int, default=None, help="Maximum number of search results to return"
    )
    mesh_search_p.add_argument(
        "--threshold",
        type=float,
        default=None,
        help="Minimum cosine similarity threshold (0.0 to 1.0)",
    )
    mesh_search_p.add_argument(
        "--index", action="store_true", help="Force re-indexing across all workspace roots"
    )

    mesh_run_p = mesh_sub.add_parser(
        "run",
        help="Execute an autonomous goal task across workspaces in topological dependency order",
        parents=[sub_common_parser],
    )
    mesh_run_p.add_argument("task", help="Goal or task description to execute across projects")
    mesh_run_p.add_argument(
        "--repos", default=None, help="Comma-separated subset of workspace names to target"
    )

    bench_p = sub.add_parser(
        "bench",
        help="Run automated developer benchmark suites and evaluate agent efficacy (Phase 26)",
        parents=[sub_common_parser],
    )
    bench_sub = bench_p.add_subparsers(dest="bench_command", required=True)

    bench_list_p = bench_sub.add_parser(
        "list",
        help="List available benchmark suites and tasks",
        parents=[sub_common_parser],
    )
    bench_list_p.add_argument("--suite", default=None, help="Filter tasks by suite name")
    bench_list_p.add_argument("--category", default=None, help="Filter tasks by category")
    bench_list_p.add_argument("--tag", default=None, help="Filter tasks by tag")

    bench_run_p = bench_sub.add_parser(
        "run",
        help="Execute benchmark tasks in isolated sandboxes and generate scorecard",
        parents=[sub_common_parser],
    )
    bench_run_p.add_argument("--suite", default="core", help="Suite name to run (default: core)")
    bench_run_p.add_argument("--task", default=None, help="Specific task ID to run")
    bench_run_p.add_argument("--category", default=None, help="Filter tasks by category")
    bench_run_p.add_argument("--tag", default=None, help="Filter tasks by tag")
    bench_run_p.add_argument("--model", default=None, help="Model override for benchmark execution")
    bench_run_p.add_argument("--output", default=None, help="Output file path for generated report")
    bench_run_p.add_argument(
        "--format", choices=["table", "markdown", "json"], default="table", help="Output format"
    )
    bench_run_p.add_argument(
        "--file", default=None, help="Custom JSON file containing benchmark tasks"
    )

    arena_p = sub.add_parser(
        "arena",
        help="Run multi-model comparative arena benchmarks and generate leaderboards (Phase 26)",
        parents=[sub_common_parser],
    )
    arena_sub = arena_p.add_subparsers(dest="arena_command", required=True)

    arena_compare_p = arena_sub.add_parser(
        "compare",
        help="Run head-to-head comparison across multiple models",
        parents=[sub_common_parser],
    )
    arena_compare_p.add_argument(
        "--models", required=True, help="Comma-separated list of models to evaluate"
    )
    arena_compare_p.add_argument(
        "--suite", default="core", help="Benchmark suite to run (default: core)"
    )
    arena_compare_p.add_argument(
        "--output", default=None, help="Output file path for generated leaderboard"
    )
    arena_compare_p.add_argument(
        "--format", choices=["markdown", "table", "json"], default="markdown", help="Output format"
    )
    arena_compare_p.add_argument(
        "--file", default=None, help="Custom JSON file containing benchmark tasks"
    )

    mcp_p = sub.add_parser(
        "mcp",
        help="Run agentcli as a Model Context Protocol (MCP) stdio JSON-RPC server",
        parents=[sub_common_parser],
    )
    mcp_p.add_argument(
        "--allow-write",
        action="store_true",
        help="Permit mutating file operations (write, create, delete, mkdir)",
    )
    mcp_p.add_argument(
        "--allow-execution",
        action="store_true",
        help="Permit arbitrary command execution via shell_execution tool",
    )

    sessions_p = sub.add_parser(
        "sessions", help="Manage persisted conversation sessions", parents=[sub_common_parser]
    )
    sessions_sub = sessions_p.add_subparsers(dest="sessions_command", required=True)

    list_p = sessions_sub.add_parser(
        "list", help="List recent conversation sessions", parents=[sub_common_parser]
    )
    list_p.add_argument(
        "--limit", type=int, default=20, help="Maximum sessions to list (default: 20)"
    )

    show_p = sessions_sub.add_parser(
        "show", help="Show message history for a session", parents=[sub_common_parser]
    )
    show_p.add_argument("session_id", help="Session ID to inspect")

    clear_p = sessions_sub.add_parser(
        "clear", help="Clear all stored conversation sessions", parents=[sub_common_parser]
    )
    clear_p.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")

    config_p = sub.add_parser(
        "config", help="Manage agentcli configuration", parents=[sub_common_parser]
    )
    config_sub = config_p.add_subparsers(dest="config_command", required=True)
    init_p = config_sub.add_parser(
        "init", help="Write a default config file", parents=[sub_common_parser]
    )
    init_p.add_argument(
        "--local",
        action="store_true",
        help="Write config to agentcli.toml in the current working directory",
    )
    config_sub.add_parser(
        "show", help="Print the resolved configuration", parents=[sub_common_parser]
    )

    return parser


async def run_chat(args: argparse.Namespace, config: Config) -> int:
    if getattr(args, "budget", None):
        config.routing.budget_tier = args.budget
    if getattr(args, "max_cost", None) is not None:
        config.routing.max_cost_usd = args.max_cost

    forced_model = args.model
    show_model = getattr(args, "show_model", False) or getattr(args, "verbose", False)
    verbose = getattr(args, "verbose", False)

    if not config.routing.enabled and not forced_model:
        forced_model = config.openrouter.default_model

    history: list[ChatMessage] = []

    if args.file:
        try:
            preloaded = expand_file_references(" ".join(f"@{f}" for f in args.file))
        except FileReadError as exc:
            logger.error("%s", exc)
            return ExitCode.CONFIG_ERROR
        history.append(
            ChatMessage(
                role="system",
                content=f"The user has shared the following file(s) for context:\n\n{preloaded}",
            )
        )
        print(f"Loaded {len(args.file)} file(s) into context.")

    resume_id = getattr(args, "resume", None)

    try:
        session = AgentSession(
            config,
            forced_model=forced_model,
            initial_history=history if not resume_id else None,
            session_id=resume_id,
        )
    except OpenRouterError as exc:
        logger.error("%s", exc)
        return ExitCode.CONFIG_ERROR

    if resume_id:
        if session.is_resumed:
            print(f"Resumed session: {session.session_id} ({len(session.history)} messages loaded)")
        else:
            print(f"No session found with ID '{resume_id}'. Starting a new session instead.")

    plain = getattr(args, "plain", False)
    no_color = getattr(args, "no_color", False)
    renderer = ConsoleRenderer(plain=plain, no_color=no_color)
    interactive_prompt = InteractivePrompt(plain=plain)

    await session.initialize_mcp()

    ws_summary = await session.auto_ground_workspace()
    if ws_summary and (verbose or show_model):
        safe_print(f"[workspace] {ws_summary}")

    active_model_str = (
        "auto (task-routed)"
        if session.router is not None
        else (forced_model or config.openrouter.default_model or "auto")
    )
    budget_tier_str = getattr(config.routing, "budget_tier", "medium")
    preset_str = getattr(config.app, "preset", "coding") or "coding"
    cwd_name = Path.cwd().name

    if renderer.is_rich_enabled:
        banner_content = (
            f"Version: v{__version__} | Model: {active_model_str} | Budget: {budget_tier_str}\n"
            f"Workspace: {cwd_name} | Preset: {preset_str}\n"
            f"Type your prompt, @file references, or /help (Ctrl+C to quit)"
        )
        safe_print(draw_box(title="agentcli chat", content=banner_content, width=72, rounded=True))
    else:
        if session.router is not None:
            print("agentcli -- model: auto (task-based routing)  (Ctrl+C or /exit to quit)")
        else:
            print(f"agentcli -- model: {active_model_str}  (Ctrl+C or /exit to quit)")

    # Display loaded messages if resuming an existing session
    if session.is_resumed and session.history:
        history_msgs = [m for m in session.history if m.role in ("user", "assistant")]
        if history_msgs:
            if renderer.is_rich_enabled:
                renderer.console.print(
                    f"\n[dim]─── Restored {len(history_msgs)} conversation message(s) ───[/dim]"
                )
            else:
                print(f"\n--- Restored {len(history_msgs)} conversation message(s) ---")
            for msg in history_msgs:
                if msg.role == "user":
                    if renderer.is_rich_enabled:
                        renderer.console.print(
                            f"\n[bold blue]you[/bold blue] [bold cyan]❯[/bold cyan] {msg.content}"
                        )
                    else:
                        safe_print(f"\nyou> {msg.content}")
                elif msg.role == "assistant":
                    if renderer.is_rich_enabled:
                        renderer.console.print(
                            "[bold green]agentcli[/bold green] [bold cyan]❯[/bold cyan]"
                        )
                        renderer.render_markdown(msg.content or "")
                    else:
                        safe_print(f"\nagentcli> {msg.content}")
            if renderer.is_rich_enabled:
                renderer.console.print(
                    "[dim]──────────────────────────────────────────────[/dim]\n"
                )
            else:
                print("----------------------------------------------\n")

    interrupted = False
    try:
        while True:
            try:
                user_input = (await interactive_prompt.get_input_async("you> ")).strip()
                user_input = resolve_slash_command(user_input)
            except EOFError:
                break
            except KeyboardInterrupt:
                interrupted = True
                break

            if not user_input:
                continue
            if user_input in {"/exit", "/quit", "/exist", "/q"}:
                break

            # --- IN-SESSION SLASH COMMANDS (Phase 18) ---------------------
            if user_input in {"/help", "/h"}:
                if renderer.is_rich_enabled:
                    renderer.console.print(
                        "\n[bold cyan]Available Slash Commands:[/bold cyan]\n"
                        "  [bold]/help[/bold]                 Show this help message\n"
                        "  [bold]/models [free|paid][/bold]   List available models with [green][FREE][/green] / [yellow][PAID][/yellow] indicators\n"
                        "  [bold]/model [model|auto][/bold]   View or switch active model (or return to auto-routing)\n"
                        "  [bold]/history[/bold]              View conversation history in current session\n"
                        "  [bold]/budget [tier][/bold]        View or set budget tier ([green]low[/green], [yellow]medium[/yellow], [red]high[/red])\n"
                        "  [bold]/goal <description>[/bold]   Run an autonomous multi-step goal loop directly in chat\n"
                        "  [bold]/diff[/bold]                 Inspect file diffs generated during session\n"
                        "  [bold]/tokens[/bold]               Show current session token usage breakdown\n"
                        "  [bold]/cost[/bold]                 Show current session estimated cost in USD\n"
                        "  [bold]/clear, /cls[/bold]          Clear terminal screen\n"
                        "  [bold]/reset[/bold]                Reset conversation history and start fresh\n"
                        "  [bold]/exit, /quit[/bold]          Exit agentcli\n"
                    )
                else:
                    print(
                        "\nAvailable Slash Commands:\n"
                        "  /help                 Show this help message\n"
                        "  /models [free|paid]   List available models with [FREE] / [PAID] indicators\n"
                        "  /model [model|auto]   View or switch active model (or auto routing)\n"
                        "  /history              View conversation history in current session\n"
                        "  /budget [tier]        View or set budget tier (low, medium, high)\n"
                        "  /goal <description>   Run an autonomous multi-step goal loop\n"
                        "  /diff                 Inspect file diffs generated during session\n"
                        "  /tokens               Show current session token usage breakdown\n"
                        "  /cost                 Show current session estimated cost in USD\n"
                        "  /clear, /cls          Clear terminal screen\n"
                        "  /reset                Reset conversation history and start fresh\n"
                        "  /exit, /quit          Exit agentcli\n"
                    )
                continue

            if user_input in {"/history", "/messages"}:
                msgs = [m for m in session.history if m.role in ("user", "assistant")]
                if not msgs:
                    print("(No conversation history in current session)")
                else:
                    if renderer.is_rich_enabled:
                        renderer.console.print(
                            f"\n[bold cyan]─── Session History ({len(msgs)} messages) ───[/bold cyan]"
                        )
                    else:
                        print(f"\n--- Session History ({len(msgs)} messages) ---")
                    for msg in msgs:
                        if msg.role == "user":
                            if renderer.is_rich_enabled:
                                renderer.console.print(
                                    f"\n[bold blue]you[/bold blue] [bold cyan]❯[/bold cyan] {msg.content}"
                                )
                            else:
                                safe_print(f"\nyou> {msg.content}")
                        elif msg.role == "assistant":
                            if renderer.is_rich_enabled:
                                renderer.console.print(
                                    "[bold green]agentcli[/bold green] [bold cyan]❯[/bold cyan]"
                                )
                                renderer.render_markdown(msg.content or "")
                            else:
                                safe_print(f"\nagentcli> {msg.content}")
                    if renderer.is_rich_enabled:
                        renderer.console.print(
                            "[bold cyan]───────────────────────────────────────────────[/bold cyan]\n"
                        )
                    else:
                        print("-----------------------------------------------\n")
                continue

            if user_input.startswith(("/budget", "\\budget")):
                budget_parts = user_input.split(maxsplit=2)
                budget_subcmd = budget_parts[1].lower() if len(budget_parts) > 1 else ""
                budget_val = budget_parts[2].strip() if len(budget_parts) > 2 else ""

                if not budget_subcmd or budget_subcmd in ("status", "info", "show"):
                    current_tier = config.routing.budget_tier
                    print(f"Current budget tier: {current_tier}")
                    print("\n" + session.governor.format_summary() + "\n")
                elif budget_subcmd in ("low", "medium", "high", "tier"):
                    tier_name = budget_val if budget_subcmd == "tier" else budget_subcmd
                    if tier_name in ("low", "medium", "high"):
                        config.routing.budget_tier = tier_name
                        if session.router is not None:
                            session.router._budget_tier = tier_name
                        print(f"Budget tier updated to: {tier_name}")
                    else:
                        print(f"Invalid budget tier '{tier_name}'. Choose from: low, medium, high")
                elif budget_subcmd in ("set", "limit", "max-cost"):
                    if not budget_val:
                        print("Usage: /budget set <amount_usd>")
                    else:
                        try:
                            val = float(budget_val.lstrip("$"))
                            session.governor.set_budget(max_cost_usd=val)
                            config.routing.max_cost_usd = val
                            print(f"Session budget ceiling set to: ${val:.4f} USD")
                        except ValueError:
                            print(
                                f"Invalid budget amount: '{budget_val}'. Must be a positive number."
                            )
                elif budget_subcmd in ("tokens", "max-tokens"):
                    if not budget_val:
                        print("Usage: /budget max-tokens <count>")
                    else:
                        try:
                            t_val = int(budget_val.replace(",", ""))
                            session.governor.set_budget(max_tokens=t_val)
                            print(f"Session token budget ceiling set to: {t_val:,} tokens")
                        except ValueError:
                            print(f"Invalid token count: '{budget_val}'.")
                elif budget_subcmd in ("reset", "clear"):
                    session.governor.reset()
                    session.cumulative_cost_usd = 0.0
                    print("Budget and cost counters reset for current session.")
                else:
                    print(f"Invalid budget tier '{budget_subcmd}'. Choose from: low, medium, high")
                continue

            if user_input in {"/models", "/model"} or user_input.startswith(
                ("/models", "/model list", "/model free", "/model paid")
            ):
                filter_type = (
                    "free" if "free" in user_input else ("paid" if "paid" in user_input else None)
                )
                active_curr = forced_model or "auto"
                if session.registry is None:
                    from .routing.registry import ModelRegistry

                    session.registry = ModelRegistry(config.routing)

                if "--refresh" in user_input:
                    await session.registry.refresh_from_openrouter(session.client)

                all_models_list = session.registry.all_models()
                filtered = all_models_list
                if filter_type == "free":
                    filtered = [m for m in all_models_list if m.is_free]
                elif filter_type == "paid":
                    filtered = [m for m in all_models_list if not m.is_free]

                if renderer.is_rich_enabled:
                    from rich.table import Table

                    tbl = Table(
                        title="Available OpenRouter Models (agentcli)",
                        border_style="cyan",
                    )
                    tbl.add_column("Status", style="bold green", justify="center")
                    tbl.add_column("Type", justify="center")
                    tbl.add_column("Tier", justify="center")
                    tbl.add_column("Context", justify="right")
                    tbl.add_column("Model ID", style="bold white")

                    for m in filtered:
                        status_str = (
                            "[bold green]● ACTIVE[/bold green]"
                            if (
                                active_curr == m.id
                                or (active_curr == "auto" and m.id == "google/gemma-4-31b-it:free")
                            )
                            else ""
                        )
                        type_str = (
                            "[bold green][FREE][/bold green]"
                            if m.is_free
                            else "[bold yellow][PAID][/bold yellow]"
                        )
                        tier_style = (
                            "green"
                            if m.tier == "low"
                            else ("yellow" if m.tier == "medium" else "magenta")
                        )
                        tier_str = f"[{tier_style}]{m.tier.upper()}[/{tier_style}]"
                        ctx_str = (
                            f"{m.context_window // 1000}k"
                            if m.context_window >= 1000
                            else str(m.context_window)
                        )
                        tbl.add_row(status_str, type_str, tier_str, ctx_str, m.id)

                    renderer.console.print(tbl)
                    renderer.console.print(
                        "[dim]Tip: Switch models using [bold]/model <model-id>[/bold] or [bold]/model auto[/bold][/dim]\n"
                    )
                else:
                    from .routing.registry import format_models_text

                    print(
                        "\n"
                        + format_models_text(
                            all_models_list,
                            active_model=active_curr,
                            filter_type=filter_type,
                        )
                        + "\n"
                    )
                continue

            if user_input.startswith("/model "):
                parts = user_input.split(maxsplit=1)
                target_model = parts[1].strip()
                if target_model.lower() == "auto":
                    forced_model = None
                    session.forced_model = None
                    if session.registry is not None:
                        session.router = Router(
                            session.registry,
                            config.routing.max_fallbacks,
                            budget_tier=config.routing.budget_tier,
                        )
                    print("Switched to auto model routing [FREE/PAID auto-selection].")
                else:
                    forced_model = target_model
                    session.forced_model = target_model
                    session.router = None
                    is_free = target_model.endswith(":free") or (
                        session.registry
                        and any(
                            m.id == target_model and m.is_free
                            for m in session.registry.all_models()
                        )
                    )
                    badge = "[FREE]" if is_free else "[PAID]"
                    print(f"Forced model set to: {target_model} {badge}")
                continue

            if user_input in {"/tokens", "/cost"}:
                stats = await session.get_session_stats()
                cost = session.cumulative_cost_usd
                print(
                    f"Token Usage: {stats['total_tokens']} total "
                    f"({stats['user_tokens']} prompt, {stats['assistant_tokens']} completion)"
                )
                print(f"Estimated Cost: ${cost:.6f} USD\n")
                print(session.governor.format_summary())
                continue

            if user_input in {"/diff", "/diffs"}:
                from .subagents.base import SubAgentTask, SubAgentType
                from .subagents.workspace import WorkspaceAgent

                agent = WorkspaceAgent()
                task = SubAgentTask(
                    agent_type=SubAgentType.WORKSPACE, payload={"operation": "git_diff"}
                )
                res = await agent.run(task)
                diff_text = res.output.get("diff", "") if res.success else ""
                if diff_text:
                    if renderer.is_rich_enabled:
                        renderer.console.print("\n[bold cyan]─── Workspace Diff ───[/bold cyan]")
                        renderer.console.print(diff_text)
                        renderer.console.print("[bold cyan]──────────────────────[/bold cyan]\n")
                    else:
                        print(f"\n--- Workspace Diff ---\n{diff_text}\n----------------------\n")
                else:
                    print("(No uncommitted changes in workspace)")
                continue

            if user_input.startswith(("/undo", "/rollback", "/revert")):
                undo_parts = user_input.split(maxsplit=1)
                sub_action = undo_parts[1].strip().lower() if len(undo_parts) > 1 else ""
                if sub_action == "diff":
                    diff_res = session.checkpoint_manager.get_diff()
                    print(f"\n--- Checkpoint Diff ---\n{diff_res}\n-----------------------\n")
                elif sub_action in ("list", "history"):
                    cps = session.checkpoint_manager.list_checkpoints()
                    if not cps:
                        print("No checkpoints recorded in this session.")
                    else:
                        print("\nAvailable Checkpoints:")
                        for cp in cps:
                            print(
                                f"  [{cp['id']}] {cp['description']} ({cp['file_count']} file(s) tracked)"
                            )
                else:
                    rollback_res = session.checkpoint_manager.rollback()
                    if rollback_res["success"]:
                        reverted = rollback_res.get("reverted_files", [])
                        if reverted:
                            print(
                                f"Rollback successful (Checkpoint {rollback_res.get('checkpoint_id')}). Reverted {len(reverted)} file(s):"
                            )
                            for f in reverted:
                                print(f"  - {f}")
                        else:
                            print(
                                f"Rollback completed. No modified files to revert for checkpoint {rollback_res.get('checkpoint_id')}."
                            )
                    else:
                        print(f"Rollback failed: {rollback_res.get('error', 'Unknown error')}")
                continue

            if user_input.startswith(("/tasks", "/task", "/bg")):
                task_parts = user_input.split(maxsplit=2)
                task_subcmd = task_parts[1].lower() if len(task_parts) > 1 else "list"
                target_id = task_parts[2].strip() if len(task_parts) > 2 else ""

                if task_subcmd in ("list", "ls") or (len(task_parts) == 1):
                    all_tasks = session.task_manager.list_tasks()
                    if not all_tasks:
                        print("No background tasks currently active.")
                    else:
                        print(f"\n--- Background Tasks ({len(all_tasks)}) ---")
                        for t in all_tasks:
                            print(
                                f"  [{t['id']}] {t['command']} (status: {t['status']}, uptime: {t['uptime_seconds']}s, lines: {t['total_lines']})"
                            )
                        print("------------------------------------\n")
                elif task_subcmd == "status":
                    if not target_id:
                        print("Usage: /tasks status <task_id>")
                    else:
                        status_info = session.task_manager.get_status(target_id)
                        if "error" in status_info:
                            print(f"Error: {status_info['error']}")
                        else:
                            print(f"\nTask [{target_id}] Status:")
                            for k, v in status_info.items():
                                print(f"  {k}: {v}")
                elif task_subcmd in ("logs", "log"):
                    if not target_id:
                        print("Usage: /tasks logs <task_id> [tail]")
                    else:
                        log_info = session.task_manager.get_logs(target_id, tail=30)
                        if "error" in log_info:
                            print(f"Error: {log_info['error']}")
                        else:
                            print(f"\n--- Logs for [{target_id}] ({log_info['status']}) ---")
                            for line in log_info.get("lines", []):
                                print(line)
                            print("------------------------------------\n")
                elif task_subcmd in ("kill", "stop"):
                    if not target_id:
                        print("Usage: /tasks kill <task_id>")
                    else:
                        kill_res = await session.task_manager.kill_task(target_id)
                        if kill_res.get("success"):
                            print(f"Task [{target_id}] terminated.")
                        else:
                            print(f"Failed to terminate [{target_id}]: {kill_res.get('error')}")
                else:
                    print("Usage: /tasks [list | status <id> | logs <id> | kill <id>]")
                continue

            if user_input.startswith(("/skill", "/skills")):
                skill_parts = user_input.split(maxsplit=2)
                skill_subcmd = skill_parts[1].lower() if len(skill_parts) > 1 else "list"
                target_skill = skill_parts[2].strip() if len(skill_parts) > 2 else ""

                if skill_subcmd in ("list", "ls") or len(skill_parts) == 1:
                    skills_list = session.skill_engine.list_available_skills()
                    if not skills_list:
                        print("No skills discovered in workspace or user directory.")
                    else:
                        print(f"\n--- Available Skills ({len(skills_list)}) ---")
                        for s in skills_list:
                            source_badge = f"[{s['source_type'].upper()}]"
                            print(
                                f"  {source_badge} {s['name']} (v{s['version']}): {s['description']}"
                            )
                        print("------------------------------------\n")
                        print(
                            "Run a skill with: /skill run <name> or inspect with /skill info <name>\n"
                        )
                elif skill_subcmd == "info":
                    if not target_skill:
                        print("Usage: /skill info <skill_name>")
                    else:
                        manifest = session.skill_engine.loader.get_skill(target_skill)
                        if not manifest:
                            print(
                                f"Skill '{target_skill}' not found. Run '/skill list' to see available skills."
                            )
                        else:
                            print(f"\nSkill [{manifest.name}] (v{manifest.version})")
                            print(f"  Description: {manifest.description}")
                            print(
                                f"  Source: {manifest.source_type} ({manifest.skill_dir or 'builtin'})"
                            )
                            print(
                                f"  Execution Mode: {manifest.execution_mode} (max {manifest.max_iterations} iterations)"
                            )
                            if manifest.parameters:
                                print("  Parameters:")
                                for p_name, p in manifest.parameters.items():
                                    req_str = (
                                        " (required)" if p.required else f" (default: {p.default})"
                                    )
                                    print(f"    - {p_name} [{p.type}]{req_str}: {p.description}")
                            if manifest.required_tools:
                                print(f"  Required Tools: {', '.join(manifest.required_tools)}")
                            print()
                elif skill_subcmd == "reload":
                    session.skill_engine.loader.reload()
                    total = len(session.skill_engine.loader.list_skills())
                    print(f"Reloaded skills. Found {total} skill(s).")
                elif skill_subcmd in ("run", "exec") or session.skill_engine.loader.has_skill(
                    skill_subcmd
                ):
                    if skill_subcmd in ("run", "exec"):
                        actual_name = target_skill.split(maxsplit=1)[0] if target_skill else ""
                        raw_args_str = (
                            target_skill.split(maxsplit=1)[1]
                            if len(target_skill.split(maxsplit=1)) > 1
                            else ""
                        )
                    else:
                        actual_name = skill_subcmd
                        raw_args_str = target_skill

                    if not actual_name:
                        print("Usage: /skill run <skill_name> [param=value ...]")
                        continue

                    parsed_args: dict[str, Any] = {}
                    if raw_args_str:
                        for token in raw_args_str.split():
                            if "=" in token:
                                k, v = token.split("=", 1)
                                parsed_args[k.strip()] = v.strip()
                            else:
                                parsed_args["target"] = token

                    try:
                        manifest, rendered = session.skill_engine.prepare_skill(
                            skill_name=actual_name,
                            arguments=parsed_args,
                        )
                        print(
                            f"\nExecuting skill '{manifest.name}' ({manifest.execution_mode})...\n"
                        )

                        if manifest.execution_mode == "loop" or session.should_use_loop(rendered):
                            await session.async_add_user_message(rendered)
                            loop_summary = UNVERIFIED_COMPLETION
                            try:
                                with renderer.status_spinner(f"Running skill {manifest.name}..."):
                                    async with closing_loop_stream(
                                        session.run_loop(rendered)
                                    ) as events:
                                        async for event in events:
                                            renderer.render_loop_event(event, verbose=verbose)
                                            if isinstance(event, FinishEvent):
                                                loop_summary = event.summary
                                                if getattr(event, "output", None):
                                                    loop_summary = (
                                                        f"{event.summary}\n\n{event.output}"
                                                    )
                                                break
                                            elif isinstance(event, LoopErrorEvent):
                                                loop_summary = f"[loop error] {event.error}"
                                                break
                                        else:
                                            safe_print(UNVERIFIED_COMPLETION)
                                await session.async_add_assistant_message(
                                    f"[Skill: {manifest.name}]\n{loop_summary or '(completed)'}"
                                )
                            except LoopIterationLimitError as exc:
                                print(f"\n[skill-runner] Iteration limit reached: {exc}")
                            except KeyboardInterrupt:
                                print("\n[interrupted]")
                    except KeyError as k_err:
                        print(f"Error: {k_err}")
                else:
                    print("Usage: /skill [list | info <name> | run <name> [args] | reload]")
                continue

            if user_input.startswith(("/branch", "/worktree", "/wt")):
                branch_parts = user_input.split(maxsplit=2)
                branch_subcmd = branch_parts[1].lower() if len(branch_parts) > 1 else "list"
                target_branch = branch_parts[2].strip() if len(branch_parts) > 2 else ""

                if branch_subcmd in ("list", "ls") or len(branch_parts) == 1:
                    wts = session.worktree_manager.list_worktrees()
                    if not wts:
                        print(
                            "\nNo active Git worktrees. Create one with: /branch create <branch-name>\n"
                        )
                    else:
                        print(f"\n--- Active Git Worktrees ({len(wts)}) ---")
                        for wt in wts:
                            status_badge = f"[{wt.status.upper()}]"
                            print(
                                f"  {status_badge} {wt.branch} -> {wt.path} (base: {wt.base_ref})"
                            )
                        print("------------------------------------------\n")
                        print(
                            "Actions: /branch diff <name> | /branch merge <name> | /branch discard <name>\n"
                        )
                elif branch_subcmd in ("create", "add", "new"):
                    if not target_branch:
                        print("Usage: /branch create <branch_name> [base_ref]")
                    else:
                        create_parts = target_branch.split(maxsplit=1)
                        b_name = create_parts[0].strip()
                        b_base = create_parts[1].strip() if len(create_parts) > 1 else None
                        try:
                            meta = session.worktree_manager.create_worktree(b_name, base_ref=b_base)
                            print(
                                f"\nCreated sandboxed worktree for branch '{meta.branch}'\n  Location: {meta.path}\n  Base Ref: {meta.base_ref}\n"
                            )
                        except Exception as exc:  # noqa: BLE001
                            print(f"Error creating worktree: {exc}")
                elif branch_subcmd in ("status", "info"):
                    target = target_branch or session.worktree_manager.get_current_branch()
                    try:
                        st = session.worktree_manager.get_worktree_status(target)
                        print(f"\nWorktree Sandbox Status: {st['branch']}")
                        print(f"  Path: {st['path']}")
                        print(
                            f"  Dirty: {'Yes' if st['dirty'] else 'No'} ({st['changes_count']} change(s))"
                        )
                        if st["changes"]:
                            print("  Modified files:")
                            for ch in st["changes"]:
                                print(f"    - {ch}")
                        print()
                    except Exception as exc:  # noqa: BLE001
                        print(f"Error checking worktree status: {exc}")
                elif branch_subcmd == "diff":
                    target = target_branch
                    if not target:
                        wts = session.worktree_manager.list_worktrees()
                        target = wts[0].branch if wts else ""
                    if not target:
                        print("Usage: /branch diff <branch_name>")
                    else:
                        try:
                            diff_out = session.worktree_manager.compute_diff(target)
                            if not diff_out.strip():
                                print(f"No differences between sandbox '{target}' and base.")
                            else:
                                print(f"\n--- Unified Diff for Sandbox '{target}' ---")
                                print(diff_out)
                                print("------------------------------------------\n")
                        except Exception as exc:  # noqa: BLE001
                            print(f"Error computing diff: {exc}")
                elif branch_subcmd == "merge":
                    if not target_branch:
                        print("Usage: /branch merge <branch_name> [strategy: squash|merge]")
                    else:
                        m_parts = target_branch.split(maxsplit=1)
                        b_name = m_parts[0].strip()
                        strategy = m_parts[1].strip() if len(m_parts) > 1 else "squash"
                        try:
                            merge_res = session.worktree_manager.merge_worktree(
                                b_name, strategy=strategy
                            )
                            if merge_res.get("success"):
                                print(
                                    f"\nSuccessfully merged worktree '{b_name}' into target ({merge_res.get('strategy')})\n"
                                )
                            else:
                                print(f"\nMerge failed: {merge_res.get('error')}\n")
                        except Exception as exc:  # noqa: BLE001
                            print(f"Error merging worktree: {exc}")
                elif branch_subcmd in ("discard", "delete", "remove"):
                    if not target_branch:
                        print("Usage: /branch discard <branch_name>")
                    else:
                        removed = session.worktree_manager.remove_worktree(
                            target_branch, force=True, delete_branch=True
                        )
                        if removed:
                            print(f"Pruned and discarded worktree '{target_branch}'.")
                        else:
                            print(f"Failed to find or remove worktree '{target_branch}'.")
                elif branch_subcmd == "prune":
                    pruned = session.worktree_manager.prune_all()
                    print(f"Pruned {pruned} orphan worktree reference(s).")
                else:
                    print(
                        "Usage: /branch [list | create <name> | status <name> | diff <name> | merge <name> | discard <name> | prune]"
                    )
                continue

            if user_input.startswith(("/healing", "/heal")):
                h_parts = user_input.split(maxsplit=2)
                h_subcmd = h_parts[1].lower() if len(h_parts) > 1 else "status"
                h_target = h_parts[2].strip() if len(h_parts) > 2 else ""

                if h_subcmd in ("status", "info"):
                    enabled_str = "Enabled" if session.auto_healing.is_enabled else "Disabled"
                    snaps = session.auto_healing.list_snapshots()
                    report = session.drift_detector.evaluate_drift()
                    print(f"\n--- Agent Self-Healing Status [{enabled_str}] ---")
                    print(
                        f"  Drift Severity: {report.severity.value.upper()} (Score: {report.drift_score:.3f})"
                    )
                    print(f"  Cycle/Loop Detected: {'Yes' if report.is_loop_detected else 'No'}")
                    if report.cycle_signature:
                        print(f"  Cycle Signature: {report.cycle_signature}")
                    print(f"  Consecutive Failures: {report.consecutive_failures}")
                    print(
                        f"  Total Actions Tracked: {report.total_actions_count} ({report.unique_actions_count} unique)"
                    )
                    print(f"  Active Snapshots: {len(snaps)}")
                    if report.reasons:
                        print("  Active Drift Warnings:")
                        for r in report.reasons:
                            print(f"    - {r}")
                    if snaps:
                        print("  Recent Snapshots:")
                        for s in snaps[:3]:
                            print(f"    • [{s['id']}] {s['description']} ({s['file_count']} files)")
                    print("------------------------------------------------\n")
                    print(
                        "Actions: /healing rollback [id] | /healing reset | /healing [enable|disable]\n"
                    )
                elif h_subcmd == "rollback":
                    h_target_id: str | None = h_target if h_target else None
                    h_res: dict[str, Any] = session.auto_healing.rollback_to_snapshot(h_target_id)
                    if h_res.get("success"):
                        reverted = ", ".join(h_res.get("reverted_files", [])) or "none"
                        print(
                            f"\nSuccessfully rolled back snapshot '{h_res.get('snapshot_id')}': {reverted}\n"
                        )
                    else:
                        print(f"\nRollback failed: {h_res.get('error')}\n")

                elif h_subcmd == "reset":
                    session.auto_healing.reset()
                    session.drift_detector.reset()
                    print("Self-healing and drift detector history reset successfully.")
                elif h_subcmd in ("enable", "on"):
                    session.auto_healing.enable()
                    print("Auto-healing snapshots and rollbacks enabled.")
                elif h_subcmd in ("disable", "off"):
                    session.auto_healing.disable()
                    print("Auto-healing snapshots and rollbacks disabled.")
                else:
                    print("Usage: /healing [status | rollback <id> | reset | enable | disable]")
                continue

            if user_input in {"/clear", "/cls"}:
                renderer.clear()
                continue

            if user_input == "/reset":
                session.history.clear()
                await session.auto_ground_workspace()
                print("Session reset. Conversation history cleared.")
                continue

            if user_input.startswith("/goal"):
                parts = user_input.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    print("Usage: /goal <task description>")
                    continue
                goal_text = parts[1].strip()
                loop_summary = UNVERIFIED_COMPLETION
                try:
                    with renderer.status_spinner("Running autonomous goal loop..."):
                        async with closing_loop_stream(session.run_loop(goal_text)) as events:
                            async for event in events:
                                renderer.render_loop_event(event, verbose=verbose)
                                if isinstance(event, FinishEvent):
                                    loop_summary = event.summary
                                    if getattr(event, "output", None):
                                        loop_summary = f"{event.summary}\n\n{event.output}"
                                    break
                                elif isinstance(event, LoopErrorEvent):
                                    loop_summary = f"[loop error] {event.error}"
                                    break
                            else:
                                safe_print(UNVERIFIED_COMPLETION)
                    await session.async_add_assistant_message(
                        f"[Autonomous Goal: {goal_text}]\n{loop_summary or '(completed)'}"
                    )
                except LoopIterationLimitError as exc:
                    print(f"\n[agent-loop] Iteration limit reached: {exc}")
                except KeyboardInterrupt:
                    print("\n[interrupted]")
                continue

            try:
                expanded = expand_file_references(user_input)
            except FileReadError as exc:
                logger.error("%s", exc)
                continue

            # --- AGENTIC LOOP PATH (Phase 4) ----------------------------
            if session.should_use_loop(expanded):
                await session.async_add_user_message(expanded)
                if verbose:
                    safe_print(
                        "[agent-loop] Multi-step task detected -- running Plan->Act->Reflect loop"
                    )
                loop_summary = UNVERIFIED_COMPLETION
                try:
                    with renderer.status_spinner("Thinking and planning steps..."):
                        async with closing_loop_stream(session.run_loop(expanded)) as events:
                            async for event in events:
                                renderer.render_loop_event(event, verbose=verbose)
                                if isinstance(event, FinishEvent):
                                    if getattr(event, "output", None):
                                        loop_summary = f"{event.summary}\n\n{event.output}"
                                    else:
                                        loop_summary = event.summary
                                    break
                                elif isinstance(event, LoopErrorEvent):
                                    loop_summary = f"[loop error] {event.error}"
                                    break
                            else:
                                safe_print(UNVERIFIED_COMPLETION)
                    await session.async_add_assistant_message(loop_summary or "(loop completed)")
                except LoopIterationLimitError as exc:
                    print(f"\n[agent-loop] Iteration limit reached: {exc}")
                    session.pop_last_message()
                except KeyboardInterrupt:
                    print("\n[interrupted]")
                    session.pop_last_message()
                continue

            # --- SIMPLE SINGLE-TURN CHAT PATH (unchanged from Phase 1/2) --
            await session.async_add_user_message(expanded)

            reply_parts: list[str] = []

            # Determine routing decision before try block so it's available for error handling
            decision = None
            trimmed = session.get_grounded_history()
            try:
                if session.router is not None:
                    decision = session.router.decide(classify(expanded))
            except NoAvailableModelError as exc:
                print(f"\n[routing error] {exc}")
                session.pop_last_message()
                continue

            requested_primary = decision.primary if decision is not None else None

            try:
                first_chunk: str | None = None
                with renderer.status_spinner("Thinking..."):
                    stream = (
                        session.client.chat_stream(trimmed, models=decision.models)
                        if decision is not None
                        else session.client.chat_stream(trimmed, model=forced_model)
                    )
                    stream_iter = aiter(stream)
                    try:
                        first_chunk = await anext(stream_iter)
                    except StopAsyncIteration:
                        first_chunk = None

                if renderer.is_rich_enabled:
                    renderer.console.print(
                        "[bold green]assistant[/bold green] [bold cyan]❯[/bold cyan] ", end=""
                    )
                else:
                    print("assistant> ", end="", flush=True)
                if first_chunk is not None:
                    try:
                        print(first_chunk, end="", flush=True)
                    except UnicodeEncodeError:
                        safe_print(first_chunk, end="", flush=True)
                    reply_parts.append(first_chunk)
                    async for delta in stream_iter:
                        try:
                            print(delta, end="", flush=True)
                        except UnicodeEncodeError:
                            safe_print(delta, end="", flush=True)
                        reply_parts.append(delta)

                full_reply = "".join(reply_parts)
                if not full_reply.strip():
                    print("(model returned an empty response)")
                else:
                    print()
                if (show_model or verbose) and session.last_served_model:
                    if decision is not None and decision.is_fallback:
                        safe_print(
                            f"[model: {session.last_served_model} -- "
                            f"fallback from category {decision.requested_category} to {decision.served_category}]"
                        )
                    elif requested_primary and session.last_served_model != requested_primary:
                        safe_print(
                            f"[model: {session.last_served_model} -- "
                            f"routed from {requested_primary}]"
                        )
                    elif show_model:
                        print(f"[model: {session.last_served_model}]")

                usage = getattr(session.client, "last_usage", {})
                out_tokens = (
                    usage.get("completion_tokens") if usage else estimate_tokens(full_reply)
                )
                if verbose:
                    if usage:
                        print(
                            f"[tokens: prompt={usage.get('prompt_tokens', 0)}, "
                            f"completion={usage.get('completion_tokens', 0)}, "
                            f"total={usage.get('total_tokens', 0)}]"
                        )
                    else:
                        in_tok = estimate_tokens(expanded)
                        out_tok_est = int(out_tokens or 0)
                        print(
                            f"[tokens: prompt~{in_tok}, completion~{out_tok_est}, total~{in_tok + out_tok_est}]"
                        )

                await session.async_add_assistant_message(full_reply, token_count=out_tokens)
                session.mark_success(requested_primary)

            except KeyboardInterrupt:
                print("\n[interrupted]")
                partial = "".join(reply_parts)
                if partial:
                    await session.async_add_assistant_message(partial + "\n[interrupted]")
                else:
                    session.pop_last_message()  # don't poison history with empty turn
                continue
            except OpenRouterError as exc:
                logger.error("%s", exc)
                if requested_primary is not None:
                    session.mark_failure(
                        session.client.last_served_model or requested_primary,
                        exc,
                        rate_limited=isinstance(exc, RateLimitedError),
                    )
                session.pop_last_message()  # don't poison history with a failed turn
                continue

    finally:
        try:
            await session.aclose()
        except (Exception, asyncio.CancelledError, KeyboardInterrupt) as exc:  # noqa: BLE001
            logger.debug("Error closing session: %s", exc)

    if interrupted:
        return ExitCode.USER_INTERRUPT
    return ExitCode.SUCCESS


async def run_goal(args: argparse.Namespace, config: Config) -> int:
    """Execute an autonomous goal-driven task using AgentLoop."""
    goal: str = getattr(args, "goal", "")
    forced_model: str | None = getattr(args, "model", None)
    if getattr(args, "budget", None):
        config.routing.budget_tier = args.budget
    if getattr(args, "max_cost", None) is not None:
        config.routing.max_cost_usd = args.max_cost

    allow_write: bool = getattr(args, "allow_write", False)
    if allow_write:
        config.subagents.allow_write = True

    renderer = ConsoleRenderer(
        plain=getattr(args, "plain", False),
        no_color=getattr(args, "no_color", False),
    )

    # 1. Load project instructions (AGENTS.md) if enabled
    initial_context_parts: list[str] = []
    if not getattr(args, "no_agents_md", False):
        agents_context = load_agents_md()
        if agents_context:
            initial_context_parts.append(agents_context)

    # 2. Expand any explicit --file arguments
    for file_ref in getattr(args, "file", []):
        try:
            content = expand_file_references(f"@{file_ref}")
            initial_context_parts.append(content)
        except FileReadError as err:
            logger.error("Error reading file context %s: %s", file_ref, err)
            return ExitCode.GENERAL_ERROR

    # 3. Auto-ground workspace git status if in a git repo
    lifecycle_enabled = invocation_lifecycle_enabled()
    session = AgentSession(config=config)
    registry: Any = None
    loop: Any = None
    try:
        try:
            await session.initialize_mcp()
            git_summary = await session.auto_ground_workspace()
            if git_summary:
                initial_context_parts.append(f"Workspace Context: {git_summary}")
        except Exception as exc:  # noqa: BLE001
            logger.debug("Workspace grounding or MCP init skipped: %s", exc)

        initial_context = "\n\n".join(initial_context_parts) if initial_context_parts else None

        # 4. Build registry & load plugins
        from .agent.loop import AgentLoop, LoopIterationLimitError
        from .agent.registry import ToolRegistry
        from .routing.router import Router

        registry = ToolRegistry(config=config)
        session.mcp_manager.register_tools(registry)
        for p in config.app.plugins:
            registry.load_plugin_file(p)

        router: Router | None = None
        if config.routing.enabled and not forced_model:
            from .routing.registry import ModelRegistry

            model_registry = ModelRegistry(config.routing)
            router = Router(
                model_registry,
                config.routing.max_fallbacks,
                budget_tier=config.routing.budget_tier,
            )

        raw_max_iter = getattr(args, "max_iterations", None) or getattr(
            config.agent_loop, "max_iterations", 5
        )
        max_iterations: int = int(raw_max_iter) if raw_max_iter is not None else 5
        max_cost_usd = getattr(args, "max_cost", None) or getattr(
            config.routing, "max_cost_usd", None
        )

        if renderer.is_rich_enabled:
            renderer.console.print(f"[bold cyan]🎯 Goal:[/bold cyan] [bold]{goal}[/bold]")
            if forced_model:
                renderer.console.print(
                    f"[dim]Model: {forced_model} | Max Iterations: {max_iterations}[/dim]\n"
                )
            else:
                budget_label = config.routing.budget_tier.upper()
                renderer.console.print(
                    f"[dim]Autonomous Router ({budget_label} budget) | Max Iterations: {max_iterations}[/dim]\n"
                )
        else:
            print(f"Goal: {goal}")
            print(f"Max iterations: {max_iterations}\n")

        loop = AgentLoop(
            goal=goal,
            registry=registry,
            router=router,
            max_iterations=max_iterations,
            plan_model=forced_model,
            reflect_model=forced_model,
            config=config,
            initial_context=initial_context,
            max_cost_usd=max_cost_usd,
        )
        loop._lifecycle_enabled = lifecycle_enabled

        try:
            async with closing_loop_stream(loop.run()) as events:
                async for event in events:
                    renderer.render_loop_event(event, verbose=True)
                    if isinstance(event, FinishEvent):
                        return ExitCode.SUCCESS
                    if isinstance(event, LoopErrorEvent):
                        logger.error("Loop failed: %s", event.error)
                        return ExitCode.GENERAL_ERROR
        except LoopIterationLimitError as exc:
            if renderer.is_rich_enabled:
                renderer.console.print(f"[bold red]❌ Limit Reached:[/bold red] {exc}")
            else:
                print(f"[limit-reached] {exc}")
            return ExitCode.GENERAL_ERROR
        except RateLimitedError as exc:
            logger.error("Rate limit encountered: %s", exc)
            return ExitCode.GENERAL_ERROR
        except OpenRouterError as exc:
            logger.error("Model API error: %s", exc)
            return ExitCode.GENERAL_ERROR
        except KeyboardInterrupt:
            if renderer.is_rich_enabled:
                renderer.console.print("\n[yellow]⚠️ Interrupted by user[/yellow]")
            else:
                print("\n[interrupted]")
            return ExitCode.USER_INTERRUPT
        except Exception as exc:  # noqa: BLE001
            logger.error("Execution failed: %s", exc)
            return ExitCode.GENERAL_ERROR

        logger.error(UNVERIFIED_COMPLETION)
        return ExitCode.GENERAL_ERROR
    finally:
        if lifecycle_enabled:
            try:
                try:
                    await close_resource_safely(loop, "agent loop", logger)
                finally:
                    await close_resource_safely(registry, "tool registry", logger)
            finally:
                await close_resource_safely(session, "session", logger)


def _render_loop_event(event: object, *, verbose: bool) -> None:
    """Print a human-readable summary of a LoopEvent.

    Only detailed step/reflect events are shown in verbose mode.
    Plan and finish events are always shown so the user knows progress.
    """
    if isinstance(event, PlanEvent):
        label = "[re-plan]" if event.is_replan else "[plan]"
        safe_print(f"\n{label} iteration {event.iteration}: {len(event.plan)} step(s) planned")
        if verbose:
            for i, step in enumerate(event.plan):
                safe_print(f"  step {i + 1}: {step.get('agent_type')} -- {step.get('payload', {})}")
    elif isinstance(event, StepStartEvent) and verbose:
        safe_print(f"  [step {event.step_index + 1}] running {event.agent_type}...", flush=True)
    elif isinstance(event, StepResultEvent) and verbose:
        r = event.result
        status = "[OK]" if (r and r.success) else "[FAIL]"
        err = f" ({r.error})" if (r and not r.success and r.error) else ""
        timing = (
            f" ({event.duration_seconds:.2f}s)"
            if getattr(event, "duration_seconds", 0.0) > 0.0
            else ""
        )
        safe_print(f"  [step {event.step_index + 1}] {status}{err}{timing}")
    elif isinstance(event, ReflectEvent) and verbose:
        safe_print(f"  [reflect] {event.decision} -- {event.reason}")
    elif isinstance(event, FinishEvent):
        safe_print(f"\n[done] {event.summary}")
        if getattr(event, "output", None):
            safe_print(f"\n{event.output}\n")
    elif isinstance(event, LoopErrorEvent):
        safe_print(f"\n[loop-error] {event.error}")


def run_sessions(args: argparse.Namespace, config: Config) -> int:
    from .memory.store import MemoryStore

    if not config.memory.enabled:
        print("Memory persistence is disabled in config ([memory] enabled = false).")
        return ExitCode.SUCCESS

    store = MemoryStore(config.memory.db_path or None)
    try:
        if args.sessions_command == "list":
            sessions = store.list_sessions(limit=args.limit)
            if not sessions:
                print("No saved sessions found.")
                return ExitCode.SUCCESS
            print(f"{'SESSION ID':<14} {'UPDATED':<20} {'MSGS':<6} {'TOKENS':<8} {'TITLE'}")
            print("-" * 75)
            for s in sessions:
                stats = store.get_session_stats(s.id)
                msg_count = stats["message_count"]
                tokens = stats["total_tokens"]
                updated_dt = s.updated_at[:19].replace("T", " ")
                print(f"{s.id:<14} {updated_dt:<20} {msg_count:<6} {tokens:<8} {s.title[:24]}")
            return ExitCode.SUCCESS

        if args.sessions_command == "show":
            session = store.get_session(args.session_id)
            if not session:
                logger.error("Session '%s' not found.", args.session_id)
                return ExitCode.GENERAL_ERROR
            stats = store.get_session_stats(args.session_id)
            print(f"Session ID: {session.id}")
            print(f"Title:      {session.title}")
            print(f"Created:    {session.created_at[:19].replace('T', ' ')}")
            print(f"Updated:    {session.updated_at[:19].replace('T', ' ')}")
            print(f"Messages:   {stats['message_count']}")
            print(
                f"Token Usage: {stats['total_tokens']} total "
                f"({stats['user_tokens']} prompt, {stats['assistant_tokens']} completion)"
            )
            print("Est. Cost:    $0.0000 (free tier models)")
            print("-" * 75)
            messages = store.get_messages(args.session_id)
            if not messages:
                print("(No messages in session)")
            for msg in messages:
                role_label = msg.role.upper()
                time_label = msg.created_at[:19].replace("T", " ")
                tok_info = f" [{msg.token_count} tokens]" if msg.token_count is not None else ""
                print(f"\n[{role_label}] ({time_label}){tok_info}")
                print(msg.content)
            return ExitCode.SUCCESS

        if args.sessions_command == "clear":
            if not args.yes:
                try:
                    confirm = (
                        input("Are you sure you want to delete all saved sessions? [y/N]: ")
                        .strip()
                        .lower()
                    )
                except (EOFError, KeyboardInterrupt):
                    print("\nAborted.")
                    return ExitCode.SUCCESS
                if confirm not in ("y", "yes"):
                    print("Aborted.")
                    return ExitCode.SUCCESS
            count = store.clear_all_sessions()
            print(f"Cleared {count} stored session(s).")
            return ExitCode.SUCCESS
    finally:
        store.close()
    return ExitCode.GENERAL_ERROR


def run_config(args: argparse.Namespace, config: Config) -> int:
    if args.config_command == "init":
        target = Path("agentcli.toml") if getattr(args, "local", False) else None
        path, written = init_config(path=target)
        if written:
            print(f"Wrote default config to {path}")
        else:
            print(f"Config file already exists at {path} -- leaving it untouched.")
        return ExitCode.SUCCESS
    if args.config_command == "show":
        print(f"openrouter.api_key_env  = {config.openrouter.api_key_env}")
        print(f"openrouter.default_model = {config.openrouter.default_model}")
        print(f"openrouter.timeout_seconds = {config.openrouter.timeout_seconds}")
        print(f"openrouter.max_retries  = {config.openrouter.max_retries}")
        print(f"openrouter.base_url     = {config.openrouter.base_url}")
        print(f"app.stream              = {config.app.stream}")
        print(f"app.history_turns       = {config.app.history_turns}")
        print(f"memory.enabled          = {config.memory.enabled}")
        print(f"memory.db_path          = {config.memory.db_path or '(default platform path)'}")
        print(f"memory.retention_days   = {config.memory.retention_days}")
        print(f"memory.cache_enabled    = {config.memory.cache_enabled}")
        print(f"memory.max_shared_bytes = {config.memory.max_shared_context_bytes}")
        print(f"memory.budget_ratio     = {config.memory.budget_ratio}")
        print(f"memory.max_cache_entries = {config.memory.max_cache_entries}")
        print(f"memory.max_cache_bytes  = {config.memory.max_cache_bytes}")
        print(f"embeddings.enabled      = {config.embeddings.enabled}")
        print(f"embeddings.model        = {config.embeddings.model}")
        print(f"embeddings.threshold    = {config.embeddings.similarity_threshold}")
        print(f"embeddings.max_results  = {config.embeddings.max_results}")
        return ExitCode.SUCCESS
    return ExitCode.GENERAL_ERROR


async def run_search(args: argparse.Namespace, config: Config) -> int:
    """Execute semantic code search across workspace (Phase 24)."""
    from .embeddings import EmbeddingEngine, VectorIndex, VectorStore

    renderer = ConsoleRenderer(
        plain=getattr(args, "plain", False), no_color=getattr(args, "no_color", False)
    )
    query = getattr(args, "query", "")
    top_k = getattr(args, "top_k", None) or config.embeddings.max_results
    threshold = getattr(args, "threshold", None) or config.embeddings.similarity_threshold
    file_filter = getattr(args, "filter", None)
    force_index = getattr(args, "index", False)

    db_path = config.embeddings.cache_path or None
    store = VectorStore(db_path=db_path)
    engine = EmbeddingEngine(
        config=config.openrouter,
        model=config.embeddings.model,
        batch_size=config.embeddings.batch_size,
    )
    index = VectorIndex(
        store=store,
        engine=engine,
        similarity_threshold=threshold,
        max_results=top_k,
    )

    try:
        with renderer.status_spinner("Indexing workspace code chunks..."):
            newly_indexed = await index.index_workspace(root=".", force=force_index)
        if newly_indexed > 0:
            logger.info("Indexed %d new code chunks.", newly_indexed)

        with renderer.status_spinner(f"Searching for: '{query}'..."):
            results = await index.search(
                query=query,
                top_k=top_k,
                threshold=threshold,
                file_filter=file_filter,
            )

        if not results:
            print(
                f"No semantic matches found for '{query}' (similarity threshold: {threshold:.2f})."
            )
            return ExitCode.SUCCESS

        print(f"\nFound {len(results)} semantic match(es) for '{query}':\n")
        for i, res in enumerate(results, 1):
            score_pct = f"{res.score * 100:.1f}%"
            header = f"[{i}] {res.file_path}:{res.start_line}-{res.end_line} ({res.chunk.chunk_type}, similarity: {score_pct})"
            print(header)
            renderer.render_file_preview(res.file_path, res.content)
            print()

        return ExitCode.SUCCESS
    finally:
        store.close()


async def run_mesh(args: argparse.Namespace, config: Config) -> int:
    """Execute monorepo mesh command (Phase 25)."""
    from .mesh import MultiRepoIndex, ProjectDependencyGraph, WorkspaceRegistry

    mesh_cmd = getattr(args, "mesh_command", None)
    registry = WorkspaceRegistry()
    registry.load_from_config(config.mesh.workspaces)
    if config.mesh.auto_discover and not registry.list_workspaces():
        registry.auto_discover(max_depth=config.mesh.discovery_depth)

    graph = ProjectDependencyGraph(registry)

    if mesh_cmd == "list":
        workspaces = registry.list_workspaces()
        if not workspaces:
            print("No workspaces discovered or configured in the monorepo mesh.")
            return ExitCode.SUCCESS

        print(f"\nMonorepo Mesh Workspaces ({len(workspaces)} registered):\n")
        for ws in workspaces:
            deps = ", ".join(ws.dependencies) if ws.dependencies else "-"
            tags = f" [{', '.join(ws.tags)}]" if ws.tags else ""
            print(f"  * {ws.name:<16} ({ws.workspace_type.value:<7}) -> {ws.path}{tags}")
            if ws.dependencies:
                print(f"      dependencies: {deps}")
            if ws.description:
                print(f"      description:  {ws.description}")
        print()
        return ExitCode.SUCCESS

    elif mesh_cmd == "graph":
        print(f"\n{graph.render_ascii_tree()}\n")
        return ExitCode.SUCCESS

    elif mesh_cmd == "search":
        from .embeddings import EmbeddingEngine, VectorStore

        query = getattr(args, "query", "")
        repo = getattr(args, "repo", None)
        top_k = getattr(args, "top_k", None) or config.embeddings.max_results
        threshold = getattr(args, "threshold", None) or config.embeddings.similarity_threshold

        store = VectorStore(db_path=config.embeddings.cache_path or None)
        engine = EmbeddingEngine(config=config.openrouter, model=config.embeddings.model)
        m_index = MultiRepoIndex(
            registry=registry,
            store=store,
            engine=engine,
            similarity_threshold=threshold,
            max_results=top_k,
        )

        try:
            if getattr(args, "index", False):
                await m_index.index_all()

            results = await m_index.search(query=query, repo=repo, top_k=top_k, threshold=threshold)
            if not results:
                target_str = f" in repository '{repo}'" if repo else " across monorepo mesh"
                print(
                    f"No semantic matches found for '{query}'{target_str} (similarity threshold: {threshold:.2f})."
                )
                return ExitCode.SUCCESS

            print(f"\nFound {len(results)} cross-repo semantic match(es) for '{query}':\n")
            for i, res in enumerate(results, 1):
                score_pct = f"{res.score * 100:.1f}%"
                print(
                    f"[{i}] [{res.workspace}] {res.file_path}:{res.result.start_line}-{res.result.end_line} ({res.result.chunk.chunk_type}, similarity: {score_pct})"
                )
                print(f"    {res.content.splitlines()[0] if res.content else ''}")
            print()
            return ExitCode.SUCCESS
        finally:
            store.close()

    elif mesh_cmd == "run":
        task_str = getattr(args, "task", "")
        repos = getattr(args, "repos", None)
        target_workspaces = [r.strip() for r in repos.split(",")] if repos else None

        try:
            build_order = graph.topological_sort(target_workspaces)
        except Exception as exc:  # noqa: BLE001
            print(f"[mesh error] Dependency resolution failed: {exc}")
            return ExitCode.GENERAL_ERROR

        print(
            f"\nExecuting task across monorepo mesh in topological order: {' -> '.join(build_order)}\n"
        )
        from .session import AgentSession

        lifecycle_enabled = invocation_lifecycle_enabled()
        for ws_name in build_order:
            ws_obj = registry.get(ws_name)
            ws_path = ws_obj.resolved_path if ws_obj else Path.cwd()
            print(f"--- Running step for workspace: [{ws_name}] ({ws_path}) ---")
            session = AgentSession(config=config)
            scoped_task = f"In workspace '{ws_name}' ({ws_path}): {task_str}"
            completed = False
            error = UNVERIFIED_COMPLETION
            try:
                async with closing_loop_stream(session.run_loop(scoped_task)) as events:
                    async for event in events:
                        if isinstance(event, FinishEvent):
                            completed = True
                            break
                        if isinstance(event, LoopErrorEvent):
                            error = f"[loop error] {event.error}"
                            break
                if not completed:
                    print(f"Workspace [{ws_name}]: {error}")
                    return ExitCode.GENERAL_ERROR
                print(f"Completed workspace: [{ws_name}]\n")
            finally:
                if lifecycle_enabled:
                    await close_resource_safely(session, "mesh session", logger)

        return ExitCode.SUCCESS

    return ExitCode.GENERAL_ERROR


def run_bench(args: argparse.Namespace, config: Config) -> int:
    """Handle `agentcli bench` subcommands."""
    from .arena.loader import TaskLoader
    from .arena.runner import BenchmarkRunner
    from .arena.scorecard import ScorecardFormatter
    from .arena.task import TaskCategory

    loader = TaskLoader()
    bench_cmd = getattr(args, "bench_command", "")

    if bench_cmd == "list":
        suites = loader.get_suites()
        suite_filter = getattr(args, "suite", None)
        category_str = getattr(args, "category", None)
        tag_filter = getattr(args, "tag", None)

        category_enum = None
        if category_str:
            try:
                category_enum = TaskCategory(category_str)
            except ValueError:
                pass

        print("\nAvailable Benchmark Suites and Tasks:\n")
        total_matched = 0
        for s_name, tasks in suites.items():
            if suite_filter and suite_filter.lower() != s_name.lower():
                continue
            filtered = loader.filter_tasks(tasks, category=category_enum, tag=tag_filter)
            if not filtered:
                continue
            print(f"=== Suite: {s_name} ({len(filtered)} tasks) ===")
            for t in filtered:
                tags_str = f"[{', '.join(t.tags)}]" if t.tags else ""
                print(f"  • {t.id:<35} | {t.category.value:<12} | {t.title} {tags_str}")
                total_matched += 1
            print()

        if total_matched == 0:
            print("No benchmark tasks matched the specified filters.")
        return ExitCode.SUCCESS

    elif bench_cmd == "run":
        custom_file = getattr(args, "file", None)
        if custom_file:
            custom_path = Path(custom_file)
            if not custom_path.exists():
                print(f"[benchmark error] Custom task file not found: {custom_file}")
                return ExitCode.GENERAL_ERROR
            tasks = loader.load_from_json(custom_path)
        else:
            suite_name = getattr(args, "suite", "core") or "core"
            suites = loader.get_suites()
            if suite_name not in suites:
                print(
                    f"[benchmark error] Unknown benchmark suite: '{suite_name}'. Available: {list(suites.keys())}"
                )
                return ExitCode.GENERAL_ERROR
            tasks = suites[suite_name]

        # Apply filters
        task_id = getattr(args, "task", None)
        category_str = getattr(args, "category", None)
        tag_filter = getattr(args, "tag", None)
        category_enum = None
        if category_str:
            try:
                category_enum = TaskCategory(category_str)
            except ValueError:
                pass

        tasks = loader.filter_tasks(tasks, category=category_enum, tag=tag_filter, task_id=task_id)
        if not tasks:
            print("[benchmark] No tasks to execute after applying filters.")
            return ExitCode.SUCCESS

        model = getattr(args, "model", None) or config.openrouter.default_model
        print(f"\nStarting benchmark run on {len(tasks)} task(s) using model '{model}'...\n")

        runner = BenchmarkRunner(config=config, model=model)

        def _progress(idx: int, total: int, t: Any, res: Any) -> None:
            status = "PASS" if res.success else "FAIL"
            print(
                f"[{idx}/{total}] {t.id:<35} -> {status} ({res.latency_seconds:.2f}s, turns: {res.turns_count}, cost: ${res.cost_usd:.4f})"
            )

        results = runner.run_suite(tasks, progress_callback=_progress)

        fmt = getattr(args, "format", "table")
        if fmt == "table":
            output_text = ScorecardFormatter.render_table(
                results, title=f"Benchmark: {getattr(args, 'suite', 'custom')}"
            )
        elif fmt == "markdown":
            output_text = ScorecardFormatter.render_markdown_report(
                suite_name=getattr(args, "suite", "custom"), results=results
            )
        else:
            output_text = ScorecardFormatter.to_json(results)

        print("\n" + output_text)

        out_path_str = getattr(args, "output", None)
        if out_path_str:
            out_path = Path(out_path_str)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(output_text, encoding="utf-8")
            print(f"\nSaved benchmark scorecard to: {out_path.resolve()}")

        return ExitCode.SUCCESS

    return ExitCode.GENERAL_ERROR


def run_arena(args: argparse.Namespace, config: Config) -> int:
    """Handle `agentcli arena` subcommands."""
    from .arena.loader import TaskLoader
    from .arena.runner import ArenaRunner
    from .arena.scorecard import ScorecardFormatter

    loader = TaskLoader()
    arena_cmd = getattr(args, "arena_command", "")

    if arena_cmd == "compare":
        models_str = getattr(args, "models", "")
        models = [m.strip() for m in models_str.split(",") if m.strip()]
        if not models:
            print("[arena error] No models specified. Please pass --models <m1,m2,...>")
            return ExitCode.GENERAL_ERROR

        custom_file = getattr(args, "file", None)
        if custom_file:
            custom_path = Path(custom_file)
            if not custom_path.exists():
                print(f"[arena error] Custom task file not found: {custom_file}")
                return ExitCode.GENERAL_ERROR
            tasks = loader.load_from_json(custom_path)
        else:
            suite_name = getattr(args, "suite", "core") or "core"
            suites = loader.get_suites()
            if suite_name not in suites:
                print(
                    f"[arena error] Unknown benchmark suite: '{suite_name}'. Available: {list(suites.keys())}"
                )
                return ExitCode.GENERAL_ERROR
            tasks = suites[suite_name]

        print(
            f"\nRunning Arena comparison across {len(models)} model(s) on {len(tasks)} task(s)...\n"
        )

        arena_runner = ArenaRunner(config=config)

        def _arena_progress(model: str, idx: int, total: int, t: Any, res: Any) -> None:
            status = "PASS" if res.success else "FAIL"
            print(f"[{model}] [{idx}/{total}] {t.id:<30} -> {status} ({res.latency_seconds:.2f}s)")

        arena_results = arena_runner.run_comparison(
            tasks, models, progress_callback=_arena_progress
        )

        fmt = getattr(args, "format", "markdown")
        if fmt == "markdown" or fmt == "table":
            leaderboard_text = ScorecardFormatter.render_arena_leaderboard(arena_results)
        else:
            leaderboard_text = ScorecardFormatter.to_json(arena_results)

        print("\n" + leaderboard_text)

        out_path_str = getattr(args, "output", None)
        if out_path_str:
            out_path = Path(out_path_str)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(leaderboard_text, encoding="utf-8")
            print(f"Saved Arena leaderboard to: {out_path.resolve()}")

        return ExitCode.SUCCESS

    return ExitCode.GENERAL_ERROR


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    try:
        config = load_config(preset=getattr(args, "preset", None))
    except ConfigError as exc:
        logger.error(str(exc))
        return ExitCode.CONFIG_ERROR

    if getattr(args, "plugin", None):
        config.app.plugins.extend(args.plugin)

    if getattr(args, "no_agents_md", False):
        config.app.load_agents_md = False

    if getattr(args, "allow_write", False):
        config.subagents.allow_write = True

    if args.command == "mcp":
        from .agent.registry import ToolRegistry
        from .mcp import run_mcp
        from .policy import RunPolicy
        from .runtime import RunContext

        allow_write = getattr(args, "allow_write", False)
        allow_execution = getattr(args, "allow_execution", False)
        mcp_policy = RunPolicy(
            root=Path.cwd(),
            allow_write=allow_write,
            allow_execution=allow_execution,
        )
        context = RunContext(policy=mcp_policy)
        reg = ToolRegistry(config=config, context=context)
        for p in config.app.plugins:
            reg.load_plugin_file(p)
        return run_mcp(registry=reg)

    if args.command == "mesh":
        try:
            return asyncio.run(run_mesh(args, config))
        except KeyboardInterrupt:
            return ExitCode.USER_INTERRUPT
    if args.command == "search":
        try:
            return asyncio.run(run_search(args, config))
        except KeyboardInterrupt:
            return ExitCode.USER_INTERRUPT
    if args.command == "bench":
        try:
            return run_bench(args, config)
        except KeyboardInterrupt:
            return ExitCode.USER_INTERRUPT
    if args.command == "arena":
        try:
            return run_arena(args, config)
        except KeyboardInterrupt:
            return ExitCode.USER_INTERRUPT
    if args.command == "run":
        try:
            return asyncio.run(run_goal(args, config))
        except KeyboardInterrupt:
            return ExitCode.USER_INTERRUPT
    if args.command == "chat":
        try:
            return asyncio.run(run_chat(args, config))
        except KeyboardInterrupt:
            # Real SIGINT can surface here (e.g. delivered during async cleanup
            # on Windows) after the REPL already handled the first press.
            return ExitCode.USER_INTERRUPT
    if args.command == "tui":
        from .ui.tui_app import run_tui

        try:
            return asyncio.run(run_tui(args, config))
        except KeyboardInterrupt:
            return ExitCode.USER_INTERRUPT
    if args.command == "watch":
        from .watcher import run_watch

        try:
            return asyncio.run(run_watch(args, config))
        except KeyboardInterrupt:
            return ExitCode.USER_INTERRUPT
    if args.command == "sessions":
        return run_sessions(args, config)
    if args.command == "config":
        return run_config(args, config)

    parser.print_help()
    return ExitCode.GENERAL_ERROR


if __name__ == "__main__":
    sys.exit(main())
