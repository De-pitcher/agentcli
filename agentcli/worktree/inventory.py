"""Read-only governed inventory with fixed acquisition and owned process lifetimes."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..io_boundary import filesystem_request, query
from ..processes import run_process
from .manager import WorktreeManager, WorktreeMetadata

if TYPE_CHECKING:
    from ..policy import RunPolicy


def authorize_inventory(payload: dict[str, Any]) -> None:
    """Validate the governed contract before any resource acquisition."""
    from ..policy import PolicyDenied

    action = payload.get("action", "list")
    if set(payload) - {"action"} or not isinstance(action, str) or action.lower() != "list":
        raise PolicyDenied(
            "Governed worktree supports only list inventory without selectors or flags"
        )


def _local_absolute(raw: str) -> Path:
    """Validate a local absolute spelling without consulting the filesystem."""
    normalized = raw.replace("\\", "/") if os.name == "nt" else raw
    if not raw or "\0" in raw or raw.startswith("\\\\") or normalized.startswith("//"):
        raise ValueError("Alternate path namespaces are unsupported")
    parts = normalized.split("/")
    if any(part in {".", ".."} for part in parts):
        raise ValueError("Path traversal spellings are unsupported")
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError("An absolute path is required")
    if os.name == "nt":
        for part in path.parts[1:]:
            device = part.split(".", 1)[0].rstrip(" ").upper()
            if (
                part.endswith((" ", "."))
                or any(character in '<>:"|?*' or ord(character) < 32 for character in part)
                or device in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
                or re.fullmatch(r"(?:COM|LPT)[1-9¹²³]", device)
            ):
                raise ValueError("Alternate Windows file names are unsupported")
    return path


def _catalog_child(raw: str, base: Path) -> Path:
    path = _local_absolute(raw)
    if path.parent != base:
        raise ValueError("Inventory path is outside managed storage")
    return path


def resolve_git(policy: RunPolicy) -> str:
    """Resolve host Git in the owned helper without cwd or workspace executable search."""
    environment = policy.environment()
    search = next((value for key, value in environment.items() if key.upper() == "PATH"), "")
    name = "git.exe" if os.name == "nt" else "git"
    for entry in search.split(os.pathsep):
        try:
            directory = _local_absolute(entry)
            if directory.is_relative_to(policy.root):
                continue
            directory = directory.resolve(strict=True)
            if directory.is_relative_to(policy.root):
                continue
            executable = (directory / name).resolve(strict=True)
            if executable.is_relative_to(policy.root):
                continue
            if stat.S_ISREG(executable.stat().st_mode) and os.access(executable, os.X_OK):
                return str(executable)
        except (OSError, ValueError, RuntimeError):
            continue
    raise FileNotFoundError("A trusted absolute Git executable is unavailable")


def read_catalog(policy: RunPolicy) -> list[dict[str, str]]:
    """Run only in the owned helper; read the fixed workspace catalog without writes."""
    catalog_path = policy.path(".agentcli/worktrees/.worktrees.json")
    try:
        WorktreeManager._unredirected_path(catalog_path, regular_file=True)
    except FileNotFoundError:
        return []
    descriptor = os.open(
        catalog_path,
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Inventory requires a regular catalog")
        acquired = bytearray()
        while len(acquired) <= policy.max_file_bytes:
            chunk = os.read(descriptor, min(65536, policy.max_file_bytes + 1 - len(acquired)))
            if not chunk:
                break
            acquired.extend(chunk)
    finally:
        os.close(descriptor)
    if len(acquired) > policy.max_file_bytes:
        raise ValueError("Inventory catalog exceeds acquisition limit")
    catalog = json.loads(acquired, object_pairs_hook=WorktreeManager._unique_catalog_object)
    if not isinstance(catalog, dict):
        raise TypeError("Inventory catalog must be an object")
    base = policy.path(".agentcli/worktrees")
    names: set[str] = set()
    paths: set[Path] = set()
    records = []
    for branch, item in catalog.items():
        if not isinstance(item, dict):
            raise TypeError("Invalid inventory record")
        values = {
            "id": item.get("id", branch),
            "branch": item.get("branch", branch),
            "path": item.get("path"),
            "base_ref": item.get("base_ref", "HEAD"),
            "created_at": item.get("created_at", ""),
            "status": item.get("status", "active"),
            "commit_sha": item.get("commit_sha", ""),
        }
        if any(not isinstance(value, str) for value in values.values()):
            raise TypeError("Invalid inventory metadata type")
        if not branch or values["branch"] != branch or not values["id"] or not values["path"]:
            raise ValueError("Invalid inventory identity")
        metadata = WorktreeMetadata(**values)
        lexical = _catalog_child(metadata.path, policy.root / ".agentcli/worktrees")
        target = policy.path(lexical)
        if target.parent != base or target == policy.root:
            raise ValueError("Inventory path is outside managed storage")
        identities = {branch.lower(), metadata.id.lower()}
        if target in paths or names.intersection(identities):
            raise ValueError("Ambiguous inventory identity")
        paths.add(target)
        names.update(identities)
        try:
            verified = WorktreeManager._unredirected_path(target)
        except FileNotFoundError:
            continue
        if not verified.is_dir():
            raise ValueError("Inventory worktree is not a directory")
        metadata.path = str(verified)
        records.append(metadata.to_dict())
    return records


def _live_records(data: bytes) -> list[dict[str, str]]:
    if not data.endswith(b"\0\0"):
        raise ValueError("Incomplete Git inventory")
    result = []
    paths: set[str] = set()
    branches: set[str] = set()
    for block in os.fsdecode(data[:-2]).split("\0\0"):
        record: dict[str, str] = {}
        for field in block.split("\0"):
            key, _, value = field.partition(" ")
            if not key or key in record:
                raise ValueError("Ambiguous Git inventory")
            record[key] = value
        path = record.get("worktree", "")
        if (
            not path
            or not Path(path).is_absolute()
            or ("HEAD" not in record and "bare" not in record)
        ):
            raise ValueError("Invalid Git inventory")
        if "bare" not in record and (
            not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", record.get("HEAD", ""))
            or (("branch" in record) == ("detached" in record))
            or ("branch" in record and not record["branch"].startswith("refs/heads/"))
        ):
            raise ValueError("Invalid Git branch identity")
        if "branch" in record:
            if record["branch"] in branches:
                raise ValueError("Ambiguous Git branch identity")
            branches.add(record["branch"])
        identity = os.path.normcase(os.path.abspath(path))
        if identity in paths:
            raise ValueError("Ambiguous Git worktree path")
        paths.add(identity)
        result.append(record)
    return result


def _helper_records(value: Any, policy: RunPolicy) -> list[dict[str, str]]:
    """Validate the helper response before it can affect a published inventory."""
    fields = {"id", "branch", "path", "base_ref", "created_at", "status", "commit_sha"}
    if not isinstance(value, list):
        raise TypeError("Invalid inventory helper response")
    names: set[str] = set()
    paths: set[Path] = set()
    records: list[dict[str, str]] = []
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != fields
            or any(not isinstance(field, str) for field in item.values())
        ):
            raise ValueError("Invalid inventory helper record")
        path = _catalog_child(item["path"], policy.root / ".agentcli/worktrees")
        identities = {item["id"].lower(), item["branch"].lower()}
        if (
            not item["id"]
            or not item["branch"]
            or not path.is_absolute()
            or path.parent != policy.root / ".agentcli/worktrees"
            or path in paths
            or names.intersection(identities)
        ):
            raise ValueError("Invalid inventory helper identity")
        paths.add(path)
        names.update(identities)
        records.append(item)
    return records


async def list_inventory(policy: RunPolicy) -> dict[str, Any]:
    """Return only catalog-backed live worktrees, with no partial or truncated result."""
    try:
        catalog = _helper_records(
            await query(filesystem_request("worktree_catalog", policy), policy), policy
        )
        if not catalog:
            return {"worktrees": [], "total": 0}
        raw_git = await query(filesystem_request("worktree_git", policy), policy)
        if not isinstance(raw_git, str):
            raise TypeError("Invalid Git helper response")
        executable = _local_absolute(raw_git)
        if executable.is_relative_to(policy.root):
            raise ValueError("Workspace executables are not trusted Git")
        git = str(executable)
        prefix = await run_process([git, "rev-parse", "--show-prefix"], policy, cwd=policy.root)
        if prefix.returncode or prefix.truncated or prefix.stdout not in {b"\n", b"\r\n"}:
            raise ValueError("Inventory workspace must be the Git repository root")
        output = await run_process(
            [git, "worktree", "list", "--porcelain", "-z"], policy, cwd=policy.root
        )
        if output.returncode or output.truncated:
            raise ValueError("Git inventory failed or exceeded acquisition limit")
        live = _live_records(output.stdout)
        live_paths = {
            os.path.normcase(os.path.abspath(record["worktree"])): record for record in live[1:]
        }
        selected = []
        for item in catalog:
            ref = f"refs/heads/{item['branch']}"
            record = live_paths.get(os.path.normcase(item["path"]))
            if (
                record
                and record.get("branch") == ref
                and not any(flag in record for flag in ("detached", "bare", "prunable"))
            ):
                selected.append(item)
        selected.sort(key=lambda item: item["created_at"], reverse=True)
        result = {"worktrees": selected, "total": len(selected)}
        if len(json.dumps(result).encode("utf-8")) > policy.max_output_bytes:
            raise ValueError("Inventory result exceeds output limit")
        return result
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        raise ValueError(
            "Worktree inventory unavailable or exceeds its authorized limits"
        ) from None
