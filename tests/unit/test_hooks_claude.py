"""Claude Code-shaped hook payloads (PreToolUse / PostToolUse)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from antigravity_guard import hooks


def _run_pre(payload: dict[str, Any]) -> dict[str, Any]:
    out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", out):
        hooks.handle_pre_tool_hook()
    return json.loads(out.getvalue())


def _bash(command: str, cwd: str, **extra: Any) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "session_id": "abcd-1234",
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "x"},
        "cwd": cwd,
        **extra,
    }


def test_is_claude_payload_distinguishes_harnesses() -> None:
    assert hooks._is_claude_payload({"tool_name": "Bash"})
    assert hooks._is_claude_payload({"hook_event_name": "Stop"})
    assert not hooks._is_claude_payload({"toolCall": {"name": "run_command"}})
    assert not hooks._is_claude_payload({})


def test_normalize_maps_bash_to_run_command() -> None:
    norm = hooks._normalize_claude_pre_tool(_bash("git status", "/r", transcript_path="/t.jsonl"))
    assert norm["toolCall"] == {"name": "run_command", "args": {"CommandLine": "git status"}}
    assert norm["conversationId"] == "abcd-1234"
    assert norm["cwd"] == "/r"
    assert norm["transcriptPath"] == "/t.jsonl"


def test_normalize_tolerates_malformed_input() -> None:
    norm = hooks._normalize_claude_pre_tool({"tool_name": "Read", "tool_input": "oops"})
    assert norm["toolCall"]["name"] == "Read"
    assert norm["toolCall"]["args"] == {"CommandLine": ""}


def test_non_shell_tool_is_allowed_with_empty_output(tmp_path: Path) -> None:
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": "x"},
        "cwd": str(tmp_path),
    }
    assert _run_pre(payload) == {}


def test_no_verify_is_denied_in_claude_shape(tmp_path: Path) -> None:
    result = _run_pre(_bash("git commit --no-verify -m x", str(tmp_path)))
    spec = result["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    assert spec["permissionDecision"] == "deny"
    assert "--no-verify" in spec["permissionDecisionReason"]


def test_render_overwrite_keeps_other_tool_input_fields() -> None:
    original = {"tool_input": {"command": "git commit -m a", "description": "d", "timeout": 5}}
    out = hooks._render_claude_pre_tool(
        {"decision": "allow", "overwrite": {"CommandLine": "git commit -m a -m t"}}, original
    )
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "allow"
    assert spec["updatedInput"] == {"command": "git commit -m a -m t", "description": "d", "timeout": 5}


def test_render_plain_allow_is_empty() -> None:
    assert hooks._render_claude_pre_tool({"decision": "allow"}, {}) == {}


def test_collect_trailers_uses_claude_label() -> None:
    trailers = hooks._collect_commit_trailers("git commit -m x", "sid-1", None, trailer_label="Claude")
    assert trailers == ["Claude-Session-ID: sid-1"]
    assert (
        hooks._collect_commit_trailers(
            "git commit -m 'Claude-Session-ID: sid-1'", "sid-1", None, trailer_label="Claude"
        )
        == []
    )


def test_claude_commit_gets_claude_trailer_via_updated_input(tmp_path: Path) -> None:
    with (
        patch.object(hooks, "_check_commit_gates", return_value=None),
        patch.object(hooks, "resolve_trusted_cwd", return_value=None),
    ):
        result = _run_pre(_bash('git commit -m "msg"', str(tmp_path)))
    updated = result["hookSpecificOutput"]["updatedInput"]
    assert updated["description"] == "x"
    assert updated["command"].endswith('-m "Claude-Session-ID: abcd-1234"')


def test_post_tool_claude_payload_is_accepted(tmp_path: Path) -> None:
    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": "s",
        "tool_name": "Bash",
        "tool_input": {"command": "git status"},
        "cwd": str(tmp_path),
    }
    out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", out):
        hooks.handle_post_tool_hook()
    assert json.loads(out.getvalue()) == {}


def _post(tool: str, tool_input: dict[str, Any], cwd: Path) -> dict[str, Any] | None:
    from antigravity_guard.skill_receipts import capture_post_tool_skill_receipt

    payload = {"hook_event_name": "PostToolUse", "session_id": "sid-9", "tool_name": tool, "tool_input": tool_input}
    return capture_post_tool_skill_receipt(payload, cwd)


def test_claude_skill_tool_records_receipt_and_strips_plugin_prefix(tmp_path: Path) -> None:
    rec = _post("Skill", {"skill": "my-plugin:tdd"}, tmp_path)
    assert rec is not None
    assert rec["skill"] == "tdd"
    assert rec["sessionId"] == "sid-9"


def test_claude_skill_tool_without_name_is_ignored(tmp_path: Path) -> None:
    assert _post("Skill", {}, tmp_path) is None


def test_claude_agent_tool_records_subagent_receipt(tmp_path: Path) -> None:
    rec = _post("Agent", {"subagent_type": "Explore", "description": "find x", "prompt": "p"}, tmp_path)
    assert rec is not None
    assert rec["skill"] == "subagent:Explore"
    assert rec["role"] == "find x"


def test_claude_read_of_skill_md_records_receipt(tmp_path: Path) -> None:
    skill = tmp_path / ".claude" / "skills" / "tdd" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: tdd\n---\n")
    rec = _post("Read", {"file_path": str(skill)}, tmp_path)
    assert rec is not None
    assert rec["skill"] == "tdd"


def test_claude_read_of_other_file_is_ignored(tmp_path: Path) -> None:
    assert _post("Read", {"file_path": str(tmp_path / "a.py")}, tmp_path) is None


def test_claude_plugin_data_env_is_used(tmp_path: Path, monkeypatch: Any) -> None:
    data = tmp_path / "data"
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(data))
    _post("Skill", {"skill": "tdd"}, tmp_path)
    assert (data / "skill-receipts.jsonl").is_file()
