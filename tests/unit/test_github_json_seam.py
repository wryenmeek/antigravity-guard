"""Every `gh` JSON read goes through `github.run_gh_json` and keeps its own failure contract (#210)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import patch

import pytest

from antigravity_guard import github, workflows

_Fault = Exception | subprocess.CompletedProcess[str]


def _done(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


FAULTS: dict[str, _Fault] = {
    "timeout": subprocess.TimeoutExpired(cmd=["gh"], timeout=5),
    "gh-missing": FileNotFoundError("gh"),
    "undecodable-output": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    "exit-1": _done(returncode=1, stderr="denied"),
    "bad-json": _done("{not json"),
    "empty-output": _done(""),
}

RAISES: dict[str, Callable[[], object]] = {
    "run_gh_json": lambda: github.run_gh_json(["gh", "api", "x"]),
    "get_pr_body": lambda: github.get_pr_body(1, "o/r"),
    "get_pr_comments": lambda: github.get_pr_comments(1, "o/r"),
    "get_all_pr_commits_and_head": lambda: github.get_all_pr_commits_and_head(1, "o/r"),
    "get_unresolved_review_threads": lambda: github.get_unresolved_review_threads(1, "o/r"),
    "fetch_candidate_issues": lambda: workflows.fetch_candidate_issues("o/r"),
    "fetch_open_blockers": lambda: workflows.fetch_open_blockers("o/r", 1),
}

RETURNS_EMPTY: dict[str, tuple[Callable[[], object], object]] = {
    "resolve_pr_number": (lambda: github.resolve_pr_number("1", "o/r"), None),
    "fetch_pr_details": (
        lambda: workflows.fetch_pr_details("o/r", 1),
        {"files": [], "reviews": [], "recent_comments": []},
    ),
    "fetch_candidate_issues(issues=...)": (lambda: workflows.fetch_candidate_issues("o/r", issues=[1]), []),
}


def _run(fault: _Fault) -> AbstractContextManager[object]:
    if isinstance(fault, Exception):
        return patch.object(github.subprocess, "run", side_effect=fault)
    return patch.object(github.subprocess, "run", return_value=fault)


@pytest.mark.parametrize("fault", FAULTS.values(), ids=FAULTS)
@pytest.mark.parametrize("call", RAISES.values(), ids=RAISES)
def test_fail_closed_readers_raise_runtime_error(call: Callable[[], object], fault: _Fault) -> None:
    with _run(fault), pytest.raises(RuntimeError):
        call()


@pytest.mark.parametrize("fault", FAULTS.values(), ids=FAULTS)
@pytest.mark.parametrize(("call", "empty"), RETURNS_EMPTY.values(), ids=RETURNS_EMPTY)
def test_best_effort_readers_return_empty(call: Callable[[], object], empty: object, fault: _Fault) -> None:
    with _run(fault):
        assert call() == empty


@pytest.mark.parametrize("fault", FAULTS.values(), ids=FAULTS)
def test_fetch_open_prs_reports_the_failure(fault: _Fault) -> None:
    with _run(fault):
        res = workflows.fetch_open_prs("o/r")
    assert res["ok"] is False
    assert res["error"]
    assert res["prs"] == []


def test_repo_slug_falls_back_to_none_when_gh_payload_is_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.chdir(tmp_path)
    for payload in ("{not json", "[]", '{"owner": null, "name": "r"}'):
        with (
            patch.object(github._git, "run_git", return_value=None),
            patch.object(github.subprocess, "run", return_value=_done(payload)),
        ):
            assert github.get_repo_owner_and_name() == (None, None), payload


def test_failure_types_tell_timeout_and_malformed_json_apart() -> None:
    with _run(FAULTS["timeout"]), pytest.raises(github.GhTimeoutError, match="timed out after 7s"):
        github.run_gh_json(["gh", "api", "x"], timeout=7)
    with _run(FAULTS["bad-json"]), pytest.raises(github.GhJsonError, match="invalid JSON"):
        github.run_gh_json(["gh", "api", "x"])


def test_view_reader_rejects_a_payload_that_is_not_an_object() -> None:
    with (
        patch.object(github.subprocess, "run", return_value=_done("[]")),
        pytest.raises(RuntimeError, match="Unexpected gh pr view payload for PR #3 body"),
    ):
        github.get_pr_body(3, "o/r")


@pytest.mark.parametrize("payload", ["null", "{}"])
def test_workflow_list_readers_reject_wrong_shape_json(payload: str) -> None:
    with _run(_done(payload)):
        res = workflows.fetch_open_prs("o/r")
    assert res["repo"] == "o/r"
    assert res["ok"] is False
    assert res["error"]
    assert res["prs"] == []

    with _run(_done(payload)), pytest.raises(RuntimeError, match="unexpected payload"):
        workflows.fetch_candidate_issues("o/r")


@pytest.mark.parametrize("payload", ["null", "[]"])
def test_workflow_object_readers_reject_wrong_shape_json(payload: str) -> None:
    with _run(_done(payload)):
        assert workflows.fetch_pr_details("o/r", 1) == {"files": [], "reviews": [], "recent_comments": []}
        assert workflows.fetch_candidate_issues("o/r", issues=[1]) == []


def test_json_reads_strip_git_hook_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_DIR", "/tmp/poison")
    with patch.object(github.subprocess, "run", return_value=_done(json.dumps({"body": "x"}))) as run:
        assert github.get_pr_body(1) == "x"
    assert run.call_args.args[0][0] == "gh"
    assert "GIT_DIR" not in run.call_args.kwargs["env"]
