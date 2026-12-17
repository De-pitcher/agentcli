"""TDD tests for Step 4a: AutoHealingManager path containment and symlink/TOCTOU safety."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agentcli.agent.checkpoints import FileSnapshot
from agentcli.agent.rollback import AutoHealingManager


def test_rollback_characterization_valid_in_root_paths(tmp_path: Path) -> None:
    """Valid relative, nested non-existent, normalized, and in-root absolute paths work."""
    root = tmp_path / "repo"
    root.mkdir()
    hello = root / "hello.txt"
    hello.write_text("original", encoding="utf-8")

    mgr = AutoHealingManager(root_dir=root)
    snap_id = mgr.take_snapshot("valid paths")

    # Relative existing
    mgr.record_file_before_mutation("hello.txt", snapshot_id=snap_id)
    # Nested non-existent
    mgr.record_file_before_mutation("new_dir/created.txt", snapshot_id=snap_id)
    # Normalized in-root
    mgr.record_file_before_mutation("./hello.txt", snapshot_id=snap_id)
    mgr.record_file_before_mutation("sub/../hello.txt", snapshot_id=snap_id)
    # In-root absolute path
    other = root / "other.txt"
    other.write_text("v1", encoding="utf-8")
    mgr.record_file_before_mutation(str(other), snapshot_id=snap_id)

    # Mutate files
    hello.write_text("mutated", encoding="utf-8")
    other.write_text("v2", encoding="utf-8")
    created = root / "new_dir" / "created.txt"
    created.parent.mkdir(parents=True, exist_ok=True)
    created.write_text("temp", encoding="utf-8")

    res = mgr.rollback_to_snapshot(snap_id)
    assert res["success"] is True
    assert hello.read_text(encoding="utf-8") == "original"
    assert other.read_text(encoding="utf-8") == "v1"
    assert not created.exists()


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "../outside.txt",
        "sub/../../outside.txt",
        ".",
        "",
        "bad\x00name.txt",
    ],
)
def test_record_refuses_traversal_root_and_nul_without_raising(
    tmp_path: Path, unsafe_path: str
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    mgr = AutoHealingManager(root_dir=root)
    snap_id = mgr.take_snapshot("unsafe record")
    mgr.record_file_before_mutation(unsafe_path, snapshot_id=snap_id)

    assert mgr._snapshots[-1].files == {}
    assert outside.read_text(encoding="utf-8") == "secret"


def test_record_refuses_external_absolute_and_directory_targets(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    subdir = root / "subdir"
    subdir.mkdir()
    outside = tmp_path / "external.txt"
    outside.write_text("keep", encoding="utf-8")

    mgr = AutoHealingManager(root_dir=root)
    snap_id = mgr.take_snapshot("external and dir")
    mgr.record_file_before_mutation(str(outside), snapshot_id=snap_id)
    mgr.record_file_before_mutation("subdir", snapshot_id=snap_id)

    assert mgr._snapshots[-1].files == {}
    assert outside.read_text(encoding="utf-8") == "keep"
    assert subdir.is_dir()


def test_rollback_refuses_tampered_snapshot_entries_and_continues_safe(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    safe = root / "safe.txt"
    safe.write_text("v1", encoding="utf-8")

    mgr = AutoHealingManager(root_dir=root)
    snap_id = mgr.take_snapshot("tampered")
    mgr.record_file_before_mutation("safe.txt", snapshot_id=snap_id)
    safe.write_text("v2", encoding="utf-8")

    # Inject unsafe snapshot entries directly
    mgr._snapshots[-1].files["../outside.txt"] = FileSnapshot(
        rel_path="../outside.txt", exists=True, content="pwned"
    )
    mgr._snapshots[-1].files[str(outside)] = FileSnapshot(
        rel_path=str(outside), exists=False
    )

    res = mgr.rollback_to_snapshot(snap_id)
    assert res["success"] is False
    assert any("Refused unsafe rollback path" in err for err in res["errors"])
    assert outside.read_text(encoding="utf-8") == "untouched"
    assert safe.read_text(encoding="utf-8") == "v1"


def test_rollback_refuses_symlink_escape_and_toctou(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-orig", encoding="utf-8")
    link = root / "escape.txt"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("OS does not permit creating symlinks without elevated privilege")

    mgr = AutoHealingManager(root_dir=root)
    snap_id = mgr.take_snapshot("symlink")
    mgr.record_file_before_mutation("escape.txt", snapshot_id=snap_id)
    assert mgr._snapshots[-1].files == {}

    # TOCTOU: record non-existent path, then replace with symlink before rollback
    toctou = root / "toctou.txt"
    mgr.record_file_before_mutation("toctou.txt", snapshot_id=snap_id)
    assert "toctou.txt" in mgr._snapshots[-1].files
    os.symlink(outside, toctou)

    res = mgr.rollback_to_snapshot(snap_id)
    assert res["success"] is False
    assert any("Refused unsafe rollback path" in err for err in res["errors"])
    assert outside.read_text(encoding="utf-8") == "outside-orig"


def test_deterministic_lstat_rejects_symlink_reparse_and_intermediate_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic lstat simulation runs on all hosts without symlink privileges."""
    import stat
    from types import SimpleNamespace

    root = tmp_path / "repo"
    root.mkdir()
    sub = root / "sub_link"
    sub.mkdir()
    target = sub / "file.txt"
    target.write_text("data", encoding="utf-8")
    link_file = root / "sym_file.txt"
    link_file.write_text("data", encoding="utf-8")

    real_lstat = Path.lstat

    def fake_lstat(self: Path) -> object:
        if self == sub:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o755,
                st_file_attributes=0x400,  # FILE_ATTRIBUTE_REPARSE_POINT
            )
        if self == link_file:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK | 0o777,
                st_file_attributes=0,
            )
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", fake_lstat)

    mgr = AutoHealingManager(root_dir=root)
    snap_id = mgr.take_snapshot("deterministic reparse")
    mgr.record_file_before_mutation("sub_link/file.txt", snapshot_id=snap_id)
    mgr.record_file_before_mutation("sym_file.txt", snapshot_id=snap_id)

    assert mgr._snapshots[-1].files == {}


def test_deterministic_parent_directory_toctou_swap_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a parent directory becomes a reparse point before rollback, rollback refuses it."""
    import stat
    from types import SimpleNamespace

    root = tmp_path / "repo"
    root.mkdir()
    parent = root / "nested"
    parent.mkdir()
    target = parent / "a.txt"
    target.write_text("v1", encoding="utf-8")

    mgr = AutoHealingManager(root_dir=root)
    snap_id = mgr.take_snapshot("parent toctou")
    mgr.record_file_before_mutation("nested/a.txt", snapshot_id=snap_id)
    target.write_text("v2", encoding="utf-8")

    real_lstat = Path.lstat

    def swapped_lstat(self: Path) -> object:
        if self == parent:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o755,
                st_file_attributes=0x400,
            )
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", swapped_lstat)
    res = mgr.rollback_to_snapshot(snap_id)
    assert res["success"] is False
    assert any("Refused unsafe rollback path" in err for err in res["errors"])
    assert target.read_text(encoding="utf-8") == "v2"


def test_rollback_preserves_exact_crlf_line_endings(tmp_path: Path) -> None:
    """Atomic rollback write must preserve exact CRLF bytes without \\r\\r\\n doubling."""
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "crlf.txt"
    target.write_bytes(b"a\r\nb\r\n")

    mgr = AutoHealingManager(root_dir=root)
    snap_id = mgr.take_snapshot("crlf")
    mgr.record_file_before_mutation("crlf.txt", snapshot_id=snap_id)

    target.write_bytes(b"modified\n")
    res = mgr.rollback_to_snapshot(snap_id)
    assert res["success"] is True
    assert target.read_bytes() == b"a\r\nb\r\n"
