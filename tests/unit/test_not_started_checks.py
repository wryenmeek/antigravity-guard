"""Zero-step CI failures: annotation lookup, and its output in `pr-triage` and `verify`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import cli, github
from antigravity_guard import workflows as wf
from tests.unit.workflow_harness import WorkflowRun, make_repo

BUDGET = "The job was not started because an Actions budget is preventing further use."
JOB_URL = "https://github.com/o/r/actions/runs/900/job/{}"


def _check(job_id: int, name: str = "build", conclusion: str = "FAILURE") -> dict[str, Any]:
    return {"name": name, "conclusion": conclusion, "status": "COMPLETED", "detailsUrl": JOB_URL.format(job_id)}


# GitHub replies by API path. Job 1 ran no step, job 2 failed in a step, job 3 ran no step and has no annotation.
REPLIES: dict[str, Any] = {
    "repos/o/r/actions/jobs/1": {"id": 1, "steps": []},
    "repos/o/r/check-runs/1/annotations": [{"message": BUDGET + "\n"}, {"message": BUDGET}, {"message": ""}],
    "repos/o/r/actions/jobs/2": {"id": 2, "steps": [{"name": "test", "conclusion": "failure"}]},
    "repos/o/r/actions/jobs/3": {"id": 3, "steps": []},
    "repos/o/r/check-runs/3/annotations": [],
}


def _gh(cmd: list[str], calls: list[str] | None = None) -> subprocess.CompletedProcess[str]:
    if calls is not None:
        calls.append(cmd[2])
    if cmd[1] == "api" and cmd[2] in REPLIES:
        return subprocess.CompletedProcess(cmd, 0, json.dumps(REPLIES[cmd[2]]), "")
    return subprocess.CompletedProcess(cmd, 1, "", "HTTP 404")


def test_find_not_started_checks_reports_annotations_of_zero_step_jobs() -> None:
    calls: list[str] = []
    checks = [_check(1), _check(2, "test"), _check(3, "deploy")]
    with patch("subprocess.run", side_effect=lambda cmd, **_kw: _gh(cmd, calls)):
        found = github.find_not_started_checks("o/r", checks)
    assert found == [
        github.NotStartedCheck("build", 1, JOB_URL.format(1), (BUDGET,)),
        github.NotStartedCheck("deploy", 3, JOB_URL.format(3), ()),
    ]
    assert found[0].summary == f"build did not start: {BUDGET}"
    assert found[1].summary == "deploy did not start: GitHub gives no reason"
    assert "repos/o/r/check-runs/2/annotations" not in calls


def test_find_not_started_checks_skips_what_it_cannot_read() -> None:
    legacy_status = {"context": "legacy/ci", "state": "FAILURE", "targetUrl": "https://ci.example.com/1"}
    with patch("subprocess.run", side_effect=lambda cmd, **_kw: _gh(cmd)):
        found = github.find_not_started_checks("o/r", [legacy_status, _check(404), _check(1)])
    assert [item.check_run_id for item in found] == [1]
    with patch("subprocess.run", side_effect=lambda cmd, **_kw: _gh(cmd)):
        assert github.find_not_started_checks("o/r", [_check(2)] * 5 + [_check(1)]) == []


def test_fetch_not_started_checks_reads_only_failed_checks() -> None:
    rollup = {"statusCheckRollup": [_check(1), _check(3, conclusion="SUCCESS")]}
    calls: list[str] = []

    def fake(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rollup), "")
        return _gh(cmd, calls)

    with patch("subprocess.run", side_effect=fake):
        assert [c.name for c in wf.fetch_not_started_checks("o/r", 5)] == ["build"]
    assert calls == ["repos/o/r/actions/jobs/1", "repos/o/r/check-runs/1/annotations"]
    with patch("subprocess.run", side_effect=OSError("no gh")):
        assert wf.fetch_not_started_checks("o/r", 5) == []


def test_pr_triage_shows_why_a_check_did_not_start(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pr = {
        "number": 5,
        "title": "Add x",
        "author": {"login": "a"},
        "headRefName": "x",
        "baseRefName": "main",
        "isDraft": False,
        "statusCheckRollup": [_check(1), _check(2, "test")],
    }
    prompts: list[str] = []

    def reply(_role: str, prompt: str) -> dict[str, Any]:
        prompts.append(prompt)
        return {
            "repo": "o/r",
            "number": 5,
            "title": "Add x",
            "ci_status": "failing",
            "review_status": "NONE",
            "priority": "high",
            "recommended_action": "fix-ci",
            "blockers": ["a | b"],
        }

    class Triage(WorkflowRun):
        def gh(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps([pr]), "")
            return _gh(cmd)

    Triage("pr-triage", make_repo(tmp_path), reply).execute({"repos": ["o/r"]})
    out = capsys.readouterr().out
    assert f"build did not start: {BUDGET}; a \\| b" in out
    assert "test did not start" not in out
    assert BUDGET in prompts[0]
    assert "failed_check_items" not in prompts[0]


def test_fetch_open_prs_parallel_strips_failed_check_items() -> None:
    pr = {
        "number": 5,
        "title": "Add x",
        "author": {"login": "a"},
        "headRefName": "x",
        "baseRefName": "main",
        "isDraft": False,
        "statusCheckRollup": [_check(1)],
    }

    def fake(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([pr]), "")
        if cmd[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"files": [], "reviews": [], "comments": []}), "")
        return _gh(cmd)

    with patch("subprocess.run", side_effect=fake):
        prs, errs = wf.fetch_open_prs_parallel(["o/r"])
    assert not errs
    assert len(prs) == 1
    assert "failed_check_items" not in prs[0]
    assert prs[0]["not_started_checks"] == [f"build did not start: {BUDGET}"]


@pytest.mark.parametrize("passed", [True, False])
def test_verify_adds_the_reason_without_changing_the_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], passed: bool
) -> None:
    check = github.NotStartedCheck("build", 1, JOB_URL.format(1), (BUDGET,))
    monkeypatch.setattr("sys.argv", ["antigravity-guard", "verify", "--pr", "5", "--repo", "o/r", "--timeout", "42"])
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(passed, "telemetry result", None, "abc")),
        patch.object(cli, "fetch_not_started_checks", return_value=[check]) as lookup,
        pytest.raises(SystemExit) as exit_info,
    ):
        cli.main()
    assert exit_info.value.code == (0 if passed else 1)
    lookup.assert_called_once_with("o/r", 5, timeout_sec=42)
    captured = capsys.readouterr()
    text = captured.out if passed else captured.err
    assert text == f"telemetry result\nNote: CI check build did not start: {BUDGET} ({JOB_URL.format(1)})\n"
