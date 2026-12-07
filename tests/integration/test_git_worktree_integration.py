"""Real git worktree & filesystem integration tests for hook guards and pruning."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import antigravity_guard.cli as guard_cli
from tests.conftest import GitWorktreeFixture, _clean_git_env


def test_real_worktree_blocks_merge_and_prunes_cleanly(git_worktree_env: GitWorktreeFixture) -> None:
    """Real git worktree triggers merge block inside .worktrees/ and cleans up on prune."""
    # 1. PreToolUse inside real linked worktree denies gh pr merge
    payload = {
        "conversationId": "12345678-1234-4234-8234-1234567890ab",
        "cwd": str(git_worktree_env.worktree_dir),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 10 --merge"}},
    }
    stdout_buf = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", stdout_buf):
        guard_cli.handle_pre_tool_hook()

    res = json.loads(stdout_buf.getvalue())
    assert res["decision"] == "deny"
    assert "WORKTREE GUARD BLOCKED" in res["reason"]

    # 2. Pruning from primary repo removes real linked worktree and merged branch
    prune_res = guard_cli.prune_merged_branches_and_worktrees(str(git_worktree_env.repo_dir), quiet=True)
    assert git_worktree_env.branch_name in prune_res["pruned_branches"]
    assert not git_worktree_env.worktree_dir.exists()
    branches = subprocess.run(
        ["git", "-C", str(git_worktree_env.repo_dir), "branch", "--list", git_worktree_env.branch_name],
        capture_output=True,
        text=True,
        check=True,
        env=_clean_git_env(),
    )
    assert branches.stdout.strip() == ""


def test_real_dash_f_commit_msg_resolves_relative_to_payload_cwd(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relative -F path resolves inside repo_dir (never process CWD) and blocks ../ traversal."""
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    msg_file = git_worktree_env.repo_dir / "COMMIT_EDITMSG"
    msg_file.write_text("feat: real git commit\n", encoding="utf-8")

    cid = "12345678-1234-4234-8234-1234567890ab"
    payload = {
        "conversationId": cid,
        "cwd": str(git_worktree_env.repo_dir),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -F COMMIT_EDITMSG"}},
    }
    stdout_buf = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", stdout_buf):
        guard_cli.handle_pre_tool_hook()

    out = json.loads(stdout_buf.getvalue())
    assert out["decision"] == "allow"
    assert f"Antigravity-Session-ID: {cid}" in msg_file.read_text(encoding="utf-8")
    assert not (other_cwd / "COMMIT_EDITMSG").exists()

    # Traverse outside repo_dir via relative ../outside.txt
    outside_msg = git_worktree_env.repo_dir.parent / "outside.txt"
    outside_msg.write_text("escape attempt\n", encoding="utf-8")
    bad_payload = {
        "conversationId": cid,
        "cwd": str(git_worktree_env.repo_dir),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -F ../outside.txt"}},
    }
    bad_out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(bad_payload))), patch("sys.stdout", bad_out):
        guard_cli.handle_pre_tool_hook()

    denied = json.loads(bad_out.getvalue())
    assert denied["decision"] == "deny"
    assert outside_msg.read_text(encoding="utf-8") == "escape attempt\n"


def _init_disposable_repo(repo: Path) -> None:
    """Initializes a clean disposable git repo on `main` with one committed file."""
    repo.mkdir(parents=True, exist_ok=True)
    env = _clean_git_env()
    for args in (
        ["init", "--initial-branch=main"],
        ["config", "user.name", "Test Agent"],
        ["config", "user.email", "test@example.com"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=15, env=env)
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True, capture_output=True, timeout=15, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )


def test_prune_preserves_dirty_zero_commit_invoking_worktree(tmp_path: Path) -> None:
    """CLI prune run from a dirty 0-commit linked worktree preserves branch, worktree, and dirty files."""
    repo = tmp_path / "repo"
    _init_disposable_repo(repo)
    env = _clean_git_env()

    subprocess.run(
        ["git", "-C", str(repo), "branch", "feat/stale-merged"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )
    wt_dir = repo / ".worktrees" / "zero-wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", "feat/zero-commit", str(wt_dir), "main"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )
    (wt_dir / "tracked.txt").write_text("dirty edit\n", encoding="utf-8")
    (wt_dir / "untracked.txt").write_text("new file\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", "prune", "--quiet", "--cwd", str(wt_dir)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert wt_dir.is_dir()
    assert (wt_dir / "tracked.txt").read_text(encoding="utf-8") == "dirty edit\n"
    assert (wt_dir / "untracked.txt").read_text(encoding="utf-8") == "new file\n"

    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        env=env,
    ).stdout
    assert "feat/zero-commit" in branches
    assert "feat/stale-merged" not in branches


def test_prune_preserves_clean_zero_commit_invoking_worktree(tmp_path: Path) -> None:
    """Prune run from a clean 0-commit linked worktree keeps active branch and HEAD intact."""
    repo = tmp_path / "repo"
    _init_disposable_repo(repo)
    env = _clean_git_env()

    subprocess.run(
        ["git", "-C", str(repo), "branch", "feat/stale-merged"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )
    wt_dir = repo / ".worktrees" / "clean-zero-wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", "feat/clean-zero", str(wt_dir), "main"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )

    nested_dir = wt_dir / "nested" / "sub"
    nested_dir.mkdir(parents=True)
    res = guard_cli.prune_merged_branches_and_worktrees(str(nested_dir), quiet=True)
    assert res["pruned_branches"] == ["feat/stale-merged"]
    assert wt_dir.is_dir()
    head_branch = subprocess.run(
        ["git", "-C", str(wt_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        env=env,
    ).stdout.strip()
    assert head_branch == "feat/clean-zero"


def test_prune_skips_staged_dirty_and_locked_secondary_worktrees(tmp_path: Path) -> None:
    """Prune skips staged, unstaged-dirty, untracked-only, and locked secondary worktrees while removing clean ones."""
    repo = tmp_path / "repo"
    _init_disposable_repo(repo)
    env = _clean_git_env()

    clean_wt = repo / ".worktrees" / "clean-wt"
    staged_wt = repo / ".worktrees" / "staged-wt"
    dirty_wt = repo / ".worktrees" / "dirty-wt"
    untracked_wt = repo / ".worktrees" / "untracked-only-wt"
    locked_wt = repo / ".worktrees" / "locked-wt"
    for branch, wt in (
        ("feat/clean-merged", clean_wt),
        ("feat/staged-wt", staged_wt),
        ("feat/dirty-wt", dirty_wt),
        ("feat/untracked-only-wt", untracked_wt),
        ("feat/locked-wt", locked_wt),
    ):
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", branch, str(wt), "main"],
            check=True,
            capture_output=True,
            timeout=15,
            env=env,
        )

    (staged_wt / "staged.txt").write_text("staged work\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(staged_wt), "add", "staged.txt"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )
    (dirty_wt / "tracked.txt").write_text("unstaged edit\n", encoding="utf-8")
    nested_untracked = untracked_wt / "sub" / "note.txt"
    nested_untracked.parent.mkdir(parents=True)
    nested_untracked.write_text("nested untracked\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "lock", str(locked_wt)],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )

    res = guard_cli.prune_merged_branches_and_worktrees(str(repo), quiet=True)
    assert res["pruned_branches"] == ["feat/clean-merged"]
    assert not clean_wt.exists()
    assert staged_wt.is_dir()
    assert (staged_wt / "staged.txt").read_text(encoding="utf-8") == "staged work\n"
    assert dirty_wt.is_dir()
    assert (dirty_wt / "tracked.txt").read_text(encoding="utf-8") == "unstaged edit\n"
    assert untracked_wt.is_dir()
    assert nested_untracked.read_text(encoding="utf-8") == "nested untracked\n"
    assert locked_wt.is_dir()

    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        env=env,
    ).stdout
    assert "feat/staged-wt" in branches
    assert "feat/dirty-wt" in branches
    assert "feat/untracked-only-wt" in branches
    assert "feat/locked-wt" in branches
    assert "feat/clean-merged" not in branches
