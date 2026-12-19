"""Characterization and failure contracts for managed worktree removal."""

from __future__ import annotations

import json
import logging
import os
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentcli.worktree.manager import WorktreeManager, WorktreeMetadata


@pytest.fixture
def removal_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo with spaces"
    repo.mkdir()
    for args in (
        ["init", "-b", "main"],
        ["config", "user.name", "Removal Test"],
        ["config", "user.email", "removal@example.invalid"],
        ["commit", "--allow-empty", "-m", "initial"],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("delete_branch", [False, True])
def test_clean_removal_preserves_public_contract(
    removal_repo: Path, force: bool, delete_branch: bool
) -> None:
    manager = WorktreeManager(removal_repo, "custom managed trees")
    wt = manager.create_worktree("feature/clean", custom_id="custom-id")
    unrelated = manager.create_worktree("feature/unrelated")
    lookup = "CUSTOM-ID" if force else "FEATURE/CLEAN"

    assert manager.remove_worktree(lookup, force=force, delete_branch=delete_branch) is True

    assert not Path(wt.path).exists()
    assert Path(unrelated.path).is_dir()
    catalog = json.loads(manager._meta_file.read_text(encoding="utf-8"))
    assert wt.branch not in catalog
    assert catalog[unrelated.branch]["id"] == unrelated.id
    branch = subprocess.run(
        ["git", "show-ref", "--verify", f"refs/heads/{wt.branch}"],
        cwd=removal_repo,
        capture_output=True,
        check=False,
    )
    assert (branch.returncode == 0) is (not delete_branch)


def test_unknown_removal_preserves_catalog(removal_repo: Path) -> None:
    manager = WorktreeManager(removal_repo)
    wt = manager.create_worktree("feature/keep")
    original = manager._meta_file.read_bytes()

    assert manager.remove_worktree("unknown") is False

    assert manager._meta_file.read_bytes() == original
    assert Path(wt.path).is_dir()


@dataclass
class RemovalFixture:
    manager: WorktreeManager
    target: Path
    metadata: WorktreeMetadata
    recursive_delete: Mock
    calls: list[list[str]] = field(default_factory=list)
    rows: list[dict[str, str]] = field(default_factory=list)
    remove_code: int = 1
    branch_code: int = 0
    disappear: bool = False
    remove_error: Exception | None = None

    def run_git(
        self,
        args: list[str],
        cwd: Path | None = None,
        check: bool = False,
        timeout: float | None = None,
        lossless: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        stdout = ""
        code = 0
        if args[:2] == ["worktree", "list"]:
            separator = "\0" if "-z" in args else "\n"
            stdout = (
                separator.join(
                    separator.join(f"{key} {value}" if value else key for key, value in row.items())
                    + separator
                    for row in self.rows
                )
                + separator
            )
        elif args[:2] == ["worktree", "remove"]:
            if self.remove_error:
                raise self.remove_error
            code = self.remove_code
            if self.disappear:
                self.target.rename(self.target.with_name("retained-removed-content"))
        elif args[0] == "branch":
            code = self.branch_code
        elif args[0] == "rev-parse":
            stdout = "a" * 40 + "\n"
        return subprocess.CompletedProcess(["git", *args], code, stdout, "refused" if code else "")

    def write_catalog(self, catalog: dict[str, object]) -> bytes:
        self.manager._meta_file.write_text(json.dumps(catalog, indent=2), encoding="utf-8")
        return self.manager._meta_file.read_bytes()

    def assert_retained(self, original: bytes) -> None:
        assert self.manager._meta_file.read_bytes() == original
        assert (self.target / "sentinel.txt").read_text(encoding="utf-8") == "retain"
        self.recursive_delete.assert_not_called()
        assert not any(args[:2] == ["worktree", "prune"] for args in self.calls)
        assert not any(args[0] == "branch" for args in self.calls)


@pytest.fixture
def removal_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RemovalFixture:
    repo = tmp_path / "fake repo with spaces"
    repo.mkdir()
    (repo / ".git").mkdir()
    manager = WorktreeManager(repo, "managed trees")
    target = manager.worktree_base_dir / "feature_safe"
    target.mkdir()
    (target / "sentinel.txt").write_text("retain", encoding="utf-8")
    metadata = WorktreeMetadata("target-id", "feature/safe", str(target))
    delete = Mock(name="inert_recursive_deletion")
    fixture = RemovalFixture(manager, target, metadata, delete)
    fixture.rows = [
        {"worktree": str(repo), "HEAD": "b" * 40, "branch": "refs/heads/main"},
        {"worktree": str(target), "HEAD": "a" * 40, "branch": "refs/heads/feature/safe"},
    ]
    fixture.write_catalog({metadata.branch: metadata.to_dict()})
    monkeypatch.setattr(manager, "_run_git", fixture.run_git)
    monkeypatch.setattr("agentcli.worktree.manager.shutil.rmtree", delete)
    return fixture


@pytest.mark.parametrize("force", [False, True])
def test_git_refusal_retains_everything(removal_fixture: RemovalFixture, force: bool) -> None:
    fixture = removal_fixture
    original = fixture.manager._meta_file.read_bytes()

    assert fixture.manager.remove_worktree("target-id", force=force, delete_branch=True) is False

    fixture.assert_retained(original)
    removals = [args for args in fixture.calls if args[:2] == ["worktree", "remove"]]
    assert len(removals) == 1
    assert ("--force" in removals[0]) is force


def test_zero_exit_with_residual_directory_retains_catalog(removal_fixture: RemovalFixture) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    original = fixture.manager._meta_file.read_bytes()

    assert fixture.manager.remove_worktree("target-id", delete_branch=True) is False

    fixture.assert_retained(original)


@pytest.mark.parametrize("error", [PermissionError("denied"), subprocess.TimeoutExpired("git", 1)])
def test_remove_exception_reports_failure(
    removal_fixture: RemovalFixture, error: Exception
) -> None:
    fixture = removal_fixture
    fixture.remove_error = error
    original = fixture.manager._meta_file.read_bytes()

    assert fixture.manager.remove_worktree("target-id", delete_branch=True) is False

    fixture.assert_retained(original)


@pytest.mark.parametrize(
    "change",
    [
        "primary",
        "managed-root",
        "outside",
        "wrong-branch",
        "detached",
        "locked",
        "duplicate-id",
        "duplicate-path",
    ],
)
def test_unproven_target_never_reaches_git_remove(
    removal_fixture: RemovalFixture, change: str
) -> None:
    fixture = removal_fixture
    row = fixture.metadata.to_dict()
    catalog: dict[str, object] = {fixture.metadata.branch: row}
    if change == "primary":
        row["path"] = str(fixture.manager.repo_root)
        row["branch"] = "main"
        catalog = {"main": row}
    elif change == "managed-root":
        row["path"] = str(fixture.manager.worktree_base_dir)
        fixture.rows[1]["worktree"] = str(fixture.manager.worktree_base_dir)
    elif change == "outside":
        row["path"] = str(fixture.manager.repo_root / "outside")
        Path(str(row["path"])).mkdir()
        fixture.rows[1]["worktree"] = str(row["path"])
    elif change == "wrong-branch":
        fixture.rows[1]["branch"] = "refs/heads/something-else"
    elif change == "detached":
        del fixture.rows[1]["branch"]
        fixture.rows[1]["detached"] = ""
    elif change == "locked":
        fixture.rows[1]["locked"] = "do not remove"
    elif change == "duplicate-id":
        duplicate = dict(row, branch="feature/other", path=str(fixture.target.with_name("other")))
        catalog["feature/other"] = duplicate
    elif change == "duplicate-path":
        catalog["feature/other"] = dict(row, id="other-id", branch="feature/other")
    original = fixture.write_catalog(catalog)

    assert fixture.manager.remove_worktree("target-id", delete_branch=True) is False

    fixture.assert_retained(original)
    assert not any(args[:2] == ["worktree", "remove"] for args in fixture.calls)


@pytest.mark.parametrize("raw", ['{"broken":', "[]", '{"feature/safe": null}'])
def test_invalid_catalog_is_preserved(removal_fixture: RemovalFixture, raw: str) -> None:
    fixture = removal_fixture
    fixture.manager._meta_file.write_text(raw, encoding="utf-8")

    assert fixture.manager.remove_worktree("target-id") is False

    fixture.assert_retained(raw.encode("utf-8"))
    assert not any(args[:2] == ["worktree", "remove"] for args in fixture.calls)


def test_failed_branch_cleanup_retains_recovery_catalog(
    removal_fixture: RemovalFixture, caplog: pytest.LogCaptureFixture
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    fixture.branch_code = 1
    original = fixture.manager._meta_file.read_bytes()

    with caplog.at_level(logging.WARNING):
        assert fixture.manager.remove_worktree("target-id", delete_branch=True) is False

    assert not fixture.target.exists()
    assert fixture.manager._meta_file.read_bytes() == original
    assert "worktree removed" in caplog.text.lower()
    assert "branch" in caplog.text.lower()
    assert "retained" in caplog.text.lower()
    fixture.recursive_delete.assert_not_called()


def test_atomic_catalog_failure_preserves_original(
    removal_fixture: RemovalFixture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    original = fixture.manager._meta_file.read_bytes()
    replace = Mock(side_effect=PermissionError("catalog locked"))
    monkeypatch.setattr("os.replace", replace)

    with caplog.at_level(logging.WARNING):
        assert fixture.manager.remove_worktree("target-id") is False

    assert not fixture.target.exists()
    assert fixture.manager._meta_file.read_bytes() == original
    replace.assert_called_once()
    assert "worktree removed" in caplog.text.lower()
    assert "catalog" in caplog.text.lower()
    assert "retained" in caplog.text.lower()
    assert sorted(path.name for path in fixture.manager.worktree_base_dir.iterdir()) == [
        ".worktrees.json",
        "retained-removed-content",
    ]


@pytest.mark.parametrize("redirect", ["link", "junction", "ancestor", "catalog"])
def test_redirected_paths_are_retained(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch, redirect: str
) -> None:
    fixture = removal_fixture
    original = fixture.manager._meta_file.read_bytes()
    original_lstat = Path.lstat
    redirected = {
        "ancestor": fixture.manager.worktree_base_dir,
        "catalog": fixture.manager._meta_file,
    }.get(redirect, fixture.target)

    def redirected_lstat(path: Path) -> object:
        if path == redirected:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK if redirect == "link" else stat.S_IFDIR,
                st_file_attributes=0x400 if redirect != "link" else 0,
            )
        return original_lstat(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "lstat", redirected_lstat)
        assert fixture.manager.remove_worktree("target-id") is False

    fixture.assert_retained(original)
    assert not any(args[:2] == ["worktree", "remove"] for args in fixture.calls)


@pytest.mark.parametrize(
    "change", ["case-branch", "id-branch", "catalog-locked", "key-mismatch", "invalid-unrelated"]
)
def test_catalog_identity_collisions_or_invalid_claims_are_retained(
    removal_fixture: RemovalFixture, change: str
) -> None:
    fixture = removal_fixture
    row = fixture.metadata.to_dict()
    catalog: dict[str, object] = {fixture.metadata.branch: row}
    if change == "case-branch":
        catalog["FEATURE/SAFE"] = dict(
            row, branch="FEATURE/SAFE", id="second-id", path=str(fixture.target.with_name("second"))
        )
    elif change == "id-branch":
        catalog["target-id"] = dict(
            row, branch="target-id", id="second-id", path=str(fixture.target.with_name("second"))
        )
    elif change == "catalog-locked":
        row["status"] = "locked"
    elif change == "key-mismatch":
        row["branch"] = "feature/other"
    else:
        catalog["unrelated"] = {"unrecognized": "retain this data"}
    original = fixture.write_catalog(catalog)

    assert fixture.manager.remove_worktree("target-id") is False

    fixture.assert_retained(original)
    assert not any(args[:2] == ["worktree", "remove"] for args in fixture.calls)


def test_duplicate_json_keys_are_retained(removal_fixture: RemovalFixture) -> None:
    fixture = removal_fixture
    row = json.dumps(fixture.metadata.to_dict())
    raw = ('{"feature/safe": ' + row + ', "feature/safe": ' + row + "}").encode()
    fixture.manager._meta_file.write_bytes(raw)

    assert fixture.manager.remove_worktree("target-id") is False

    fixture.assert_retained(raw)
    assert not any(args[:2] == ["worktree", "remove"] for args in fixture.calls)


@pytest.mark.parametrize("change", ["duplicate", "prunable", "failed-list", "malformed"])
def test_unreliable_live_identity_never_reaches_remove(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    fixture = removal_fixture
    original = fixture.manager._meta_file.read_bytes()
    if change == "duplicate":
        fixture.rows.append(dict(fixture.rows[1]))
    elif change == "prunable":
        fixture.rows[1]["prunable"] = "missing administrative entry"
    elif change in {"failed-list", "malformed"}:

        def failed_list(
            args: list[str],
            cwd: Path | None = None,
            check: bool = False,
            timeout: float | None = None,
            lossless: bool = False,
        ) -> subprocess.CompletedProcess[str]:
            fixture.calls.append(args)
            return subprocess.CompletedProcess(
                args, 1 if change == "failed-list" else 0, "worktree\0\0", ""
            )

        monkeypatch.setattr(fixture.manager, "_run_git", failed_list)

    assert fixture.manager.remove_worktree("target-id") is False

    fixture.assert_retained(original)
    assert not any(args[:2] == ["worktree", "remove"] for args in fixture.calls)


def test_catalog_change_before_remove_has_no_destructive_effects(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = removal_fixture
    original_git = fixture.run_git
    changed = fixture.manager._meta_file.read_bytes() + b"\n"

    def changed_git(
        args: list[str],
        cwd: Path | None = None,
        check: bool = False,
        timeout: float | None = None,
        lossless: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        result = original_git(args, cwd, check, timeout)
        fixture.manager._meta_file.write_bytes(changed)
        return result

    monkeypatch.setattr(fixture.manager, "_run_git", changed_git)

    assert fixture.manager.remove_worktree("target-id") is False

    fixture.assert_retained(changed)
    assert not any(args[:2] == ["worktree", "remove"] for args in fixture.calls)


def test_catalog_change_after_remove_retains_new_data(
    removal_fixture: RemovalFixture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    original_git = fixture.run_git
    changed = fixture.manager._meta_file.read_bytes() + b"\n"

    def changed_git(
        args: list[str],
        cwd: Path | None = None,
        check: bool = False,
        timeout: float | None = None,
        lossless: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        result = original_git(args, cwd, check, timeout)
        if args[:2] == ["worktree", "remove"]:
            fixture.manager._meta_file.write_bytes(changed)
        return result

    monkeypatch.setattr(fixture.manager, "_run_git", changed_git)
    with caplog.at_level(logging.WARNING):
        assert fixture.manager.remove_worktree("target-id", delete_branch=True) is False

    assert fixture.manager._meta_file.read_bytes() == changed
    assert "worktree removed" in caplog.text.lower()
    assert not any(args[0] == "branch" for args in fixture.calls)


def test_changed_branch_after_remove_is_retained(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    original_git = fixture.run_git
    original = fixture.manager._meta_file.read_bytes()

    def changed_git(
        args: list[str],
        cwd: Path | None = None,
        check: bool = False,
        timeout: float | None = None,
        lossless: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        result = original_git(args, cwd, check, timeout)
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(args, 0, "c" * 40 + "\n", "")
        return result

    monkeypatch.setattr(fixture.manager, "_run_git", changed_git)

    assert fixture.manager.remove_worktree("target-id", delete_branch=True) is False

    assert fixture.manager._meta_file.read_bytes() == original
    assert not any(args[0] == "branch" for args in fixture.calls)


def test_real_dirty_refusal_preserves_disposable_data(removal_repo: Path) -> None:
    manager = WorktreeManager(removal_repo)
    wt = manager.create_worktree("feature/dirty")
    sentinel = Path(wt.path) / "untracked.txt"
    sentinel.write_text("preserve dirty work", encoding="utf-8")
    unrelated = removal_repo / "unrelated.txt"
    unrelated.write_text("preserve unrelated work", encoding="utf-8")
    original = manager._meta_file.read_bytes()

    assert manager.remove_worktree(wt.id, force=False, delete_branch=True) is False

    assert sentinel.read_text(encoding="utf-8") == "preserve dirty work"
    assert unrelated.read_text(encoding="utf-8") == "preserve unrelated work"
    assert manager._meta_file.read_bytes() == original
    assert manager.get_worktree(wt.id) is not None


def test_absolute_custom_directory_is_supported(removal_repo: Path, tmp_path: Path) -> None:
    managed = tmp_path / "outside managed trees"
    manager = WorktreeManager(removal_repo, str(managed))
    wt = manager.create_worktree("feature/custom-absolute")

    assert manager.remove_worktree(wt.id, force=False) is True

    assert not Path(wt.path).exists()
    assert manager._load_meta() == {}


def test_unmerged_branch_cleanup_returns_partial_failure(
    removal_repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    manager = WorktreeManager(removal_repo)
    wt = manager.create_worktree("feature/unmerged")
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "unmerged work"],
        cwd=wt.path,
        check=True,
        capture_output=True,
    )
    original = manager._meta_file.read_bytes()

    with caplog.at_level(logging.WARNING):
        assert manager.remove_worktree(wt.id, force=False, delete_branch=True) is False

    assert not Path(wt.path).exists()
    assert manager._meta_file.read_bytes() == original
    subprocess.run(
        ["git", "show-ref", "--verify", f"refs/heads/{wt.branch}"],
        cwd=removal_repo,
        check=True,
        capture_output=True,
    )
    assert "worktree removed" in caplog.text.lower()
    assert "branch deletion outcome unconfirmed" in caplog.text.lower()


def test_atomic_success_preserves_unrelated_metadata(removal_fixture: RemovalFixture) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    unrelated = {
        "id": "unrelated-id",
        "branch": "unrelated",
        "path": str(fixture.target.with_name("other")),
        "future_metadata": {"retain": ["all", "values"]},
    }
    fixture.write_catalog(
        {fixture.metadata.branch: fixture.metadata.to_dict(), "unrelated": unrelated}
    )

    assert fixture.manager.remove_worktree("target-id") is True

    assert json.loads(fixture.manager._meta_file.read_text(encoding="utf-8")) == {
        "unrelated": unrelated
    }
    fixture.recursive_delete.assert_not_called()
    assert not any(args[:2] == ["worktree", "prune"] for args in fixture.calls)
    assert not any(args[0] == "branch" for args in fixture.calls)


def test_catalog_conflict_before_atomic_replace_preserves_new_data(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    changed = fixture.manager._meta_file.read_bytes() + b"\n"

    def concurrent_update(_descriptor: int) -> None:
        fixture.manager._meta_file.write_bytes(changed)

    monkeypatch.setattr("os.fsync", concurrent_update)

    assert fixture.manager.remove_worktree("target-id") is False

    assert fixture.manager._meta_file.read_bytes() == changed
    assert not any(
        path.name.endswith(".tmp") for path in fixture.manager.worktree_base_dir.iterdir()
    )


def test_catalog_failure_after_branch_delete_describes_partial_state(
    removal_fixture: RemovalFixture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    original = fixture.manager._meta_file.read_bytes()
    monkeypatch.setattr("os.replace", Mock(side_effect=PermissionError("locked")))

    with caplog.at_level(logging.WARNING):
        assert fixture.manager.remove_worktree("target-id", delete_branch=True) is False

    assert fixture.manager._meta_file.read_bytes() == original
    assert "worktree removed and branch deleted" in caplog.text.lower()
    assert "catalog retained" in caplog.text.lower()


def test_missing_selected_path_retains_catalog(removal_fixture: RemovalFixture) -> None:
    fixture = removal_fixture
    original = fixture.manager._meta_file.read_bytes()
    fixture.target.rename(fixture.target.with_name("retained-removed-content"))

    assert fixture.manager.remove_worktree("target-id") is False

    assert fixture.manager._meta_file.read_bytes() == original
    assert not any(args[:2] == ["worktree", "remove"] for args in fixture.calls)


def test_lossless_git_list_disables_text_translation(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = os.fsencode("worktree managed 漢字\r\npath\0branch refs/heads/topic\0\0")
    run = Mock(return_value=subprocess.CompletedProcess(["git"], 0, raw, b""))
    monkeypatch.setattr("agentcli.worktree.manager.subprocess.run", run)

    result = WorktreeManager._run_git(
        removal_fixture.manager, ["worktree", "list", "--porcelain", "-z"], lossless=True
    )

    assert run.call_args.kwargs["text"] is False
    assert os.fsencode(result.stdout) == raw
    assert "\r\n" in result.stdout


def test_lossless_git_list_preserves_posix_filename_bytes(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = b"worktree managed-\xff\0branch refs/heads/topic\0\0"
    run = Mock(return_value=subprocess.CompletedProcess(["git"], 0, raw, b""))
    monkeypatch.setattr("agentcli.worktree.manager.subprocess.run", run)
    # Simulate POSIX's filesystem decoder on every test host without a platform skip.
    decoder = Mock(side_effect=lambda data: data.decode("utf-8", "surrogateescape"))
    monkeypatch.setattr("agentcli.worktree.manager.os.fsdecode", decoder)

    result = WorktreeManager._run_git(
        removal_fixture.manager, ["worktree", "list", "--porcelain", "-z"], lossless=True
    )

    assert result.stdout.encode("utf-8", "surrogateescape") == raw
    assert run.call_args.kwargs["text"] is False


def test_legacy_git_calls_keep_text_mode(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Mock(return_value=subprocess.CompletedProcess(["git"], 0, "branch\n", ""))
    monkeypatch.setattr("agentcli.worktree.manager.subprocess.run", run)

    result = WorktreeManager._run_git(removal_fixture.manager, ["rev-parse", "HEAD"])

    assert run.call_args.kwargs["text"] is True
    assert result.stdout == "branch\n"


def test_unicode_managed_directory_uses_lossless_live_identity(removal_repo: Path) -> None:
    manager = WorktreeManager(removal_repo, "managed 漢字 trees")
    wt = manager.create_worktree("feature/unicode")

    assert manager.remove_worktree(wt.id, force=False) is True

    assert not Path(wt.path).exists()


def test_unicode_id_uses_legacy_lowercase_matching(removal_fixture: RemovalFixture) -> None:
    fixture = removal_fixture
    fixture.write_catalog({fixture.metadata.branch: dict(fixture.metadata.to_dict(), id="straße")})
    original = fixture.manager._meta_file.read_bytes()

    assert fixture.manager.remove_worktree("STRASSE") is False

    fixture.assert_retained(original)
    assert not any(args[:2] == ["worktree", "remove"] for args in fixture.calls)


def test_unicode_id_preserves_existing_lowercase_alias(removal_fixture: RemovalFixture) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    fixture.write_catalog({fixture.metadata.branch: dict(fixture.metadata.to_dict(), id="straße")})

    assert fixture.manager.remove_worktree("STRAẞE") is True

    assert fixture.manager._load_meta() == {}


@pytest.mark.parametrize("delete_branch", [False, True])
def test_unattempted_branch_cleanup_is_distinguished(
    removal_fixture: RemovalFixture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    delete_branch: bool,
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    original_git = fixture.run_git
    original = fixture.manager._meta_file.read_bytes()

    def denied_catalog_read(
        args: list[str],
        cwd: Path | None = None,
        check: bool = False,
        timeout: float | None = None,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        result = original_git(args, cwd, check, timeout)
        if args[:2] == ["worktree", "remove"]:
            monkeypatch.setattr(
                fixture.manager,
                "_read_removal_catalog",
                Mock(side_effect=PermissionError("locked")),
            )
        return result

    monkeypatch.setattr(fixture.manager, "_run_git", denied_catalog_read)
    with caplog.at_level(logging.WARNING):
        assert fixture.manager.remove_worktree("target-id", delete_branch=delete_branch) is False

    expected = "branch deletion not attempted" if delete_branch else "branch deletion not requested"
    assert expected in caplog.text.lower()
    assert fixture.manager._meta_file.read_bytes() == original
    assert not any(args[0] == "branch" for args in fixture.calls)


@pytest.mark.parametrize("outcome", ["timeout", "nonzero"])
def test_branch_dispatch_uncertainty_does_not_claim_retention(
    removal_fixture: RemovalFixture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    original = fixture.manager._meta_file.read_bytes()
    original_git = fixture.run_git
    simulated_deleted_branches: list[str] = []

    def late_failure(
        args: list[str],
        cwd: Path | None = None,
        check: bool = False,
        timeout: float | None = None,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        if args[0] == "branch":
            simulated_deleted_branches.append(fixture.metadata.branch)
            if outcome == "timeout":
                raise subprocess.TimeoutExpired("git branch", 30)
            return subprocess.CompletedProcess(args, 1, "", "late failure")
        return original_git(args, cwd, check, timeout)

    monkeypatch.setattr(fixture.manager, "_run_git", late_failure)
    with caplog.at_level(logging.WARNING):
        assert fixture.manager.remove_worktree("target-id", delete_branch=True) is False

    assert simulated_deleted_branches == [fixture.metadata.branch]
    assert fixture.manager._meta_file.read_bytes() == original
    assert "branch deletion outcome unconfirmed" in caplog.text.lower()
    assert "branch not deleted" not in caplog.text.lower()


@pytest.mark.parametrize("outcome", ["timeout", "nonzero"])
def test_worktree_dispatch_uncertainty_reports_unconfirmed(
    removal_fixture: RemovalFixture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    original = fixture.manager._meta_file.read_bytes()
    original_git = fixture.run_git

    def late_failure(
        args: list[str],
        cwd: Path | None = None,
        check: bool = False,
        timeout: float | None = None,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        result = original_git(args, cwd, check, timeout)
        if args[:2] == ["worktree", "remove"]:
            if outcome == "timeout":
                raise subprocess.TimeoutExpired("git worktree", 30)
            return subprocess.CompletedProcess(args, 1, "", "late failure")
        return result

    monkeypatch.setattr(fixture.manager, "_run_git", late_failure)
    with caplog.at_level(logging.WARNING):
        assert fixture.manager.remove_worktree("target-id", delete_branch=True) is False

    assert not fixture.target.exists()
    assert fixture.manager._meta_file.read_bytes() == original
    assert "worktree removal outcome unconfirmed" in caplog.text.lower()
    assert not any(args[0] == "branch" for args in fixture.calls)


@pytest.mark.parametrize("phase", ["initial", "before-remove", "after-remove", "before-replace"])
def test_nonregular_catalog_is_never_opened(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    fixture.disappear = True
    original = fixture.manager._meta_file.read_bytes()
    original_lstat = Path.lstat
    original_read = Path.read_bytes
    original_git = fixture.run_git
    nonregular = phase == "initial"

    def catalog_stat(path: Path) -> object:
        if path == fixture.manager._meta_file and nonregular:
            return SimpleNamespace(st_mode=stat.S_IFIFO, st_file_attributes=0)
        return original_lstat(path)

    def safe_read(path: Path) -> bytes:
        if path == fixture.manager._meta_file and nonregular:
            pytest.fail("Attempted to open a simulated nonregular catalog")
        return original_read(path)

    def changed_git(
        args: list[str],
        cwd: Path | None = None,
        check: bool = False,
        timeout: float | None = None,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal nonregular
        result = original_git(args, cwd, check, timeout)
        if (phase == "before-remove" and args[:2] == ["worktree", "list"]) or (
            phase == "after-remove" and args[:2] == ["worktree", "remove"]
        ):
            nonregular = True
        return result

    def before_replace(_descriptor: int) -> None:
        nonlocal nonregular
        nonregular = True

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "lstat", catalog_stat)
        scoped.setattr(Path, "read_bytes", safe_read)
        scoped.setattr(fixture.manager, "_run_git", changed_git)
        if phase == "before-replace":
            scoped.setattr("os.fsync", before_replace)
        assert fixture.manager.remove_worktree("target-id") is False

    assert fixture.manager._meta_file.read_bytes() == original
    fixture.recursive_delete.assert_not_called()


def test_inaccessible_path_is_not_treated_as_confirmed_removed(
    removal_fixture: RemovalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = removal_fixture
    fixture.remove_code = 0
    original = fixture.manager._meta_file.read_bytes()
    original_git = fixture.run_git
    original_lstat = os.lstat
    dispatched = False

    def lost_access(path: str | Path, *, dir_fd: int | None = None) -> os.stat_result:
        if Path(path) == fixture.target and dispatched:
            raise PermissionError("cannot confirm target disappearance")
        return original_lstat(path, dir_fd=dir_fd)

    def dispatched_git(
        args: list[str],
        cwd: Path | None = None,
        check: bool = False,
        timeout: float | None = None,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal dispatched
        result = original_git(args, cwd, check, timeout)
        if args[:2] == ["worktree", "remove"]:
            dispatched = True
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr("os.lstat", lost_access)
        scoped.setattr("os.path.lexists", Mock(return_value=False))
        scoped.setattr(fixture.manager, "_run_git", dispatched_git)
        assert fixture.manager.remove_worktree("target-id") is False

    fixture.assert_retained(original)
