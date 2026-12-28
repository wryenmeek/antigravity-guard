"""#163: installed bundle content drift that equal versions hide, and the hook latency invariant (ADR-0005)."""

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
REMEDY = "antigravity-guard sync-plugin --clean-legacy"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository root holding a copy of the real bundle, so tests can edit it."""
    root = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "plugin", root / "plugin")
    return root


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("AGY_BIN", raising=False)
    monkeypatch.setattr(plugin_sync.shutil, "which", lambda _name: None)
    return home


@pytest.fixture
def installed(repo: Path, fake_home: Path) -> Path:
    """The bundle of `repo`, installed into the fake home by the real sync."""
    return Path(plugin_sync.sync_plugin_local(repo_root=repo)["installed_dir"])


def _run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["antigravity-guard", *argv])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    return int(exc.value.code or 0)


# --- plugin_content_hash -------------------------------------------------------------------------------------------


def test_content_hash_is_stable_and_covers_paths_and_bytes(repo: Path) -> None:
    plugin = repo / "plugin"
    original = plugin_sync.plugin_content_hash(plugin)
    assert original is not None and len(original) == 64
    assert plugin_sync.plugin_content_hash(REPO_ROOT / "plugin") == original

    rules = plugin / "rules" / "AGENTS.md"
    text = rules.read_bytes()
    rules.write_bytes(text + b"\n## 99. New section\n")
    assert plugin_sync.plugin_content_hash(plugin) != original
    rules.write_bytes(text)
    assert plugin_sync.plugin_content_hash(plugin) == original

    rules.rename(rules.with_name("RENAMED.md"))
    assert plugin_sync.plugin_content_hash(plugin) != original


def test_content_hash_separates_names_from_bytes(tmp_path: Path) -> None:
    """Moving a byte between a file's name and its content changes the hash."""
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    (one / "ab").write_bytes(b"c")
    (two / "a").write_bytes(b"bc")
    assert plugin_sync.plugin_content_hash(one) != plugin_sync.plugin_content_hash(two)


def test_content_hash_ignores_install_metadata_and_generated_files(repo: Path) -> None:
    plugin = repo / "plugin"
    original = plugin_sync.plugin_content_hash(plugin)
    (plugin / "installed_version.json").write_text("{}", encoding="utf-8")
    (plugin / ".DS_Store").write_bytes(b"\0")
    cache = plugin / "workflows" / "pr-triage" / "__pycache__"
    cache.mkdir()
    (cache / "workflow.cpython-311.pyc").write_bytes(b"\0")
    assert plugin_sync.plugin_content_hash(plugin) == original

    # Only the metadata file at the bundle root is generated; the same name deeper down is content.
    (plugin / "rules" / "installed_version.json").write_text("{}", encoding="utf-8")
    assert plugin_sync.plugin_content_hash(plugin) != original


def test_content_hash_of_absent_empty_or_unreadable_bundle_is_none(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert plugin_sync.plugin_content_hash(tmp_path / "missing") is None
    (tmp_path / "empty").mkdir()
    assert plugin_sync.plugin_content_hash(tmp_path / "empty") is None

    def _denied(_self: Path) -> bytes:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_bytes", _denied)
    assert plugin_sync.plugin_content_hash(repo / "plugin") is None


def test_unlistable_subdirectory_gives_no_hash_instead_of_a_partial_one(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_scandir = os.scandir

    def _scandir(path: str | os.PathLike[str]) -> object:
        if os.fspath(path).endswith("rules"):
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", _scandir)
    assert plugin_sync.plugin_content_hash(repo / "plugin") is None


# --- installed_plugin_content_drift --------------------------------------------------------------------------------


def test_fresh_sync_compares_equal_even_with_links_and_generated_files(repo: Path, fake_home: Path) -> None:
    """Whatever sync copies, resolves, or adds, a fresh install has no drift."""
    plugin = repo / "plugin"
    (repo / "shared").mkdir()
    (repo / "shared" / "extra.md").write_text("shared\n", encoding="utf-8")
    (plugin / "rules" / "linked.md").symlink_to(repo / "shared" / "extra.md")
    (plugin / "shared").symlink_to(repo / "shared", target_is_directory=True)
    (plugin / "empty").mkdir()
    (plugin / ".DS_Store").write_bytes(b"\0")
    (plugin / "installed_version.json").write_text("{}", encoding="utf-8")

    dest = Path(plugin_sync.sync_plugin_local(repo_root=repo)["installed_dir"])
    assert plugin_sync.installed_plugin_content_drift(repo) is None
    recorded = json.loads((dest / "installed_version.json").read_text(encoding="utf-8"))
    assert recorded == {"version": __version__, "content_sha256": plugin_sync.plugin_content_hash(dest)}

    (repo / "shared" / "extra.md").write_text("changed\n", encoding="utf-8")
    assert plugin_sync.installed_plugin_content_drift(repo) is not None


def test_repo_change_after_sync_is_drift(repo: Path, installed: Path) -> None:
    (repo / "plugin" / "rules" / "AGENTS.md").write_text("# newer rules\n", encoding="utf-8")
    warning = plugin_sync.installed_plugin_content_drift(repo)
    assert warning is not None and warning.startswith("[antigravity-guard] WARNING:")
    assert REMEDY in warning and str(installed) in warning


def test_local_edit_of_the_install_is_drift(repo: Path, installed: Path) -> None:
    """The recorded hash still matches the repository here; the files on disk do not."""
    (installed / "rules" / "AGENTS.md").write_text("# edited by hand\n", encoding="utf-8")
    assert REMEDY in (plugin_sync.installed_plugin_content_drift(repo) or "")


def test_differing_recorded_hash_is_drift(repo: Path, installed: Path) -> None:
    metadata = {"version": __version__, "content_sha256": "0" * 64}
    (installed / "installed_version.json").write_text(json.dumps(metadata), encoding="utf-8")
    assert REMEDY in (plugin_sync.installed_plugin_content_drift(repo) or "")


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        json.dumps({"version": __version__}).encode(),
        json.dumps({"version": __version__, "content_sha256": 7}).encode(),
        json.dumps({"version": __version__, "content_sha256": None}).encode(),
        b"[1, 2]",
        b"null",
        b"{not json",
        b"\xff\xfe\x00",
        b"",
    ],
)
def test_absent_malformed_or_legacy_metadata(
    repo: Path,
    installed: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    metadata: bytes | None,
) -> None:
    """Unusable metadata never blocks: current files stay silent, and stale files are still found."""
    path = installed / "installed_version.json"
    path.unlink()
    if metadata is not None:
        path.write_bytes(metadata)
    monkeypatch.setattr(cli, "validate_plugin_bundle", lambda **_kwargs: (True, []))
    assert _run_main(monkeypatch, "validate-plugin", "--repo-root", str(repo)) == 0
    assert capsys.readouterr().err == ""

    (repo / "plugin" / "rules" / "AGENTS.md").write_text("# newer rules\n", encoding="utf-8")
    assert _run_main(monkeypatch, "validate-plugin", "--repo-root", str(repo)) == 0
    assert REMEDY in capsys.readouterr().err


def test_absent_install_or_repo_bundle_yields_no_warning(
    repo: Path, installed: Path, tmp_path: Path, fake_home: Path
) -> None:
    assert plugin_sync.installed_plugin_content_drift(repo, tmp_path / "missing") is None
    assert plugin_sync.installed_plugin_content_drift(tmp_path / "no-repo") is None


# --- explicit commands ---------------------------------------------------------------------------------------------


def test_validate_plugin_warns_on_content_drift_with_equal_versions(
    repo: Path, installed: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "plugin" / "rules" / "AGENTS.md").write_text("# newer rules\n", encoding="utf-8")
    assert _run_main(monkeypatch, "validate-plugin", "--strict", "--skip-agy", "--repo-root", str(repo)) == 0
    captured = capsys.readouterr()
    assert "validated cleanly" in captured.out and "WARNING" not in captured.out
    assert "content" in captured.err and REMEDY in captured.err


def test_version_drift_is_reported_alone(
    repo: Path, installed: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A newer install needs a CLI upgrade; also telling the user to re-sync would contradict that."""
    (installed / "plugin.json").write_text(json.dumps({"version": "999.0.0"}), encoding="utf-8")
    monkeypatch.setattr(cli, "validate_plugin_bundle", lambda **_kwargs: (True, []))
    assert _run_main(monkeypatch, "validate-plugin", "--repo-root", str(repo)) == 0
    err = capsys.readouterr().err
    assert err.count("WARNING") == 1 and "newer than" in err and "sync-plugin" not in err


def test_sync_plugin_warns_when_the_install_still_differs(
    repo: Path, installed: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "plugin" / "rules" / "AGENTS.md").write_text("# newer rules\n", encoding="utf-8")
    result = {"installed_dir": str(installed), "version": __version__}
    monkeypatch.setattr(cli, "sync_plugin_local", lambda **_kwargs: result)
    assert _run_main(monkeypatch, "sync-plugin", "--repo-root", str(repo)) == 0
    assert REMEDY in capsys.readouterr().err


def test_sync_plugin_clears_the_drift(
    repo: Path, installed: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "plugin" / "rules" / "AGENTS.md").write_text("# newer rules\n", encoding="utf-8")
    assert _run_main(monkeypatch, "sync-plugin", "--repo-root", str(repo)) == 0
    assert _run_main(monkeypatch, "validate-plugin", "--repo-root", str(repo)) == 0
    assert capsys.readouterr().err == ""


# --- hook latency invariant (ADR-0005) -----------------------------------------------------------------------------

# Runs one CLI command and reports every file open and directory listing under a `plugin/` bundle on stderr.
_RECORDER = """
import os, sys
roots = tuple(os.path.realpath(p) + os.sep for p in sys.argv.pop(1).split(os.pathsep))
def audit(event, args):
    if event in ("open", "os.scandir", "os.listdir") and args and isinstance(args[0], (str, bytes, os.PathLike)):
        path = os.path.join(os.path.realpath(os.fsdecode(args[0])), "")
        for root in roots:
            if path.startswith(root):
                os.write(2, f"TOUCHED {event} {path[len(root):].rstrip(os.sep)}\\n".encode())
sys.addaudithook(audit)
from antigravity_guard.cli import main
main()
"""


def _touched(home: Path, installed: Path, *argv: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "AGY_BIN"}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PLUGIN_DATA=str(home / "pdata"),
        PYTHONPATH=os.pathsep.join(filter(None, [str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")])),
    )
    payload = {
        "conversationId": "content-drift-test",
        "cwd": str(home),
        "toolCall": {"name": "view_file", "args": {"AbsolutePath": str(home / "README.md")}},
    }
    roots = os.pathsep.join([str(installed), str(REPO_ROOT / "plugin")])
    proc = subprocess.run(
        [sys.executable, "-c", _RECORDER, roots, *argv],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env=env,
    )
    return proc, [line for line in proc.stderr.splitlines() if line.startswith("TOUCHED ")]


@pytest.mark.parametrize("hook", ["hook-pre-tool", "hook-post-tool"])
def test_hooks_read_only_the_installed_manifest(fake_home: Path, installed: Path, hook: str) -> None:
    """Hooks neither list nor hash a bundle, even when its content has drifted."""
    (installed / "rules" / "AGENTS.md").write_text("# stale\n", encoding="utf-8")
    proc, touched = _touched(fake_home, installed, hook)
    assert proc.returncode == 0, proc.stderr
    assert touched == ["TOUCHED open plugin.json"]
    assert "WARNING" not in proc.stderr


def test_recorder_sees_the_walk_of_an_explicit_command(fake_home: Path, installed: Path) -> None:
    """Control for the test above: the same recorder does see `validate-plugin` list and read both bundles."""
    proc, touched = _touched(fake_home, installed, "validate-plugin")
    assert proc.returncode == 0, proc.stderr
    assert touched.count("TOUCHED open rules/AGENTS.md") == 2
    assert "TOUCHED os.scandir rules" in touched
