"""TDD tests for Step 4b: WorktreeManager.create_worktree retention-first safety."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agentcli.worktree.manager import WorktreeManager


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True
    )


def test_create_worktree_characterization_valid_idempotent_and_existing_branch(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = WorktreeManager(repo_root=repo)

    # New branch
    wt1 = mgr.create_worktree("feat/alpha")
    assert Path(wt1.path).is_dir()
    # Idempotent repeat
    wt1_again = mgr.create_worktree("feat/alpha")
    assert wt1_again.path == wt1.path
    assert wt1_again.branch == "feat/alpha"

    # Existing branch checkout
    subprocess.run(["git", "branch", "existing-br"], cwd=repo, check=True, capture_output=True)
    wt2 = mgr.create_worktree("existing-br")
    assert Path(wt2.path).is_dir()
    assert wt2.branch == "existing-br"


def test_create_worktree_retains_preexisting_uncataloged_directory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = WorktreeManager(repo_root=repo)

    target = mgr.worktree_base_dir / "untracked_dir"
    target.mkdir(parents=True, exist_ok=True)
    sentinel = target / "sentinel.txt"
    sentinel.write_text("do-not-delete", encoding="utf-8")

    with pytest.raises(RuntimeError, match="retained"):
        mgr.create_worktree("untracked_dir")

    assert target.is_dir()
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete"


def test_create_worktree_refuses_sanitized_branch_collision(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = WorktreeManager(repo_root=repo)

    wt_first = mgr.create_worktree("feat/a")
    marker = Path(wt_first.path) / "keep.txt"
    marker.write_text("alive", encoding="utf-8")

    with pytest.raises(RuntimeError, match="retained"):
        mgr.create_worktree("feat_a")

    assert Path(wt_first.path).is_dir()
    assert marker.read_text(encoding="utf-8") == "alive"


@pytest.mark.parametrize("bad_branch", [".", ".."])
def test_create_worktree_refuses_dot_and_traversal_branch_names(
    tmp_path: Path, bad_branch: str
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = WorktreeManager(repo_root=repo)
    sentinel = mgr.worktree_base_dir.parent / "keep_agentcli.txt"
    sentinel.write_text("safe", encoding="utf-8")

    with pytest.raises(ValueError):
        mgr.create_worktree(bad_branch)

    assert sentinel.read_text(encoding="utf-8") == "safe"


def test_create_worktree_retains_preexisting_non_dir_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = WorktreeManager(repo_root=repo)

    target_file = mgr.worktree_base_dir / "file_collision"
    target_file.write_text("precious-file", encoding="utf-8")

    with pytest.raises(RuntimeError):
        mgr.create_worktree("file_collision")

    assert target_file.is_file()
    assert target_file.read_text(encoding="utf-8") == "precious-file"


def test_create_worktree_rejects_leading_dash_branch_and_base_ref(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = WorktreeManager(repo_root=repo)

    with pytest.raises(ValueError):
        mgr.create_worktree("--force")

    with pytest.raises(ValueError):
        mgr.create_worktree("safe-branch", base_ref="--orphan")
