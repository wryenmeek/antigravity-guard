"""#53: `antigravity-guard doctor` diagnostics, with stub tools on PATH and synthetic runtime artifacts."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard import __version__, cli, doctor, plugin_sync
from tests.conftest import create_telemetry_db, encode_length_delimited

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src" / "antigravity_guard"
CID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
PRIVATE_TEXT = "SECRET transcript text"
ENTRY = {"type": "PLANNER_RESPONSE", "content": PRIVATE_TEXT, "tool_calls": [{"name": "view_file", "args": {}}]}


def _graphql_reply(**overrides: Any) -> dict[str, Any]:
    types = {t: {"fields": [{"name": f} for f in names]} for t, names in doctor.GRAPHQL_FIELDS.items()}
    return {"data": {**types, **overrides}}


class Machine:
    """A fake home and a PATH that holds only stub tools."""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.bin = root / "bin"
        self.home.mkdir()
        self.bin.mkdir()

    def tool(self, name: str, script: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        path.chmod(0o755)

    def gh(self, *, auth: str = "exit 0", graphql: Any = None, drop_field: str = "") -> None:
        fields = sorted(set().union(*doctor.GH_JSON_FIELDS.values()) - {drop_field})
        (self.bin / "gh.json").write_text(json.dumps(graphql or _graphql_reply()), encoding="utf-8")
        listing = "".join(f"  {field}\\n" for field in fields)
        self.tool(
            "gh",
            'case "$1" in\n'
            "--version) echo 'gh version 2.89.0 (2026-03-26)' ;;\n"
            f"auth) {auth} ;;\n"
            f"api) /bin/cat '{self.bin / 'gh.json'}' ;;\n"
            f"*) printf 'Specify one or more fields:\\n{listing}' >&2; exit 1 ;;\n"
            "esac",
        )

    def conversation(self, name: str = CID) -> Path:
        return self.home / ".gemini" / "antigravity" / "conversations" / f"{name}.db"

    def transcript(self, *lines: object, tail: str = "") -> Path:
        path = self.home / ".gemini/antigravity/brain" / CID / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines)
        path.write_text(text + tail, encoding="utf-8")
        return path

    def hashes(self) -> dict[str, str]:
        files = (p for p in self.home.rglob("*") if p.is_file())
        return {str(p): f"{hashlib.sha256(p.read_bytes()).hexdigest()} {p.stat().st_mtime_ns}" for p in files}


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    """A healthy machine: every tool works, the plugin is synced, and the runtime artifacts have the known format."""
    git = shutil.which("git")
    m = Machine(tmp_path)
    m.tool("git", f"exec '{git}' \"$@\"")
    m.tool("agy", "echo '1.5.32'")
    m.tool("infigraph", "echo 'infigraph 0.9.1'")
    m.tool("antigravity-guard", f"exec '{sys.executable}' -m antigravity_guard.cli \"$@\"")
    m.gh()
    monkeypatch.setenv("PATH", str(m.bin))
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT / "src"))
    monkeypatch.setenv("HOME", str(m.home))
    monkeypatch.setenv("USERPROFILE", str(m.home))
    monkeypatch.delenv("AGY_BIN", raising=False)
    monkeypatch.chdir(tmp_path)
    plugin_sync.sync_plugin_local(repo_root=REPO_ROOT, target_config_dir=plugin_sync.default_install_dir())
    create_telemetry_db(m.conversation())
    m.transcript(ENTRY)
    return m


def _doctor(monkeypatch: pytest.MonkeyPatch, *flags: str) -> int:
    monkeypatch.setattr(sys, "argv", ["antigravity-guard", "doctor", *flags])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    return int(exc.value.code or 0)


# --- the command ---------------------------------------------------------------------------------------------------


def test_healthy_machine_reports_every_check_and_exits_zero(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _doctor(monkeypatch, "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["healthy"] is True and report["guard_version"] == __version__
    checks = {c["name"]: c for c in report["checks"]}
    assert list(checks) == [
        "git",
        "gh",
        "gh_auth",
        "gh_json_fields",
        "github_graphql",
        "agy",
        "infigraph",
        "installed_plugin",
        "hook_payloads",
        "conversation_db",
        "transcript",
    ]
    assert {c["status"] for c in checks.values()} == {"pass"}, report
    assert checks["gh"]["version"] == "2.89.0"
    assert checks["agy"]["version"] == "1.5.32"
    assert checks["infigraph"]["version"] == "0.9.1"
    assert checks["installed_plugin"]["version"] == __version__


def test_missing_infigraph_is_informational_and_a_missing_required_tool_fails(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (machine.bin / "infigraph").unlink()
    assert _doctor(monkeypatch) == 0
    out = capsys.readouterr().out
    assert "[INFO] infigraph" in out and "Healthy." in out

    (machine.bin / "gh").unlink()
    assert _doctor(monkeypatch) == 1
    out = capsys.readouterr().out
    assert "[FAIL] gh:" in out and "fix: Install the GitHub CLI" in out and "Not healthy" in out
    assert "gh_auth" not in out  # one missing tool is one finding


def test_doctor_changes_no_file_and_reveals_nothing_private(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Holds for a healthy machine and for one where the plugin, database, and transcript are all broken."""
    machine.gh(auth="echo 'Token: ghp_SECRET for wryen' >&2; exit 1")
    for broken in (False, True):
        if broken:
            (plugin_sync.default_install_dir() / "plugin.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
            machine.conversation().write_text(PRIVATE_TEXT, encoding="utf-8")
            machine.transcript(PRIVATE_TEXT, ENTRY)
        before = machine.hashes()
        for flags in ((), ("--json",)):
            assert _doctor(monkeypatch, *flags) == 1
            captured = capsys.readouterr()
            for private in (str(machine.home), "SECRET", CID, "wryen"):
                assert private not in captured.out + captured.err
        assert machine.hashes() == before


def test_only_the_cli_and_the_drift_watch_use_doctor() -> None:
    """ADR-0005: no hook, receipt, or audit module can reach these slow probes."""
    importers = {
        path.name
        for path in SRC.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.ImportFrom) and (node.module or "").endswith("doctor"))
        or (isinstance(node, (ast.Import, ast.ImportFrom)) and any(a.name.endswith("doctor") for a in node.names))
    }
    assert importers == {"cli.py", "drift_watch.py"}


@pytest.mark.parametrize("hook", ["hook-pre-tool", "hook-post-tool", "hook-stop"])
def test_hooks_do_not_run_doctor(hook: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _forbidden(*_args: object) -> list[doctor.Check]:
        raise AssertionError("doctor ran inside a hook")

    monkeypatch.setattr(doctor, "run_checks", _forbidden)
    monkeypatch.setenv("HOME", str(tmp_path))
    stdin = tmp_path / "payload.json"
    stdin.write_text(json.dumps({"toolCall": {"name": "view_file", "args": {}}}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["antigravity-guard", hook])
    with stdin.open(encoding="utf-8") as fh, pytest.raises(SystemExit) as exc:
        monkeypatch.setattr(sys, "stdin", fh)
        cli.main()
    assert exc.value.code == 0


# --- tools ---------------------------------------------------------------------------------------------------------


def test_tool_that_fails_or_hangs_is_reported(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    machine.tool("git", "echo 'license not accepted' >&2; exit 69")
    broken = doctor.check_git()
    assert broken.status == "fail" and "license" not in broken.detail and broken.remediation

    monkeypatch.setattr(doctor, "VERSION_TIMEOUT_SEC", 1)
    machine.tool("agy", "exec /bin/sleep 20")
    machine.tool("infigraph", "exec /bin/sleep 20")
    hung = doctor.check_agy()
    assert hung.status == "fail" and "1s" in hung.detail
    assert doctor.check_infigraph().status == "info"


def test_agy_is_required_only_where_antigravity_is_in_use(machine: Machine) -> None:
    (machine.bin / "agy").unlink()
    assert doctor.check_agy().status == "fail"
    shutil.rmtree(machine.home / ".gemini")
    assert doctor.check_agy().status == "info"
    assert doctor.check_installed_plugin().status == "info"


def test_version_is_optional_in_tool_output(machine: Machine) -> None:
    machine.tool("infigraph", "echo development build")
    check = doctor.check_infigraph()
    assert (check.status, check.version) == ("pass", None)


# --- GitHub --------------------------------------------------------------------------------------------------------


def test_gh_auth_failure_and_timeout(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    machine.gh(auth="exit 1")
    check = doctor.check_gh_auth()
    assert check.status == "fail" and "gh auth login" in (check.remediation or "")

    monkeypatch.setattr(doctor, "GITHUB_TIMEOUT_SEC", 1)
    machine.gh(auth="exec /bin/sleep 20")
    assert doctor.check_gh_auth().status == "warn"


def test_gh_json_fields(machine: Machine) -> None:
    assert doctor.check_gh_json_fields().status == "pass"
    machine.gh(drop_field="headRefOid")
    check = doctor.check_gh_json_fields()
    assert check.status == "fail" and "pr view: headRefOid" in check.detail
    machine.tool("gh", "echo 'unknown error' >&2; exit 1")
    assert doctor.check_gh_json_fields().status == "warn"


@pytest.mark.parametrize(
    ("reply", "status", "named"),
    [
        (_graphql_reply(), "pass", ""),
        (
            _graphql_reply(PullRequest={"fields": [{"name": "commits"}, {"name": "headRefOid"}]}),
            "fail",
            "reviewThreads",
        ),
        (_graphql_reply(PullRequestReviewThread=None), "fail", "PullRequestReviewThread.isResolved"),
        ({"data": None}, "fail", "PullRequest.commits"),
        (["unexpected"], "fail", "PullRequest.commits"),
    ],
)
def test_github_graphql_fields(machine: Machine, reply: Any, status: str, named: str) -> None:
    machine.gh(graphql=reply)
    check = doctor.check_github_graphql()
    assert check.status == status and named in check.detail


def test_unreachable_graphql_is_a_warning(machine: Machine) -> None:
    machine.tool("gh", "echo 'HTTP 502' >&2; exit 1")
    assert doctor.check_github_graphql().status == "warn"


def _gh_json_calls() -> dict[str, set[str]]:
    """Every `[..., "<noun>", "<verb>", ..., "--json", <fields>]` list in `src/`, as command -> fields."""
    found: dict[str, set[str]] = {}
    for path in SRC.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.List):
                continue
            words = [e.value if isinstance(e, ast.Constant) else e for e in node.elts]
            if "--json" not in words[:-1]:
                continue
            fields = words[words.index("--json") + 1]
            if isinstance(fields, ast.Name):
                fields = getattr(importlib.import_module(f"antigravity_guard.{path.stem}"), fields.id)
            command = " ".join(str(w) for w in [w for w in words if w != "gh"][:2])
            if isinstance(fields, str) and command.split()[0] in {"pr", "issue", "repo"}:
                found.setdefault(command, set()).update(fields.split(","))
    return found


def test_checked_json_fields_are_the_ones_the_source_reads() -> None:
    calls = _gh_json_calls()
    assert "headRefOid" in calls["pr view"]  # the scan does find the calls
    # `resolve_pr_number` builds its command in steps, so the scan cannot see this one.
    calls["pr view"].add("number")
    assert {command: set(fields) for command, fields in doctor.GH_JSON_FIELDS.items()} == calls


# --- installed plugin and hooks ------------------------------------------------------------------------------------


def test_installed_plugin_states(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    install_dir = plugin_sync.default_install_dir()
    assert "content match" in doctor.check_installed_plugin().detail

    (install_dir / "rules" / "AGENTS.md").write_text("# stale\n", encoding="utf-8")
    stale = doctor.check_installed_plugin()
    assert stale.status == "warn" and "sync-plugin --clean-legacy" in (stale.remediation or "")

    (install_dir / "plugin.json").write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")
    old = doctor.check_installed_plugin()
    assert (old.status, old.version) == ("warn", "1.0.0")
    assert "~/.gemini" in old.detail and "older than" in old.detail
    assert old.remediation == "Run `antigravity-guard sync-plugin --clean-legacy` to reinstall the plugin."

    for text in ("{not json", "[]", '{"version": 3}'):
        (install_dir / "plugin.json").write_text(text, encoding="utf-8")
        assert doctor.check_installed_plugin().status == "fail"

    shutil.rmtree(install_dir)
    assert doctor.check_installed_plugin().status == "warn"


def test_content_is_not_claimed_as_compared_without_a_checkout(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A CLI installed from a wheel has no bundle beside it, unless doctor runs inside a checkout."""
    monkeypatch.setattr(doctor, "__file__", str(tmp_path / "lib" / "python3.11" / "antigravity_guard" / "doctor.py"))
    (plugin_sync.default_install_dir() / "rules" / "AGENTS.md").write_text("# stale\n", encoding="utf-8")
    check = doctor.check_installed_plugin()
    assert check.status == "info" and "not compared" in check.detail

    monkeypatch.chdir(REPO_ROOT)
    assert doctor.check_installed_plugin().status == "warn"


@pytest.mark.parametrize(
    "script",
    [
        'echo \'{"decision": "allow"}\'',  # allows a push to main
        'echo \'{"decision": "deny"}\'',  # denies everything, as for an unreadable payload
        "echo not json",
        "exit 2",
    ],
)
def test_hook_cli_with_wrong_decisions_fails(machine: Machine, script: str) -> None:
    machine.tool("antigravity-guard", script)
    check = doctor.check_hook_payloads()
    assert check.status == "fail" and "antigravity PreToolUse" in check.detail


def test_hook_cli_missing_from_path_fails(machine: Machine) -> None:
    (machine.bin / "antigravity-guard").unlink()
    check = doctor.check_hook_payloads()
    assert check.status == "fail" and "PATH" in check.detail


# --- conversation database -----------------------------------------------------------------------------------------


def _set_rows(db_path: Path, *blobs: object) -> None:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM gen_metadata")
        conn.executemany("INSERT INTO gen_metadata VALUES (?, ?)", list(enumerate(blobs)))
        conn.commit()


@pytest.mark.parametrize(
    "blob",
    [
        b"",
        b"\xff\xff\xff",
        b"\x08\x01",  # field 1 as a varint instead of a message
        encode_length_delimited(1, encode_length_delimited(4, encode_length_delimited(2, b"text"))),
        "text instead of a blob",
        None,
    ],
)
def test_undecodable_rows_fail(machine: Machine, blob: object) -> None:
    _set_rows(machine.conversation(), blob)
    check = doctor.check_conversation_db()
    assert check.status == "fail" and check.remediation


def test_changed_table_or_corrupt_database_fails(machine: Machine) -> None:
    with contextlib.closing(sqlite3.connect(machine.conversation())) as conn:
        conn.execute("ALTER TABLE gen_metadata RENAME COLUMN data TO payload")
        conn.commit()
    assert doctor.check_conversation_db().status == "fail"
    machine.conversation().write_text("not a database", encoding="utf-8")
    assert doctor.check_conversation_db().status == "fail"


def test_newest_database_with_rows_decides(machine: Machine) -> None:
    newer = machine.conversation("bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    create_telemetry_db(newer)
    _set_rows(newer)
    os.utime(machine.conversation(), (1, 1))
    assert doctor.check_conversation_db().status == "pass"  # a conversation without turns says nothing
    _set_rows(newer, b"\xff")
    assert doctor.check_conversation_db().status == "fail"


def test_database_in_use_is_left_alone_and_wal_mode_gets_no_side_files(machine: Machine) -> None:
    db_path = machine.conversation()
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO gen_metadata SELECT 1, data FROM gen_metadata")
        conn.commit()
        assert doctor.check_conversation_db().status == "info"  # turns can still be in the write-ahead log
    assert [p.name for p in db_path.parent.iterdir()] == [db_path.name]

    before = machine.hashes()
    assert doctor.check_conversation_db().status == "pass"
    assert machine.hashes() == before
    assert [p.name for p in db_path.parent.iterdir()] == [db_path.name]


# --- transcript ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "tail", "status"),
    [
        ([ENTRY, {"type": "USER_INPUT"}, {"type": "GENERIC", "tool_calls": None}], "", "warn"),
        ([ENTRY], '{"type": "still being writ', "pass"),
        ([ENTRY, "{broken"], "", "warn"),
        ([ENTRY, {"type": "GENERIC", "tool_calls": [{"tool": "renamed"}]}], "", "warn"),
        ([{"tool_calls": [{"name": "invoke_subagent"}]}], "", "pass"),
        ([ENTRY, {"tool_calls": [{"name": "view_file"}]}], "", "warn"),
        ([{"type": "GENERIC", "tool_calls": None}, ["not", "an", "object"]], "", "fail"),
        ([{"type": "GENERIC", "tool_calls": {"name": "not a list"}}], "", "fail"),
        ([], "", "info"),
    ],
)
def test_transcript_structure(machine: Machine, lines: list[object], tail: str, status: str) -> None:
    machine.transcript(*lines, tail=tail)
    assert doctor.check_transcript().status == status


def test_no_artifacts_is_informational(machine: Machine) -> None:
    shutil.rmtree(machine.home / ".gemini")
    assert doctor.check_conversation_db().status == "info"
    assert doctor.check_transcript().status == "info"
