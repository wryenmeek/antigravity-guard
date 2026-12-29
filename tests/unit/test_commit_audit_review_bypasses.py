"""Ways round the commit guard, the closing-keyword check and the review proof that must stay closed."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from antigravity_guard import cli
from antigravity_guard._git import clean_env
from antigravity_guard.issue_audit import extract_closed_issue_numbers, validate_audit_ledger, verify_issue_audits
from antigravity_guard.skill_receipts import collect_pending_footers

PARENT = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CHILD = "11111111-2222-4333-8444-555555555555"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=15, env=clean_env())


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    return root


def _pre_tool(repo: Path, command: str, **fields: str) -> dict[str, str]:
    payload = {
        **fields,
        "conversationId": PARENT,
        "cwd": str(repo),
        "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
    }
    out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", out):
        cli.handle_pre_tool_hook()
    return json.loads(out.getvalue())


@pytest.mark.parametrize(
    "command",
    [
        "git commit -nm 'fix: x'",
        "git commit -anm 'fix: x'",
        "git commit -qan -m 'fix: x'",
        "git commit --no-verif -m 'fix: x'",
        "git commit --no-veri -m 'fix: x'",
        "git commit -m 'fix: x' '--no-verify'",
        "git commit -m 'fix: x' && git commit -nm 'fix: y'",
        "bash -c 'git commit -nm x'",
    ],
)
def test_every_no_verify_form_of_a_commit_is_denied(repo: Path, command: str) -> None:
    res = _pre_tool(repo, command)
    assert res["decision"] == "deny"
    assert "--no-verify" in res["reason"]


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.hooksPath=/dev/null commit -m 'fix: x'",
        "git -c CORE.HOOKSPATH= commit -m 'fix: x'",
        "git -C . -c user.name=a -c core.hookspath=/dev/null commit -m 'fix: x'",
        "git --config-env=core.hooksPath=NOPE commit -m 'fix: x'",
        "git --config-env core.hooksPath=NOPE commit -m 'fix: x'",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m 'fix: x'",
        "export GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\"; git commit -m 'fix: x'",
        "bash -c 'git -c core.hooksPath=/dev/null commit -m x'",
    ],
)
def test_a_commit_that_overrides_the_hooks_path_is_denied(repo: Path, command: str) -> None:
    res = _pre_tool(repo, command)
    assert res["decision"] == "deny"
    assert "core.hooksPath" in res["reason"]


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'docs: explain core.hooksPath and --no-verbose'",
        "git commit -m '-nice'",
        "git commit -am 'fix: name'",
        "git commit -mname",
        "git commit -Snone -m 'fix: x'",
        "git commit -uno -m 'fix: x'",
        "git commit --no-verbose --no-edit -m 'fix: x'",
        "git commit -m 'fix: x' -- name.txt",
        "git -c user.name=n commit -m 'fix: x'",
    ],
)
def test_a_commit_that_keeps_its_hooks_is_allowed(repo: Path, command: str) -> None:
    assert _pre_tool(repo, command)["decision"] == "allow"


@pytest.mark.parametrize(
    "text",
    [
        "Closes: #5",
        "closes:#5",
        "FIXES : #5",
        "Closes o/r#5",
        "Resolves: my-org/my.repo#5",
        "Closes https://github.com/o/r/issues/5",
        "fixed: https://ghe.example.com/o/r/issues/5.",
    ],
)
def test_every_github_reference_form_closes_the_issue(text: str) -> None:
    assert extract_closed_issue_numbers(text) == [5]


@pytest.mark.parametrize("text", ["Closes o/r/x#5", "Closes: the #5 gap", "Closes https://github.com/o/r/pull/5"])
def test_other_text_after_a_keyword_closes_nothing(text: str) -> None:
    assert extract_closed_issue_numbers(text) == []


@pytest.mark.parametrize("url", ["git@github.com:O/r.git", "https://github.com/o/R", "ssh://git@github.com/o/r.git/"])
def test_only_references_to_a_remote_of_the_repository_count(repo: Path, url: str) -> None:
    text = "Closes #1, closes o/r#2, closes other/r#3, closes https://github.com/o/r/issues/4, closes xo/r#6"
    assert extract_closed_issue_numbers(text, repo) == [1, 2, 3, 4, 6]  # no remote is known: every reference counts
    _git(repo, "remote", "add", "origin", "https://github.com/fork/r.git")
    _git(repo, "remote", "add", "upstream", url)
    assert extract_closed_issue_numbers(text, repo) == [1, 2, 4]


def test_a_commit_that_closes_an_issue_by_its_full_name_needs_a_ledger(repo: Path) -> None:
    _git(repo, "remote", "add", "origin", "https://github.com/o/r.git")
    assert verify_issue_audits(repo, closing_text="feat: x\n\nCloses o/r#5")[0] is False
    assert verify_issue_audits(repo, closing_text="feat: x\n\nCloses other/r#5")[0] is True


def _hook_file(repo: Path, folder: str, *, tracked: bool = True) -> None:
    (repo / folder).mkdir(parents=True, exist_ok=True)
    (repo / folder / "commit-msg").write_text("#!/bin/sh\n", encoding="utf-8")
    if tracked:
        _git(repo, "add", f"{folder}/commit-msg")


@pytest.mark.parametrize(
    "command",
    [
        "git config core.hooksPath /dev/null",
        "git config --global CORE.HOOKSPATH ''",
        "git config --local --type path core.hooksPath untracked",
        "git config set core.hooksPath .git/hooks",
        "git config --add core.hooksPath ../elsewhere",
        "git config --replace-all core.hooksPath empty",
        "git config core.hooksPath $DIR",
        "git config --unset core.hooksPath",
        "git config --unset-a core.hooksPath",
        "git config unset core.hooksPath",
        "git config --remove-section core",
        "git config rename-section core old",
        "git -C . config -f .git/config core.hooksPath /dev/null && git commit -m 'fix: x'",
        "bash -c 'git config core.hooksPath /dev/null'",
        "cd $DIR && git config core.hooksPath .githooks",
    ],
)
def test_a_config_call_that_switches_the_hooks_off_is_denied(repo: Path, command: str) -> None:
    _hook_file(repo, ".githooks")
    _hook_file(repo, "untracked", tracked=False)
    (repo / "empty").mkdir()
    res = _pre_tool(repo, command)
    assert res["decision"] == "deny"
    assert "core.hooksPath" in res["reason"]


@pytest.mark.parametrize(
    "command",
    [
        "git config core.hooksPath .githooks",
        "git config set --local core.hooksPath .githooks/",
        "git config core.hooksPath .husky/_",
        "cd sub && git config core.hooksPath .githooks",
        "git -C sub config core.hooksPath .githooks",
        "git config core.hooksPath",
        "git config --get core.hooksPath",
        "git config --get core.hooksPath /dev/null",
        "git config get core.hooksPath",
        "git config --list",
        "git config user.name core.hooksPath",
        "git config --remove-section alias",
        "echo git config core.hooksPath /dev/null",
    ],
)
def test_config_calls_that_keep_the_tracked_hooks_are_allowed(repo: Path, command: str) -> None:
    for folder in (".githooks", ".husky"):
        _hook_file(repo, folder)
    (repo / ".husky" / "_").mkdir()
    (repo / "sub").mkdir()
    assert _pre_tool(repo, command)["decision"] == "allow"


@pytest.fixture
def gated_repo(repo: Path) -> Path:
    """A second repository, next to `repo`, with a staged file that needs a Skill Receipt."""
    other = repo.parent / "other"
    (other / ".github").mkdir(parents=True)
    _git(other, "init", "-q")
    rule = {"pattern": "*.py", "required_skills": ["tdd"], "enforcement": "gate"}
    (other / ".github" / "required-skills.json").write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
    (other / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(other, "add", "app.py")
    return other


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'fix: x' && git -C ../other commit -m 'fix: y'",
        "git commit -m 'fix: x' && cd ../other && git commit -m 'fix: y'",
        "git commit -m 'fix: x'; env -C ../other git commit -m 'fix: y'",
        "(cd ../other && git status) ; git commit -m 'fix: x' ; cd ../other ; git commit -m 'fix: y'",
        "git commit -m a && git commit -m b && git -C ../other commit -m c",
    ],
)
def test_every_commit_of_a_command_passes_the_gates_of_its_repository(gated_repo: Path, command: str) -> None:
    repo = gated_repo.parent / "repo"
    res = _pre_tool(repo, command)
    assert res["decision"] == "deny"
    assert "SKILL GATE" in res["reason"]


def test_a_later_commit_needs_a_directory_that_can_be_resolved(repo: Path) -> None:
    res = _pre_tool(repo, "git commit -m 'fix: x' && git -C $OTHER commit -m 'fix: y'")
    assert res["decision"] == "deny"
    assert "trusted repository directory" in res["reason"]


def test_the_directory_option_of_a_later_commit_applies_once(repo: Path) -> None:
    (repo / "docs").mkdir()
    assert _pre_tool(repo, "git commit -m 'fix: x' && git -C docs commit -m 'fix: y'")["decision"] == "allow"


def test_a_later_commit_that_closes_an_issue_needs_a_ledger_there(repo: Path) -> None:
    other = repo.parent / "other"
    (other / ".infigraph" / "reviews").mkdir(parents=True)
    _git(other, "init", "-q")
    closing = "git commit -m 'fix: x' && git -C ../other commit -m 'fix: y' -m 'Closes #5'"
    res = _pre_tool(repo, closing)
    assert res["decision"] == "deny"
    assert "ISSUE GATE" in res["reason"]
    assert _pre_tool(repo, "git commit -m 'fix: x' && git -C ../other commit -m 'fix: y'")["decision"] == "allow"


def _review_proof(repo: Path, entry: dict[str, object]) -> tuple[bool, bool]:
    """Whether the ledger check and the footer check accept `CHILD` as a child of the session that logged `entry`."""
    home_log = repo.parent / "home/.gemini/antigravity/brain" / CHILD / ".system_generated/logs/transcript.jsonl"
    home_log.parent.mkdir(parents=True)
    home_log.write_text("{}\n", encoding="utf-8")
    parent_log = repo.parent / "parent.jsonl"
    parent_log.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    criterion = {"id": "AC-1", "status": "IMPLEMENTED", "artifact": "app.py"}
    ledger = repo / ".infigraph/reviews/issue_9_audit.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(
        json.dumps({"subagent_conversation_id": CHILD, "findings": [], "acceptance_criteria": [criterion]}),
        encoding="utf-8",
    )
    (repo / ".git/SKILL_FOOTERS").write_text(
        f"validated-by: ce-code-review at 2026-01-01T00:00:00Z (sessionId {CHILD}, resultType read_file)\n",
        encoding="utf-8",
    )
    errors = validate_audit_ledger(
        ledger, repo, allow_seeded=False, verify_transcripts=True, parent_transcript=parent_log
    )
    return errors == [], bool(collect_pending_footers(repo, session_id=PARENT, transcript_path=parent_log))


@pytest.mark.parametrize(
    "entry",
    [
        {"tool_calls": [{"name": "invoke_subagent", "args": {"Prompt": f"Continue the review of {CHILD}"}}]},
        {"tool": "invoke_subagent", "args": {"Prompt": f"Continue the review of {CHILD}"}, "result": "started"},
        {"name": "invoke_subagent", "tool_calls": [{"name": "invoke_subagent", "args": CHILD}]},
        {"tool": "invoke_subagent", "Prompt": CHILD},
    ],
)
def test_a_session_id_in_a_subagent_prompt_is_not_review_proof(repo: Path, entry: dict[str, object]) -> None:
    assert _review_proof(repo, entry) == (False, False)


@pytest.mark.parametrize(
    "entry",
    [
        {"tool_calls": [{"name": "invoke_subagent", "args": {"Role": "R"}, "result": {"conversationId": CHILD}}]},
        {"tool": "invoke_subagent", "output": f"Created the following subagent: {CHILD.upper()}"},
        {"type": "GENERIC", "content": f"Created the following subagent:\n{CHILD}"},
    ],
)
def test_a_session_id_in_the_subagent_output_is_review_proof(repo: Path, entry: dict[str, object]) -> None:
    assert _review_proof(repo, entry) == (True, True)


def test_a_closing_keyword_asks_for_a_ledger_only_in_the_repository_of_its_commit(gated_repo: Path) -> None:
    repo = gated_repo.parent / "repo"
    (gated_repo / ".github" / "required-skills.json").unlink()
    entry: dict[str, object] = {"name": "invoke_subagent", "output": CHILD}
    assert _review_proof(repo, entry)[0]
    log = str(repo.parent / "parent.jsonl")
    command = "git commit -m 'fix: x' -m 'Closes #9' && git -C ../other commit -m 'fix: y'"
    assert _pre_tool(repo, command, transcriptPath=log)["decision"] == "allow"
    later = "git commit -m 'fix: x' -m 'Closes #9' && git -C ../other commit -m 'fix: y' -m \"$NOTE\""
    assert _pre_tool(repo, later, transcriptPath=log)["decision"] == "deny"
