"""Regression tests for guard-integrity bypasses (command prefixes, refspecs, gh flags, trailers, receipts)."""

from __future__ import annotations

from pathlib import Path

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
        "scripts/invoke-skill.sh",
        "quality-gate",
    )
    skill, path = extract_skill_from_command({"CommandLine": "bash scripts/invoke-skill.sh quality-gate"}, tmp_path)
    assert skill == "quality-gate"
    assert path == script.resolve()
