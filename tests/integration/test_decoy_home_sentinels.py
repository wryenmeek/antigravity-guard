"""#40: decoy-home sentinel field proof for CLI commands that read or write under the user's home directory.

Each command runs as a real subprocess with `HOME`, `USERPROFILE`, and `XDG_*` redirected into a disposable
decoy home full of unrelated sentinel files. SHA-256 snapshots taken before and after the command must match
for every path outside the command's permitted targets, and the expected target artifacts must exist so a
no-op cannot pass. This proves the observable guarantee "only the permitted targets changed inside the
decoy home"; it is not a filesystem sandbox and does not trace every syscall.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.conftest import _clean_git_env, create_telemetry_db

REPO_ROOT = Path(__file__).resolve().parents[2]
XDG_VARS = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")

SENTINELS = (
    ".bashrc",
    ".gitconfig",
    ".claude/settings.json",
    ".agents/skills/sentinel-skill/SKILL.md",
    ".gemini/config/skills/installed-skill/SKILL.md",
    ".gemini/config/plugins/other-plugin/plugin.json",
    ".gemini/config/plugins/antigravity-guard.notes",
    ".gemini/antigravity/conversations/keep.db",
    ".local/bin/other-tool",
    ".local/bin/antigravity-guard",
    ".local/bin/antigravity-telemetry",
    "xdg/config/app/config.toml",
    "xdg/data/app/data.bin",
    "xdg/state/app/state.json",
    "xdg/cache/app/cache.bin",
)

SYNC_TARGETS = (
    ".gemini/config/plugins/antigravity-guard",
    ".gemini/antigravity/bin/antigravity-guard",
    ".gemini/antigravity/bin/antigravity-telemetry",
)
DISCOVER_TARGETS = (".gemini/config/skills/sentinel-skill",)


@dataclass(frozen=True)
class DecoyHome:
    """A disposable home directory seeded with sentinel files, plus the environment that points at it."""

    root: Path
    env: dict[str, str]

    def snapshot(self, permitted: tuple[str, ...]) -> dict[str, str]:
        """Hashes every file and symlink under the decoy home except the permitted target paths."""
        state: dict[str, str] = {}
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            for name in [*filenames, *(d for d in dirnames if (Path(dirpath) / d).is_symlink())]:
                path = Path(dirpath) / name
                rel = path.relative_to(self.root).as_posix()
                if any(rel == t or rel.startswith(f"{t}/") for t in permitted):
                    continue
                if path.is_symlink():
                    state[rel] = f"symlink:{os.readlink(path)}"
                else:
                    state[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return state

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "antigravity_guard.cli", *args],
            cwd=self.root.parent,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )


def assert_sentinels_unchanged(before: dict[str, str], after: dict[str, str]) -> None:
    """Fails with every added, removed, or modified path outside the permitted targets."""
    changes = sorted(
        [f"added {p}" for p in after.keys() - before.keys()]
        + [f"removed {p}" for p in before.keys() - after.keys()]
        + [f"modified {p}" for p in before.keys() & after.keys() if before[p] != after[p]]
    )
    assert not changes, "Command touched paths outside its permitted targets:\n" + "\n".join(changes)


@pytest.fixture
def decoy_home(tmp_path: Path) -> DecoyHome:
    root = tmp_path / "decoy-home"
    for rel in SENTINELS:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        body = f"---\nname: {path.parent.name}\n---\n# sentinel\n" if path.name == "SKILL.md" else f"sentinel {rel}\n"
        path.write_text(body, encoding="utf-8")
    env = _clean_git_env()
    for var in ("PLUGIN_DATA", "CLAUDE_PLUGIN_DATA", "AGY_BIN"):
        env.pop(var, None)
    env.update(HOME=str(root), USERPROFILE=str(root))
    for var, sub in zip(XDG_VARS, ("config", "data", "state", "cache"), strict=True):
        env[var] = str(root / "xdg" / sub)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")]))
    return DecoyHome(root, env)


def test_sync_plugin_writes_only_its_plugin_targets(decoy_home: DecoyHome) -> None:
    """`sync-plugin` installs the bundle and bin links into the decoy home and leaves every sentinel intact."""
    before = decoy_home.snapshot(SYNC_TARGETS)
    res = decoy_home.run_cli("sync-plugin", "--repo-root", str(REPO_ROOT))
    assert res.returncode == 0, res.stdout + res.stderr

    installed = decoy_home.root / ".gemini" / "config" / "plugins" / "antigravity-guard"
    assert str(installed) in res.stdout
    assert (installed / "plugin.json").is_file()
    assert (installed / "installed_version.json").is_file()
    for exe in ("antigravity-guard", "antigravity-telemetry"):
        link = decoy_home.root / ".gemini" / "antigravity" / "bin" / exe
        assert link.is_symlink()
        assert Path(os.readlink(link)) == decoy_home.root / ".local" / "bin" / exe
    assert_sentinels_unchanged(before, decoy_home.snapshot(SYNC_TARGETS))


def test_discover_skills_link_missing_writes_only_skill_links(decoy_home: DecoyHome) -> None:
    """`discover-skills --link-missing` links the unlinked decoy skill and leaves every sentinel intact."""
    before = decoy_home.snapshot(DISCOVER_TARGETS)
    res = decoy_home.run_cli("discover-skills", "--link-missing")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Linked now: sentinel-skill" in res.stdout

    link = decoy_home.root / ".gemini" / "config" / "skills" / "sentinel-skill"
    assert link.is_symlink()
    assert Path(os.readlink(link)) == decoy_home.root / ".agents" / "skills" / "sentinel-skill"
    assert_sentinels_unchanged(before, decoy_home.snapshot(DISCOVER_TARGETS))


@pytest.mark.parametrize(
    "script",
    [
        pytest.param("(home / '.bashrc').write_text('clobbered')", id="modifies-dotfile"),
        pytest.param("(home / '.gemini/config/plugins/other-plugin/plugin.json').unlink()", id="deletes-sibling"),
        pytest.param("(home / 'xdg/config/app/new.toml').write_text('x')", id="adds-xdg-file"),
        pytest.param(
            "(home / '.gemini/config/skills/stray').symlink_to(home / '.agents/skills/sentinel-skill')",
            id="links-outside-target",
        ),
    ],
)
def test_harness_detects_simulated_writer_outside_targets(decoy_home: DecoyHome, script: str) -> None:
    """A writer that touches anything outside the permitted targets fails the harness (damage stays in tmp)."""
    before = decoy_home.snapshot(DISCOVER_TARGETS)
    code = f"import os\nfrom pathlib import Path\nhome = Path(os.environ['HOME'])\n{script}\n"
    subprocess.run([sys.executable, "-c", code], env=decoy_home.env, check=True, timeout=30)
    with pytest.raises(AssertionError, match="outside its permitted targets"):
        assert_sentinels_unchanged(before, decoy_home.snapshot(DISCOVER_TARGETS))


def test_harness_allows_writes_inside_permitted_targets(decoy_home: DecoyHome) -> None:
    """Writes confined to the permitted target paths do not trip the harness."""
    before = decoy_home.snapshot(SYNC_TARGETS)
    target = decoy_home.root / ".gemini" / "config" / "plugins" / "antigravity-guard" / "plugin.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}", encoding="utf-8")
    assert_sentinels_unchanged(before, decoy_home.snapshot(SYNC_TARGETS))


def test_doctor_writes_nothing(decoy_home: DecoyHome) -> None:
    """`doctor` reads the plugin, conversation database, and transcript, and has no permitted target."""
    synced = decoy_home.run_cli("sync-plugin", "--repo-root", str(REPO_ROOT))
    assert synced.returncode == 0, synced.stderr
    gemini = decoy_home.root / ".gemini" / "antigravity"
    (gemini / "conversations" / "keep.db").unlink()
    create_telemetry_db(gemini / "conversations" / "real.db")
    logs = gemini / "brain" / "session" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript.jsonl").write_text('{"type": "USER_INPUT", "content": "private words"}\n', encoding="utf-8")

    # `gh` keeps its own state files under the home; an empty tool directory keeps this about doctor itself.
    tools = decoy_home.root.parent / "tools"
    tools.mkdir()
    decoy_home.env["PATH"] = str(tools)
    before = decoy_home.snapshot(())
    res = decoy_home.run_cli("doctor", "--json")
    assert_sentinels_unchanged(before, decoy_home.snapshot(()))

    assert res.returncode == 1  # git and gh are missing here
    statuses = {check["name"]: check["status"] for check in json.loads(res.stdout)["checks"]}
    assert statuses["installed_plugin"] == statuses["conversation_db"] == statuses["transcript"] == "pass"
    assert statuses["git"] == statuses["gh"] == "fail" and statuses["infigraph"] == "info"
    assert "private words" not in res.stdout and str(decoy_home.root) not in res.stdout + res.stderr
