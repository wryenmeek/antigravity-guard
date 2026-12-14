"""Claude Code-shaped hook payloads (PreToolUse / PostToolUse)."""

from __future__ import annotations

import contextlib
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


def test_antigravity_payload_keeps_native_deny_shape(tmp_path: Path) -> None:
    payload = {
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit --no-verify -m x"}},
        "cwd": str(tmp_path),
    }
    result = _run_pre(payload)
    assert result["decision"] == "deny"
    assert "hookSpecificOutput" not in result


def _assert_fail_closed(result: dict) -> None:
    assert result["decision"] == "deny"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert result["hookSpecificOutput"]["hookEventName"] == "PreToolUse"


def test_unrecognised_payload_is_denied() -> None:
    _assert_fail_closed(_run_pre({}))
    _assert_fail_closed(_run_pre({"unrelated": "shape"}))


def test_unparseable_or_non_object_payload_is_denied() -> None:
    for raw in ("not json", "", "[1, 2]", "null"):
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(raw)), patch("sys.stdout", out):
            hooks.handle_pre_tool_hook()
        _assert_fail_closed(json.loads(out.getvalue()))


def test_evaluation_exception_is_denied_for_both_harnesses(tmp_path: Path) -> None:
    """An internal error while evaluating must deny, not exit 1 (non-blocking in Claude Code)."""
    claude = _bash("git status", str(tmp_path))
    native = {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}, "cwd": str(tmp_path)}
    for payload in (claude, native):
        with patch.object(hooks, "_evaluate_pre_tool_payload", side_effect=KeyError("boom")):
            result = _run_pre(payload)
        _assert_fail_closed(result)
        assert "KeyError" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_malformed_claude_tool_input_is_tolerated(tmp_path: Path) -> None:
    assert _run_pre({"tool_name": "Bash", "tool_input": "oops", "cwd": str(tmp_path)}) == {}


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


def test_collect_trailers_skips_unsafe_session_id() -> None:
    assert hooks._collect_commit_trailers("git commit -m x", "x$(touch y)", None, trailer_label="Claude") == []


def test_claude_commit_gets_claude_trailer_via_updated_input(tmp_path: Path) -> None:
    payload = _bash('git commit -m "msg"', str(tmp_path))
    payload["tool_input"]["timeout"] = 5
    result = _run_pre(payload)
    updated = result["hookSpecificOutput"]["updatedInput"]
    assert updated["description"] == "x"
    assert updated["timeout"] == 5
    assert updated["command"].endswith('-m "Claude-Session-ID: abcd-1234"')


def test_existing_claude_trailer_is_not_duplicated(tmp_path: Path) -> None:
    result = _run_pre(_bash('git commit -m "Claude-Session-ID: other"', str(tmp_path)))
    assert result == {}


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


def test_claude_skill_tool_strips_only_own_plugin_prefix(tmp_path: Path) -> None:
    rec = _post("Skill", {"skill": "antigravity-guard:tdd"}, tmp_path)
    assert rec is not None
    assert rec["skill"] == "tdd"
    assert rec["sessionId"] == "sid-9"


def test_claude_skill_tool_keeps_foreign_plugin_prefix(tmp_path: Path) -> None:
    rec = _post("Skill", {"skill": "my-plugin:tdd"}, tmp_path)
    assert rec is not None
    assert rec["skill"] == "my-plugin:tdd"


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


def test_claude_failed_skill_activation_records_no_receipt(tmp_path: Path) -> None:
    from antigravity_guard.skill_receipts import capture_post_tool_skill_receipt

    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": "sid-9",
        "tool_name": "Skill",
        "tool_input": {"skill": "tdd"},
        "tool_response": {"success": False},
    }
    assert capture_post_tool_skill_receipt(payload, tmp_path) is None
    payload["tool_response"] = {"success": True}
    assert capture_post_tool_skill_receipt(payload, tmp_path) is not None


def _run_pre_harness(payload: dict[str, Any], harness: str | None) -> dict[str, Any]:
    out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", out):
        hooks.handle_pre_tool_hook(harness)
    return json.loads(out.getvalue())


def test_explicit_harness_claude_routes_claude_payload(tmp_path: Path) -> None:
    result = _run_pre_harness(_bash("git status", str(tmp_path)), "claude")
    assert "permissionDecision" not in json.dumps(result) or "deny" not in json.dumps(result)


def test_explicit_harness_claude_denies_antigravity_shaped_payload() -> None:
    result = _run_pre_harness({"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}, "claude")
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_explicit_harness_antigravity_does_not_sniff_claude_payload(tmp_path: Path) -> None:
    result = _run_pre_harness(_bash("git status", str(tmp_path)), "antigravity")
    assert "deny" in json.dumps(result)


def test_hooks_json_and_cli_pass_explicit_harness_flag() -> None:
    import antigravity_guard.cli as guard_cli

    config = json.loads((Path(__file__).parents[2] / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    commands = [h["command"] for event in config["hooks"].values() for entry in event for h in entry["hooks"]]
    assert commands and all("--harness claude" in c for c in commands)
    with (
        patch("sys.argv", ["antigravity-guard", "hook-stop", "--harness", "claude"]),
        patch.object(guard_cli, "handle_stop_hook_cli") as stop,
        contextlib.suppress(SystemExit),
    ):
        guard_cli.main()
    stop.assert_called_once_with("claude")
