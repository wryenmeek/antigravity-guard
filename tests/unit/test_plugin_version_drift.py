"""Runtime CLI-vs-installed-plugin version drift: detection, CLI surfacing, and non-blocking hook warnings."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from antigravity_guard import __version__, cli, plugin_sync

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"


def _older(version: str) -> str:
    major, minor, patch = (int(part) for part in version.split(".")[:3])
    return f"{major - 1}.{minor}.{patch}" if major else f"0.0.{max(patch - 1, 0)}"


def _newer(version: str) -> str:
    major, minor, patch = (int(part) for part in version.split(".")[:3])
    return f"{major + 1}.{minor}.{patch}"


def _install(home: Path, manifest: object) -> Path:
    """Writes an installed plugin manifest under a fake home and returns the install directory."""
    install_dir = home / ".gemini" / "config" / "plugins" / "antigravity-guard"
    install_dir.mkdir(parents=True, exist_ok=True)
    text = manifest if isinstance(manifest, str) else json.dumps(manifest)
    (install_dir / "plugin.json").write_text(text, encoding="utf-8")
    return install_dir


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def test_default_install_dir_follows_home(fake_home: Path) -> None:
    assert plugin_sync.default_install_dir() == fake_home / ".gemini" / "config" / "plugins" / "antigravity-guard"


@pytest.mark.parametrize(
    ("installed", "relation", "remedy"),
    [
        (_older(__version__), "older than", "sync-plugin --clean-legacy"),
        (_newer(__version__), "newer than", "uv tool install --force ."),
        ("not-a-semver", "different from", "sync-plugin --clean-legacy"),
    ],
)
def test_drift_warning_names_relation_and_remedy(tmp_path: Path, installed: str, relation: str, remedy: str) -> None:
    install_dir = _install(tmp_path, {"name": "antigravity-guard", "version": installed})
    warning = plugin_sync.installed_plugin_version_drift(install_dir)
    assert warning is not None
    assert warning.startswith("[antigravity-guard] WARNING:")
    assert f"v{installed}" in warning and f"v{__version__}" in warning
    assert relation in warning and remedy in warning
    assert str(install_dir) in warning


@pytest.mark.parametrize(
    "manifest",
    [
        {"name": "antigravity-guard", "version": __version__},
        {"name": "antigravity-guard", "version": f"  {__version__}  "},
        {"name": "antigravity-guard"},
        {"name": "antigravity-guard", "version": 2},
        {"name": "antigravity-guard", "version": "   "},
        ["not", "an", "object"],
        "{not json",
    ],
)
def test_matching_or_malformed_manifest_yields_no_warning(tmp_path: Path, manifest: object) -> None:
    assert plugin_sync.installed_plugin_version_drift(_install(tmp_path, manifest)) is None


def test_absent_install_yields_no_warning(tmp_path: Path, fake_home: Path) -> None:
    assert plugin_sync.installed_plugin_version_drift(tmp_path / "missing") is None
    assert plugin_sync.installed_plugin_version_drift() is None


def test_unreadable_manifest_yields_no_warning(tmp_path: Path) -> None:
    install_dir = tmp_path / "antigravity-guard"
    (install_dir / "plugin.json").mkdir(parents=True)  # a directory where the file should be -> OSError
    assert plugin_sync.installed_plugin_version_drift(install_dir) is None


def test_warning_helper_swallows_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(_install_dir: Path | None = None) -> str | None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(cli, "installed_plugin_version_drift", _boom)
    cli._warn_installed_plugin_drift()
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def _run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["antigravity-guard", *argv])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    return int(exc.value.code or 0)


def test_validate_plugin_warns_on_drift_without_failing(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(fake_home, {"name": "antigravity-guard", "version": _older(__version__)})
    monkeypatch.setattr(cli, "validate_plugin_bundle", lambda **_kwargs: (True, []))
    assert _run_main(monkeypatch, "validate-plugin", "--skip-agy") == 0
    captured = capsys.readouterr()
    assert "validated cleanly" in captured.out
    assert "WARNING" not in captured.out
    assert "older than" in captured.err and "sync-plugin --clean-legacy" in captured.err


@pytest.mark.parametrize("installed", [__version__, None])
def test_validate_plugin_silent_when_matching_or_absent(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], installed: str | None
) -> None:
    if installed is not None:
        # The whole bundle, not only its manifest: `validate-plugin` also compares content.
        shutil.copytree(REPO_ROOT / "plugin", plugin_sync.default_install_dir())
    monkeypatch.setattr(cli, "validate_plugin_bundle", lambda **_kwargs: (True, []))
    assert _run_main(monkeypatch, "validate-plugin") == 0
    assert "WARNING" not in capsys.readouterr().err


def test_sync_plugin_checks_the_directory_it_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = _install(tmp_path, {"name": "antigravity-guard", "version": _newer(__version__)})
    monkeypatch.setattr(
        cli, "sync_plugin_local", lambda **_kwargs: {"installed_dir": str(stale), "version": __version__}
    )
    assert _run_main(monkeypatch, "sync-plugin") == 0
    captured = capsys.readouterr()
    assert f"Synced antigravity-guard v{__version__}" in captured.out
    assert "newer than" in captured.err and "uv tool install --force ." in captured.err


def test_sync_plugin_real_install_is_silent(
    tmp_path: Path, fake_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fresh sync from this checkout installs a manifest whose version matches the CLI, so no warning."""
    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.setattr(plugin_sync.shutil, "which", lambda _name: None)
    monkeypatch.delenv("AGY_BIN", raising=False)
    assert _run_main(monkeypatch, "sync-plugin", "--repo-root", str(repo_root)) == 0
    assert (fake_home / ".gemini" / "config" / "plugins" / "antigravity-guard" / "plugin.json").is_file()
    assert "WARNING" not in capsys.readouterr().err


def _hook(hook: str, home: Path, payload: dict[str, object]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PLUGIN_DATA=str(home / "pdata"),
        PYTHONPATH=os.pathsep.join(filter(None, [str(SRC_DIR), env.get("PYTHONPATH", "")])),
    )
    return subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", hook],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env=env,
    )


@pytest.mark.parametrize("hook", ["hook-pre-tool", "hook-post-tool"])
def test_hooks_warn_on_stderr_without_changing_their_decision(tmp_path: Path, hook: str) -> None:
    payload: dict[str, object] = {
        "conversationId": "drift-test",
        "cwd": str(tmp_path),
        "toolCall": {"name": "view_file", "args": {"AbsolutePath": str(tmp_path / "README.md")}},
    }
    clean_home, drift_home = tmp_path / "clean", tmp_path / "drift"
    clean_home.mkdir()
    _install(drift_home, {"name": "antigravity-guard", "version": _older(__version__)})

    clean = _hook(hook, clean_home, payload)
    drifted = _hook(hook, drift_home, payload)

    assert clean.returncode == drifted.returncode == 0
    assert drifted.stdout == clean.stdout
    assert "WARNING" not in clean.stderr
    assert "older than" in drifted.stderr and "sync-plugin --clean-legacy" in drifted.stderr


def test_hook_with_malformed_install_is_unchanged(tmp_path: Path) -> None:
    payload: dict[str, object] = {
        "conversationId": "drift-test",
        "cwd": str(tmp_path),
        "toolCall": {"name": "view_file", "args": {"AbsolutePath": str(tmp_path / "README.md")}},
    }
    clean_home, broken_home = tmp_path / "clean", tmp_path / "broken"
    clean_home.mkdir()
    _install(broken_home, "{not json")
    clean = _hook("hook-pre-tool", clean_home, payload)
    broken = _hook("hook-pre-tool", broken_home, payload)
    assert broken.returncode == 0
    assert broken.stdout == clean.stdout
    assert broken.stderr == clean.stderr
