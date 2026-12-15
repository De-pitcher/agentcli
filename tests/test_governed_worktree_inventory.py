"""Compatibility and read-only contracts for governed worktree inventory."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from agentcli.agent.registry import ToolRegistry
from agentcli.mcp import MCPServer
from agentcli.policy import PolicyDenied, RunPolicy
from agentcli.processes import ProcessOutput
from agentcli.runtime import RunContext
from agentcli.subagents.base import SubAgentTask, SubAgentType
from agentcli.subagents.worktree import WorktreeAgent
from agentcli.tools_schema import TOOL_DEFINITIONS
from agentcli.worktree.manager import WorktreeManager, WorktreeMetadata


def worktree_task(payload: dict[str, object]) -> SubAgentTask:
    return SubAgentTask(agent_type=SubAgentType.WORKTREE, payload=payload)


def legacy_manager(path: Path) -> WorktreeManager:
    metadata = WorktreeMetadata("managed-id", "feature/managed", str(path))
    stub = SimpleNamespace(
        policy=None,
        list_worktrees=Mock(return_value=[metadata]),
        create_worktree=Mock(return_value=metadata),
        get_worktree_status=Mock(return_value={"dirty": False}),
        remove_worktree=Mock(return_value=True),
        compute_diff=Mock(return_value="diff"),
        merge_worktree=Mock(return_value={"success": True}),
        prune_all=Mock(return_value=0),
    )
    return cast(WorktreeManager, stub)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"action": "list"}, {"action": "LIST"}])
async def test_unmanaged_list_preserves_metadata_and_envelope(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    manager = legacy_manager(tmp_path)
    result = await WorktreeAgent(manager=manager).run(worktree_task(payload))

    assert result.success is True
    assert result.output == {"worktrees": [manager.list_worktrees()[0].to_dict()], "total": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["remove", "delete", "discard"])
async def test_unmanaged_removal_aliases_preserve_legacy_contract(
    tmp_path: Path, action: str
) -> None:
    manager = legacy_manager(tmp_path)
    result = await WorktreeAgent(manager=manager).run(
        worktree_task({"action": action, "name": "feature/managed"})
    )

    assert result.success is True
    assert result.output == {"removed": True, "branch": "feature/managed"}
    cast(Mock, manager.remove_worktree).assert_called_once_with(
        branch_or_id="feature/managed", force=True, delete_branch=False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"action": "list"}, {"action": "LIST"}])
async def test_governed_absent_inventory_does_not_create_storage(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    context = RunContext(policy=RunPolicy(root=tmp_path))
    registry = ToolRegistry(context=context)
    try:
        result = await registry.execute("worktree", payload)
        assert result.success is True, result.error
        assert result.output == {"worktrees": [], "total": 0}
        assert list(tmp_path.iterdir()) == []
    finally:
        await context.aclose()


@pytest.mark.asyncio
async def test_policy_bound_constructor_never_constructs_legacy_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructor = Mock(side_effect=AssertionError("Legacy manager must not be constructed"))
    monkeypatch.setattr("agentcli.subagents.worktree.WorktreeManager", constructor)
    agent = WorktreeAgent(config={"policy": RunPolicy(root=tmp_path)})

    result = await agent.run(worktree_task({}))

    assert result.success is True, result.error
    assert result.output == {"worktrees": [], "total": 0}
    constructor.assert_not_called()


DENIED_PAYLOADS: list[dict[str, object]] = [
    dict[str, object](action=action, branch="feature/managed")
    for action in (
        "create",
        "add",
        "new",
        "status",
        "info",
        "diff",
        "merge",
        "apply",
        "discard",
        "remove",
        "delete",
        "prune",
        "unknown",
    )
]
DENIED_PAYLOADS.extend(
    [
        {"force": False},
        {"force": True},
        {"delete_branch": False},
        {"delete_branch": True},
        {"action": "list", "operation": "remove"},
        {"action": "list", "operation": "list"},
        {"action": "list", "branch": "feature/managed"},
        {"action": "list", "name": "feature/managed"},
        {"action": "list", "path": "."},
        {"action": None},
    ]
)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", DENIED_PAYLOADS)
async def test_elevated_governed_calls_deny_before_legacy_methods(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    manager = legacy_manager(tmp_path)
    agent = WorktreeAgent(manager=manager)
    policy = RunPolicy(root=tmp_path, allow_write=True, allow_execution=True, allow_discard=True)
    with policy.activate():
        result = await agent.run(worktree_task(payload))

    assert result.success is False
    assert result.error
    for value in vars(manager).values():
        if isinstance(value, Mock):
            value.assert_not_called()


@pytest.mark.parametrize("payload", DENIED_PAYLOADS)
def test_policy_denies_worktree_noninventory_even_when_elevated(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    policy = RunPolicy(root=tmp_path, allow_write=True, allow_execution=True, allow_discard=True)
    with pytest.raises((PolicyDenied, TypeError)):
        policy.authorize("worktree", payload)


@pytest.mark.asyncio
async def test_mcp_and_native_advertise_the_same_list_only_contract(tmp_path: Path) -> None:
    context = RunContext(policy=RunPolicy(root=tmp_path))
    registry = ToolRegistry(context=context)
    server = MCPServer(registry=registry)
    try:
        response = await server._handle_request_impl(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert response is not None
        definition = next(
            item for item in response["result"]["tools"] if item["name"] == "worktree"
        )
        native = TOOL_DEFINITIONS["worktree"]["function"]
        assert definition["inputSchema"] == native["parameters"]
        assert native["parameters"]["properties"]["action"]["enum"] == ["list"]
        assert native["parameters"].get("required", []) == []
        assert native["parameters"]["additionalProperties"] is False
        result = await server._handle_request_impl(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "worktree", "arguments": {}},
            }
        )
        assert result is not None and result["result"]["isError"] is False
        assert json.loads(result["result"]["content"][0]["text"]) == {"worktrees": [], "total": 0}
    finally:
        await server.aclose()
        await context.aclose()


@pytest.mark.parametrize("action", ["list", "create", "add", "remove", "delete", "discard"])
def test_workspace_worktree_is_explicitly_blocked(tmp_path: Path, action: str) -> None:
    policy = RunPolicy(root=tmp_path, allow_write=True, allow_execution=True, allow_discard=True)
    with pytest.raises(PolicyDenied):
        policy.authorize("workspace", {"operation": "git_worktree", "action": action})


@pytest.fixture
def inventory_repo(tmp_path: Path) -> tuple[Path, WorktreeMetadata]:
    root = tmp_path / "inventory 漢字 repo"
    root.mkdir()
    for args in (
        ["init", "-b", "main"],
        ["config", "user.name", "Inventory Test"],
        ["config", "user.email", "inventory@example.invalid"],
        ["commit", "--allow-empty", "-m", "initial"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    metadata = WorktreeManager(root).create_worktree("feature/managed", custom_id="inventory-id")
    return root, metadata


async def governed_call(policy: RunPolicy, payload: dict[str, object] | None = None):
    context = RunContext(policy=policy)
    try:
        return await ToolRegistry(context=context).execute("worktree", payload or {})
    finally:
        await context.aclose()


@pytest.mark.asyncio
async def test_real_native_and_mcp_inventory_is_scoped_and_read_only(
    inventory_repo: tuple[Path, WorktreeMetadata],
) -> None:
    root, metadata = inventory_repo
    unrelated = WorktreeManager(root, "unrelated trees").create_worktree("unrelated/private")
    catalog = root / ".agentcli/worktrees/.worktrees.json"
    stored = json.loads(catalog.read_text(encoding="utf-8"))
    stored[metadata.branch]["future_private_field"] = "synthetic-unknown-field"
    catalog.write_text(json.dumps(stored), encoding="utf-8")
    original = catalog.read_bytes()
    expected = {"worktrees": [metadata.to_dict()], "total": 1}
    result = await governed_call(RunPolicy(root=root))
    assert result.success is True, result.error
    assert result.output == expected
    assert unrelated.path not in json.dumps(result.output)
    assert "synthetic-unknown-field" not in json.dumps(result.output)
    context = RunContext(policy=RunPolicy(root=root))
    server = MCPServer(registry=ToolRegistry(context=context))
    try:
        response = await server._handle_request_impl(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "worktree", "arguments": {"action": "list"}},
            }
        )
        assert response is not None
        assert response["result"]["isError"] is False
        assert json.loads(response["result"]["content"][0]["text"]) == expected
    finally:
        await server.aclose()
        await context.aclose()
    assert catalog.read_bytes() == original
    assert Path(metadata.path).is_dir()
    assert Path(unrelated.path).is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", DENIED_PAYLOADS)
async def test_registry_and_mcp_deny_before_factory(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    policy = RunPolicy(root=tmp_path, allow_write=True, allow_execution=True, allow_discard=True)
    context = RunContext(policy=policy)
    registry = ToolRegistry(context=context)
    factory = Mock(side_effect=AssertionError("Rejected request reached factory"))
    registry._factories["worktree"] = factory
    server = MCPServer(registry=registry)
    try:
        native = await registry.execute("worktree", payload)
        assert native.success is False
        response = await server._handle_request_impl(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "worktree", "arguments": payload},
            }
        )
        assert response is not None and response["result"]["isError"] is True
        factory.assert_not_called()
        assert list(tmp_path.iterdir()) == []
    finally:
        await server.aclose()
        await context.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["json", "array", "null", "duplicate-id", "outside", "malformed-type", "oversize"]
)
async def test_invalid_catalog_fails_without_git_or_partial_data(
    inventory_repo: tuple[Path, WorktreeMetadata], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    root, metadata = inventory_repo
    catalog = root / ".agentcli/worktrees/.worktrees.json"
    data: object = {metadata.branch: metadata.to_dict()}
    if change == "array":
        data = []
    elif change == "null":
        data = {metadata.branch: None}
    elif change == "duplicate-id":
        data = {
            metadata.branch: metadata.to_dict(),
            "other": dict(
                metadata.to_dict(), branch="other", path=str(root / ".agentcli/worktrees/other")
            ),
        }
    elif change == "outside":
        data = {
            metadata.branch: dict(metadata.to_dict(), path=str(root.parent / "private-outside"))
        }
    elif change == "malformed-type":
        data = {metadata.branch: dict(metadata.to_dict(), status={"private": "do not leak"})}
    raw = b"not-json" if change == "json" else json.dumps(data).encode()
    catalog.write_bytes(raw)
    processes = AsyncMock(side_effect=AssertionError("Invalid catalog reached Git"))
    monkeypatch.setattr("agentcli.worktree.inventory.run_process", processes)
    policy = RunPolicy(root=root, max_file_bytes=len(raw) - 1 if change == "oversize" else 1048576)

    result = await governed_call(policy)

    assert result.success is False
    assert result.output is None
    assert "private-outside" not in (result.error or "")
    assert "do not leak" not in (result.error or "")
    assert catalog.read_bytes() == raw
    processes.assert_not_called()


@pytest.mark.asyncio
async def test_nested_workspace_does_not_query_parent_inventory(
    inventory_repo: tuple[Path, WorktreeMetadata], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentcli.worktree import inventory

    root, _ = inventory_repo
    nested = root / "nested"
    nested.mkdir()
    base = nested / ".agentcli/worktrees"
    target = base / "nested-target"
    target.mkdir(parents=True)
    metadata = WorktreeMetadata("nested-id", "feature/managed", str(target))
    (base / ".worktrees.json").write_text(
        json.dumps({metadata.branch: metadata.to_dict()}), encoding="utf-8"
    )
    real_run = inventory.run_process
    calls: list[list[str] | str] = []

    async def observed_run(args, policy, **kwargs):
        calls.append(args)
        return await real_run(args, policy, **kwargs)

    monkeypatch.setattr(inventory, "run_process", observed_run)
    result = await governed_call(RunPolicy(root=nested))

    assert result.success is False
    assert len(calls) == 1
    assert isinstance(calls[0], list)
    assert Path(calls[0][0]).is_absolute()
    assert calls[0][1:] == ["rev-parse", "--show-prefix"]
    assert result.output is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["nonzero", "truncated", "incomplete", "duplicate-path", "duplicate-branch", "invalid-head"],
)
async def test_git_failure_and_ambiguous_inventory_never_return_partial_data(
    inventory_repo: tuple[Path, WorktreeMetadata], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root, metadata = inventory_repo
    primary = f"worktree {root}\0HEAD {'b' * 40}\0branch refs/heads/main\0\0"
    target = f"worktree {metadata.path}\0HEAD {'a' * 40}\0branch refs/heads/{metadata.branch}\0\0"
    raw = os.fsencode(primary + target)
    if failure == "incomplete":
        raw = raw[:-1]
    elif failure == "duplicate-path":
        raw += os.fsencode(target)
    elif failure == "duplicate-branch":
        raw += os.fsencode(target.replace(metadata.path, str(root / "private-unrelated")))
    elif failure == "invalid-head":
        raw = raw.replace(b"a" * 40, b"private-invalid-head")
    outputs = [
        ProcessOutput(0, b"\n", b"", False),
        ProcessOutput(
            1 if failure == "nonzero" else 0, raw, b"private stderr canary", failure == "truncated"
        ),
    ]
    process = AsyncMock(side_effect=outputs)
    monkeypatch.setattr("agentcli.worktree.inventory.run_process", process)

    result = await governed_call(RunPolicy(root=root))

    assert result.success is False
    assert result.output is None
    assert "private" not in (result.error or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [64, 512])
async def test_inventory_output_bounds_fail_closed(
    inventory_repo: tuple[Path, WorktreeMetadata], limit: int
) -> None:
    root, metadata = inventory_repo
    catalog = root / ".agentcli/worktrees/.worktrees.json"
    catalog.write_text(
        json.dumps({metadata.branch: dict(metadata.to_dict(), base_ref="x" * 2048)}),
        encoding="utf-8",
    )
    original = catalog.read_bytes()

    result = await governed_call(RunPolicy(root=root, max_output_bytes=limit))

    assert result.success is False
    assert result.output is None
    assert catalog.read_bytes() == original


@pytest.mark.parametrize("kind", ["link", "junction", "fifo", "ancestor-link", "ancestor-junction"])
def test_catalog_special_file_or_redirection_never_opens(
    inventory_repo: tuple[Path, WorktreeMetadata], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from agentcli import io_boundary
    from agentcli.worktree.inventory import read_catalog

    root, _ = inventory_repo
    catalog = root / ".agentcli/worktrees/.worktrees.json"
    redirected = catalog.parent if kind.startswith("ancestor-") else catalog
    original_stat = Path.lstat
    opened = Mock(side_effect=AssertionError("Unsupported catalog was opened"))

    def special_stat(path: Path):
        if path == redirected:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK
                if kind.endswith("link")
                else stat.S_IFIFO
                if kind == "fifo"
                else stat.S_IFREG,
                st_file_attributes=0x400 if kind.endswith("junction") else 0,
            )
        return original_stat(path)

    monkeypatch.setattr(io_boundary, "in_worker", True)
    monkeypatch.setattr(Path, "lstat", special_stat)
    monkeypatch.setattr("os.open", opened)
    with pytest.raises((ValueError, PolicyDenied)):
        read_catalog(RunPolicy(root=root))
    opened.assert_not_called()


@pytest.mark.parametrize("kind", ["outside", "traversal", "dot", "unc", "namespace", "device"])
def test_untrusted_catalog_path_is_rejected_before_any_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from agentcli import io_boundary
    from agentcli.worktree.inventory import read_catalog

    root = tmp_path / "workspace"
    base = root / ".agentcli/worktrees"
    base.mkdir(parents=True)
    raw = {
        "outside": str(tmp_path / "never-probe-outside"),
        "traversal": str(base) + os.sep + ".." + os.sep + "worktrees" + os.sep + "topic",
        "dot": str(base) + os.sep + "." + os.sep + "topic",
        "unc": "//inventory.invalid/share/topic",
        "namespace": r"\\?\C:\never-probe\topic",
        "device": r"\\.\pipe\never-probe",
    }[kind]
    metadata = WorktreeMetadata("inventory-id", "topic", raw)
    (base / ".worktrees.json").write_text(
        json.dumps({"topic": metadata.to_dict()}), encoding="utf-8"
    )
    original_path = RunPolicy.path
    probes: list[str] = []

    def observed_path(self: RunPolicy, value: str | Path, *, write: bool = False) -> Path:
        if str(value) == raw:
            probes.append(raw)
            raise AssertionError("Untrusted metadata reached filesystem policy inspection")
        return original_path(self, value, write=write)

    monkeypatch.setattr(io_boundary, "in_worker", True)
    monkeypatch.setattr(RunPolicy, "path", observed_path)
    with pytest.raises((ValueError, PolicyDenied)):
        read_catalog(RunPolicy(root=root))
    assert probes == []


@pytest.mark.parametrize("name", ["topic:stream", "topic.", "CONIN$", "CON .txt"])
def test_windows_reserved_paths_do_not_depend_on_newer_library_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    from agentcli.worktree import inventory

    # Simulate Windows spelling checks with the less complete legacy API on every host.
    # Replacing this module binding leaves pathlib's actual host implementation intact.
    monkeypatch.setattr(
        inventory,
        "os",
        SimpleNamespace(name="nt", path=SimpleNamespace(isreserved=lambda _raw: False)),
    )
    with pytest.raises(ValueError):
        inventory._local_absolute(str(tmp_path / name))


@pytest.mark.parametrize(
    "raw",
    [
        r"\/inventory.invalid/share",
        r"/\inventory.invalid/share",
        r"\/?/C:/untrusted",
        r"/\./pipe/untrusted",
    ],
)
def test_windows_mixed_namespace_prefixes_are_rejected_before_inspection(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    from agentcli.worktree import inventory

    inspection = Mock(side_effect=AssertionError("Mixed namespace reached path inspection"))
    monkeypatch.setattr(inventory, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(Path, "is_absolute", inspection)
    with pytest.raises(ValueError):
        inventory._local_absolute(raw)
    inspection.assert_not_called()


@pytest.mark.asyncio
async def test_inventory_dispatches_only_the_resolved_absolute_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentcli.worktree import inventory

    root = tmp_path / "workspace"
    metadata = WorktreeMetadata("inventory-id", "topic", str(root / ".agentcli/worktrees/topic"))
    executable = tmp_path / "trusted" / ("git.exe" if os.name == "nt" else "git")
    helper_calls: list[str] = []

    async def helper(request, policy):
        helper_calls.append(request["operation"])
        if request["operation"] == "worktree_catalog":
            return [metadata.to_dict()]
        assert request["operation"] == "worktree_git"
        return str(executable)

    listing = os.fsencode(
        f"worktree {root}\0HEAD {'b' * 40}\0branch refs/heads/main\0\0"
        f"worktree {metadata.path}\0HEAD {'a' * 40}\0branch refs/heads/topic\0\0"
    )
    process = AsyncMock(
        side_effect=[ProcessOutput(0, b"\n", b"", False), ProcessOutput(0, listing, b"", False)]
    )
    monkeypatch.setattr(inventory, "query", helper)
    monkeypatch.setattr(inventory, "run_process", process)

    result = await inventory.list_inventory(RunPolicy(root=root))

    assert result == {"worktrees": [metadata.to_dict()], "total": 1}
    assert helper_calls == ["worktree_catalog", "worktree_git"]
    assert process.call_args_list[0].args[0] == [str(executable), "rev-parse", "--show-prefix"]
    assert process.call_args_list[1].args[0] == [
        str(executable),
        "worktree",
        "list",
        "--porcelain",
        "-z",
    ]
    assert all(call.kwargs["cwd"] == root for call in process.call_args_list)


def test_git_resolution_ignores_relative_and_workspace_search_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentcli.worktree.inventory import resolve_git

    workspace = tmp_path / "workspace"
    trusted = tmp_path / "trusted git installation"
    workspace.mkdir()
    trusted.mkdir()
    name = "git.exe" if os.name == "nt" else "git"
    executable = trusted / name
    executable.write_bytes(b"inert test file; never executed")
    executable.chmod(0o755)
    (workspace / name).write_bytes(b"inert workspace file; never executed")
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "relative", str(workspace), str(trusted)]))
    original_resolve = Path.resolve
    probes: list[Path] = []

    def checked_resolve(path: Path, strict: bool = False) -> Path:
        if path.is_relative_to(workspace):
            probes.append(path)
            raise AssertionError("Workspace search path was inspected")
        return original_resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", checked_resolve)

    assert resolve_git(RunPolicy(root=workspace)) == str(executable)
    assert probes == []


@pytest.mark.parametrize("redirect", ["directory", "executable"])
def test_git_resolution_rejects_resolved_workspace_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, redirect: str
) -> None:
    from agentcli.worktree.inventory import resolve_git

    workspace = tmp_path / "workspace"
    trusted_alias = tmp_path / "trusted alias"
    workspace.mkdir()
    trusted_alias.mkdir()
    name = "git.exe" if os.name == "nt" else "git"
    original_resolve = Path.resolve
    original_stat = Path.stat
    stat_probes: list[Path] = []

    def redirected_resolve(path: Path, strict: bool = False) -> Path:
        if redirect == "directory" and path == trusted_alias:
            return workspace
        if redirect == "executable" and path == trusted_alias / name:
            return workspace / name
        return original_resolve(path, strict=strict)

    def checked_stat(path: Path, **kwargs):
        if path.is_relative_to(workspace):
            stat_probes.append(path)
            raise AssertionError("Resolved workspace executable was inspected")
        return original_stat(path, **kwargs)

    monkeypatch.setenv("PATH", str(trusted_alias))
    monkeypatch.setattr(Path, "resolve", redirected_resolve)
    monkeypatch.setattr(Path, "stat", checked_stat)
    with pytest.raises(FileNotFoundError):
        resolve_git(RunPolicy(root=workspace))
    assert stat_probes == []


@pytest.mark.parametrize("search", ["", ".", "relative", "//inventory.invalid/git"])
def test_git_resolution_has_no_current_directory_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, search: str
) -> None:
    from agentcli.worktree.inventory import resolve_git

    name = "git.exe" if os.name == "nt" else "git"
    (tmp_path / name).write_bytes(b"inert; never executed")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", search)
    resolve = Mock(side_effect=AssertionError("Unsafe search path was inspected"))
    monkeypatch.setattr(Path, "resolve", resolve)

    with pytest.raises(FileNotFoundError):
        resolve_git(RunPolicy(root=tmp_path))
    resolve.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["type", "relative", "workspace", "namespace"])
async def test_unsafe_git_helper_response_never_dispatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from agentcli.worktree import inventory

    metadata = WorktreeMetadata(
        "inventory-id", "topic", str(tmp_path / ".agentcli/worktrees/topic")
    )
    response: object = {
        "type": {},
        "relative": "git",
        "workspace": str(tmp_path / "git.exe"),
        "namespace": r"\\?\C:\untrusted\git.exe",
    }[kind]

    async def helper(request, policy):
        return [metadata.to_dict()] if request["operation"] == "worktree_catalog" else response

    process = AsyncMock(side_effect=AssertionError("Unsafe executable response was dispatched"))
    monkeypatch.setattr(inventory, "query", helper)
    monkeypatch.setattr(inventory, "run_process", process)
    with pytest.raises(ValueError, match="Worktree inventory unavailable"):
        await inventory.list_inventory(RunPolicy(root=tmp_path))
    process.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cancel", "deadline"])
async def test_inventory_owns_and_stops_its_git_process(
    inventory_repo: tuple[Path, WorktreeMetadata], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from agentcli import processes
    from agentcli.worktree import inventory

    root, _ = inventory_repo
    marker = root / "owned-process-ready"
    process_ref: list[asyncio.subprocess.Process] = []
    original_spawn = asyncio.create_subprocess_exec
    real_run = processes.run_process

    async def observed_spawn(*args, **kwargs):
        process = await original_spawn(*args, **kwargs)
        if "-c" in args:
            process_ref.append(process)
        return process

    async def fixed_git(args, policy, **kwargs):
        assert kwargs["cwd"] == root
        assert "OPENROUTER_API_KEY" not in policy.environment()
        assert Path(args[0]).is_absolute()
        assert not Path(args[0]).is_relative_to(root)
        if args[1:] == ["rev-parse", "--show-prefix"]:
            return await real_run(args, policy, **kwargs)
        assert args[1:] == ["worktree", "list", "--porcelain", "-z"]
        code = (
            "import os,sys,time; from pathlib import Path; "
            "p=Path(sys.argv[1]); t=p.with_suffix('.tmp'); "
            "t.write_text(str(os.getpid())); t.replace(p); time.sleep(60)"
        )
        return await real_run([sys.executable, "-I", "-c", code, str(marker)], policy, **kwargs)

    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-inventory-canary")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", observed_spawn)
    monkeypatch.setattr(inventory, "run_process", fixed_git)
    policy = RunPolicy(root=root, timeout_seconds=3 if mode == "deadline" else 10)
    operation = asyncio.create_task(governed_call(policy))
    try:
        async with asyncio.timeout(2):
            while not marker.exists():
                await asyncio.sleep(0.01)
        assert process_ref and process_ref[0].returncode is None
        if mode == "cancel":
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(operation, 5)
        else:
            result = await asyncio.wait_for(operation, 5)
            assert result.success is False
            assert result.output is None
        assert process_ref[0].returncode is not None
    finally:
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        for process in process_ref:
            if process.returncode is None:
                process.kill()
                await process.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["shape", "fields", "path", "duplicate"])
async def test_malformed_helper_response_never_reaches_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    record = WorktreeMetadata(
        "inventory-id", "topic", str(tmp_path / ".agentcli/worktrees/topic")
    ).to_dict()
    response: object = [record]
    if change == "shape":
        response = {"private": "unexpected response"}
    elif change == "fields":
        response = [dict(record, private="must not leak")]
    elif change == "path":
        response = [dict(record, path=str(tmp_path.parent / "private-unrelated"))]
    else:
        response = [record, dict(record)]
    monkeypatch.setattr("agentcli.worktree.inventory.query", AsyncMock(return_value=response))
    process = AsyncMock(side_effect=AssertionError("Invalid response reached Git"))
    monkeypatch.setattr("agentcli.worktree.inventory.run_process", process)

    result = await governed_call(RunPolicy(root=tmp_path))

    assert result.success is False
    assert result.output is None
    assert "private" not in (result.error or "")
    process.assert_not_called()
