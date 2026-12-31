"""`antigravity-guard doctor`: read-only health checks for external tools and Antigravity runtime schemas.

Runs only on an explicit command or in the scheduled drift watch (`drift_watch.py`), never in a harness hook (ADR-0005).
Every subprocess has a finite timeout. Details name home paths as `~` and never hold credentials, raw command output,
transcript text, or conversation data.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from antigravity_guard import __version__, _git, github
from antigravity_guard.plugin_sync import (
    default_install_dir,
    find_agy,
    installed_plugin_content_drift,
    installed_plugin_version_drift,
)
from antigravity_guard.telemetry import (
    _DEFAULT_BRAIN_DIRS,
    _DEFAULT_CONV_DIRS,
    _METADATA_SQL,
    _decode_row_metrics,
)

PASS, INFO, WARN, FAIL = "pass", "info", "warn", "fail"

VERSION_TIMEOUT_SEC = 10  # one `<tool> --version` or `gh ... --json` call
GITHUB_TIMEOUT_SEC = 20  # one call that reaches GitHub
HOOK_TIMEOUT_SEC = 20  # one synthetic hook call

_MAX_ARTIFACTS = 5  # newest conversation databases or transcripts to look at
_MAX_ROWS = 20
_MAX_TRANSCRIPT_BYTES = 1024 * 1024
_VERSION_RE = re.compile(r"\d+(?:\.\d+)+[\w.+-]*")
_SCHEMA_FIX = "Update antigravity-guard. If the newest release still fails, report the format change as an issue."
_SYNC_FIX = "Run `antigravity-guard sync-plugin --clean-legacy`."

# Fields the guard reads from `gh <command> --json`. A test compares this table with the calls in `src/`.
GH_JSON_FIELDS: dict[str, frozenset[str]] = {
    "pr view": frozenset({"body", "comments", "commits", "files", "headRefName", "headRefOid", "number", "reviews"}),
    "pr list": frozenset(
        {"author", "baseRefName", "headRefName", "isDraft", "mergeStateStatus", "number", "reviewDecision"}
        | {"statusCheckRollup", "title", "updatedAt", "url"}
    ),
    "issue view": frozenset({"body", "comments", "labels", "number", "state", "title", "updatedAt", "url"}),
    "issue list": frozenset({"body", "comments", "labels", "number", "state", "title", "updatedAt", "url"}),
    "repo view": frozenset({"name", "owner"}),
}
# GraphQL fields that the merge gate reads. `fields` omits deprecated names, so a planned removal shows up early.
GRAPHQL_FIELDS: dict[str, frozenset[str]] = {
    "PullRequest": frozenset({"commits", "headRefOid", "reviewThreads"}),
    "PullRequestReviewThread": frozenset({"comments", "id", "isOutdated", "isResolved"}),
}


@dataclass(frozen=True)
class Check:
    """One diagnostic. `fail` breaks a requirement; `warn` needs attention; `info` needs nothing."""

    name: str
    status: str
    detail: str
    version: str | None = None
    remediation: str | None = None


def _attempt(run: Callable[[], subprocess.CompletedProcess[str] | None]) -> subprocess.CompletedProcess[str] | None:
    """Runs one probe; None when the program is missing, cannot start, times out, or prints undecodable output."""
    try:
        return run()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _run(argv: list[str], *, timeout: int, stdin: str | None = None) -> subprocess.CompletedProcess[str] | None:
    return _attempt(
        lambda: subprocess.run(
            argv,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_git.clean_env(),
        )
    )


def _json_object(text: str | bytes) -> dict[str, Any] | None:
    """Parses one JSON object; None for anything else."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


# --- tools ---------------------------------------------------------------------------------------------------------


def _tool_check(
    name: str,
    installed: bool,
    run: Callable[[], subprocess.CompletedProcess[str] | None],
    *,
    problem: str,
    fix: str,
) -> Check:
    """Reports one tool's version. `problem` is the status for a tool that is missing or does not run."""
    if not installed:
        return Check(name, problem, f"{name} is not installed or not on PATH.", remediation=fix)
    res = _attempt(run)
    if res is None or res.returncode != 0:
        reason = f"did not finish within {VERSION_TIMEOUT_SEC}s or could not start" if res is None else "failed"
        return Check(name, problem, f"`{name} --version` {reason}.", remediation=f"Reinstall {name}, then retry.")
    match = _VERSION_RE.search(res.stdout)
    return Check(name, PASS, f"{name} is available.", version=match.group(0) if match else None)


def _antigravity_in_use() -> bool:
    """True when this home has an installed plugin bundle or Antigravity conversations."""
    dirs = [default_install_dir(), *(Path(os.path.expanduser(d)) for d in _DEFAULT_CONV_DIRS)]
    return any(d.is_dir() for d in dirs)


def check_git() -> Check:
    return _tool_check(
        "git",
        shutil.which("git") is not None,
        lambda: _git.run_git(".", "--version", timeout=VERSION_TIMEOUT_SEC),
        problem=FAIL,
        fix="Install git and put it on PATH.",
    )


def check_gh() -> Check:
    return _tool_check(
        "gh",
        shutil.which("gh") is not None,
        lambda: github.run_gh(["--version"], timeout=VERSION_TIMEOUT_SEC),
        problem=FAIL,
        fix="Install the GitHub CLI (https://cli.github.com) and put it on PATH.",
    )


def check_agy() -> Check:
    """`agy` is required where Antigravity is in use; a Claude Code only machine does not need it."""
    agy = find_agy()
    return _tool_check(
        "agy",
        agy is not None,
        lambda: _run([str(agy), "--version"], timeout=VERSION_TIMEOUT_SEC),
        problem=FAIL if _antigravity_in_use() else INFO,
        fix="Install the Antigravity CLI and put `agy` on PATH, or set AGY_BIN.",
    )


def check_infigraph() -> Check:
    """`infigraph` is optional (ADR-0004): no state of it is a warning or a failure."""
    path = shutil.which("infigraph")
    return _tool_check(
        "infigraph",
        path is not None,
        lambda: _run([str(path), "--version"], timeout=VERSION_TIMEOUT_SEC),
        problem=INFO,
        fix="Optional. Install infigraph only if you want its blast-radius analysis.",
    )


# --- GitHub --------------------------------------------------------------------------------------------------------


def check_gh_auth() -> Check:
    name = "gh_auth"
    res = _attempt(lambda: github.run_gh(["auth", "status", "--hostname", "github.com"], timeout=GITHUB_TIMEOUT_SEC))
    if res is None:
        return Check(name, WARN, f"`gh auth status` did not finish within {GITHUB_TIMEOUT_SEC}s.", remediation="Retry.")
    if res.returncode != 0:
        fix = "Run `gh auth login`. In CI, set GH_TOKEN."
        return Check(name, FAIL, "gh has no valid github.com login, or cannot reach GitHub.", remediation=fix)
    return Check(name, PASS, "gh has a valid github.com login.")


def _missing_gh_fields(command: str, required: frozenset[str]) -> list[str] | None:
    """Required `--json` fields that `gh <command>` does not offer; None when gh does not list its fields."""
    # `--json` without a value makes gh print its fields and stop, without a network call.
    res = _attempt(lambda: github.run_gh([*command.split(), "--json"], timeout=VERSION_TIMEOUT_SEC))
    offered = {line.strip() for line in res.stderr.splitlines() if line.startswith("  ")} if res else set()
    return [f"{command}: {field}" for field in sorted(required - offered)] if offered else None


def check_gh_json_fields() -> Check:
    name = "gh_json_fields"
    results = [_missing_gh_fields(command, fields) for command, fields in GH_JSON_FIELDS.items()]
    missing = [field for result in results for field in result or []]
    if missing:
        fix = "Upgrade gh. If it is current, update antigravity-guard."
        return Check(name, FAIL, f"gh does not offer these --json fields: {', '.join(missing)}.", remediation=fix)
    if None in results:
        return Check(name, WARN, "gh did not list its --json fields, so they are not checked.", remediation="Retry.")
    return Check(name, PASS, "gh offers every --json field that the guard reads.")


def _type_fields(reply: Any, type_name: str) -> set[str]:
    """Field names of one type in the introspection reply; empty when the type or the expected shape is gone."""
    node: Any = reply
    for key in ("data", type_name, "fields"):
        node = node.get(key) if isinstance(node, dict) else None
    return {str(f.get("name")) for f in node if isinstance(f, dict)} if isinstance(node, list) else set()


def check_github_graphql() -> Check:
    name = "github_graphql"
    types = " ".join(f'{t}: __type(name: "{t}") {{ fields {{ name }} }}' for t in GRAPHQL_FIELDS)
    try:
        reply = github.run_gh_json(["gh", "api", "graphql", "-f", f"query={{ {types} }}"], timeout=GITHUB_TIMEOUT_SEC)
    except RuntimeError:
        fix = "Check the network and `gh auth status`, then retry."
        return Check(name, WARN, "GitHub's GraphQL schema could not be read, so it is not checked.", remediation=fix)
    missing = [f"{t}.{f}" for t, need in GRAPHQL_FIELDS.items() for f in sorted(need - _type_fields(reply, t))]
    if missing:
        detail = f"GitHub's GraphQL schema no longer offers, or has deprecated: {', '.join(missing)}."
        return Check(name, FAIL, detail, remediation="Update antigravity-guard; `verify` reads these fields.")
    return Check(name, PASS, "GitHub's GraphQL schema has the pull request fields that `verify` reads.")


def _github_checks() -> list[Check]:
    gh = check_gh()
    if gh.status != PASS:
        return [gh]
    return [gh, check_gh_auth(), check_gh_json_fields(), check_github_graphql()]


# --- installed plugin and hooks ------------------------------------------------------------------------------------


def _comparable_repo_root() -> Path | None:
    """The checkout this CLI runs from, else the current directory, when it holds this plugin's bundle."""
    for root in (Path(__file__).resolve().parents[2], Path.cwd()):
        with contextlib.suppress(OSError):
            manifest = _json_object((root / "plugin" / "plugin.json").read_bytes())
            if manifest is not None and manifest.get("name") == "antigravity-guard":
                return root
    return None


def check_installed_plugin() -> Check:
    name, install_dir = "installed_plugin", default_install_dir()
    if not install_dir.is_dir():
        status, fix = (WARN, _SYNC_FIX) if _antigravity_in_use() else (INFO, None)
        return Check(name, status, "The Antigravity plugin is not installed.", remediation=fix)
    try:
        manifest = _json_object((install_dir / "plugin.json").read_bytes())
    except OSError:
        manifest = None
    version = manifest.get("version") if manifest else None
    if not isinstance(version, str) or not version.strip():
        return Check(name, FAIL, "The installed plugin.json is missing, unreadable, or malformed.", None, _SYNC_FIX)
    version = version.strip()
    drift = installed_plugin_version_drift(install_dir)
    if drift:
        # "<prefix> WARNING: <what>. <fix>", with this home's path in <what>.
        text = drift.split("WARNING: ", 1)[-1].replace(os.path.expanduser("~"), "~")
        detail, _, fix = text.partition(". ")
        return Check(name, WARN, f"{detail}.", version, fix)
    repo_root = _comparable_repo_root()
    if repo_root is None:
        detail = "The version matches. Content is not compared: run doctor in an antigravity-guard checkout to do that."
        return Check(name, INFO, detail, version)
    if installed_plugin_content_drift(repo_root, install_dir):
        detail = "The version matches, but the installed files differ from the checkout's plugin/ bundle."
        return Check(name, WARN, detail, version, _SYNC_FIX)
    return Check(name, PASS, "Version and content match the checkout's plugin/ bundle.", version)


def _hook_payload(harness: str, command: str, cwd: str) -> dict[str, Any]:
    """A synthetic PreToolUse payload in one harness's documented shape."""
    if harness == "claude":
        return {
            "session_id": "doctor",
            "cwd": cwd,
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
        }
    call = {"name": "run_command", "args": {"CommandLine": command, "Cwd": cwd}}
    return {"conversationId": "doctor", "cwd": cwd, "toolCall": call}


def _hook_denies(cli: str, harness: str, command: str) -> bool | None:
    """Asks the hook CLI about a command that never runs; None when it gives no JSON decision."""
    payload = json.dumps(_hook_payload(harness, command, os.getcwd()))
    res = _run([cli, "hook-pre-tool", "--harness", harness], timeout=HOOK_TIMEOUT_SEC, stdin=payload)
    reply = _json_object(res.stdout) if res is not None and res.returncode == 0 else None
    if reply is None:
        return None
    if harness == "claude":
        output = reply.get("hookSpecificOutput")
        return isinstance(output, dict) and output.get("permissionDecision") == "deny"
    return reply.get("decision") == "deny"


def check_hook_payloads() -> Check:
    """Sends synthetic payloads to the CLI that the harnesses call. The commands in them are never run."""
    name, cli = "hook_payloads", shutil.which("antigravity-guard")
    if cli is None:
        fix = "Put the CLI on the PATH of the shell that starts your harness."
        return Check(name, FAIL, "antigravity-guard is not on PATH, so harness hooks cannot run it.", remediation=fix)
    for harness in ("antigravity", "claude"):
        harmless, forbidden = (_hook_denies(cli, harness, cmd) for cmd in ("git status", "git push origin main"))
        # An unreadable payload is denied too, so the denial means nothing unless the harmless command is allowed.
        if harmless is not False or forbidden is not True:
            detail = f"The {harness} PreToolUse hook did not give the expected decision for a synthetic payload."
            return Check(name, FAIL, detail, remediation="Reinstall the CLI: `uv tool install --force .`")
    return Check(name, PASS, "The PreToolUse hook reads Antigravity and Claude Code payloads.")


# --- Antigravity runtime artifacts ---------------------------------------------------------------------------------


def _newest(paths: Iterable[Path]) -> list[Path]:
    """The newest files first, at most `_MAX_ARTIFACTS`; files that disappear meanwhile are skipped."""
    dated: list[tuple[float, Path]] = []
    for path in paths:
        with contextlib.suppress(OSError):
            dated.append((path.stat().st_mtime, path))
    return [path for _, path in sorted(dated, reverse=True)[:_MAX_ARTIFACTS]]


def _artifacts(dirs: tuple[str, ...], pattern: str) -> Iterator[Path]:
    for raw_dir in dirs:
        yield from Path(os.path.expanduser(raw_dir)).glob(pattern)


def _is_open_elsewhere(db_path: Path) -> bool:
    """True when a write-ahead log or rollback journal holds content, so the database file alone is incomplete."""
    for suffix in ("-wal", "-journal"):
        with contextlib.suppress(OSError):
            if Path(f"{db_path}{suffix}").stat().st_size > 0:
                return True
    return False


def _read_metadata_rows(db_path: Path) -> list[Any]:
    """First `gen_metadata` rows, through the query that `post` uses."""
    # `mode=ro` alone still lets SQLite create -wal and -shm files beside a WAL database; `immutable=1` prevents that.
    with contextlib.closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        return [blob for _idx, blob in conn.execute(_METADATA_SQL).fetchmany(_MAX_ROWS)]


def _has_token_usage(blob: Any) -> bool:
    try:
        return isinstance(blob, bytes) and any(_decode_row_metrics(blob)[:4])
    except (TypeError, ValueError):
        return False


def check_conversation_db() -> Check:
    """Newest idle conversation database: `gen_metadata(idx, data)` rows decode to token counts."""
    name = "conversation_db"
    databases = _newest(p for p in _artifacts(_DEFAULT_CONV_DIRS, "*.db") if not _is_open_elsewhere(p))
    for db_path in databases:
        try:
            rows = _read_metadata_rows(db_path)
        except sqlite3.Error:
            detail = "The newest conversation database has no readable gen_metadata(idx, data) table."
            return Check(name, FAIL, detail, remediation=_SCHEMA_FIX)
        if any(_has_token_usage(blob) for blob in rows):
            return Check(name, PASS, "The newest conversation database has the format that `post` reads.")
        if rows:
            detail = "The gen_metadata rows of the newest conversation database do not decode to token counts."
            return Check(name, FAIL, detail, remediation=_SCHEMA_FIX)
    return Check(name, INFO, "No idle conversation database with recorded turns, so the format is not checked.")


def _complete_lines(path: Path) -> list[bytes]:
    """Complete, non-empty lines from the start of the file; a line still being written is left out."""
    with path.open("rb") as fh:
        text = fh.read(_MAX_TRANSCRIPT_BYTES)
    return [line for line in text.split(b"\n")[:-1] if line.strip()]


def _is_transcript_entry(line: bytes) -> bool:
    """Checks the documented transcript shape, with one supported tool-call-only form."""
    entry = _json_object(line)
    if entry is None:
        return False
    calls = entry.get("tool_calls", [])
    if not isinstance(calls, list) or not all(
        isinstance(call, dict) and isinstance(call.get("name"), str) for call in calls
    ):
        return False
    if isinstance(entry.get("type"), str):
        return True
    return any(call["name"] == "invoke_subagent" for call in calls)


def check_transcript() -> Check:
    """Newest `transcript.jsonl`: its lines have the structure that receipt and audit checks read."""
    name = "transcript"
    for path in _newest(_artifacts(_DEFAULT_BRAIN_DIRS, "*/.system_generated/logs/transcript.jsonl")):
        try:
            lines = _complete_lines(path)
        except OSError:
            continue
        if not lines:
            continue
        bad = sum(not _is_transcript_entry(line) for line in lines)
        if bad:
            detail = f"{bad} of {len(lines)} entries in the newest transcript do not have the expected structure."
            return Check(name, FAIL if bad == len(lines) else WARN, detail, remediation=_SCHEMA_FIX)
        return Check(name, PASS, "The newest transcript has the structure that receipt and audit checks read.")
    return Check(name, INFO, "No readable transcript with entries, so the structure is not checked.")


# --- command -------------------------------------------------------------------------------------------------------


def run_checks() -> list[Check]:
    """Runs every diagnostic in report order."""
    return [
        check_git(),
        *_github_checks(),
        check_agy(),
        check_infigraph(),
        check_installed_plugin(),
        check_hook_payloads(),
        check_conversation_db(),
        check_transcript(),
    ]


def format_checks(checks: list[Check]) -> str:
    """One line for each check, and a `fix:` line where there is something to do."""
    lines: list[str] = []
    for check in checks:
        version = f" ({check.version})" if check.version else ""
        lines.append(f"[{check.status.upper()}] {check.name}{version}: {check.detail}")
        if check.remediation:
            lines.append(f"    fix: {check.remediation}")
    return "\n".join(lines)


def run_doctor(args: argparse.Namespace) -> int:
    """Prints the diagnostics; exit code 1 when a required tool or a schema contract is broken."""
    checks = run_checks()
    healthy = all(check.status != FAIL for check in checks)
    if args.as_json:
        report = {"healthy": healthy, "guard_version": __version__, "checks": [asdict(check) for check in checks]}
        print(json.dumps(report, indent=2))
    else:
        print(format_checks(checks))
        print("Healthy." if healthy else "Not healthy: fix the checks marked FAIL.")
    return 0 if healthy else 1
