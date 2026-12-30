"""Environment fingerprint for feedback, retrospectives, and `doctor`: versions and coarse facts, never paths."""

from __future__ import annotations

import contextlib
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from antigravity_guard import __version__, _git
from antigravity_guard.github import run_gh
from antigravity_guard.plugin_data import install_salt, resolve_plugin_data_dir, salted_hash
from antigravity_guard.plugin_sync import find_agy

PROBE_TIMEOUT_SEC = 2
# `gh` 2.91 and later sends usage data and writes a device ID even for `gh --version`. A local probe must do neither.
_GH_QUIET_ENV = {"GH_TELEMETRY": "false", "DO_NOT_TRACK": "true"}
_OS_FAMILIES = {"darwin": "macos", "linux": "linux", "win32": "windows", "cygwin": "windows"}
_VERSION_RE = re.compile(r"\d{1,6}(?:\.\d{1,6}){1,3}")


def env_fingerprint(cwd: str | Path | None = None, *, hook_mode: bool = False) -> dict[str, Any]:
    """Describes this environment.

    `hook_mode` returns only `guard_version` and `os`: no subprocess, no disk access, no network. Otherwise tool
    versions are probed (None when a tool is missing, slow, or unreadable), and `env_hash` is added. `env_hash`
    uses only the OS family, Python `major.minor`, and the local install salt, so a tool update does not change it;
    it is None when local storage is unavailable.
    """
    os_family = _OS_FAMILIES.get(sys.platform, "other")
    fingerprint: dict[str, Any] = {"guard_version": __version__, "os": os_family}
    if hook_mode:
        return fingerprint
    root = Path(cwd) if cwd is not None else Path.cwd()
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    env_hash = None
    with contextlib.suppress(OSError):
        env_hash = salted_hash(install_salt(resolve_plugin_data_dir(create=True)), "env", os_family, python)
    return {
        **fingerprint,
        "python": python,
        "agy": _probe(_agy_version),
        "gh": _probe(lambda: run_gh(["--version"], timeout=PROBE_TIMEOUT_SEC, extra_env=_GH_QUIET_ENV)),
        "git": _probe(lambda: _git.run_git(root, "--version", timeout=PROBE_TIMEOUT_SEC)),
        "infigraph_dir": (Path(_git.resolve_common_repo_root(root)) / ".infigraph").is_dir(),
        "env_hash": env_hash,
    }


def _agy_version() -> subprocess.CompletedProcess[str] | None:
    agy = find_agy()
    if agy is None:
        return None
    return subprocess.run([agy, "--version"], capture_output=True, text=True, timeout=PROBE_TIMEOUT_SEC, check=False)


def _probe(run: Callable[[], subprocess.CompletedProcess[str] | None]) -> str | None:
    """Returns only the version number a tool prints, so no path or account name can enter the fingerprint."""
    try:
        result = run()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    match = _VERSION_RE.search(result.stdout or "") if result is not None and result.returncode == 0 else None
    return match[0] if match else None
