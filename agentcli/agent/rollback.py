"""Agent Auto-Healing & File Rollback Manager (Phase 36).

Provides transactional filesystem snapshots, automatic rollbacks when loops
or critical drift occur, and recovery prompt synthesis for resilient self-healing.
"""

from __future__ import annotations

import logging
import os
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .checkpoints import MAX_SNAPSHOT_FILE_BYTES, FileSnapshot
from .drift_detector import DriftReport

logger = logging.getLogger(__name__)

MAX_HEALING_SNAPSHOTS = 20


def _is_reparse_or_symlink(info: os.stat_result) -> bool:
    """Return True if *info* describes a symlink or Windows reparse point."""
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & reparse_flag
    )


@dataclass
class HealingSnapshot:
    """Snapshot of files captured prior to a risky or mutative agent action."""

    id: str
    iteration: int
    description: str
    timestamp: float = field(default_factory=time.time)
    files: dict[str, FileSnapshot] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


class AutoHealingManager:
    """Orchestrates automatic snapshot capture, rollbacks, and recovery prompts."""

    def __init__(
        self,
        root_dir: Path | str = ".",
        max_snapshots: int = MAX_HEALING_SNAPSHOTS,
        enabled: bool = True,
    ) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.max_snapshots = max_snapshots
        self._enabled = enabled
        self._snapshots: list[HealingSnapshot] = []
        self._recent_errors: list[str] = []
        self._consecutive_failures: int = 0

    @property
    def is_enabled(self) -> bool:
        """Return True if auto-healing snapshots and rollbacks are enabled."""
        return self._enabled

    def enable(self) -> None:
        """Enable auto-healing snapshots and rollbacks."""
        self._enabled = True

    def disable(self) -> None:
        """Disable auto-healing snapshots and rollbacks."""
        self._enabled = False

    def take_snapshot(
        self,
        description: str = "Pre-step snapshot",
        iteration: int = 0,
        paths: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Capture filesystem snapshot before executing a step."""
        if not self._enabled:
            return ""

        snapshot_id = uuid.uuid4().hex[:8]
        snapshot = HealingSnapshot(
            id=snapshot_id,
            iteration=iteration,
            description=description,
            metadata=metadata or {},
        )
        self._snapshots.append(snapshot)

        if paths:
            for p in paths:
                self.record_file_before_mutation(p, snapshot_id=snapshot_id)

        if len(self._snapshots) > self.max_snapshots:
            self._snapshots.pop(0)

        return snapshot_id

    def _resolve_contained_path(self, rel_path: str) -> tuple[str, Path]:
        """Resolve and validate that *rel_path* is strictly contained under *root_dir*."""
        if not isinstance(rel_path, str) or not rel_path.strip() or "\x00" in rel_path:
            raise ValueError(f"Invalid rollback path: {rel_path!r}")

        raw = Path(rel_path)
        if not raw.is_absolute() and (raw.drive or raw.root):
            raise ValueError(f"Drive-relative path not permitted: {rel_path}")

        cur = self.root_dir
        if raw.is_absolute():
            lexical = Path(os.path.abspath(raw))
            if lexical == self.root_dir or not lexical.is_relative_to(self.root_dir):
                raise ValueError(f"Path escapes workspace root: {rel_path}")
            for part in lexical.relative_to(self.root_dir).parts:
                cur = cur / part
                try:
                    info = cur.lstat()
                except FileNotFoundError:
                    continue
                if _is_reparse_or_symlink(info):
                    raise ValueError(f"Symlink or reparse point not permitted: {rel_path}")
        else:
            for part in raw.parts:
                if part in ("", "."):
                    continue
                if part == "..":
                    if cur == self.root_dir:
                        raise ValueError(f"Path escapes workspace root: {rel_path}")
                    cur = cur.parent
                    continue
                cur = cur / part
                try:
                    info = cur.lstat()
                except FileNotFoundError:
                    continue
                if _is_reparse_or_symlink(info):
                    raise ValueError(f"Symlink or reparse point not permitted: {rel_path}")

        resolved = cur.resolve(strict=False)
        if resolved == self.root_dir or not resolved.is_relative_to(self.root_dir):
            raise ValueError(f"Path escapes workspace root: {rel_path}")

        return resolved.relative_to(self.root_dir).as_posix(), resolved

    def record_file_before_mutation(
        self, rel_path: str, snapshot_id: str | None = None
    ) -> None:
        """Record the state of a file in the active or latest snapshot."""
        if not self._enabled:
            return

        target_snap: HealingSnapshot | None = None
        if snapshot_id:
            for s in self._snapshots:
                if s.id == snapshot_id:
                    target_snap = s
                    break
        else:
            target_snap = self._snapshots[-1] if self._snapshots else None

        if target_snap is None:
            return

        try:
            norm_path, full_path = self._resolve_contained_path(rel_path)
        except (ValueError, OSError) as exc:
            logger.warning("Refused unsafe snapshot path %r: %s", rel_path, exc)
            return

        if norm_path in target_snap.files:
            return  # Already recorded in this snapshot

        open_flags = (
            os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            fd = os.open(full_path, open_flags)
        except FileNotFoundError:
            target_snap.files[norm_path] = FileSnapshot(rel_path=norm_path, exists=False)
            return
        except OSError as exc:
            logger.warning("Refused non-regular or inaccessible snapshot path %r: %s", rel_path, exc)
            return

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                logger.warning("Refused non-regular path for snapshot: %r", rel_path)
                return
            chunks: list[bytes] = []
            remaining = MAX_SNAPSHOT_FILE_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw_bytes = b"".join(chunks)
        except OSError:
            target_snap.files[norm_path] = FileSnapshot(
                rel_path=norm_path, exists=True, is_binary=True
            )
            return
        finally:
            os.close(fd)

        if len(raw_bytes) > MAX_SNAPSHOT_FILE_BYTES:
            target_snap.files[norm_path] = FileSnapshot(
                rel_path=norm_path, exists=True, is_binary=True
            )
            return

        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            target_snap.files[norm_path] = FileSnapshot(
                rel_path=norm_path, exists=True, is_binary=True
            )
            return

        target_snap.files[norm_path] = FileSnapshot(
            rel_path=norm_path, exists=True, content=text
        )

    def record_failure(
        self, error: str, step_info: dict[str, Any] | None = None
    ) -> int:
        """Record an execution error and increment consecutive failure counter."""
        self._recent_errors.append(error)
        if len(self._recent_errors) > 10:
            self._recent_errors.pop(0)
        self._consecutive_failures += 1
        return self._consecutive_failures

    def reset_consecutive_failures(self) -> None:
        """Reset the failure counter following a successful step."""
        self._consecutive_failures = 0

    def get_recent_errors(self) -> list[str]:
        """Return list of recent error messages."""
        return list(self._recent_errors)

    def rollback_last(self) -> dict[str, Any]:
        """Roll back the most recent snapshot."""
        return self.rollback_to_snapshot(None)

    def rollback_to_snapshot(
        self, snapshot_id: str | None = None
    ) -> dict[str, Any]:
        """Revert all file mutations recorded in the specified snapshot."""
        if not self._snapshots:
            return {
                "success": False,
                "error": "No auto-healing snapshots available to restore",
                "reverted_files": [],
            }

        target_snap: HealingSnapshot | None = None
        if snapshot_id is None:
            target_snap = self._snapshots[-1]
        else:
            for s in self._snapshots:
                if s.id == snapshot_id:
                    target_snap = s
                    break

        if target_snap is None:
            return {
                "success": False,
                "error": f"Snapshot '{snapshot_id}' not found",
                "reverted_files": [],
            }

        reverted: list[str] = []
        errors: list[str] = []

        for rel_path, snap in target_snap.files.items():
            try:
                _, full_path = self._resolve_contained_path(rel_path)
            except (ValueError, OSError) as exc:
                errors.append(f"Refused unsafe rollback path {rel_path}: {exc}")
                continue
            try:
                if not snap.exists:
                    if full_path.exists():
                        full_path.unlink()
                        reverted.append(f"deleted {rel_path}")
                else:
                    full_path.parent.mkdir(parents=True, exist_ok=True)
                    if snap.content is not None:
                        tmp_name: str | None = None
                        try:
                            with tempfile.NamedTemporaryFile(
                                mode="w",
                                encoding="utf-8",
                                newline="",
                                dir=full_path.parent,
                                delete=False,
                            ) as tmp_file:
                                tmp_name = tmp_file.name
                                tmp_file.write(snap.content)
                            _, verified_path = self._resolve_contained_path(rel_path)
                            os.replace(tmp_name, verified_path)
                            tmp_name = None
                            reverted.append(f"restored {rel_path}")
                        except (ValueError, OSError) as exc:
                            if tmp_name is not None:
                                try:
                                    os.unlink(tmp_name)
                                except OSError:
                                    pass
                            if isinstance(exc, ValueError):
                                errors.append(f"Refused unsafe rollback path {rel_path}: {exc}")
                            else:
                                errors.append(f"Failed to restore {rel_path}: {exc}")
            except OSError as exc:
                errors.append(f"Failed to restore {rel_path}: {exc}")

        # Remove the restored snapshot from active list
        if target_snap in self._snapshots:
            self._snapshots.remove(target_snap)

        logger.info(
            "AutoHealing rollback performed on snapshot '%s': %d files reverted (%s)",
            target_snap.id,
            len(reverted),
            ", ".join(reverted) if reverted else "none",
        )

        return {
            "success": len(errors) == 0,
            "snapshot_id": target_snap.id,
            "description": target_snap.description,
            "reverted_files": reverted,
            "errors": errors,
        }

    def synthesize_recovery_prompt(
        self,
        drift_report: DriftReport | None = None,
        recent_errors: list[str] | None = None,
        goal: str = "",
    ) -> str:
        """Synthesize a structured recovery strategy prompt for the planner/reflector."""
        errors = recent_errors or self._recent_errors
        err_snippet = "\n".join(f"- {e}" for e in errors[-3:]) if errors else "- Unknown error"

        reasons = drift_report.reasons if drift_report else []
        reasons_snippet = "\n".join(f"- {r}" for r in reasons) if reasons else "- Plan execution drifted from primary goal."

        severity = drift_report.severity.value if drift_report else "critical"
        cycle_sig = drift_report.cycle_signature if drift_report else None

        guidelines = [
            "1. Do NOT repeat the exact same failed command, query, or file mutation.",
            "2. If a specific tool keeps failing, switch to an alternative tool or approach (e.g. read before edit, run tests sequentially, inspect diagnostics).",
            "3. Decompose complex multi-step operations into smaller, verifiable sub-steps.",
            "4. Verify preconditions before modifying files or executing commands.",
        ]

        if cycle_sig:
            guidelines.insert(
                0,
                f"🚨 BREAK CYCLE: An execution loop was detected on '{cycle_sig}'. You MUST avoid this action and choose an alternative path.",
            )

        prompt_lines = [
            f"=== AGENT SELF-HEALING RECOVERY GUIDANCE (Severity: {severity.upper()}) ===",
            f"Goal: {goal}" if goal else "",
            "",
            "Recent Failures / Root Causes:",
            err_snippet,
            "",
            "Drift & Cycle Diagnostics:",
            reasons_snippet,
            "",
            "Mandatory Recovery Strategy:",
            "\n".join(guidelines),
            "===============================================================",
        ]

        return "\n".join(line for line in prompt_lines if line is not None)

    def list_snapshots(self) -> list[dict[str, Any]]:
        """List summary of recorded snapshots."""
        return [
            {
                "id": s.id,
                "iteration": s.iteration,
                "description": s.description,
                "timestamp": s.timestamp,
                "file_count": len(s.files),
                "files": list(s.files.keys()),
            }
            for s in reversed(self._snapshots)
        ]

    def reset(self) -> None:
        """Clear all snapshots and failure records."""
        self._snapshots.clear()
        self._recent_errors.clear()
        self._consecutive_failures = 0


__all__ = [
    "AutoHealingManager",
    "HealingSnapshot",
]
