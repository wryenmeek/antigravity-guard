"""`verify --pending-when-missing-report`: a PR with no report yet waits instead of failing."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

import antigravity_guard.cli as cli
from antigravity_guard import telemetry

HEAD = "abcdef1234567890"
MISSING = telemetry._evaluate_receipt_coverage(  # the real message for a session commit with no report
    7, [{}], {"11111111-1111-4111-8111-111111111111"}, [("abc", "11111111-1111-4111-8111-111111111111")], None, HEAD
)[1]
INCOMPLETE = "[ANTIGRAVITY MERGE GUARD FAILED: INCOMPLETE SESSION PROVENANCE]\nMissing Session IDs: ['x']"


def _run(monkeypatch: pytest.MonkeyPatch, *flags: str, post_status: bool = True) -> int:
    status_flag = ["--post-status"] if post_status else []
    monkeypatch.setattr("sys.argv", ["antigravity-guard", "verify", "--pr", "7", *status_flag, *flags])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    code = exc.value.code
    assert isinstance(code, int)
    return code


def test_missing_report_is_recognised_from_the_real_message() -> None:
    assert telemetry.is_missing_report(MISSING)
    assert not telemetry.is_missing_report(INCOMPLETE)
    assert not telemetry.is_missing_report("[ANTIGRAVITY MERGE GUARD FAILED: UNRESOLVED REVIEW COMMENTS]")


def test_missing_report_posts_pending_and_passes_when_opted_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(False, MISSING, None, HEAD)),
        patch.object(cli, "post_commit_status", return_value=(True, "ok")) as status,
        patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "1"}),
    ):
        assert _run(monkeypatch, "--pending-when-missing-report") == 0
    sha, state, desc = status.call_args.args[:3]
    assert (sha, state) == (HEAD, "pending")
    assert "antigravity-guard post --pr 7" in desc
    assert len(desc) <= 140
    out = capsys.readouterr().out
    assert "::warning title=Telemetry report pending::" in out
    assert "MISSING TELEMETRY REPORT" in out


def test_missing_report_still_fails_without_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(False, MISSING, None, HEAD)),
        patch.object(cli, "post_commit_status", return_value=(True, "ok")) as status,
    ):
        assert _run(monkeypatch) == 1
    assert status.call_args.args[1] == "failure"


@pytest.mark.parametrize(
    "message",
    [
        INCOMPLETE,
        "[ANTIGRAVITY MERGE GUARD FAILED: UNRESOLVED REVIEW COMMENTS]\n1 thread",
        "Could not inspect PR commits",
    ],
)
def test_other_telemetry_failures_still_fail_when_opted_in(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(False, message, None, HEAD)),
        patch.object(cli, "post_commit_status", return_value=(True, "ok")) as status,
    ):
        assert _run(monkeypatch, "--pending-when-missing-report") == 1
    assert status.call_args.args[1] == "failure"


@pytest.mark.parametrize(
    ("flag", "gate"),
    [("--verify-skill-receipts", "verify_skills"), ("--verify-issue-audits", "verify_issue_audits")],
)
def test_missing_report_with_a_failed_audit_gate_still_fails(
    monkeypatch: pytest.MonkeyPatch, flag: str, gate: str
) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(False, MISSING, None, HEAD)),
        patch.object(cli, gate, return_value=(False, "Gate failed")),
        patch.object(cli, "post_commit_status", return_value=(True, "ok")) as status,
    ):
        assert _run(monkeypatch, "--pending-when-missing-report", flag) == 1
    assert status.call_args.args[1] == "failure"


def test_pending_flag_requires_post_status(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch.object(cli, "verify_pr_telemetry") as verify:
        assert _run(monkeypatch, "--pending-when-missing-report", post_status=False) == 2
    verify.assert_not_called()


def test_pending_fails_closed_when_the_status_cannot_be_posted(monkeypatch: pytest.MonkeyPatch) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(False, MISSING, None, HEAD)),
        patch.object(cli, "post_commit_status", return_value=(False, "HTTP 403")) as status,
    ):
        assert _run(monkeypatch, "--pending-when-missing-report") == 1
    assert status.call_args.args[1] == "pending"


def test_pending_fails_closed_without_a_head_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(False, MISSING, None, None)),
        patch.object(cli, "post_commit_status", return_value=(True, "ok")) as status,
    ):
        assert _run(monkeypatch, "--pending-when-missing-report") == 1
    status.assert_not_called()


def test_a_covering_report_still_reports_success(monkeypatch: pytest.MonkeyPatch) -> None:
    receipt = {"total_billed_tokens": 1200, "cache_hit_pct": 80}
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(True, "PASSED", receipt, HEAD)),
        patch.object(cli, "post_commit_status", return_value=(True, "ok")) as status,
    ):
        assert _run(monkeypatch, "--pending-when-missing-report") == 0
    assert status.call_args.args[1:3] == ("success", "Verified: 1,200 billed (80% cache)")


def test_action_and_repo_workflow_wire_the_opt_in() -> None:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with open(os.path.join(root, "action.yml"), encoding="utf-8") as f:
        action = f.read()
    with open(os.path.join(root, ".github", "workflows", "verify-telemetry.yml"), encoding="utf-8") as f:
        workflow = f.read()
    assert "pending-when-missing-report:" in action
    assert "default: 'false'" in action.split("pending-when-missing-report:")[1].split("trusted-base-ref:")[0]
    assert "ARGS+=(--pending-when-missing-report)" in action
    assert "pending-when-missing-report: 'true'" in workflow
