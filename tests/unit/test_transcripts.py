"""#97: `_transcripts` is the one transcript parser behind Issue Audit Ledgers and Skill Receipts."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

import pytest

from antigravity_guard import _transcripts
from antigravity_guard._git import clean_env
from antigravity_guard.issue_audit import verify_issue_audits
from antigravity_guard.skill_receipts import collect_pending_footers, verify_skills

PARENT = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CHILD = "11111111-2222-4333-8444-555555555555"
AGENT_ID = "a1b2c3d4e5f6a7b8c"

TOOL_CALL = {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "result": {"id": CHILD}}]}
TOOL_RESULT = {"tool": "invoke_subagent", "result": f"Created the following subagent: {CHILD.upper()}"}
CREATED = {"type": "GENERIC", "status": "DONE", "content": f"Created the following subagent:\n{CHILD}"}
WORKFLOW_DONE = {"type": "SYSTEM_MESSAGE", "content": f"- [agent:research] Review: done, turn 1 ({CHILD}): ok"}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo with one gated staged file and a complete ledger, both of which depend on child agent `CHILD`."""
    home = tmp_path / "home"
    child_log = home / ".gemini/antigravity/brain" / CHILD / ".system_generated/logs/transcript.jsonl"
    child_log.parent.mkdir(parents=True)
    child_log.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)

    root = tmp_path / "repo"
    (root / ".github/hooks/state").mkdir(parents=True)
    (root / ".infigraph/reviews").mkdir(parents=True)
    rule = {"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}
    (root / ".github/required-skills.json").write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
    app = root / "app.py"
    app.write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "app.py"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, env=clean_env(), timeout=15)

    receipt = {"skill": "ce-code-review", "tool": "read_file", "epoch": time.time() + 5, "sessionId": CHILD}
    (root / ".github/hooks/state/skill-receipts.jsonl").write_text(json.dumps(receipt) + "\n", encoding="utf-8")
    (root / ".git/SKILL_FOOTERS").write_text(
        f"validated-by: ce-code-review at 2026-01-01T00:00:00Z (sessionId {CHILD}, resultType read_file)\n",
        encoding="utf-8",
    )
    criterion = {
        "id": "AC-1",
        "status": "IMPLEMENTED",
        "artifact": "app.py",
        "artifact_sha256": hashlib.sha256(app.read_bytes()).hexdigest(),
    }
    ledger = {"subagent_conversation_id": CHILD, "findings": [], "acceptance_criteria": [criterion]}
    (root / ".infigraph/reviews/issue_9_audit.json").write_text(json.dumps(ledger), encoding="utf-8")
    return root


def _write_transcript(path: Path, *entries: dict[str, object]) -> Path:
    path.write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
        encoding="utf-8",
    )
    return path


def _corroborated(repo: Path, transcript: Path) -> tuple[bool, bool, bool]:
    """Whether the issue audit gate, the skill gate and footer collection each accept `CHILD` from `transcript`."""
    audit_ok, _ = verify_issue_audits(repo, issue_num=9, mode="strict", transcript_path=transcript)
    skills_ok, _ = verify_skills(repo, staged_only=True, session_id=PARENT, transcript_path=transcript)
    footers = collect_pending_footers(repo, session_id=PARENT, transcript_path=transcript)
    return audit_ok, skills_ok, bool(footers)


@pytest.mark.parametrize("entry", [TOOL_CALL, TOOL_RESULT, CREATED, WORKFLOW_DONE])
def test_audit_and_skill_gates_both_accept_a_real_child_entry(
    repo: Path, tmp_path: Path, entry: dict[str, object]
) -> None:
    assert _corroborated(repo, _write_transcript(tmp_path / "parent.jsonl", entry)) == (True, True, True)


@pytest.mark.parametrize(
    "entry",
    [
        {**TOOL_CALL, "status": "ERROR"},
        {**TOOL_RESULT, "status": "error"},
        {**CREATED, "status": "ERROR"},
        {**WORKFLOW_DONE, "status": "ERROR"},
        {"type": "USER_INPUT", "content": f"Please run invoke_subagent for {CHILD}"},
        {"type": "GENERIC", "content": f"invoke_subagent was mentioned with {CHILD}"},
        {"type": "USER_INPUT", "content": f"Created the following subagent: {CHILD}"},
        {"tool": "invoke_subagent", "content": f"[ANTIGRAVITY ISSUE GATE BLOCKED] {CHILD} was not invoked"},
        {"type": "GENERIC", "content": f"- [agent:research] Review: failed ({CHILD})"},
        {"tool_calls": [{"name": "run_command", "args": f"echo invoke_subagent {CHILD}"}]},
    ],
)
def test_audit_and_skill_gates_both_reject_error_entries_and_prose(
    repo: Path, tmp_path: Path, entry: dict[str, object]
) -> None:
    assert _corroborated(repo, _write_transcript(tmp_path / "parent.jsonl", entry)) == (False, False, False)


@pytest.mark.parametrize("text", [CHILD, CHILD.upper()])
def test_is_uuid4_accepts_any_letter_case(text: str) -> None:
    assert _transcripts.is_uuid4(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        f" {CHILD}",
        f"{CHILD}\n",
        f"{CHILD}0",
        CHILD.replace("-4333-", "-1333-"),  # not version 4
        CHILD.replace("-8444-", "-c444-"),  # not the RFC 4122 variant
        AGENT_ID,
        "-" * 36,
    ],
)
def test_is_uuid4_rejects_anything_but_one_whole_uuidv4(text: str) -> None:
    assert not _transcripts.is_uuid4(text)


def test_child_subagent_ids_without_a_readable_transcript_is_empty(tmp_path: Path) -> None:
    assert _transcripts.child_subagent_ids(None) == set()
    assert _transcripts.child_subagent_ids(tmp_path) == set()
    assert _transcripts.child_subagent_ids(tmp_path / "missing.jsonl") == set()


def test_child_subagent_ids_skips_malformed_lines(tmp_path: Path) -> None:
    log = tmp_path / "parent.jsonl"
    log.write_text(f'invoke_subagent {CHILD}\n["invoke_subagent", "{CHILD}"]\n', encoding="utf-8")
    assert _transcripts.child_subagent_ids(log) == set()


@pytest.mark.parametrize(
    "tool_calls",
    [None, f"invoke_subagent {CHILD}", {"name": "invoke_subagent", "result": {"id": CHILD}}],
)
def test_child_subagent_ids_handles_null_or_non_list_tool_calls(tmp_path: Path, tool_calls: object) -> None:
    log = _write_transcript(
        tmp_path / "parent.jsonl",
        {"type": "PLANNER_RESPONSE", "tool_calls": tool_calls, "note": f"invoke_subagent {CHILD}"},
    )
    assert _transcripts.child_subagent_ids(log) == set()


def test_claude_parent_reported_agent_streams_and_handles_oserror(tmp_path: Path) -> None:
    assert _transcripts.claude_parent_reported_agent(tmp_path, AGENT_ID) is False  # directory -> OSError
    assert _transcripts.claude_parent_reported_agent(tmp_path / "missing.jsonl", AGENT_ID) is False

    parent = _write_transcript(
        tmp_path / "parent.jsonl",
        {"toolUseResult": {"agentId": AGENT_ID.upper()}, "note": "a\u2028b"},
    )
    assert _transcripts.claude_parent_reported_agent(parent, AGENT_ID) is True
    assert _transcripts.claude_parent_reported_agent(parent, f"  {AGENT_ID.upper()}  ") is True
    assert _transcripts.claude_parent_reported_agent(parent, "") is False
    assert _transcripts.claude_parent_reported_agent(parent, "   ") is False

    empty_id_parent = _write_transcript(tmp_path / "empty_id.jsonl", {"toolUseResult": {"agentId": ""}})
    assert _transcripts.claude_parent_reported_agent(empty_id_parent, "") is False
    assert _transcripts.claude_parent_reported_agent(empty_id_parent, "   ") is False


@pytest.mark.parametrize(
    "entry",
    [
        {"status": "ERROR", "toolUseResult": {"agentId": AGENT_ID}},
        {"is_error": True, "toolUseResult": {"agentId": AGENT_ID}},
        {"message": {"content": [{"is_error": True}]}, "toolUseResult": {"agentId": AGENT_ID}},
        {"message": {"content": f"agentId {AGENT_ID}"}},
        {"toolUseResult": f"agentId {AGENT_ID}"},
    ],
)
def test_claude_parent_reported_agent_rejects_errors_and_prose(tmp_path: Path, entry: dict[str, object]) -> None:
    parent = _write_transcript(tmp_path / "parent.jsonl", entry)
    assert _transcripts.claude_parent_reported_agent(parent, AGENT_ID) is False
