"""#201: the merge guard checks the ledgers of the pull request that it merges, not every ledger in the checkout."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import antigravity_guard._git as git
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


def _valid_ledger(
    repo: Path,
    *,
    artifact_sha256: str | None = None,
    acceptance_criteria: list[dict[str, Any]] | None = None,
    findings: list[dict[str, Any]] | None = None,
) -> str:
    """A complete ledger whose artifact hash matches the selected checkout content."""
    expected_sha = artifact_sha256 or hashlib.sha256((repo / "README.md").read_bytes()).hexdigest()
    data = {
        "audit_phase": "VERIFIED_COMPLETE",
        "subagent_conversation_id": REVIEWER,
        "acceptance_criteria": acceptance_criteria
        or [
            {
                "id": "AC-1",
                "status": "IMPLEMENTED",
                "artifact": "README.md",
                "artifact_sha256": expected_sha,
            }
        ],
        "findings": findings or [],
    }
    return json.dumps(data)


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
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    child_log = (
        home / ".gemini" / "antigravity" / "brain" / REVIEWER / ".system_generated" / "logs" / "transcript.jsonl"
    )
    child_log.parent.mkdir(parents=True)
    child_log.write_text("{}\n", encoding="utf-8")
    parent_log = tmp_path / "parent-transcript.jsonl"
    parent_log.write_text(
        json.dumps({"tool_calls": [{"name": "invoke_subagent", "args": {"conversation_id": REVIEWER}}]}) + "\n",
        encoding="utf-8",
    )
    default_head = _git(repo, "rev-parse", "HEAD")
    for var in ("GITHUB_REPOSITORY", "GH_REPO", "GH_HOST"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli, "verify_pr_telemetry", lambda *_a, **_k: (True, "", None, None))

    def _merge(
        body: str = "",
        *,
        commit: str = "feat: x",
        head: str | None = default_head,
        cmd: str = "gh pr merge 99 --repo o/r",
        mcp: dict[str, Any] | None = None,
        transcript_path: str | None = str(parent_log),
    ) -> dict[str, Any]:
        call = {"name": "merge_pull_request", "args": {}} if mcp else {"name": "run_command", "args": {}}
        if mcp is None:
            call["args"] = {"CommandLine": cmd}
        payload = {"toolCall": call, "cwd": str(repo), "mcpInput": mcp, "transcriptPath": transcript_path}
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
    head = _commit_ledger(repo, 98, _valid_ledger(repo))
    _git(repo, "checkout", "-q", "main")
    assert merge("Closes #98", head=head) == {"decision": "allow"}


@pytest.mark.parametrize("mention", ["Part of #26", "https://github.com/o/r/issues/26"])
def test_open_ledger_of_an_issue_that_the_pr_names_still_denies(merge: Merge, repo: Path, mention: str) -> None:
    _commit_ledger(repo, 26, _ledger("SEEDED_OPEN"))
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    head = _commit_ledger(repo, 98, _valid_ledger(repo))
    _git(repo, "checkout", "-q", "main")
    decision = merge(f"Closes #98\n\n{mention}", head=head)
    assert decision["decision"] == "deny"
    assert "issue_26_audit.json is still in `SEEDED_OPEN`" in decision["reason"]


@pytest.mark.parametrize("keyword", ["Closes", "Fixes", "Resolves"])
def test_ledger_of_a_closed_issue_is_still_checked_in_full(merge: Merge, repo: Path, keyword: str) -> None:
    head = _commit_ledger(repo, 26, _ledger())
    decision = merge(f"{keyword} #26", head=head)
    assert decision["decision"] == "deny"
    assert "stale artifact_sha256" in decision["reason"]


def test_closing_keyword_in_a_commit_message_is_read(merge: Merge, repo: Path) -> None:
    head = _commit_ledger(repo, 26, _ledger())
    assert "stale artifact_sha256" in merge(commit="fix: y, closes #26", head=head)["reason"]


@pytest.mark.parametrize("cmd", ["gh pr merge 99 -R o/r -b 'Closes #26'", "gh pr merge 99 -R o/r -t 'x, fixes #26'"])
def test_closing_keyword_in_the_merge_commit_message_is_read(merge: Merge, repo: Path, cmd: str) -> None:
    head = _commit_ledger(repo, 26, _ledger())
    assert "stale artifact_sha256" in merge(cmd=cmd, head=head)["reason"]


def test_mcp_merge_uses_the_same_scope(merge: Merge, repo: Path) -> None:
    head = _commit_ledger(repo, 26, _ledger())
    call = {"owner": "o", "repo": "r", "pullNumber": 99}
    assert merge(mcp=call, head=head) == {"decision": "allow"}
    assert "stale artifact_sha256" in merge("Closes #26", mcp=call, head=head)["reason"]
    assert "stale artifact_sha256" in merge(mcp={**call, "commit_message": "closes #26"}, head=head)["reason"]


def test_missing_ledger_of_a_closed_issue_denies(merge: Merge) -> None:
    decision = merge("Closes #98")
    assert decision["decision"] == "deny"
    assert "Missing or unreadable issue audit ledger" in decision["reason"]
    assert "issue_98_audit.json" in decision["reason"]
    assert "issue_26_audit.json" not in decision["reason"]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (_ledger("SEEDED_OPEN"), "SEEDED_OPEN"),
        (_ledger(subagent_conversation_id="me"), "Invalid subagent_conversation_id"),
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
    head = _commit_ledger(repo, 26, text)
    decision = merge("Refs #26", head=head)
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


@pytest.mark.parametrize("failure", ["unavailable", "nonzero"])
def test_indeterminate_pr_ledger_diff_denies(
    merge: Merge, repo: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    head = _commit_ledger(repo, 98, _valid_ledger(repo))
    run_git = git.run_git

    def fail_diff(repo_dir: str | Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str] | None:
        if args and args[0] == "diff":
            if failure == "unavailable":
                return None
            return subprocess.CompletedProcess(["git", "diff"], 128, "", "cannot resolve head")
        return run_git(repo_dir, *args, **kwargs)

    monkeypatch.setattr(git, "run_git", fail_diff)
    decision = merge("Closes #98", head=head)
    assert decision["decision"] == "deny"
    assert "could not determine which issue audit ledgers the PR changed" in decision["reason"]


def test_unresolvable_pr_head_does_not_fall_back_to_local_ledger(merge: Merge, repo: Path) -> None:
    _write(repo, 98, _valid_ledger(repo))
    decision = merge("Closes #98", head=UNKNOWN_SHA)
    assert decision["decision"] == "deny"
    assert "not available as a commit" in decision["reason"]


def test_non_commit_pr_head_denies(merge: Merge, repo: Path) -> None:
    tree_sha = _git(repo, "rev-parse", "HEAD^{tree}")
    decision = merge(head=tree_sha)
    assert decision["decision"] == "deny"
    assert "not available as a commit" in decision["reason"]


def test_missing_pr_head_denies(merge: Merge) -> None:
    decision = merge(head=None)
    assert decision["decision"] == "deny"
    assert "Could not resolve the head commit" in decision["reason"]


def test_pr_head_without_parent_transcript_denies(merge: Merge, repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    head = _commit_ledger(repo, 98, _valid_ledger(repo))
    _git(repo, "checkout", "-q", "main")

    decision = merge("Closes #98", head=head, transcript_path=None)
    assert decision["decision"] == "deny"
    assert "without a parent transcript" in decision["reason"]


def test_pr_head_artifact_hash_is_checked_against_pr_head(merge: Merge, repo: Path) -> None:
    _commit_ledger(repo, 98, _valid_ledger(repo))
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    (repo / "README.md").write_text("# PR revision\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "docs: change PR artifact")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")

    decision = merge("Closes #98", head=head)
    assert decision["decision"] == "deny"
    assert "stale artifact_sha256" in decision["reason"]


def test_unchanged_local_ledger_uses_pr_head_artifact(merge: Merge, repo: Path) -> None:
    main_head = _commit_ledger(repo, 98, _valid_ledger(repo))
    _git(repo, "checkout", "-q", "-b", "feat/pr-99", main_head)
    (repo / "README.md").write_text("# PR revision\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "docs: change PR artifact")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")

    decision = merge("Closes #98", head=head)
    assert decision["decision"] == "deny"
    assert "stale artifact_sha256" in decision["reason"]


def test_pr_head_rejects_symlink_artifact(merge: Merge, repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    (repo / "artifact.md").symlink_to("README.md")
    _git(repo, "add", "artifact.md")
    _git(repo, "commit", "-m", "docs: add artifact symlink")
    criteria = [
        {
            "id": "AC-1",
            "status": "IMPLEMENTED",
            "artifact": "artifact.md",
            "artifact_sha256": hashlib.sha256(b"README.md").hexdigest(),
        }
    ]
    head = _commit_ledger(repo, 98, _valid_ledger(repo, acceptance_criteria=criteria))
    _git(repo, "checkout", "-q", "main")

    decision = merge("Closes #98", head=head)
    assert decision["decision"] == "deny"
    assert "missing or unreadable artifact at pinned PR head" in decision["reason"]


@pytest.mark.parametrize(
    ("criteria", "findings", "error"),
    [
        (
            [{"id": "AC-1", "status": "IMPLEMENTED", "artifact": "README.md", "symbols": ["missing_symbol"]}],
            [],
            "missing AST symbol",
        ),
        (
            None,
            [
                {
                    "id": "F-1",
                    "adjudication": "VERIFIED",
                    "status": "REMEDIATED",
                    "evidence": "verified",
                    "pre_fix_sha256": "a",
                    "post_fix_sha256": "b",
                    "regression_test": "test_not_in_pr_head",
                }
            ],
            "regression test not found in AST",
        ),
    ],
)
def test_pr_head_file_evidence_is_checked(
    merge: Merge,
    repo: Path,
    criteria: list[dict[str, Any]] | None,
    findings: list[dict[str, Any]],
    error: str,
) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/pr-99")
    head = _commit_ledger(repo, 98, _valid_ledger(repo, acceptance_criteria=criteria, findings=findings))
    _git(repo, "checkout", "-q", "main")

    decision = merge("Closes #98", head=head)
    assert decision["decision"] == "deny"
    assert error in decision["reason"]


@pytest.mark.parametrize("cmd", ["gh pr merge 99 -R other/r", "git merge feat/worktree-test"])
def test_merge_that_is_not_a_pr_of_this_checkout_keeps_the_full_scan(merge: Merge, cmd: str) -> None:
    assert "stale artifact_sha256" in merge(cmd=cmd)["reason"]


def test_checkout_without_ledgers_does_not_read_the_pr(merge: Merge, repo: Path) -> None:
    (repo / LEDGER_DIR / "issue_26_audit.json").unlink()
    with patch("antigravity_guard.hooks.get_pr_closing_text") as read:
        assert merge("Closes #98") == {"decision": "allow"}
    read.assert_not_called()
