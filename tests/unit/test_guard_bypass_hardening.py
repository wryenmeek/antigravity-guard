"""Regression tests for guard-integrity bypasses (command prefixes, refspecs, gh flags, trailers, receipts)."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import hooks
from antigravity_guard.skill_receipts import _invoke_skill_call, extract_skill_from_command


@pytest.mark.parametrize(
    "cmd",
    [
        "FOO=1 git commit -m x",
        "sudo -u root git commit -m x",
        "env A=1 B=2 git commit -m x",
        "nohup git commit -m x",
        "bash -c 'git commit -m x'",
        'sh -lc "echo hi; git commit -m x"',
        "bash -c \"bash -c 'git commit -m x'\"",
        "(git commit -m x)",
        "echo $(git commit -m x)",
        "command git commit -m x",
    ],
)
def test_commit_segment_found_through_prefixes_and_wrappers(cmd: str) -> None:
    assert hooks._find_commit_segment(hooks._split_shell_segments(cmd)) is not None


def test_no_verify_through_wrapper_is_still_denied() -> None:
    decision = hooks._check_commit_gates("FOO=1 git commit --no-verify -m x", "", None, {})
    assert decision is not None
    assert decision["decision"] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        "git push origin +main",
        "git push origin HEAD:refs/heads/main",
        "git push origin refs/heads/main",
        "git push --force origin feat:master",
        "git push --delete origin main",
        "FOO=1 git push origin main",
        "sudo git push origin main",
        "bash -c 'git push origin main'",
    ],
)
def test_push_to_protected_branch_detected(cmd: str) -> None:
    assert hooks.is_direct_push_to_main(cmd, "feat")


@pytest.mark.parametrize(
    "cmd",
    ["git push origin feat", "git push origin --delete feat", "git push origin refs/tags/main", "git push --tags"],
)
def test_push_to_feature_branch_allowed(cmd: str) -> None:
    assert not hooks.is_direct_push_to_main(cmd, "feat")


@pytest.mark.parametrize("cmd", ["git push", "git push origin", "git push origin HEAD"])
def test_implicit_push_from_main_detected(cmd: str) -> None:
    assert hooks.is_direct_push_to_main(cmd, "main")
    assert not hooks.is_direct_push_to_main(cmd, "feat")


@pytest.mark.parametrize(
    ("cmd", "number"),
    [
        ("gh pr merge 5 --squash", 5),
        ("gh -R o/r pr merge 5", 5),
        ("gh --repo o/r pr merge --squash 7", 7),
        ("gh pr merge --subject 'x 9' 12", 12),
        ("gh pr merge --squash", None),
    ],
)
def test_gh_merge_detected_with_global_flags(cmd: str, number: int | None) -> None:
    seg = hooks._find_merge_segment(hooks._split_shell_segments(cmd))
    assert seg is not None
    assert hooks._extract_gh_merge_pr_num(seg) == number


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ('git add a && git commit -m "x y" && git push', 'git add a && git commit -m "x y" -m T && git push'),
        ("git commit -m x", "git commit -m x -m T"),
        ('echo "a;b" ; FOO=1 git commit -m q ; ls', 'echo "a;b" ; FOO=1 git commit -m q -m T ; ls'),
        ("git commit -m x  ", "git commit -m x -m T  "),
        ("bash -c 'git commit -m x'", None),
        ("git status && echo hi", None),
    ],
)
def test_trailers_inserted_into_commit_segment_only(cmd: str, expected: str | None) -> None:
    assert hooks._insert_into_commit_segment(cmd, " -m T") == expected


def test_claude_rewrite_does_not_force_permission_allow() -> None:
    original = {"tool_name": "Bash", "tool_input": {"command": "git commit -m x", "description": "d"}}
    decision = {"decision": "allow", "overwrite": {"CommandLine": "git commit -m x -m T"}}
    specific = hooks._render_claude_pre_tool(decision, original)["hookSpecificOutput"]
    assert "permissionDecision" not in specific
    assert specific["updatedInput"] == {"command": "git commit -m x -m T", "description": "d"}


@pytest.mark.parametrize(
    "cmd",
    [
        'echo "bash scripts/invoke-skill.sh quality-gate"',
        "cat scripts/invoke-skill.sh quality-gate",
        "echo scripts/invoke-skill.sh quality-gate",
        "git commit -m 'bash scripts/invoke-skill.sh quality-gate'",
    ],
)
def test_invoke_skill_mention_does_not_mint_receipt(cmd: str, tmp_path: Path) -> None:
    assert _invoke_skill_call(cmd) is None
    assert extract_skill_from_command({"CommandLine": cmd}, tmp_path) == (None, None)


def test_real_invoke_skill_call_still_recognised(tmp_path: Path) -> None:
    script = tmp_path / "scripts" / "invoke-skill.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    assert _invoke_skill_call("cd x && bash scripts/invoke-skill.sh quality-gate --fast") == (
        "x/scripts/invoke-skill.sh",
        "quality-gate",
    )
    assert _invoke_skill_call("cd x && bash /abs/scripts/invoke-skill.sh quality-gate") == (
        "/abs/scripts/invoke-skill.sh",
        "quality-gate",
    )
    skill, path = extract_skill_from_command({"CommandLine": "bash scripts/invoke-skill.sh quality-gate"}, tmp_path)
    assert skill == "quality-gate"
    assert path == script.resolve()


def _merge_env(monkeypatch: pytest.MonkeyPatch, *, telemetry_ok: bool, resolved: int | None = None) -> list[int]:
    """Stubs git context, PR resolution and telemetry; returns the list of PR numbers verified."""
    checked: list[int] = []

    class _Cli:
        @staticmethod
        def resolve_pr_number(
            selector: str | None, repo: str | None = None, cwd: str | None = None, timeout: int | None = None
        ) -> int | None:
            return resolved

        @staticmethod
        def verify_pr_telemetry(
            pr: int, repo: str | None = None, timeout: int | None = None
        ) -> tuple[bool, str, int, int]:
            checked.append(pr)
            return telemetry_ok, "no telemetry report", 0, 0

        @staticmethod
        def get_repo_owner_and_name(cwd: str | None = None, timeout: int = 5, use_env: bool = True) -> tuple[str, str]:
            return "o", "r"

    import atexit
    import shutil
    import tempfile

    fake_repo = Path(tempfile.mkdtemp(prefix="ag-guard-test-repo-"))
    (fake_repo / ".git").mkdir()
    atexit.register(shutil.rmtree, fake_repo, True)
    monkeypatch.setattr(hooks, "_cli_mod", lambda: _Cli)
    monkeypatch.setattr(hooks, "resolve_trusted_cwd", lambda cwd: str(fake_repo) if cwd else None)
    monkeypatch.setattr(hooks, "resolve_git_context", lambda cwd: (str(cwd), False, "feat"))
    monkeypatch.setattr(hooks, "_check_merge_issue_audits", lambda root, payload: None)
    return checked


@pytest.mark.parametrize("cmd", ["gh pr merge", "gh pr merge --squash", "gh pr merge my-branch", "gh -R o/r pr merge"])
def test_bare_gh_merge_resolves_pr_and_enforces_telemetry(cmd: str, monkeypatch: pytest.MonkeyPatch) -> None:
    checked = _merge_env(monkeypatch, telemetry_ok=False, resolved=42)
    seg = hooks._find_merge_segment(hooks._split_shell_segments(cmd))
    decision = hooks._handle_merge_hook(cmd, "/repo", {}, seg)
    assert decision is not None
    assert decision["decision"] == "deny"
    assert checked == [42]


def test_bare_gh_merge_passes_when_telemetry_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    _merge_env(monkeypatch, telemetry_ok=True, resolved=42)
    seg = hooks._find_merge_segment(hooks._split_shell_segments("gh pr merge"))
    assert hooks._handle_merge_hook("gh pr merge", "/repo", {}, seg) is None


def test_gh_merge_fails_closed_when_pr_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    checked = _merge_env(monkeypatch, telemetry_ok=True, resolved=None)
    seg = hooks._find_merge_segment(hooks._split_shell_segments("gh pr merge"))
    decision = hooks._handle_merge_hook("gh pr merge", "/repo", {}, seg)
    assert decision is not None
    assert decision["decision"] == "deny"
    assert checked == []


def test_git_merge_is_not_treated_as_pr_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    checked = _merge_env(monkeypatch, telemetry_ok=False, resolved=None)
    seg = hooks._find_merge_segment(hooks._split_shell_segments("git merge feat"))
    assert hooks._handle_merge_hook("git merge feat", "/repo", {}, seg) is None
    assert checked == []


def test_gh_merge_url_selector_yields_number() -> None:
    seg = hooks._split_shell_segments("gh pr merge https://github.com/o/r/pull/77 --squash")[0]
    assert hooks._extract_gh_merge_pr_num(seg) == 77


def _mcp_payload(tool_input: dict[str, object], name: str = "mcp__github__merge_pull_request") -> dict[str, object]:
    return {
        "hook_event_name": "PreToolUse",
        "session_id": "abcd-1234",
        "tool_name": name,
        "tool_input": tool_input,
        "cwd": "/repo",
    }


def _run_claude_pre(payload: dict[str, object]) -> dict[str, Any]:
    import io
    import json
    from unittest.mock import patch

    out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", out):
        hooks.handle_pre_tool_hook()
    return json.loads(out.getvalue())


def test_mcp_merge_denied_without_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    checked = _merge_env(monkeypatch, telemetry_ok=False)
    result = _run_claude_pre(_mcp_payload({"owner": "o", "repo": "r", "pullNumber": 9}))
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert checked == [9]


def test_mcp_merge_allowed_with_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    checked = _merge_env(monkeypatch, telemetry_ok=True)
    assert (
        _run_claude_pre(
            _mcp_payload({"owner": "o", "repo": "r", "pull_number": "9"}, "mcp__MCP_DOCKER__merge_pull_request")
        )
        == {}
    )
    assert checked == [9]


def test_mcp_merge_without_pr_number_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    _merge_env(monkeypatch, telemetry_ok=True)
    result = _run_claude_pre(_mcp_payload({"owner": "o", "repo": "r"}))
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_mcp_merge_denied_from_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    _merge_env(monkeypatch, telemetry_ok=True)
    monkeypatch.setattr(hooks, "resolve_git_context", lambda cwd: ("/main", True, "feat"))
    result = _run_claude_pre(_mcp_payload({"owner": "o", "repo": "r", "pullNumber": 9}))
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_other_mcp_tools_unaffected(monkeypatch: pytest.MonkeyPatch) -> None:
    checked = _merge_env(monkeypatch, telemetry_ok=False)
    assert _run_claude_pre(_mcp_payload({"owner": "o"}, "mcp__github__list_issues")) == {}
    assert checked == []


def test_claude_hooks_json_matches_mcp_merge_tools() -> None:
    import json
    import re

    config = json.loads((Path(__file__).parents[2] / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    matcher = config["hooks"]["PreToolUse"][0]["matcher"]
    assert re.fullmatch(matcher, "mcp__MCP_DOCKER__merge_pull_request")
    assert re.fullmatch(matcher, "Bash")


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [(0, '{"number": 12}', 12), (1, "", None), (0, "not json", None), (0, '{"number": true}', None), (0, "{}", None)],
)
def test_resolve_pr_number_parses_gh_view(
    returncode: int, stdout: str, expected: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from antigravity_guard import github

    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode, stdout, "")

    monkeypatch.setattr(github.subprocess, "run", fake_run)
    assert github.resolve_pr_number("feat", repo="o/r") == expected
    assert seen[0] == ["gh", "pr", "view", "feat", "--repo", "o/r", "--json", "number"]


def test_resolve_pr_number_handles_missing_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    from antigravity_guard import github

    def boom(*_: object, **__: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(github.subprocess, "run", boom)
    assert github.resolve_pr_number() is None


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", ""])
def test_post_tool_hook_warns_on_unusable_payload(raw: str, capsys: pytest.CaptureFixture[str]) -> None:
    with patch("sys.stdin", io.StringIO(raw)):
        hooks.handle_post_tool_hook()
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {}
    assert "no skill receipt captured" in captured.err


def test_receipt_jsonl_rotates_to_newest_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from antigravity_guard import skill_receipts as sr

    monkeypatch.setattr(sr, "RECEIPT_ROTATE_BYTES", 200)
    monkeypatch.setattr(sr, "RECEIPT_KEEP_LINES", 3)
    target = tmp_path / "state" / "skill-receipts.jsonl"
    for i in range(10):
        sr._append_jsonl_line(target, {"n": i, "pad": "x" * 30})
    rows = [json.loads(line) for line in target.read_text().splitlines()]
    assert rows[-1]["n"] == 9
    assert len(rows) <= 4
    assert not target.with_name(target.name + ".tmp").exists()


def test_rotate_jsonl_noop_under_limit_and_footer_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from antigravity_guard import skill_receipts as sr

    f = tmp_path / "r.jsonl"
    f.write_text('{"a":1}\n{"a":2}\n')
    sr._rotate_jsonl(f, keep_lines=5)
    assert f.read_text() == '{"a":1}\n{"a":2}\n'
    sr._rotate_jsonl(f, keep_lines=1)
    assert f.read_text() == '{"a":2}\n'

    monkeypatch.setattr(sr, "RECEIPT_KEEP_LINES", 2)
    for i in range(4):
        sr._append_footer_line(tmp_path, f"validated-by: s{i}")
    assert (tmp_path / "SKILL_FOOTERS").read_text().splitlines() == ["validated-by: s2", "validated-by: s3"]


def test_receipt_resolves_script_against_cd_target(tmp_path: Path) -> None:
    script = tmp_path / "sub" / "scripts" / "invoke-skill.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    # The canonical script lives at the repo root, so a `cd sub` call targets a different script.
    root_script = tmp_path / "scripts" / "invoke-skill.sh"
    root_script.parent.mkdir()
    root_script.write_text("#!/bin/sh\n", encoding="utf-8")
    assert extract_skill_from_command({"CommandLine": "cd sub && sh scripts/invoke-skill.sh qg"}, tmp_path) == (
        None,
        None,
    )
    skill, path = extract_skill_from_command(
        {"CommandLine": "cd .. && sh scripts/invoke-skill.sh qg", "Cwd": str(tmp_path / "sub")}, tmp_path
    )
    assert (skill, path) == ("qg", root_script.resolve())


def test_raw_antigravity_payload_cannot_set_claude_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    from unittest.mock import patch

    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(hooks, "_evaluate_pre_tool_payload", lambda p: seen.append(p) or {"decision": "allow"})
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}, "_claude_harness": True}
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", io.StringIO()):
        hooks.handle_pre_tool_hook()
    assert "_claude_harness" not in seen[0]


@pytest.mark.parametrize(
    "name",
    [
        "mcp__MCP_DOCKER__merge_pull_request",
        "github_merge_pull_request",
        "merge_pull_request",
        "mcp.gh/merge_pull_request",
    ],
)
def test_mcp_merge_regex_covers_antigravity_names(name: str) -> None:
    assert hooks._MCP_MERGE_TOOL_RE.match(name)
    assert not hooks._MCP_MERGE_TOOL_RE.match("create_pull_request")
    assert not hooks._MCP_MERGE_TOOL_RE.match("xmerge_pull_request")


def test_antigravity_hooks_json_matches_mcp_merge_tools() -> None:
    import json
    import re

    config = json.loads((Path(__file__).parents[2] / "plugin" / "hooks.json").read_text(encoding="utf-8"))
    matcher = config["antigravity-guard-hook"]["PreToolUse"][0]["matcher"]
    assert re.fullmatch(matcher, "run_command")
    assert re.fullmatch(matcher, "github_merge_pull_request")
    assert not re.fullmatch(matcher, "read_file")


@pytest.mark.parametrize(
    "cmd",
    [
        "true\ngit push origin main",
        "echo a#b; git push origin main",
        "echo a#b\ngit push origin main",
        "true && echo x#y && git push origin main",
    ],
)
def test_newline_and_midword_hash_do_not_hide_later_commands(cmd: str) -> None:
    segments = hooks._split_shell_segments(cmd)
    assert ["git", "push", "origin", "main"] in segments


def test_quoted_newline_and_comment_hash_stay_inside_one_token() -> None:
    assert hooks._split_shell_segments('echo "a\nb" && ls') == [["echo", "a\nb"], ["ls"]]
    assert hooks._split_shell_segments("git commit -m 'fix #12'") == [["git", "commit", "-m", "fix #12"]]


@pytest.mark.parametrize("cmd", ["git commit -m x 2>&1", "git commit -m x >&2", "git commit -m x &>/dev/null"])
def test_trailer_insertion_ignores_redirection_ampersand(cmd: str) -> None:
    out = hooks._insert_into_commit_segment(cmd, " -m T")
    # Redirections may appear anywhere, so the whole piece (redirection included) stays intact.
    assert out == cmd + " -m T"


@pytest.mark.parametrize("cmd", ["# only a comment", "   ", ""])
def test_insert_into_commit_segment_tolerates_empty_pieces(cmd: str) -> None:
    assert hooks._insert_into_commit_segment(cmd, " -m T") is None


def _pre_tool(cmd: str) -> dict[str, Any]:
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}, "conversationId": "c"}
    return hooks._evaluate_pre_tool_payload(payload)


def test_commit_trailer_rewrite_does_not_skip_later_push_gate() -> None:
    rewrite = {"decision": "allow", "overwrite": {"CommandLine": "git commit -m x -m T && git push origin main"}}
    with (
        patch.object(hooks, "_handle_commit_hook", return_value=rewrite),
        patch.object(hooks, "resolve_git_context", return_value=(None, False, "feat")),
    ):
        decision = _pre_tool("git commit -m x && git push origin main")
    assert decision["decision"] == "deny"
    assert "DIRECT PUSH GUARD" in decision["reason"]


def test_commit_trailer_rewrite_does_not_skip_later_merge_gate() -> None:
    rewrite = {"decision": "allow", "overwrite": {"CommandLine": "git commit -m x -m T; gh pr merge 5"}}
    deny = {"decision": "deny", "reason": "merge blocked"}
    with (
        patch.object(hooks, "_handle_commit_hook", return_value=rewrite),
        patch.object(hooks, "_handle_merge_hook", return_value=deny),
    ):
        assert _pre_tool("git commit -m x; gh pr merge 5") == deny


def test_commit_rewrite_is_returned_when_no_later_gate_denies() -> None:
    rewrite = {"decision": "allow", "overwrite": {"CommandLine": "git commit -m x -m T"}}
    with patch.object(hooks, "_handle_commit_hook", return_value=rewrite):
        assert _pre_tool("git commit -m x") == rewrite


def test_merge_gate_gh_calls_use_bounded_timeout() -> None:
    seen: dict[str, Any] = {}

    def fake_resolve(selector: Any, repo: Any = None, cwd: Any = None, timeout: Any = None) -> int:
        seen["resolve"] = timeout
        return 7

    def fake_verify(pr: int, repo: Any = None, timeout: Any = None) -> tuple[bool, str, None, None]:
        seen["verify"] = timeout
        return True, "ok", None, None

    fake_cli = SimpleNamespace(resolve_pr_number=fake_resolve, verify_pr_telemetry=fake_verify)
    with patch.object(hooks, "_cli_mod", return_value=fake_cli):
        assert hooks._resolve_gh_merge_pr_num(["gh", "pr", "merge"], None, "o/r") == 7
        assert hooks._telemetry_denial(7, "o/r") is None
    assert seen == {"resolve": hooks._GATE_GH_TIMEOUT_SEC, "verify": hooks._GATE_GH_TIMEOUT_SEC}


def test_hook_timeouts_exceed_worst_case_gate_budget() -> None:
    root = Path(__file__).parents[2]
    claude = json.loads((root / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    agy = json.loads((root / "plugin" / "hooks.json").read_text(encoding="utf-8"))
    budget = hooks._GATE_GH_TIMEOUT_SEC * 4 + 10  # PR view + three telemetry calls + repo slug lookups
    assert claude["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] > budget
    assert agy["antigravity-guard-hook"]["PreToolUse"][0]["hooks"][0]["timeout"] > budget


def test_merge_deadline_covers_the_usual_calls_and_stays_below_hook_timeouts() -> None:
    root = Path(__file__).parents[2]
    claude = json.loads((root / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    agy = json.loads((root / "plugin" / "hooks.json").read_text(encoding="utf-8"))
    host_timeouts = (
        claude["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"],
        agy["antigravity-guard-hook"]["PreToolUse"][0]["hooks"][0]["timeout"],
    )
    usual_merge_calls = hooks._GATE_GH_TIMEOUT_SEC * 4 + 10
    assert usual_merge_calls < hooks._MERGE_DEADLINE_SEC
    assert min(host_timeouts) - hooks._MERGE_DEADLINE_SEC >= 10  # interpreter start-up and output


@pytest.mark.parametrize("harness", ["claude", None])
@pytest.mark.parametrize(
    "cmd",
    ["gh pr merge 1 && gh pr merge 2", "gh pr merge 1; gh pr merge 2", "gh pr merge 1 | gh pr merge 2"],
)
def test_chained_merge_that_outlives_the_deadline_is_denied(
    cmd: str, harness: str | None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    release = threading.Event()
    seen: list[int] = []

    def _second_merge_hangs(pr: int, repo: str | None) -> None:
        seen.append(pr)
        if pr == 2:
            release.wait(30)

    _merge_env(monkeypatch, telemetry_ok=True)
    monkeypatch.setattr(hooks, "_telemetry_denial", _second_merge_hangs)
    monkeypatch.setattr(hooks, "_MERGE_DEADLINE_SEC", 0.3)
    payload: dict[str, Any] = (
        {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/repo"}
        if harness
        else {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}, "cwd": "/repo"}
    )
    try:
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            hooks.handle_pre_tool_hook(harness)
    finally:
        release.set()
    out = json.loads(capsys.readouterr().out)
    decision = out["hookSpecificOutput"]["permissionDecision"] if harness else out["decision"]
    reason = out["hookSpecificOutput"]["permissionDecisionReason"] if harness else out["reason"]
    assert decision == "deny"
    assert "separate command" in reason
    assert seen == [1, 2]


def test_mcp_merge_that_outlives_the_deadline_is_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    monkeypatch.setattr(hooks, "_MERGE_DEADLINE_SEC", 0.1)
    monkeypatch.setattr(hooks, "_evaluate_pre_tool_payload", lambda payload: release.wait(30))
    try:
        decision = hooks._evaluate_within_deadline({"toolCall": {"name": "mcp__github__merge_pull_request"}})
    finally:
        release.set()
    assert decision["decision"] == "deny"


def test_merge_within_the_deadline_keeps_its_own_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1"}}, "cwd": "/repo"}
    _merge_env(monkeypatch, telemetry_ok=True)
    assert hooks._evaluate_within_deadline(payload) == {"decision": "allow"}
    _merge_env(monkeypatch, telemetry_ok=False)
    assert "no telemetry report" in hooks._evaluate_within_deadline(payload)["reason"]


def test_error_while_evaluating_a_merge_is_denied_not_reported_as_a_timeout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(payload: dict[str, Any]) -> dict[str, Any]:
        raise ValueError("boom")

    monkeypatch.setattr(hooks, "_evaluate_pre_tool_payload", _boom)
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1"}}}
    with patch("sys.stdin", io.StringIO(json.dumps(payload))):
        hooks.handle_pre_tool_hook()
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "deny"
    assert "ValueError" in out["reason"]


def test_unbalanced_quote_with_a_long_run_of_spaces_parses_quickly() -> None:
    """The fallback split runs before the deadline starts, so it must stay linear in the command length."""
    cmd = "gh pr merge 1 #'" + " " * 60_000 + "x"
    started = time.monotonic()
    segments = hooks._split_shell_segments(cmd)
    assert time.monotonic() - started < 3
    assert hooks._find_merge_segment(segments) is not None


def test_command_without_a_merge_has_no_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "_MERGE_DEADLINE_SEC", 0)
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}
    assert hooks._evaluate_within_deadline(payload) == {"decision": "allow"}


def test_every_chained_merge_is_gated_not_only_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    _merge_env(monkeypatch, telemetry_ok=True, resolved=None)
    seen: list[int] = []

    def _deny_second(pr: int, repo: str | None) -> dict[str, Any] | None:
        seen.append(pr)
        return {"decision": "deny", "reason": "no telemetry"} if pr == 2 else None

    monkeypatch.setattr(hooks, "_telemetry_denial", _deny_second)
    cmd = "gh pr merge 1 && gh pr merge 2"
    assert len(hooks._find_merge_segments(hooks._split_shell_segments(cmd))) == 2
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}, "cwd": "/repo"}
    decision = hooks._evaluate_pre_tool_payload(payload)
    assert decision["decision"] == "deny"
    assert seen == [1, 2]


@pytest.mark.parametrize(
    ("cmd", "base", "expected"),
    [
        ("git commit -m x", "/repo", "/repo"),
        ("cd sub && git commit -m x", "/repo", "/repo/sub"),
        ("cd /other && git commit -m x", "/repo", "/other"),
        ("cd a && cd -- b && git commit -m x", "/repo", "/repo/a/b"),
        ("git -C sub commit -m x", "/repo", "/repo/sub"),
        ("cd a && git -C ../b commit -m x", "/repo", "/repo/b"),
        ("git -c k=v commit -m x", "/repo", "/repo"),
        ("pushd sub && git commit -m x", "/repo", "/repo/sub"),
        ("{ cd sub; git commit -m x; }", "/repo", "/repo/sub"),
        ("! cd sub && git commit -m x", "/repo", "/repo/sub"),
        ("if true; then cd sub; git commit -m x; fi", "/repo", "/repo/sub"),
        ("for i in 1; do cd sub; git commit -m x; done", "/repo", "/repo/sub"),
        ("if cd sub; then git commit -m x; fi", "/repo", "/repo/sub"),
        ("if false; then :; elif cd sub; then git commit -m x; fi", "/repo", "/repo/sub"),
        ("while cd sub; do git commit -m x; break; done", "/repo", "/repo/sub"),
        ("until cd sub; do :; done; git commit -m x", "/repo", "/repo/sub"),
        ("cd $HOME && git commit -m x", "/repo", None),
        ("cd - && git commit -m x", "/repo", None),
        ("cd && git commit -m x", "/repo", None),
        ("git -C $D commit -m x", "/repo", None),
        ("git commit -m x", None, None),
    ],
)
def test_commit_target_dir_follows_cd_and_dash_c(cmd: str, base: str | None, expected: str | None) -> None:
    assert hooks._commit_target_dir(hooks._split_shell_segments(cmd), base) == expected


def test_commit_in_unresolvable_dir_is_denied(tmp_path: Path) -> None:
    result = hooks._handle_commit_hook("cd $SOMEWHERE && git commit -m x", "", str(tmp_path), {})
    assert result is not None
    assert result["decision"] == "deny"
    assert "trusted repository directory" in result["reason"]


def test_commit_without_cwd_is_denied() -> None:
    result = hooks._handle_commit_hook("git commit -m x", "", None, {})
    assert result is not None
    assert result["decision"] == "deny"


def test_issue_audit_fails_closed_when_git_cannot_list_staged(tmp_path: Path) -> None:
    from antigravity_guard import issue_audit

    with patch("antigravity_guard.issue_audit._git_files", return_value=None):
        ok, msg = issue_audit.verify_issue_audits(tmp_path, mode="commit", closing_text="Closes #5")
    assert not ok
    assert "git failed" in msg


def test_verify_skills_fails_closed_when_git_cannot_list_files(tmp_path: Path) -> None:
    from antigravity_guard import skill_receipts

    config = tmp_path / ".github" / "required-skills.json"
    config.parent.mkdir()
    config.write_text('{"rules": []}', encoding="utf-8")
    with (
        patch.object(skill_receipts, "validate_required_skills_config", return_value=[]),
        patch.object(skill_receipts, "_git_files", return_value=None),
    ):
        ok, msg = skill_receipts.verify_skills(tmp_path)
    assert not ok
    assert "git failed" in msg


def _hook_commands(config: dict[str, Any]) -> dict[str, str]:
    """Maps each event name to its hook command, for either harness's hooks.json shape."""
    events = config.get("hooks") or next(v for k, v in config.items() if isinstance(v, dict))
    out: dict[str, str] = {}
    for event, groups in events.items():
        # Exactly one group with one command, so a second registration fails loudly instead of being ignored.
        assert len(groups) == 1, f"{event} must register exactly one group"
        group = groups[0]
        # Antigravity's `Stop` entry is a bare command object; every other entry nests it under `hooks`.
        commands = group.get("hooks", [group])
        assert len(commands) == 1, f"{event} must register exactly one command"
        out[event] = commands[0]["command"]
    return out


def test_claude_and_antigravity_hooks_json_register_the_same_events_and_subcommands() -> None:
    root = Path(__file__).parents[2]
    claude = _hook_commands(json.loads((root / "hooks" / "hooks.json").read_text(encoding="utf-8")))
    agy = _hook_commands(json.loads((root / "plugin" / "hooks.json").read_text(encoding="utf-8")))
    assert set(claude) == set(agy) == {"PreToolUse", "PostToolUse", "Stop"}
    expected = {"PreToolUse": "hook-pre-tool", "PostToolUse": "hook-post-tool", "Stop": "hook-stop"}
    for event, sub in expected.items():
        assert f"antigravity-guard {sub}" in claude[event]
        assert f"antigravity-guard {sub}" in agy[event]
        assert "--harness claude" in claude[event]
        assert "--harness claude" not in agy[event]
