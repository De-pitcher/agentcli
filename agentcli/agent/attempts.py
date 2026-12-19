"""Private, invocation-scoped admission for potentially repeatable tool effects."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shlex
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from ..contracts import ToolSpec


class RepeatRefused(Exception):
    """An operation has already been admitted, or admission is unavailable."""


active_attempts: ContextVar[AttemptLedger | None] = ContextVar("active_attempts", default=None)


class AttemptLedger:
    def __init__(self, limit: int = 1024) -> None:
        self.limit = limit
        self._keys: set[bytes] = set()
        self.refusal: str | None = None
        self._closed = False

    def close(self) -> None:
        self._closed = True

    def _reject(self) -> None:
        self.refusal = "Operation repeat safety could not be established."
        raise RepeatRefused(self.refusal)

    def _bounded(self, value: Any) -> None:
        remaining = [4096, 1048576]

        def visit(item: Any, depth: int) -> None:
            remaining[0] -= 1
            if depth > 24 or remaining[0] < 0:
                self._reject()
            if type(item) is str:
                if len(item) > remaining[1]:
                    self._reject()
                try:
                    remaining[1] -= len(item.encode("utf-8"))
                except UnicodeError:
                    self._reject()
            elif type(item) is dict:
                for key, entry in item.items():
                    if type(key) is not str:
                        self._reject()
                    visit(key, depth + 1)
                    visit(entry, depth + 1)
            elif type(item) is list:
                for entry in item:
                    visit(entry, depth + 1)
            elif item is None or type(item) is bool:
                remaining[1] -= 5
            elif type(item) is int:
                if item.bit_length() > 256:
                    self._reject()
                remaining[1] -= 80
            elif type(item) is float and math.isfinite(item):
                remaining[1] -= 32
            else:
                self._reject()
            if remaining[1] < 0:
                self._reject()

        visit(value, 0)

    def admit(
        self,
        spec: ToolSpec,
        payload: dict[str, Any],
        root: Path | None = None,
        *,
        injected: bool = False,
        trusted_builtin: bool = True,
        diagnostics_cwd: str | Path | None = None,
    ) -> None:
        if self.refusal is not None:
            raise RepeatRefused(self.refusal)
        if self._closed:
            self._reject()
        self._bounded(payload)
        normalized = spec.canonical(payload)
        op = spec.operation(normalized)
        if spec.name == "file_ops":
            op = op.strip()
            normalized["operation"] = op
        observations = {
            "file_ops": {"read", "list", "exists", "stat"},
            "task_manager": {"list", "status", "logs"},
            "worktree": {"list"},
            "workspace": {"git_status", "git_diff", "git_log", "list_tree"},
        }
        if spec.effect == "observation" or (
            spec.builtin
            and trusted_builtin
            and (
                op in observations.get(spec.name, set())
                or (spec.name == "diagnostics_check" and not normalized.get("command"))
                or spec.name in {"code_analyzer", "web_search", "grep_search", "web_fetch"}
            )
        ):
            return
        normalized = {
            key: value
            for key, value in normalized.items()
            if not spec.builtin
            or key
            not in {"model", "models", "timeout", "timeout_seconds", "max_output_bytes", "tail"}
        }
        if spec.name == "file_ops":
            fields = {"operation", "path"}
            if op in {"write", "create", "append"}:
                fields |= {"content", "encoding"}
            normalized = {key: value for key, value in normalized.items() if key in fields}
            if op == "append":
                normalized.setdefault("content", "")
                normalized.setdefault("encoding", "utf-8")
            if op in {"write", "create"}:
                normalized["operation"] = "write"
                normalized.setdefault("content", "")
                normalized.setdefault("encoding", "utf-8")
            if op in {"write", "create", "append"}:
                try:
                    normalized["content"] = (
                        normalized["content"].encode(normalized["encoding"]).hex()
                    )
                except (LookupError, UnicodeError):
                    self._reject()
                normalized.pop("encoding", None)
            if isinstance(normalized.get("path"), str):
                path = Path(normalized["path"])
                normalized["path"] = os.path.normcase(
                    os.path.abspath(root / path if root is not None else path)
                )
        if spec.name == "task_manager":
            task_fields = {
                "run": {"action", "command", "cwd"},
                "send_input": {"action", "task_id", "input"},
                "kill": {"action", "task_id"},
            }.get(op)
            if task_fields is not None:
                normalized = {key: value for key, value in normalized.items() if key in task_fields}
            if op == "run":
                cwd = Path(normalized.get("cwd") or root or Path.cwd())
                normalized["cwd"] = os.path.normcase(
                    os.path.abspath(root / cwd if root is not None else cwd)
                )
            elif op == "send_input":
                try:
                    normalized["input"] = (
                        (normalized.get("input", "").rstrip("\n") + "\n").encode("utf-8").hex()
                    )
                except UnicodeError:
                    self._reject()
        if spec.name in {"shell_execution", "task_manager"} and (
            spec.name == "shell_execution" or op == "run"
        ):
            command = normalized.get("command", "")
            parts = shlex.split(
                command.strip() if spec.name == "shell_execution" else command,
                posix=os.name != "nt",
            )
            if os.name == "nt":
                if spec.name == "task_manager":
                    parts = [part.strip('"') for part in parts]
                else:
                    parts = [
                        part[1:-1]
                        if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'"
                        else part
                        for part in parts
                    ]
            normalized["command"] = parts
            if spec.name == "shell_execution":
                cwd = Path(normalized.get("working_dir") or root or Path.cwd())
                normalized["working_dir"] = os.path.normcase(
                    os.path.abspath(root / cwd if root is not None else cwd)
                )
        if spec.name == "diagnostics_check" and normalized.get("command"):
            cwd = Path(
                normalized.get("cwd")
                or normalized.get("working_dir")
                or diagnostics_cwd
                or Path.cwd()
            )
            normalized = {
                "command": normalized["command"],
                "cwd": os.path.normcase(os.path.abspath(cwd)),
            }
        try:
            serialized = json.dumps(
                [injected, spec.name, normalized],
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            if len(serialized) > 1048576:
                raise ValueError("oversize")
            key = hashlib.sha256(serialized.encode("utf-8")).digest()
        except (TypeError, ValueError, RecursionError):
            self.refusal = "Operation repeat safety could not be established."
            raise RepeatRefused(self.refusal) from None
        if key in self._keys or len(self._keys) >= self.limit:
            self.refusal = (
                "Operation refused to prevent repeat execution; prior outcome may be uncertain."
            )
            raise RepeatRefused(self.refusal)
        self._keys.add(key)
