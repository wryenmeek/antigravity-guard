"""#201: the merge guard checks the ledgers of the pull request that it merges, not every ledger in the checkout."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import antigravity_guard.cli as cli
from tests.conftest import GitWorktreeFixture, _git

LEDGER_DIR = ".infigraph/reviews"
REVIEWER = "11111111-2222-4333-8444-555555555555"
UNKNOWN_SHA = "0123456789abcdef0123456789abcdef01234567"
Merge = Callable[..., dict[str, Any]]


def _ledger(phase: str = "VERIFIED_COMPLETE", **overrides: Any) -> str:
    """A ledger whose recorded artifact hash is stale, so a full check of a `VERIFIED_COMPLETE` one fails."""
    criterion = {"id": "AC-1", "status": "IMPLEMENTED", "artifact": "README.md", "artifact_sha256": "0" * 64}
    data = {"audit_phase": phase, "subagent_conversation_id": REVIEWER, "acceptance_criteria": [criterion]}
    return json.dumps({**data, **overrides})


def _write(repo: Path, issue: int, text: str) -> Path:
    path = repo / LEDGER_DIR / f"issue_{issue}_audit.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _commit_ledger(repo: Path, issue: int, text: str) -> str:
    _git(repo, "add", "-f", str(_write(repo, issue, text)))
    _git(repo, "commit", "-m", f"test: ledger {issue}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(git_worktree_env: GitWorktreeFixture) -> Path:
    """Primary checkout of `o/r` on `main`, with a stale ledger for issue 26 that another session left behind."""
    repo = git_worktree_env.repo_dir
    _git(repo, "remote", "set-url", "origin", "https://github.com/o/r.git")
    _write(repo, 26, _ledger())
    return repo


@pytest.fixture
def merge(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Merge:
    """Sends one merge through the PreToolUse hook; GitHub answers with the given PR body, commits and head."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for var in ("GITHUB_REPOSITORY", "GH_REPO", "GH_HOST"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli, "verify_pr_telemetry", lambda *_a, **_k: (True, "", None, None))

    def _merge(
        body: str = "",
        *,
        commit: str = "feat: x",
        head: str | None = UNKNOWN_SHA,
        cmd: str = "gh pr merge 99 --repo o/r",
        mcp: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        call = {"name": "merge_pull_request", "args": {}} if mcp else {"name": "run_command", "args": {}}
        if mcp is None:
            call["args"] = {"CommandLine": cmd}
        payload = {"toolCall": call, "cwd": str(repo), "mcpInput": mcp}
        out = io.StringIO()
        commits = [{"messageHeadline": commit, "messageBody": ""}]
        with (
            patch.object(cli, "get_pr_body", return_value=body),
            patch.object(cli, "get_all_pr_commits_and_head", return_value=(commits, head)),
            patch("sys.stdin", io.StringIO(json.dumps(payload))),
            patch("sys.stdout", out),
        ):
            cli.handle_pre_tool_hook()
        return json.loads(out.getvalue())

    return _merge


def test_unrelated_stale_ledger_does_not_block_a_pr_that_closes_nothing(merge: Merge) -> None:
    assert merge("Refs #26 only as history") == {"decision": "allow"}


@pytest.mark.parametrize("phase", ["VERIFIED_COMPLETE", "SEEDED_OPEN"])
def test_unrelated_ledger_does_not_block_a_pr_whose_own_ledger_is_complete(
    merge: Merge, repo: Path, phase: str
) -> None:
    _write(repo, 26, _ledger(phase))
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    head = _commit_ledger(repo, 98, _ledger())
    _git(repo, "checkout", "-q", "main")
    assert merge("Closes #98", head=head) == {"decision": "allow"}


@pytest.mark.parametrize("mention", ["Part of #26", "https://github.com/o/r/issues/26"])
def test_open_ledger_of_an_issue_that_the_pr_names_still_denies(merge: Merge, repo: Path, mention: str) -> None:
    _write(repo, 26, _ledger("SEEDED_OPEN"))
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    head = _commit_ledger(repo, 98, _ledger())
    _git(repo, "checkout", "-q", "main")
    decision = merge(f"Closes #98\n\n{mention}", head=head)
    assert decision["decision"] == "deny"
    assert "issue_26_audit.json is still in `SEEDED_OPEN`" in decision["reason"]


@pytest.mark.parametrize("keyword", ["Closes", "Fixes", "Resolves"])
def test_ledger_of_a_closed_issue_is_still_checked_in_full(merge: Merge, keyword: str) -> None:
    decision = merge(f"{keyword} #26")
    assert decision["decision"] == "deny"
    assert "stale artifact_sha256" in decision["reason"]


def test_closing_keyword_in_a_commit_message_is_read(merge: Merge) -> None:
    assert "stale artifact_sha256" in merge(commit="fix: y, closes #26")["reason"]


@pytest.mark.parametrize("cmd", ["gh pr merge 99 -R o/r -b 'Closes #26'", "gh pr merge 99 -R o/r -t 'x, fixes #26'"])
def test_closing_keyword_in_the_merge_commit_message_is_read(merge: Merge, cmd: str) -> None:
    assert "stale artifact_sha256" in merge(cmd=cmd)["reason"]


def test_mcp_merge_uses_the_same_scope(merge: Merge) -> None:
    call = {"owner": "o", "repo": "r", "pullNumber": 99}
    assert merge(mcp=call) == {"decision": "allow"}
    assert "stale artifact_sha256" in merge("Closes #26", mcp=call)["reason"]
    assert "stale artifact_sha256" in merge(mcp={**call, "commit_message": "closes #26"})["reason"]


def test_missing_ledger_of_a_closed_issue_denies(merge: Merge) -> None:
    decision = merge("Closes #98")
    assert decision["decision"] == "deny"
    assert "Missing issue audit ledger" in decision["reason"]
    assert "issue_98_audit.json" in decision["reason"]
    assert "issue_26_audit.json" not in decision["reason"]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (_ledger("SEEDED_OPEN"), "SEEDED_OPEN"),
        (_ledger(subagent_conversation_id="me"), "invalid subagent_conversation_id"),
        (_ledger(acceptance_criteria=[]), "non-empty acceptance_criteria"),
        (_ledger(acceptance_criteria=[{"id": "AC-1", "status": "PENDING"}]), "AC-1 is not IMPLEMENTED"),
        (_ledger(acceptance_criteria=[{"id": "AC-1", "status": "IMPLEMENTED"}]), "names no artifact"),
        (_ledger(findings=[{"id": "F-1", "adjudication": "VERIFIED", "evidence": "e"}]), "F-1 is not REMEDIATED"),
        ("{", "Malformed JSON"),
    ],
)
def test_incomplete_ledger_that_only_the_pr_head_has_denies(merge: Merge, repo: Path, text: str, error: str) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    head = _commit_ledger(repo, 98, text)
    _git(repo, "checkout", "-q", "main")
    decision = merge("Closes #98", head=head)
    assert decision["decision"] == "deny"
    assert error in decision["reason"]


@pytest.mark.parametrize("error", [RuntimeError("boom"), ValueError("boom"), FileNotFoundError("boom")])
@pytest.mark.parametrize("call", ["get_pr_body", "get_all_pr_commits_and_head"])
def test_unreadable_pr_denies(repo: Path, monkeypatch: pytest.MonkeyPatch, call: str, error: Exception) -> None:
    monkeypatch.setattr(cli, "get_pr_body", lambda *_a, **_k: "")
    monkeypatch.setattr(cli, "get_all_pr_commits_and_head", lambda *_a, **_k: ([], UNKNOWN_SHA))
    with patch.object(cli, call, side_effect=error), patch("sys.stdout", io.StringIO()) as out:
        payload = {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 99 -R o/r"}},
            "cwd": str(repo),
        }
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            cli.handle_pre_tool_hook()
    decision = json.loads(out.getvalue())
    assert decision["decision"] == "deny"
    assert "PR #99" in decision["reason"] and "boom" in decision["reason"]


@pytest.mark.parametrize("text", [_ledger("SEEDED_OPEN"), "{"])
def test_open_ledger_still_denies_a_pr_that_closes_nothing(merge: Merge, repo: Path, text: str) -> None:
    _write(repo, 26, text)
    decision = merge("Refs #26")
    assert decision["decision"] == "deny"
    assert "issue_26_audit.json" in decision["reason"]


def test_ledger_that_the_pr_changes_is_checked_without_a_closing_keyword(merge: Merge, repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    head = _commit_ledger(repo, 26, _ledger())
    assert "stale artifact_sha256" in merge(head=head)["reason"]
    # The same branch in the checkout does not make its ledger part of another pull request.
    assert merge(head=_git(repo, "rev-parse", "main")) == {"decision": "allow"}


def test_pr_head_modifying_clean_local_ledger_to_seeded_open_denies(merge: Merge, repo: Path) -> None:
    """When main has a clean VERIFIED_COMPLETE ledger and pr_head changes it to SEEDED_OPEN, validate pr_head."""
    _git(repo, "add", "-f", str(repo / LEDGER_DIR / "issue_26_audit.json"))
    _git(repo, "commit", "-m", "test: clean verified ledger 26")
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    head = _commit_ledger(repo, 26, _ledger("SEEDED_OPEN"))
    _git(repo, "checkout", "-q", "main")
    decision = merge(head=head)
    assert decision["decision"] == "deny"
    assert "SEEDED_OPEN" in decision["reason"]


def test_ledgers_of_pr_fails_closed_when_git_diff_returns_none(merge: Merge) -> None:
    """If git diff cannot run (returns None), the merge guard keeps all local ledgers."""
    with patch("antigravity_guard.issue_audit._pr_changed_ledgers", return_value=None):
        decision = merge(head=UNKNOWN_SHA)
    assert decision["decision"] == "deny"
    assert "stale artifact_sha256" in decision["reason"]


def test_unknown_pr_head_keeps_the_full_scan(merge: Merge) -> None:
    assert "stale artifact_sha256" in merge(head=None)["reason"]


@pytest.mark.parametrize("cmd", ["gh pr merge 99 -R other/r", "git merge feat/worktree-test"])
def test_merge_that_is_not_a_pr_of_this_checkout_keeps_the_full_scan(merge: Merge, cmd: str) -> None:
    assert "stale artifact_sha256" in merge(cmd=cmd)["reason"]


def test_checkout_without_ledgers_does_not_read_the_pr(merge: Merge, repo: Path) -> None:
    (repo / LEDGER_DIR / "issue_26_audit.json").unlink()
    with patch("antigravity_guard.hooks.get_pr_closing_text") as read:
        assert merge("Closes #98") == {"decision": "allow"}
    read.assert_not_called()
