"""Runs the bundled `issue-implement` script end to end with fake agents and a real git repository."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import issue_audit
from tests.unit.workflow_harness import WorkflowRun, git, make_repo

ISSUE_BODY = """## Acceptance criteria

- [ ] run() returns 2
- [ ] README describes run()

### Skill Review Criteria
- [ ] Run `tdd` review
"""


def _criterion(num: int, **overrides: Any) -> dict[str, Any]:
    base = {
        "id": f"AC-{num}",
        "description": f"criterion {num}",
        "status": "IMPLEMENTED",
        "artifact": "app.py",
        "symbols": ["run"],
    }
    return base | overrides


def _audit(**overrides: Any) -> dict[str, Any]:
    base = {
        "verdict": "pass",
        "issue_complete": True,
        "remaining_work": [],
        "acceptance_criteria": [_criterion(1), _criterion(2)],
        "findings": [],
    }
    return base | overrides


class ImplementRun(WorkflowRun):
    """`issue-implement` for issue #42, with an implementer that edits `app.py` and a configurable audit."""

    def __init__(self, repo: Path, audits: list[dict[str, Any]] | None = None) -> None:
        super().__init__("issue-implement", repo, self._reply)
        self.audits = audits or [_audit()]
        self.worktree = repo / ".worktrees" / "issue-42"
        self.issue = {"number": 42, "title": "Fixes #9: return 2", "body": ISSUE_BODY, "labels": [], "comments": []}

    def implement(self) -> None:
        (self.worktree / "app.py").write_text("def run() -> int:\n    return 2\n", encoding="utf-8")
        git(self.worktree, "add", "app.py")

    def _reply(self, role: str, prompt: str) -> dict[str, Any]:
        if role.startswith("Implement"):
            self.implement()
            return {"summary_bullets": ["Closes #42 by returning 2"], "files_changed": ["app.py"], "tests_run": []}
        if role.startswith("Audit"):
            return dict(self.audits.pop(0) if len(self.audits) > 1 else self.audits[0])
        skill = re.sub(r"^Review \((.*)\)$", r"\1", role)
        return {"skill": skill, "enforcement": "advisory", "verdict": "pass", "findings": []}

    def execute(self, args: dict[str, Any] | None = None) -> None:
        selection = {"issue": self.issue, "open_blockers": [], "skipped_blocked": []}
        with (
            patch("antigravity_guard.workflows.select_ready_issue", return_value=selection),
            patch("antigravity_guard.workflows.lint_issue_batch_inproc", return_value={}),
        ):
            super().execute({"repo_slug": "o/r", "issue": 42, "post_telemetry": False, **(args or {})})

    @property
    def commit_message(self) -> str:
        branch = git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/feat").strip()
        return git(self.repo, "log", "-1", "--format=%B", branch)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path)


def test_complete_audit_closes_the_issue_and_writes_the_ledger(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = ImplementRun(repo)
    run.execute()

    assert "Closes #42" in run.pr_body and "Part of #42" not in run.pr_body
    assert "Remaining work" not in run.pr_body
    assert "\nCloses #42\n" in run.commit_message
    assert "issue_42_audit.json" in run.pr_body
    assert "issue_42_audit.json" in git(repo, "show", "--stat", "--format=", "feat/issue-42-fixes-9-return-2")
    assert "Issue left open" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("audit", "note"),
    [
        (_audit(issue_complete=False, remaining_work=["Wire the CLI"]), "Wire the CLI"),
        (_audit(remaining_work=["Closes #42 later"]), "Closes issue #42 later"),
        (_audit(acceptance_criteria=[_criterion(1)]), "covers 1 of the 2 acceptance criteria"),
        (_audit(issue_complete=False), "did not state whether the issue is complete"),
        ({k: v for k, v in _audit().items() if k != "issue_complete"}, "did not state whether"),
        ({k: v for k, v in _audit().items() if k != "remaining_work"}, "did not state whether"),
        (_audit(remaining_work="none"), "did not state whether"),
    ],
)
def test_partial_or_ambiguous_audit_keeps_the_issue_open(
    repo: Path, capsys: pytest.CaptureFixture[str], audit: dict[str, Any], note: str
) -> None:
    run = ImplementRun(repo, [audit])
    run.execute()

    assert "\nPart of #42\n" in run.pr_body
    assert note in run.pr_body
    assert "\nPart of #42\n" in run.commit_message
    # Neither the issue title nor an agent bullet can close an issue by accident.
    title = next(c for c in run.gh_calls if c[1:3] == ["pr", "create"])
    for text in (run.pr_body, run.commit_message, title[title.index("--title") + 1]):
        assert issue_audit.extract_closed_issue_numbers(text) == []
    # A Verified Complete ledger for an open issue would be false evidence.
    assert "issue_42_audit.json" not in git(repo, "show", "--stat", "--format=", "feat/issue-42-fixes-9-return-2")
    assert "Issue left open" in capsys.readouterr().out


def test_unimplemented_criterion_still_blocks_the_pr(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = ImplementRun(repo, [_audit(acceptance_criteria=[_criterion(1), _criterion(2, status="PARTIAL")])])
    run.execute({"max_fix_rounds": 0})
    assert not any(call[1:3] == ["pr", "create"] for call in run.gh_calls)
    assert "needs_attention" in capsys.readouterr().out


def test_ledger_repair_that_reveals_open_work_drops_the_ledger(repo: Path) -> None:
    broken = _audit(acceptance_criteria=[_criterion(1, symbols=["missing"]), _criterion(2)])
    run = ImplementRun(repo, [broken, _audit(remaining_work=["Second slice"])])
    run.execute()
    assert "Part of #42" in run.pr_body and "Second slice" in run.pr_body
    assert "issue_42_audit.json" not in run.pr_body
    assert not run.worktree.exists()


def test_ledger_repair_of_a_complete_audit_still_closes(repo: Path) -> None:
    broken = _audit(acceptance_criteria=[_criterion(1, symbols=["missing"]), _criterion(2)])
    run = ImplementRun(repo, [broken, _audit()])
    run.execute()
    assert "Closes #42" in run.pr_body
    ledger = git(repo, "show", "feat/issue-42-fixes-9-return-2:.infigraph/reviews/issue_42_audit.json")
    assert json.loads(ledger)["audit_phase"] == "VERIFIED_COMPLETE"


def test_unformatted_python_goes_back_to_the_implementer_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)
    repo = make_repo(tmp_path)
    (repo / "pyproject.toml").write_text("[tool.ruff]\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "configure ruff")
    git(repo, "push", "-q", "origin", "main")

    prompts: list[str] = []

    class Unformatted(ImplementRun):
        def _reply(self, role: str, prompt: str) -> dict[str, Any]:
            if role.startswith("Implement"):
                prompts.append(prompt)
            return super()._reply(role, prompt)

        def implement(self) -> None:
            super().implement()
            if len(prompts) == 1:
                (self.worktree / "app.py").write_text("def run( ): return 2\n", encoding="utf-8")
                git(self.worktree, "add", "app.py")

    run = Unformatted(repo)
    run.execute()
    assert len(prompts) == 2
    assert "- `ruff format --check .`" in prompts[0]
    assert "`ruff format --check .` failed" in prompts[1]
    assert "Closes #42" in run.pr_body


def _commit_environment(repo: Path, content: str) -> None:
    (repo / ".agents").mkdir()
    (repo / ".agents" / "environment.json").write_text(content, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "add environment")
    git(repo, "push", "-q", "origin", "main")


INSTALL_VENV = "mkdir -p .venv/bin && printf '#!/bin/sh\\ntest -d .venv' > .venv/bin/worktree-check && chmod +x .venv/bin/worktree-check && printf '*' > .venv/.gitignore"


def test_install_command_prepares_the_worktree_before_the_implementer(repo: Path) -> None:
    _commit_environment(repo, json.dumps({"install": INSTALL_VENV}))

    class Bootstrapped(ImplementRun):
        def implement(self) -> None:
            assert (self.worktree / ".venv" / "bin" / "worktree-check").is_file()
            super().implement()

    run = Bootstrapped(repo)
    run.execute({"pre_checks": ["worktree-check"]})  # found only through the worktree's `.venv/bin`
    assert "Closes #42" in run.pr_body
    assert not (repo / ".venv").exists()


def test_failed_install_command_stops_before_any_agent(repo: Path) -> None:
    _commit_environment(repo, json.dumps({"install": "echo resolving; echo no such package >&2; exit 3"}))
    run = ImplementRun(repo)
    with pytest.raises(RuntimeError, match=r"environment\.json failed in .*issue-42 \(exit 3\):\nresolving\n+no such"):
        run.execute()
    assert run.agents == [] and not any(call[1:3] == ["pr", "create"] for call in run.gh_calls)
    assert run.worktree.is_dir()


def test_bootstrap_env_false_skips_the_install_command(repo: Path) -> None:
    _commit_environment(repo, json.dumps({"install": "exit 3"}))
    run = ImplementRun(repo)
    run.execute({"bootstrap_env": False})
    assert "Closes #42" in run.pr_body


def _land_on_main(repo: Path, message: str) -> None:
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    git(repo, "push", "-q", "origin", "main")


class LandedRun(ImplementRun):
    """`ImplementRun` with a GitHub `state_reason` for the issue."""

    def __init__(self, repo: Path, audits: list[dict[str, Any]] | None = None) -> None:
        super().__init__(repo, audits)
        self.state_reason: str | None = None
        self.closing_prs: list[dict[str, Any]] = []
        self.graphql_error: str | None = None

    def gh(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["api", "graphql"]:
            if self.graphql_error:
                return subprocess.CompletedProcess(cmd, 1, "", self.graphql_error)
            payload = {
                "data": {
                    "repository": {
                        "issue": {
                            "closedByPullRequestsReferences": {"nodes": self.closing_prs},
                        }
                    }
                }
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
        if cmd[1:3] == ["api", "repos/o/r/issues/42"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"state_reason": self.state_reason}), "")
        return super().gh(cmd)


def test_landed_issue_stops_before_worktree_and_agents(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _land_on_main(repo, "feat: return 2 (#50)\n\nCloses #42")
    run = LandedRun(repo)
    run.execute()
    out = capsys.readouterr().out
    assert "already_landed" in out and "feat: return 2 (#50)" in out
    assert run.agents == [] and not run.worktree.exists()


def test_merged_pr_closing_the_issue_stops_before_worktree_and_agents(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = LandedRun(repo)
    run.closing_prs = [
        {
            "number": 51,
            "title": "feat: return 2",
            "baseRefName": "main",
            "mergedAt": "2026-12-28T01:22:28Z",
            "repository": {"nameWithOwner": "o/r"},
        }
    ]

    run.execute()

    out = capsys.readouterr().out
    assert "already_landed" in out and "merged PR #51" in out
    assert run.agents == [] and not run.worktree.exists()


@pytest.mark.parametrize(
    "closing_pr",
    [
        {
            "number": 51,
            "title": "References #42",
            "baseRefName": "main",
            "mergedAt": None,
            "repository": {"nameWithOwner": "o/r"},
        },
        {
            "number": 51,
            "title": "Closes #42",
            "baseRefName": "release",
            "mergedAt": "2026-12-28T01:22:28Z",
            "repository": {"nameWithOwner": "o/r"},
        },
    ],
)
def test_unmerged_or_unmatched_pr_does_not_stop_issue_implementation(repo: Path, closing_pr: dict[str, Any]) -> None:
    run = LandedRun(repo)
    run.closing_prs = [closing_pr]

    run.execute()

    assert run.agents
    assert "Closes #42" in run.pr_body


def test_cross_repository_pr_does_not_stop_issue_implementation(repo: Path) -> None:
    run = LandedRun(repo)
    run.closing_prs = [
        {
            "number": 51,
            "title": "Closes #42",
            "baseRefName": "main",
            "mergedAt": "2026-12-28T01:22:28Z",
            "repository": {"nameWithOwner": "other/repo"},
        }
    ]

    run.execute()

    assert run.agents
    assert "Closes #42" in run.pr_body


def test_merged_pr_lookup_failure_is_logged_and_local_check_continues(repo: Path) -> None:
    _land_on_main(repo, "feat: first slice (#50)\n\nPart of #42")
    run = LandedRun(repo)
    run.graphql_error = "GitHub API rate limit exceeded"

    run.execute()

    assert run.agents
    assert any("Could not verify merged PR closure" in msg for msg in run.logs)
    assert any("rate limit exceeded" in msg for msg in run.logs)
    assert any("Possible prior work" in msg for msg in run.logs)


def test_reopened_issue_is_implemented_again(repo: Path) -> None:
    _land_on_main(repo, "feat: return 2 (#50)\n\nCloses #42")
    run = LandedRun(repo)
    run.state_reason = "reopened"
    run.execute()
    assert "Closes #42" in run.pr_body


def test_reopened_issue_after_merged_pr_closure_is_implemented_again(repo: Path) -> None:
    run = LandedRun(repo)
    run.state_reason = "reopened"
    run.closing_prs = [
        {
            "number": 51,
            "title": "feat: return 2",
            "baseRefName": "main",
            "mergedAt": "2026-12-28T01:22:28Z",
            "repository": {"nameWithOwner": "o/r"},
        }
    ]

    run.execute()

    assert run.agents
    assert "Closes #42" in run.pr_body


def test_commit_that_only_mentions_the_issue_is_shown_to_the_implementer(repo: Path) -> None:
    _land_on_main(repo, "feat: first slice (#50)\n\nPart of #42")
    _land_on_main(repo, "feat: other work\n\nCloses #421")
    prompts: list[str] = []

    class Recorded(LandedRun):
        def _reply(self, role: str, prompt: str) -> dict[str, Any]:
            prompts.append(prompt)
            return super()._reply(role, prompt)

    run = Recorded(repo)
    run.execute()
    assert "Closes #42" in run.pr_body
    assert "feat: first slice (#50)" in prompts[0] and "feat: other work" not in prompts[0]
    warning = next((msg for msg in run.logs if "Possible prior work" in msg), "")
    assert "not proof of completion" in warning
    assert run.logs.index(warning) < next(i for i, msg in enumerate(run.logs) if "Worktree ready" in msg)
