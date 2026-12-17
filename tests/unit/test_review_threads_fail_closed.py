"""`get_unresolved_review_threads` must fail closed: an empty list means "no unresolved threads" to the merge gate."""

from __future__ import annotations

import json
from contextlib import AbstractContextManager
from unittest.mock import MagicMock, patch

import pytest

from antigravity_guard import github


def _run(result: MagicMock) -> AbstractContextManager[MagicMock]:
    return patch.object(github.subprocess, "run", return_value=result)


def test_first_page_cli_failure_raises() -> None:
    with _run(MagicMock(returncode=1, stdout="", stderr="boom")), pytest.raises(RuntimeError):
        github.get_unresolved_review_threads(1, repo="o/r")


def test_first_page_malformed_json_raises() -> None:
    with _run(MagicMock(returncode=0, stdout="not json", stderr="")), pytest.raises(RuntimeError):
        github.get_unresolved_review_threads(1, repo="o/r")


def test_non_object_json_raises() -> None:
    with _run(MagicMock(returncode=0, stdout="[]", stderr="")), pytest.raises(RuntimeError):
        github.get_unresolved_review_threads(1, repo="o/r")


@pytest.mark.parametrize("payload", [{"data": {"repository": {"pullRequest": None}}}, {"data": None}, {}])
def test_missing_pull_request_raises(payload: dict[str, object]) -> None:
    with _run(MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")), pytest.raises(RuntimeError):
        github.get_unresolved_review_threads(1, repo="o/r")


def test_unresolvable_repository_raises() -> None:
    with patch.object(github, "get_repo_owner_and_name", return_value=(None, None)), pytest.raises(RuntimeError):
        github.get_unresolved_review_threads(1)


def test_verify_pr_telemetry_denies_when_threads_cannot_be_read() -> None:
    from antigravity_guard import telemetry

    cli = MagicMock()
    cli.get_all_pr_commits_and_head.return_value = ([], "abc")
    cli.get_unresolved_review_threads.side_effect = RuntimeError("no response")
    with patch.object(telemetry, "_cli_mod", return_value=cli):
        passed, msg, _, _ = telemetry.verify_pr_telemetry(1, repo="o/r")
    assert not passed
    assert "review threads" in msg
