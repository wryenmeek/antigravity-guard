"""Plugin bundle strict validation and local Antigravity sync helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from antigravity_guard import __version__
from antigravity_guard.skill_discovery import _parse_frontmatter


def _resolve_repo_root(repo_root: Path | None) -> Path:
    """Resolves the repository that holds `plugin/`; defaults to the checkout this module runs from."""
    return (repo_root or Path(__file__).resolve().parents[2]).resolve()


def _read_pyproject_version(repo_root: Path) -> str | None:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return None
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version")
    return str(version) if isinstance(version, str) else None


def _validate_plugin_skills(skills_dir: Path) -> list[str]:
    """Validates that every plugin skill directory has a SKILL.md with `name` and `description` frontmatter."""
    if not skills_dir.is_dir():
        return ["Missing plugin/skills/*/SKILL.md"]
    skill_dirs = [p for p in sorted(skills_dir.iterdir()) if p.is_dir() and not p.name.startswith(".")]
    if not skill_dirs:
        return ["Missing plugin/skills/*/SKILL.md"]
    errors: list[str] = []
    for skill_dir in skill_dirs:
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            errors.append(f"Missing SKILL.md in plugin/skills/{skill_dir.name}")
            continue
        meta, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
        if not str(meta.get("name") or "").strip():
            errors.append(f"Missing frontmatter `name` in plugin/skills/{skill_dir.name}/SKILL.md")
        if not str(meta.get("description") or "").strip():
            errors.append(f"Missing frontmatter `description` in plugin/skills/{skill_dir.name}/SKILL.md")
    return errors


def _check_required_plugin_assets(plugin_dir: Path, manifest: dict[str, Any]) -> list[str]:
    """Validates hooks, logo SVG, skills, and rules inside the plugin bundle."""
    errors: list[str] = []
    logo_rel = manifest.get("logo")
    if not isinstance(logo_rel, str) or not (plugin_dir / logo_rel).is_file():
        errors.append("Missing valid `logo` asset file referenced in plugin/plugin.json")

    hooks_file = plugin_dir / "hooks.json"
    if not hooks_file.is_file():
        errors.append("Missing plugin/hooks.json")
    else:
        try:
            json.loads(hooks_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid JSON in plugin/hooks.json: {exc}")

    errors.extend(_validate_plugin_skills(plugin_dir / "skills"))
    if not (plugin_dir / "rules" / "AGENTS.md").is_file():
        errors.append("Missing plugin/rules/AGENTS.md")
    return errors


def find_agy() -> str | None:
    """Returns the `agy` CLI path from `AGY_BIN` or `PATH`, or None when it is not installed."""
    candidate = os.environ.get("AGY_BIN") or shutil.which("agy")
    return candidate if candidate and Path(candidate).is_file() else None


def _run_agy_strict_cli(plugin_dir: Path, *, require_agy: bool = True) -> list[str]:
    """Invokes `agy plugin validate --strict --json`; a missing `agy` is an error unless `require_agy` is False."""
    agy_bin = find_agy()
    if agy_bin is None:
        if require_agy:
            return [
                "agy CLI not found (set AGY_BIN or add agy to PATH); install it or pass --skip-agy to skip this check"
            ]
        return []
    try:
        proc = subprocess.run(
            [agy_bin, "plugin", "validate", "--strict", "--json", str(plugin_dir)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return [f"agy plugin validate --strict could not run: {exc}"]
    if proc.returncode != 0:
        detail = proc.stdout.strip() or proc.stderr.strip()
        return [f"agy plugin validate --strict failed: {detail}"]
    return []


def validate_plugin_bundle(
    repo_root: Path | None = None, strict: bool = True, require_agy: bool = True
) -> tuple[bool, list[str]]:
    """Validates plugin manifest metadata, version parity, assets, and optional `agy` strict check."""
    root = _resolve_repo_root(repo_root)
    plugin_dir = root / "plugin"
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        return False, [f"Missing plugin manifest: {manifest_path}"]

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    errors: list[str] = []
    if manifest.get("name") != "antigravity-guard":
        errors.append(f"Expected plugin name 'antigravity-guard', got {manifest.get('name')!r}")
    if manifest.get("version") != __version__:
        errors.append(f"plugin.json version {manifest.get('version')!r} != __version__ {__version__!r}")
    py_ver = _read_pyproject_version(root)
    if py_ver is not None and py_ver != __version__:
        errors.append(f"pyproject.toml version {py_ver!r} != __version__ {__version__!r}")
    errors.extend(_check_claude_manifest(root))
    if strict:
        if not manifest.get("displayName"):
            errors.append("Missing `displayName` in plugin/plugin.json")
        if not manifest.get("suggestedPrompts"):
            errors.append("Missing `suggestedPrompts` in plugin/plugin.json")
        errors.extend(_check_required_plugin_assets(plugin_dir, manifest))
        if not errors:
            errors.extend(_run_agy_strict_cli(plugin_dir, require_agy=require_agy))

    return not errors, errors


def _check_claude_manifest(root: Path) -> list[str]:
    """Checks the optional root `.claude-plugin/plugin.json` (Claude Code) for name/version parity."""
    path = root / ".claude-plugin" / "plugin.json"
    if not path.is_file():
        return []
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"Invalid .claude-plugin/plugin.json: {exc}"]
    errors: list[str] = []
    if manifest.get("name") != "antigravity-guard":
        errors.append(f"Expected .claude-plugin name 'antigravity-guard', got {manifest.get('name')!r}")
    if manifest.get("version") != __version__:
        errors.append(f".claude-plugin version {manifest.get('version')!r} != __version__ {__version__!r}")
    if not (root / "hooks" / "hooks.json").is_file():
        errors.append("Missing hooks/hooks.json for the Claude Code plugin")
    if not manifest.get("author"):
        errors.append("Missing `author` in .claude-plugin/plugin.json")
    errors.extend(_check_claude_marketplace(root))
    return errors


def _check_claude_marketplace(root: Path) -> list[str]:
    """Checks `.claude-plugin/marketplace.json` lists this plugin at the current version."""
    path = root / ".claude-plugin" / "marketplace.json"
    if not path.is_file():
        return ["Missing .claude-plugin/marketplace.json for the Claude Code plugin"]
    try:
        market = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"Invalid .claude-plugin/marketplace.json: {exc}"]
    entries = [p for p in market.get("plugins", []) if isinstance(p, dict) and p.get("name") == "antigravity-guard"]
    if len(entries) != 1:
        return ["Expected exactly one 'antigravity-guard' entry in .claude-plugin/marketplace.json"]
    if entries[0].get("version") != __version__:
        return [f".claude-plugin/marketplace.json version {entries[0].get('version')!r} != __version__ {__version__!r}"]
    return []


def _ensure_symlink(target: Path, link_path: Path) -> None:
    """Creates or refreshes a symlink safely when target exists."""
    if not target.exists():
        return
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if link_path.is_symlink() or link_path.exists():
        link_path.unlink()
    link_path.symlink_to(target)


_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def default_install_dir() -> Path:
    """Installed Antigravity plugin bundle location under the current user's home directory."""
    return Path(os.path.expanduser("~/.gemini/config/plugins")) / "antigravity-guard"


def _version_key(version: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.match(version)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def _drift_remediation(installed: str) -> tuple[str, str]:
    """Names the fix for an installed plugin that lags, leads, or otherwise differs from this CLI."""
    installed_key, cli_key = _version_key(installed), _version_key(__version__)
    if installed_key is not None and cli_key is not None and installed_key < cli_key:
        return "older than", "Run `antigravity-guard sync-plugin --clean-legacy` to reinstall the plugin."
    if installed_key is not None and cli_key is not None and installed_key > cli_key:
        return "newer than", "Upgrade the CLI, e.g. `uv tool install --force .` from an up-to-date checkout."
    return "different from", (
        "Run `antigravity-guard sync-plugin --clean-legacy`, or `uv tool install --force .` if the CLI is the stale side."
    )


def installed_plugin_version_drift(install_dir: Path | None = None) -> str | None:
    """Returns a remediation warning when the installed plugin manifest version differs from this CLI.

    Reads one local `plugin.json` and never touches the network. Matching versions and absent,
    unreadable, or malformed installs return None so hook callers never block or change output.
    """
    manifest = (install_dir or default_install_dir()) / "plugin.json"
    try:
        installed = json.loads(manifest.read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(installed, str) or not installed.strip() or installed.strip() == __version__:
        return None
    relation, fix = _drift_remediation(installed.strip())
    return (
        f"[antigravity-guard] WARNING: installed plugin v{installed.strip()} ({manifest.parent}) is {relation} "
        f"the running CLI v{__version__}. {fix}"
    )


INSTALL_METADATA_FILE = "installed_version.json"
_CONTENT_HASH_KEY = "content_sha256"
# Files a tool or the OS can drop into either tree; they are not part of the bundle.
_UNHASHED_DIRS = frozenset({"__pycache__"})
_UNHASHED_FILES = frozenset({".DS_Store"})


def _reraise(exc: OSError) -> None:
    raise exc


def _bundle_files(plugin_dir: Path) -> list[tuple[str, Path]]:
    """Lists the bundle's regular files as sorted (relative POSIX path, path) pairs, without install metadata."""
    files: list[tuple[str, Path]] = []
    # `sync-plugin` copies the target of a symlink, so follow links to see the same content on both sides.
    for current, dirs, names in os.walk(plugin_dir, onerror=_reraise, followlinks=True):
        dirs[:] = [d for d in dirs if d not in _UNHASHED_DIRS]
        for name in names:
            path = Path(current) / name
            rel = path.relative_to(plugin_dir).as_posix()
            if name not in _UNHASHED_FILES and rel != INSTALL_METADATA_FILE and path.is_file():
                files.append((rel, path))
    return sorted(files)


def plugin_content_hash(plugin_dir: Path) -> str | None:
    """Returns the SHA-256 over the bundle's sorted relative paths and file bytes, or None when unreadable or absent.

    Walks and reads the whole bundle: call it from explicit commands only, never from a harness hook (ADR-0005).
    """
    digest = hashlib.sha256()
    try:
        files = _bundle_files(plugin_dir)
        for rel, path in files:
            digest.update(os.fsencode(rel) + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    except OSError:
        return None
    return digest.hexdigest() if files else None


def _recorded_content_hash(install_dir: Path) -> str | None:
    """Content hash `sync-plugin` recorded at install time; None for absent, malformed, or older metadata."""
    try:
        recorded = json.loads((install_dir / INSTALL_METADATA_FILE).read_text(encoding="utf-8")).get(_CONTENT_HASH_KEY)
    except (OSError, ValueError, AttributeError):
        return None
    return recorded if isinstance(recorded, str) else None


def installed_plugin_content_drift(repo_root: Path | None = None, install_dir: Path | None = None) -> str | None:
    """Returns a remediation warning when the installed bundle's content differs from the repository's `plugin/`.

    Finds the drift that equal versions hide. Compares both the hash recorded at install time and the hash of the
    files on disk, so an install without a recorded hash is still checked. Reads local files only. Returns None when
    either bundle is absent or unreadable. For explicit commands only (see `plugin_content_hash`).
    """
    installed_dir = install_dir or default_install_dir()
    installed = plugin_content_hash(installed_dir)
    if installed is None:
        return None
    current = plugin_content_hash(_resolve_repo_root(repo_root) / "plugin")
    recorded = _recorded_content_hash(installed_dir)
    if current is None or (installed == current and recorded in (None, current)):
        return None
    return (
        f"[antigravity-guard] WARNING: installed plugin content ({installed_dir}) differs from this repository's "
        "plugin/ bundle. Run `antigravity-guard sync-plugin --clean-legacy` to reinstall the plugin."
    )


def sync_plugin_local(
    repo_root: Path | None = None,
    target_config_dir: Path | None = None,
    clean_legacy: bool = True,
) -> dict[str, Any]:
    """Synchronizes `plugin/` to `~/.gemini/config/plugins/antigravity-guard/` and removes legacy copy."""
    root = _resolve_repo_root(repo_root)
    ok, errors = validate_plugin_bundle(repo_root=root, strict=True, require_agy=False)
    if not ok:
        raise RuntimeError("Plugin validation failed:\n" + "\n".join(f"  - {e}" for e in errors))

    plugins_root = target_config_dir.parent if target_config_dir is not None else default_install_dir().parent
    dest_dir = target_config_dir or (plugins_root / "antigravity-guard")
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    shutil.copytree(root / "plugin", dest_dir)
    metadata = {"version": __version__, _CONTENT_HASH_KEY: plugin_content_hash(root / "plugin")}
    (dest_dir / INSTALL_METADATA_FILE).write_text(
        json.dumps(metadata, indent=2) + "\n",
        encoding="utf-8",
    )

    legacy_dir = plugins_root / "antigravity-telemetry-guard"
    removed_legacy = False
    if clean_legacy and legacy_dir.exists() and legacy_dir.resolve() != dest_dir.resolve():
        shutil.rmtree(legacy_dir)
        removed_legacy = True

    if target_config_dir is None:
        local_bin = Path(os.path.expanduser("~/.local/bin"))
        agy_bin = Path(os.path.expanduser("~/.gemini/antigravity/bin"))
        for exe in ("antigravity-guard", "antigravity-telemetry"):
            _ensure_symlink(local_bin / exe, agy_bin / exe)

    return {"installed_dir": str(dest_dir), "version": __version__, "removed_legacy": removed_legacy}
