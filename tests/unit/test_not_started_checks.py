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


# GitHub replies by API path. Job IDs differ from their check-run IDs.
REPLIES: dict[str, Any] = {
    "repos/o/r/actions/jobs/1": {
        "id": 1,
        "check_run_url": "https://api.github.com/repos/o/r/check-runs/101",
        "steps": [],
    },
    "repos/o/r/check-runs/101/annotations": [{"message": BUDGET + "\n"}, {"message": BUDGET}, {"message": ""}],
    "repos/o/r/actions/jobs/2": {
        "id": 2,
        "check_run_url": "https://api.github.com/repos/o/r/check-runs/102",
        "runner_id": 12,
        "runner_name": "ubuntu-22.04",
        "steps": [{"name": "test", "conclusion": "failure"}],
    },
    "repos/o/r/actions/jobs/3": {
        "id": 3,
        "check_run_url": "https://api.github.com/repos/o/r/check-runs/103",
        "steps": [],
    },
    "repos/o/r/check-runs/103/annotations": [],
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
        github.NotStartedCheck("build", 101, JOB_URL.format(1), (BUDGET,)),
        github.NotStartedCheck("deploy", 103, JOB_URL.format(3), ()),
    ]
    assert found[0].summary == f"build did not start: {BUDGET}"
    assert found[1].summary == "deploy did not start: GitHub gives no reason"
    assert "repos/o/r/check-runs/102/annotations" not in calls


def test_inspect_actions_job_reports_runner_and_step_failures() -> None:
    calls: list[str] = []
    with patch("subprocess.run", side_effect=lambda cmd, **_kw: _gh(cmd, calls)):
        inspection = github.inspect_actions_job("o/r", JOB_URL.format(2))

    assert inspection is not None
    assert inspection.check_run_id == 102
    assert inspection.runner == "ubuntu-22.04"
    assert inspection.steps == ("test: failure",)
    assert inspection.annotations == ()
    assert "repos/o/r/check-runs/102/annotations" not in calls


def test_inspect_actions_job_reports_invalid_check_run_reference() -> None:
    job = {"id": 1, "check_run_url": "https://[invalid/check-runs/101", "steps": []}
    with (
        patch.object(github, "run_gh_json", return_value=job) as request,
        pytest.raises(RuntimeError, match="no valid check_run_url"),
    ):
        github.inspect_actions_job("o/r", JOB_URL.format(1))

    request.assert_called_once()


def test_get_check_runs_for_sha_filters_records_to_the_pinned_sha() -> None:
    head_sha = "a" * 40
    other_sha = "b" * 40
    pages = [
        {
            "check_runs": [
                {"id": 1, "head_sha": head_sha},
                {"id": 2, "head_sha": other_sha},
            ]
        },
        {"check_runs": [{"id": 3, "head_sha": head_sha}]},
    ]
    with patch.object(github, "run_gh_json", return_value=pages) as request:
        runs = github.get_check_runs_for_sha("o/r", head_sha)

    assert [run["id"] for run in runs] == [1, 3]
    assert request.call_args.args[0] == [
        "gh",
        "api",
        "--paginate",
        "--slurp",
        f"repos/o/r/commits/{head_sha}/check-runs?per_page=100",
    ]


def test_check_run_history_keeps_older_failure_and_marks_latest_same_head_result() -> None:
    head_sha = "a" * 40
    runs = [
        {
            "id": 101,
            "name": "Package",
            "app": {"id": 15368},
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": "failure",
            "started_at": "2026-12-29T10:00:00Z",
            "completed_at": "2026-12-29T10:20:00Z",
        },
        {
            "id": 102,
            "name": "Package",
            "app": {"id": 15368},
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-29T10:05:00Z",
            "completed_at": "2026-12-29T10:06:00Z",
            "runner": "ubuntu-latest",
            "step_count": 3,
        },
        {
            "id": 3,
            "name": "Package",
            "app": {"id": 15368},
            "head_sha": "b" * 40,
            "status": "completed",
            "conclusion": "failure",
        },
    ]

    history = wf.summarize_check_run_history(runs, head_sha)

    assert len(history) == 2
    assert history[0]["conclusion"] == "failure"
    assert history[0]["latest"] is False
    assert history[0]["superseded_by"] == "success"
    assert history[1]["conclusion"] == "success"
    assert history[1]["latest"] is True


def test_latest_check_run_replaces_only_matching_rollup_identity() -> None:
    head_sha = "a" * 40
    pr = {
        "number": 5,
        "title": "Add x",
        "author": {"login": "a"},
        "headRefName": "x",
        "headRefOid": head_sha,
        "baseRefName": "main",
        "isDraft": False,
        "statusCheckRollup": [
            {"__typename": "StatusContext", "context": "Package", "state": "FAILURE"},
            {
                "__typename": "CheckRun",
                "name": "Package",
                "app": {"id": 15368},
                "status": "COMPLETED",
                "conclusion": "FAILURE",
            },
            {
                "__typename": "CheckRun",
                "name": "Package",
                "app": {"id": 789},
                "status": "COMPLETED",
                "conclusion": "FAILURE",
            },
        ],
    }
    runs = [
        {
            "id": 1,
            "name": "Package",
            "app": {"id": 15368},
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": "success",
        },
    ]

    def fake(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([pr]), "")
        if cmd[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"files": [], "reviews": [], "comments": []}), "")
        if cmd[1:3] == ["api", "--paginate"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{"check_runs": runs}]), "")
        return _gh(cmd)

    with patch("subprocess.run", side_effect=fake):
        prs, errors = wf.fetch_open_prs_parallel(["o/r"])

    assert not errors
    assert prs[0]["ci_status"] == "failing (2 failed, 1 ok)"
    assert prs[0]["failed_checks"] == ["Package", "Package"]
    assert {item["app_id"] for item in prs[0]["check_run_history"]} == {"15368"}


def test_find_not_started_checks_skips_what_it_cannot_read() -> None:
    legacy_status = {"context": "legacy/ci", "state": "FAILURE", "targetUrl": "https://ci.example.com/1"}
    with patch("subprocess.run", side_effect=lambda cmd, **_kw: _gh(cmd)):
        found = github.find_not_started_checks("o/r", [legacy_status, _check(404), _check(1)])
    assert [item.check_run_id for item in found] == [101]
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
    assert calls == ["repos/o/r/actions/jobs/1", "repos/o/r/check-runs/101/annotations"]
    with patch("subprocess.run", side_effect=OSError("no gh")):
        assert wf.fetch_not_started_checks("o/r", 5) == []


def test_pr_triage_marks_older_zero_step_budget_failure_superseded_by_success(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head_sha = "a" * 40
    pr = {
        "number": 5,
        "title": "Add x",
        "author": {"login": "a"},
        "headRefName": "x",
        "headRefOid": head_sha,
        "baseRefName": "main",
        "isDraft": False,
        "statusCheckRollup": [_check(1, name="Package")],
    }
    same_head_runs = [
        {
            "id": 101,
            "name": "Package",
            "app": {"id": 15368},
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": "failure",
            "started_at": "2026-12-29T10:00:00Z",
            "completed_at": "2026-12-29T10:00:05Z",
            "details_url": JOB_URL.format(1),
        },
        {
            "id": 102,
            "name": "Package",
            "app": {"id": 15368},
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-29T10:05:00Z",
            "completed_at": "2026-12-29T10:06:00Z",
            "details_url": JOB_URL.format(2),
        },
    ]

    def reply(_role: str, prompt: str) -> dict[str, Any]:
        snapshot = json.loads(prompt.split("```json\n", 1)[1].split("\n```", 1)[0])
        assert snapshot["ci_status"] == "passing (1)"
        return {
            "repo": "o/r",
            "number": 5,
            "title": "Add x",
            "ci_status": "failing",
            "review_status": "NONE",
            "priority": "medium",
            "recommended_action": "needs-review",
            "blockers": [],
        }

    class Triage(WorkflowRun):
        def gh(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps([pr]), "")
            if cmd[1:3] == ["api", "--paginate"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps([{"check_runs": same_head_runs}]), "")
            return _gh(cmd)

    Triage("pr-triage", make_repo(tmp_path), reply).execute({"repos": ["o/r"]})
    report = capsys.readouterr().out
    assert f"at `{head_sha}`" in report
    assert "`Package`: failure" in report
    assert "(app 15368)" in report
    assert "at 2026-12-29T10:00:05Z" in report
    assert "superseded by latest success" in report
    assert "runner not allocated, 0 steps" in report
    assert BUDGET in report
    assert "`Package`: success" in report
    assert "latest applicable result" in report
    assert "passing (1)" in report
    assert "rerun" not in report.lower()
    assert "debug" not in report.lower()


def test_fetch_open_prs_parallel_strips_failed_check_items() -> None:
    pr = {
        "number": 5,
        "title": "Add x",
        "author": {"login": "a"},
        "headRefName": "x",
        "headRefOid": "a" * 40,
        "baseRefName": "main",
        "isDraft": False,
        "statusCheckRollup": [_check(1)],
    }

    def fake(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([pr]), "")
        if cmd[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"files": [], "reviews": [], "comments": []}), "")
        if cmd[1:3] == ["api", "--paginate"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    [
                        {
                            "check_runs": [
                                {
                                    "id": 101,
                                    "name": "build",
                                    "head_sha": pr["headRefOid"],
                                    "status": "completed",
                                    "conclusion": "failure",
                                    "details_url": JOB_URL.format(1),
                                }
                            ]
                        }
                    ]
                ),
                "",
            )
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
