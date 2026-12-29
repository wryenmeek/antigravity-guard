"""Single-owner internal git subprocess execution, hook-env sanitization, and path helpers."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

GIT_HOOK_ENV_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
    }
)


def clean_env() -> dict[str, str]:
    """Return a copy of `os.environ` with git hook environment overrides stripped."""
    return {k: v for k, v in os.environ.items() if k not in GIT_HOOK_ENV_VARS}


def canonical_path(path: str | Path) -> str:
    """Normalize `path` with `os.path.realpath` when present on disk, else `os.path.abspath`."""
    raw = str(path)
    return os.path.realpath(raw) if os.path.exists(raw) else os.path.abspath(raw)


def run_git(
    repo_dir: str | Path, *args: str, timeout: int = 10, errors: str | None = None
) -> subprocess.CompletedProcess[str] | None:
    """Execute a fixed-binary git subcommand inside `repo_dir` with sanitized hook env.

    `errors` is the decode error handler. The default is strict; pass `"replace"` for output that can hold
    file content in any encoding, such as a diff.
    """
    try:
        return subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            errors=errors,
            timeout=timeout,
            check=False,
            env=clean_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def run_git_stdout(repo_dir: str | Path, *args: str, timeout: int = 5, errors: str | None = None) -> str | None:
    """Execute a git subcommand inside `repo_dir` and return stdout on exit code 0."""
    res = run_git(repo_dir, *args, timeout=timeout, errors=errors)
    return res.stdout if res is not None and res.returncode == 0 else None


def resolve_common_repo_root(start_dir: str | Path) -> str:
    """Resolve primary repository root using `--git-common-dir`."""
    start = str(start_dir)
    res = run_git(start, "rev-parse", "--git-common-dir", timeout=5)
    if res is not None and res.returncode == 0:
        common_dir = res.stdout.strip()
        if os.path.isabs(common_dir):
            return canonical_path(os.path.dirname(common_dir))
        return canonical_path(os.path.abspath(os.path.join(start, common_dir, "..")))
    return canonical_path(start)
