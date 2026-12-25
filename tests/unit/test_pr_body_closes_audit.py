"""#169: `verify --verify-issue-audits` honours `Closes #<N>` in the PR body; AC audits see issue comments."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import antigravity_guard.cli as cli
from antigravity_guard import github
from antigravity_guard import workflows as wf
from antigravity_guard._git import clean_env
from antigravity_guard.issue_audit import verify_issue_audits

HEAD = "abcdef1234567890"
OK_TELEMETRY = (True, "PASSED", None, HEAD)


def _init_repo(path: Path) -> None:
    """`git init` with hook-injected GIT_* vars stripped; otherwise a pre-commit run re-inits the real repo as bare."""
    subprocess.run(["git", "init", "-q", str(path)], check=True, env=clean_env())


def _run_verify(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr("sys.argv", ["antigravity-guard", "verify", "--pr", "7", "--verify-issue-audits"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    code = exc.value.code
    assert isinstance(code, int)
    return code


def _commits(*messages: str) -> tuple[list[dict[str, str]], str]:
    return [{"oid": "a", "messageHeadline": m, "messageBody": ""} for m in messages], HEAD


def test_verify_passes_pr_body_and_commit_messages_to_the_audit_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=OK_TELEMETRY),
        patch.object(cli, "get_all_pr_commits_and_head", return_value=_commits("feat: x\n\nFixes #11")),
        patch.object(cli, "get_pr_body", return_value="Summary\n\nCloses #42"),
        patch.object(cli, "verify_issue_audits", return_value=(True, "ok")) as gate,
    ):
        assert _run_verify(monkeypatch) == 0
    msg = gate.call_args.kwargs["commit_msg"]
    assert "Closes #42" in msg
    assert "Fixes #11" in msg
    assert gate.call_args.kwargs["mode"] == "strict"
    # The full strict scan still runs, so closing keywords never narrow it.
    assert any(not c.kwargs.get("commit_msg") for c in gate.call_args_list)


def test_verify_fails_closed_when_the_pr_body_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=OK_TELEMETRY),
        patch.object(cli, "get_all_pr_commits_and_head", return_value=_commits("feat: x")),
        patch.object(cli, "get_pr_body", side_effect=RuntimeError("boom")),
        patch.object(cli, "verify_issue_audits") as gate,
    ):
        assert _run_verify(monkeypatch) == 1
    gate.assert_not_called()
    assert "boom" in capsys.readouterr().err


def test_verify_fails_closed_when_commits_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=OK_TELEMETRY),
        patch.object(cli, "get_all_pr_commits_and_head", side_effect=RuntimeError("no commits")),
        patch.object(cli, "get_pr_body", return_value="Closes #42"),
        patch.object(cli, "verify_issue_audits") as gate,
    ):
        assert _run_verify(monkeypatch) == 1
    gate.assert_not_called()


def test_pr_body_close_keyword_requires_a_verified_complete_ledger(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    reviews = tmp_path / ".infigraph" / "reviews"
    reviews.mkdir(parents=True)
    (reviews / "issue_1_audit.json").write_text(json.dumps({"audit_phase": "VERIFIED_COMPLETE"}), encoding="utf-8")
    ok, msg = verify_issue_audits(tmp_path, mode="strict", verify_transcripts=False, commit_msg="Closes #42")
    assert not ok
    assert "issue_42_audit.json" in msg


def test_get_pr_body_reads_body_via_gh() -> None:
    proc = SimpleNamespace(returncode=0, stdout=json.dumps({"body": "Closes #9"}), stderr="")
    with patch.object(github.subprocess, "run", return_value=proc) as run:
        assert github.get_pr_body(7, "o/r") == "Closes #9"
    cmd = run.call_args.args[0]
    assert cmd[:4] == ["gh", "pr", "view", "7"]
    assert "body" in cmd
    assert cmd[-2:] == ["-R", "o/r"]


def test_get_pr_body_fails_closed_on_gh_error() -> None:
    proc = SimpleNamespace(returncode=1, stdout="", stderr="nope")
    with patch.object(github.subprocess, "run", return_value=proc), pytest.raises(RuntimeError, match="nope"):
        github.get_pr_body(7)


def test_get_pr_body_treats_null_body_as_empty() -> None:
    proc = SimpleNamespace(returncode=0, stdout=json.dumps({"body": None}), stderr="")
    with patch.object(github.subprocess, "run", return_value=proc):
        assert github.get_pr_body(7) == ""


def test_issue_fetches_request_comments() -> None:
    assert "comments" in wf._ISSUE_FIELDS.split(",")
    proc = SimpleNamespace(returncode=0, stdout="{}", stderr="")
    with patch.object(github.subprocess, "run", return_value=proc) as run:
        github.fetch_issue_via_gh(1, Path("."))
    cmd = run.call_args.args[0]
    assert "comments" in cmd[cmd.index("--json") + 1].split(",")


def test_format_issue_comments_includes_author_and_body() -> None:
    issue = {
        "comments": [
            {"author": {"login": "maintainer"}, "body": "ADR 0001 requires the outbound HTTP helper."},
            {"author": None, "body": "ghost note"},
        ]
    }
    text = wf.format_issue_comments(issue)
    assert "maintainer" in text
    assert "ADR 0001 requires the outbound HTTP helper." in text
    assert "ghost note" in text


def test_format_issue_comments_handles_missing_and_truncates() -> None:
    assert wf.format_issue_comments({}) == "(none)"
    assert wf.format_issue_comments({"comments": []}) == "(none)"
    long = {"comments": [{"author": {"login": "a"}, "body": "x" * 500}]}
    text = wf.format_issue_comments(long, limit=100)
    assert len(text) <= 200
    assert "truncated" in text


def test_issue_implement_workflow_gives_the_ac_auditor_the_comments() -> None:
    src = Path("plugin/workflows/issue-implement/workflow.py").read_text(encoding="utf-8")
    auditor_prompt = src.split("async def run_auditor()")[1].split("Staged diff:")[0]
    assert "format_issue_comments" in auditor_prompt


def test_get_pr_body_rejects_a_non_object_response() -> None:
    proc = SimpleNamespace(returncode=0, stdout="[]", stderr="")
    with patch.object(github.subprocess, "run", return_value=proc), pytest.raises(RuntimeError, match="Unexpected"):
        github.get_pr_body(7)


def test_closing_keyword_does_not_hide_other_unverified_ledgers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    reviews = tmp_path / ".infigraph" / "reviews"
    reviews.mkdir(parents=True)
    (reviews / "issue_7_audit.json").write_text(json.dumps({"audit_phase": "SEEDED_OPEN"}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(pr=7, repo=None, timeout=5)
    with (
        patch.object(cli, "get_all_pr_commits_and_head", return_value=_commits("feat: x")),
        patch.object(cli, "get_pr_body", return_value="Closes #42"),
    ):
        ok, msg = cli._verify_pr_issue_audits(args)
    assert not ok
    assert "issue_7_audit.json" in msg


def test_unreadable_gh_binary_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=OK_TELEMETRY),
        patch.object(cli, "get_all_pr_commits_and_head", side_effect=FileNotFoundError("gh")),
    ):
        assert _run_verify(monkeypatch) == 1


@pytest.mark.parametrize(
    "text",
    [
        "Close #5",
        "closed #5",
        "Closes #5",
        "fix #5",
        "Fixed #5",
        "fixes #5",
        "resolve #5",
        "RESOLVED #5",
        "Resolves #5",
    ],
)
def test_all_github_closing_keyword_forms_are_recognised(text: str) -> None:
    from antigravity_guard.issue_audit import extract_closed_issue_numbers

    assert extract_closed_issue_numbers(text) == [5]


@pytest.mark.parametrize("text", ["prefix #5", "closer #5", "fixture #5", "Closes the #5 gap"])
def test_non_closing_text_is_not_a_closing_keyword(text: str) -> None:
    from antigravity_guard.issue_audit import extract_closed_issue_numbers

    assert extract_closed_issue_numbers(text) == []


def test_issue_context_text_includes_body_and_comments(tmp_path: Path) -> None:
    issue = {"title": "T", "body": "Body here", "comments": [{"author": {"login": "m"}, "body": "ADR note"}]}
    with (
        patch.object(wf, "detect_repo_slug", return_value="o/r"),
        patch.object(wf, "_view_single_issue", return_value=issue),
    ):
        text = wf.issue_context_text(tmp_path, 9)
    assert "#9" in text
    assert "Body here" in text
    assert "ADR note" in text


def test_issue_context_text_is_empty_when_unavailable(tmp_path: Path) -> None:
    with patch.object(wf, "detect_repo_slug", return_value=None):
        assert wf.issue_context_text(tmp_path, 9) == ""
    with (
        patch.object(wf, "detect_repo_slug", return_value="o/r"),
        patch.object(wf, "_view_single_issue", return_value=None),
    ):
        assert wf.issue_context_text(tmp_path, 9) == ""


def test_pre_commit_review_and_readiness_audit_workflows_use_issue_comments() -> None:
    pre = Path("plugin/workflows/pre-commit-review/workflow.py").read_text(encoding="utf-8")
    assert "issue_context_text" in pre
    ready = Path("plugin/workflows/issue-readiness-audit/workflow.py").read_text(encoding="utf-8")
    assert "format_issue_comments" in ready


SUBAGENT_UUID = "11111111-2222-4333-8444-555555555555"


def _write_ledger(repo: Path, issue: int, ac: dict[str, object]) -> None:
    reviews = repo / ".infigraph" / "reviews"
    reviews.mkdir(parents=True, exist_ok=True)
    ledger = {
        "issue": issue,
        "audit_phase": "VERIFIED_COMPLETE",
        "subagent_conversation_id": SUBAGENT_UUID,
        "findings": [],
        "acceptance_criteria": [ac],
    }
    (reviews / f"issue_{issue}_audit.json").write_text(json.dumps(ledger), encoding="utf-8")


def _pr_body_only_gate(repo: Path, monkeypatch: pytest.MonkeyPatch, body: str = "Closes #42") -> tuple[bool, str]:
    monkeypatch.chdir(repo)
    args = argparse.Namespace(pr=7, repo=None, timeout=5)
    with (
        patch.object(cli, "get_all_pr_commits_and_head", return_value=_commits("feat: x")),
        patch.object(cli, "get_pr_body", return_value=body),
    ):
        return cli._verify_pr_issue_audits(args)


def _valid_ac(repo: Path) -> dict[str, object]:
    artifact = repo / "scripts" / "engine.py"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    return {
        "id": "AC-1",
        "status": "IMPLEMENTED",
        "artifact": "scripts/engine.py",
        "artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        "symbols": ["run"],
    }


def test_pr_body_close_keyword_passes_with_a_valid_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _init_repo(tmp_path)
    _write_ledger(tmp_path, 42, _valid_ac(tmp_path))
    ok, msg = _pr_body_only_gate(tmp_path, monkeypatch)
    assert ok, msg


def test_pr_body_close_keyword_fails_when_the_ledger_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    ok, msg = _pr_body_only_gate(tmp_path, monkeypatch)
    assert not ok
    assert "issue_42_audit.json" in msg


def test_pr_body_close_keyword_fails_on_a_stale_artifact_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _init_repo(tmp_path)
    ac = _valid_ac(tmp_path)
    (tmp_path / "scripts" / "engine.py").write_text("def run() -> int:\n    return 2\n", encoding="utf-8")
    _write_ledger(tmp_path, 42, ac)
    ok, msg = _pr_body_only_gate(tmp_path, monkeypatch)
    assert not ok
    assert "stale artifact_sha256" in msg


def test_implemented_criterion_without_an_artifact_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _init_repo(tmp_path)
    _write_ledger(tmp_path, 42, {"id": "AC-1", "status": "IMPLEMENTED"})
    ok, msg = _pr_body_only_gate(tmp_path, monkeypatch)
    assert not ok
    assert "names no artifact" in msg
