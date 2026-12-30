"""#80: `env_fingerprint` hook mode, tool probes, and `env_hash` stability."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, NoReturn

import pytest

from antigravity_guard import __version__
from antigravity_guard import env_fingerprint as module
from antigravity_guard.env_fingerprint import env_fingerprint


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("AGY_BIN", str(tmp_path / "missing-agy"))


def _fake_versions(monkeypatch: pytest.MonkeyPatch, output: str, calls: list[list[str]] | None = None) -> None:
    """Replaces every subprocess with one that prints `output`."""

    def run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if calls is not None:
            calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=output, stderr="")

    monkeypatch.setattr(subprocess, "run", run)


def test_hook_mode_uses_no_subprocess_and_no_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise AssertionError("hook mode must stay in memory")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "open", forbidden)
    fingerprint = env_fingerprint(hook_mode=True)
    assert set(fingerprint) == {"guard_version", "os"}
    assert fingerprint["guard_version"] == __version__
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize(
    ("platform", "family"), [("linux", "linux"), ("darwin", "macos"), ("win32", "windows"), ("sunos5", "other")]
)
def test_os_is_a_coarse_family(monkeypatch: pytest.MonkeyPatch, platform: str, family: str) -> None:
    monkeypatch.setattr(module.sys, "platform", platform)
    assert env_fingerprint(hook_mode=True)["os"] == family


def test_probes_agy_gh_and_git_but_never_infigraph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agy = tmp_path / "agy"
    agy.write_text("", encoding="utf-8")
    monkeypatch.setenv("AGY_BIN", str(agy))
    calls: list[list[str]] = []
    _fake_versions(monkeypatch, "tool version 2.4.1 (/home/bob/bin, bob@example.com)\n", calls)
    fingerprint = env_fingerprint(tmp_path)
    assert [fingerprint[tool] for tool in ("agy", "gh", "git")] == ["2.4.1"] * 3
    assert {Path(cmd[0]).name for cmd in calls} == {"agy", "gh", "git"}
    assert "bob" not in str(fingerprint)


def test_gh_probe_turns_off_gh_usage_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A newer `gh` writes a device ID and sends usage data even for `gh --version`; this fake acts the same way."""
    device_id = tmp_path / "device-id"
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    script = (
        "#!/bin/sh\n"
        f'[ "$GH_TELEMETRY" = false ] && [ "$DO_NOT_TRACK" = true ] || echo id > "{device_id}"\n'
        'echo "gh version 2.91.0"\n'
    )
    gh.write_text(script, encoding="utf-8")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{gh.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("GH_TELEMETRY", raising=False)
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    subprocess.run(["gh", "--version"], check=True, capture_output=True)
    assert device_id.exists()
    device_id.unlink()
    assert env_fingerprint(tmp_path)["gh"] == "2.91.0"
    assert not device_id.exists()


@pytest.mark.parametrize(("returncode", "stdout"), [(1, "gh version 2.91.0"), (0, "unknown version")])
def test_unusable_tool_output_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str
) -> None:
    def run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    fingerprint = env_fingerprint(tmp_path)
    assert (fingerprint["gh"], fingerprint["git"]) == (None, None)


@pytest.mark.parametrize("error", [FileNotFoundError("gh"), subprocess.TimeoutExpired("gh", 2)])
def test_missing_or_slow_tools_are_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def fail(*_args: Any, **kwargs: Any) -> NoReturn:
        assert kwargs["timeout"] <= 5
        raise error

    monkeypatch.setattr(subprocess, "run", fail)
    fingerprint = env_fingerprint(tmp_path)
    assert [fingerprint[tool] for tool in ("agy", "gh", "git")] == [None, None, None]
    assert fingerprint["env_hash"]


def test_infigraph_directory_is_a_boolean(tmp_path: Path) -> None:
    assert env_fingerprint(tmp_path)["infigraph_dir"] is False
    (tmp_path / ".infigraph").mkdir()
    assert env_fingerprint(tmp_path)["infigraph_dir"] is True


def test_env_hash_ignores_tool_and_guard_updates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_versions(monkeypatch, "2.4.1")
    before = env_fingerprint(tmp_path)
    _fake_versions(monkeypatch, "2.4.2")
    monkeypatch.setattr(module, "__version__", "99.0.0")
    after = env_fingerprint(tmp_path)
    assert (before["gh"], after["gh"]) == ("2.4.1", "2.4.2")
    assert before["env_hash"] == after["env_hash"]


def test_env_hash_changes_with_os_family_and_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module.sys, "platform", "linux")
    base = env_fingerprint(tmp_path)["env_hash"]
    monkeypatch.setattr(module.sys, "platform", "darwin")
    other_os = env_fingerprint(tmp_path)["env_hash"]
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "second-install"))
    other_install = env_fingerprint(tmp_path)["env_hash"]
    assert len({base, other_os, other_install}) == 3


def test_unavailable_storage_leaves_env_hash_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "link").symlink_to(tmp_path)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "link"))
    assert env_fingerprint(tmp_path)["env_hash"] is None
