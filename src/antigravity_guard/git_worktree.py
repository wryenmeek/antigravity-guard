"""Validated git context resolution and merged branch/worktree pruning."""

from __future__ import annotations

import contextlib
import os
import subprocess
from typing import Any


def resolve_trusted_cwd(raw_cwd: object) -> str | None:
    """Validates an untrusted hook `cwd` against option injection and relative paths.

    Preserves compatibility with unit tests that patch `os.path.isdir` on synthetic
    absolute paths by canonicalizing with `os.path.realpath` when present on disk.
    """
    if not isinstance(raw_cwd, str):
        return None
    cleaned = raw_cwd.strip()
    if not cleaned or cleaned.startswith("-") or "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
        return None
    normalized = os.path.normpath(cleaned)
    if not os.path.isabs(normalized) or not os.path.isdir(normalized):
        return None
    return os.path.realpath(normalized) if os.path.exists(normalized) else normalized


def _canonical_path(path: str) -> str:
    """Normalizes a path with `os.path.realpath` when present on disk."""
    return os.path.realpath(path) if os.path.exists(path) else os.path.abspath(path)


def _sanitize_cli_dir(cwd: str | None) -> str:
    """Validates an explicit CLI directory string without assuming mocked dirs exist on disk."""
    if not isinstance(cwd, str) or not cwd.strip():
        return os.getcwd()
    cleaned = cwd.strip()
    if cleaned.startswith("-") or "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
        raise ValueError(f"Invalid working directory path: {cwd!r}")
    return _canonical_path(os.path.normpath(cleaned))


_GIT_HOOK_ENV_VARS = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"})


def clean_hook_env() -> dict[str, str]:
    """Returns a copy of `os.environ` with git hook variables stripped."""
    return {k: v for k, v in os.environ.items() if k not in _GIT_HOOK_ENV_VARS}


def _run_git(repo_dir: str, *args: str, timeout: int = 10) -> subprocess.CompletedProcess[str] | None:
    """Executes a fixed-binary git subcommand inside `repo_dir` without changing process CWD."""
    clean_env = clean_hook_env()
    try:
        return subprocess.run(
            ["git", "-C", repo_dir, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=clean_env,
        )
    except Exception:
        return None


def resolve_worktree_root(raw_cwd: object) -> str | None:
    """Resolves the active checkout/worktree root (`--show-toplevel`) from a hook `cwd`."""
    trusted_cwd = resolve_trusted_cwd(raw_cwd)
    if trusted_cwd is None:
        return None
    res = _run_git(trusted_cwd, "rev-parse", "--show-toplevel", timeout=5)
    if res and res.returncode == 0 and res.stdout.strip():
        return _canonical_path(res.stdout.strip())
    return trusted_cwd


def resolve_git_context(raw_cwd: object) -> tuple[str | None, bool, str]:
    """Resolves `(repo_root, is_worktree, current_branch)` from a hook `cwd` safely."""
    trusted_cwd = resolve_trusted_cwd(raw_cwd)
    if trusted_cwd is None:
        return None, False, ""

    head_res = _run_git(trusted_cwd, "rev-parse", "--abbrev-ref", "HEAD", timeout=5)
    current_branch = head_res.stdout.strip() if head_res and head_res.returncode == 0 else ""

    git_dir_res = _run_git(trusted_cwd, "rev-parse", "--git-dir", timeout=5)
    common_res = _run_git(trusted_cwd, "rev-parse", "--git-common-dir", timeout=5)
    if not (git_dir_res and common_res and git_dir_res.returncode == 0 and common_res.returncode == 0):
        return trusted_cwd, False, current_branch

    git_dir = git_dir_res.stdout.strip()
    common_dir = common_res.stdout.strip()
    abs_git_dir = git_dir if os.path.isabs(git_dir) else os.path.abspath(os.path.join(trusted_cwd, git_dir))
    abs_common_dir = common_dir if os.path.isabs(common_dir) else os.path.abspath(os.path.join(trusted_cwd, common_dir))
    is_worktree = "worktrees" in git_dir or abs_git_dir != abs_common_dir

    if os.path.isabs(common_dir):
        repo_root = os.path.dirname(common_dir)
    else:
        repo_root = os.path.abspath(os.path.join(trusted_cwd, common_dir, ".."))
    return repo_root, is_worktree, current_branch


def _resolve_common_repo_root(start_dir: str) -> str:
    """Resolves primary repository root using `--git-common-dir` so worktree callers clean safely."""
    res = _run_git(start_dir, "rev-parse", "--git-common-dir", timeout=5)
    if res and res.returncode == 0:
        common_dir = res.stdout.strip()
        if os.path.isabs(common_dir):
            return _canonical_path(os.path.dirname(common_dir))
        return _canonical_path(os.path.abspath(os.path.join(start_dir, common_dir, "..")))
    return _canonical_path(start_dir)


def _parse_porcelain_worktrees(stdout: str) -> list[dict[str, str]]:
    """Parses `git worktree list --porcelain` entries into path/branch dictionaries."""
    worktrees: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                worktrees.append(current)
                current = {}
        elif line.startswith("worktree "):
            current["path"] = line.split(" ", 1)[1]
        elif line.startswith("branch refs/heads/"):
            current["branch"] = line.split("refs/heads/", 1)[1]
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = "true"
    if current:
        worktrees.append(current)
    return worktrees


def _collect_prune_candidates(repo_root: str, protected: set[str], default_branch: str) -> list[str]:
    """Finds non-protected local branches that are `[gone]` upstream or merged into default_branch."""
    candidates: set[str] = set()
    vv_res = _run_git(repo_root, "branch", "-vv")
    if vv_res and vv_res.returncode == 0:
        for raw_line in vv_res.stdout.splitlines():
            line = raw_line.strip()
            if ": gone]" in line:
                branch = line.split()[0].lstrip("*+").strip()
                if branch and branch not in protected:
                    candidates.add(branch)

    merged_res = _run_git(repo_root, "branch", "--merged", default_branch)
    if merged_res and merged_res.returncode == 0:
        for raw_line in merged_res.stdout.splitlines():
            branch = raw_line.strip().lstrip("*+").strip()
            if branch and branch not in protected:
                candidates.add(branch)
    return sorted(candidates)


def _is_path_protected(wt_path: str, protected_paths: set[str]) -> bool:
    """Returns True if `wt_path` equals or contains any protected path (case-normalized)."""
    norm_wt = os.path.normcase(wt_path)
    for protected_path in protected_paths:
        norm_p = os.path.normcase(protected_path)
        if norm_p == norm_wt:
            return True
        with contextlib.suppress(ValueError):
            if os.path.commonpath([norm_wt, norm_p]) == norm_wt:
                return True
    return False


def _is_worktree_safe_to_prune(wt: dict[str, str], protected_paths: set[str]) -> bool:
    """Returns True only when a linked worktree is unlocked, non-protected, and provably clean."""
    raw_path = wt.get("path")
    if not raw_path:
        return False
    wt_path = _canonical_path(raw_path)
    if _is_path_protected(wt_path, protected_paths) or wt.get("locked") == "true":
        return False
    if not os.path.exists(wt_path):
        return True
    status_res = _run_git(wt_path, "status", "--porcelain", "--untracked-files=normal", timeout=10)
    if status_res is None or status_res.returncode != 0:
        return False
    return not status_res.stdout.strip()


def _prune_single_candidate(
    repo_root: str,
    branch: str,
    branch_to_wt: dict[str, dict[str, str]],
    protected_paths: set[str],
) -> tuple[dict[str, str] | None, bool]:
    """Removes a safe linked worktree (if any) and deletes the local merged branch."""
    pruned_wt: dict[str, str] | None = None
    if branch in branch_to_wt:
        wt = branch_to_wt[branch]
        if not _is_worktree_safe_to_prune(wt, protected_paths):
            return None, False
        wt_path = os.path.abspath(wt["path"])
        if os.path.exists(wt_path):
            rm_res = _run_git(repo_root, "worktree", "remove", "--", wt_path)
            if not (rm_res and rm_res.returncode == 0):
                return None, False
        else:
            prune_res = _run_git(repo_root, "worktree", "prune")
            if not (prune_res and prune_res.returncode == 0):
                return None, False
        pruned_wt = {"branch": branch, "path": wt_path}

    del_res = _run_git(repo_root, "branch", "-D", "--", branch)
    return pruned_wt, bool(del_res and del_res.returncode == 0)


def _print_prune_summary(pruned_branches: list[str], pruned_worktrees: list[dict[str, str]]) -> None:
    """Prints human-readable summary of pruned branches and worktrees."""
    if not pruned_branches and not pruned_worktrees:
        print("[Antigravity Prune] Working tree is clean. No stale branches or worktrees to prune.")
        return
    print(
        f"[Antigravity Prune] Successfully pruned {len(pruned_branches)} merged branch(es) and {len(pruned_worktrees)} worktree(s)."
    )
    for branch in pruned_branches:
        print(f"  - Deleted branch: {branch}")
    for wt in pruned_worktrees:
        print(f"  - Removed worktree: {wt['path']} ({wt['branch']})")


def _detect_protected_branches(repo_root: str, invoking_dir: str | None = None) -> tuple[str, set[str]]:
    """Determines default branch and protected branch names for a repository."""
    head_res = _run_git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    current_branch = head_res.stdout.strip() if head_res and head_res.returncode == 0 else ""
    remote_res = _run_git(repo_root, "symbolic-ref", "refs/remotes/origin/HEAD", "--short")
    remote_head = remote_res.stdout.strip() if remote_res and remote_res.returncode == 0 else ""
    default_branch = remote_head.replace("origin/", "") if remote_head else "main"
    protected = {"main", "master", "develop", default_branch}
    if current_branch and current_branch != "HEAD":
        protected.add(current_branch)
    if invoking_dir:
        inv_res = _run_git(invoking_dir, "rev-parse", "--abbrev-ref", "HEAD")
        inv_branch = inv_res.stdout.strip() if inv_res and inv_res.returncode == 0 else ""
        if inv_branch and inv_branch != "HEAD":
            protected.add(inv_branch)
    protected.discard("")
    return default_branch, protected


def _cleanup_empty_worktrees_dir(repo_root: str) -> None:
    """Removes empty `.worktrees` directory after pruning if no worktrees remain."""
    worktrees_dir = os.path.join(repo_root, ".worktrees")
    if os.path.isdir(worktrees_dir) and not os.listdir(worktrees_dir):
        with contextlib.suppress(OSError):
            os.rmdir(worktrees_dir)


def _prune_completed_untracked_ledgers(repo_root: str) -> list[str]:
    """Removes untracked/gitignored VERIFIED_COMPLETE issue audit ledgers after merge."""
    import json
    from pathlib import Path

    reviews_dir = Path(repo_root) / ".infigraph" / "reviews"
    if not reviews_dir.is_dir():
        return []
    pruned: list[str] = []
    for ledger in sorted(reviews_dir.glob("issue_*_audit.json")):
        rel = str(ledger.relative_to(repo_root))
        tracked = _run_git(repo_root, "ls-files", "--error-unmatch", rel, timeout=5)
        if tracked and tracked.returncode == 0:
            continue
        with contextlib.suppress(OSError, json.JSONDecodeError):
            data = json.loads(ledger.read_text(encoding="utf-8"))
            if isinstance(data, dict) and str(data.get("audit_phase") or "").upper() == "VERIFIED_COMPLETE":
                ledger.unlink()
                pruned.append(rel)
    return pruned


def prune_merged_branches_and_worktrees(cwd: str | None = None, quiet: bool = False) -> dict[str, Any]:
    """Prunes branches merged into default branch or gone upstream, plus clean linked worktrees."""
    start_dir = _sanitize_cli_dir(cwd)
    repo_root = _resolve_common_repo_root(start_dir)
    _run_git(repo_root, "fetch", "--prune", timeout=30)
    default_branch, protected = _detect_protected_branches(repo_root, invoking_dir=start_dir)

    wt_res = _run_git(repo_root, "worktree", "list", "--porcelain")
    if wt_res is None or wt_res.returncode != 0:
        if not quiet:
            _print_prune_summary([], [])
        return {
            "pruned_branches": [],
            "pruned_worktrees": [],
            "pruned_ledgers": [],
        }
    worktrees = _parse_porcelain_worktrees(wt_res.stdout)
    branch_to_wt = {wt["branch"]: wt for wt in worktrees if "branch" in wt}
    main_wt_path = _canonical_path(worktrees[0]["path"]) if worktrees else _canonical_path(repo_root)
    invoking_root = resolve_worktree_root(start_dir) or start_dir
    protected_paths = {main_wt_path, invoking_root}

    pruned_worktrees: list[dict[str, str]] = []
    pruned_branches: list[str] = []
    for branch in _collect_prune_candidates(repo_root, protected, default_branch):
        wt_entry, branch_deleted = _prune_single_candidate(repo_root, branch, branch_to_wt, protected_paths)
        if wt_entry:
            pruned_worktrees.append(wt_entry)
        if branch_deleted:
            pruned_branches.append(branch)

    _run_git(repo_root, "worktree", "prune")
    _cleanup_empty_worktrees_dir(repo_root)
    pruned_ledgers = _prune_completed_untracked_ledgers(repo_root)

    if not quiet:
        _print_prune_summary(pruned_branches, pruned_worktrees)
    return {
        "pruned_branches": pruned_branches,
        "pruned_worktrees": pruned_worktrees,
        "pruned_ledgers": pruned_ledgers,
    }
