"""Runs the bundled `issue-implement` script end to end with fake agents and a real git repository."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import issue_audit
from tests.unit.workflow_harness import WorkflowRun, git, make_repo

ISSUE_BODY = """## Acceptance criteria

- [x] Existing smoke test
- [ ] run() returns 2
- [ ] README describes run()

### Skill Review Criteria
- [ ] Run `tdd` review
"""


def _criterion(num: int, **overrides: Any) -> dict[str, Any]:
    base = {
        "id": f"AC-{num}",
        "description": {1: "run() returns 2", 2: "README describes run()"}.get(num, f"criterion {num}"),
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

    def __init__(self, repo: Path, audits: list[dict[str, Any]] | None = None, issue_body: str = ISSUE_BODY) -> None:
        super().__init__("issue-implement", repo, self._reply)
        self.audits = audits or [_audit()]
        self.worktree = repo / ".worktrees" / "issue-42"
        self.issue = {"number": 42, "title": "Fixes #9: return 2", "body": issue_body, "labels": [], "comments": []}

    def implement(self) -> None:
        (self.worktree / "app.py").write_text("def run() -> int:\n    return 2\n", encoding="utf-8")
        git(self.worktree, "add", "app.py")

    def _reply(self, role: str, _prompt: str) -> dict[str, Any]:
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
        (_audit(remaining_work=["  "]), "did not state whether the issue is complete"),
        (_audit(remaining_work=["Closes #42 later"]), "Closes issue #42 later"),
        (_audit(acceptance_criteria=[_criterion(1)]), "covers 1 of the 2 open acceptance criteria"),
        (_audit(acceptance_criteria=[_criterion(1), _criterion(1)]), "does not uniquely match"),
        (_audit(acceptance_criteria=[_criterion(3), _criterion(4)]), "does not match an issue criterion"),
        (
            _audit(acceptance_criteria=[_criterion(1, description="RUN() RETURNS 2"), _criterion(2)]),
            "does not match an issue criterion",
        ),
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
    assert run.gh_calls == []
    assert "needs_attention" in capsys.readouterr().out


def test_multiline_issue_criterion_must_match_in_full(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = "## Acceptance criteria\n\n- [ ] Add endpoint\n\n  that rejects invalid tokens\n"
    audit = _audit(acceptance_criteria=[_criterion(1, description="Add endpoint")])
    run = ImplementRun(repo, [audit], issue_body=body)
    run.execute()

    assert "\nPart of #42\n" in run.pr_body
    assert "Add endpoint" in run.pr_body
    assert "Issue left open" in capsys.readouterr().out


def test_full_multiline_issue_criterion_can_close_the_issue(repo: Path) -> None:
    body = "## Acceptance criteria\n\n- [ ] Add endpoint\n\n  that rejects invalid tokens\n"
    audit = _audit(acceptance_criteria=[_criterion(1, description="Add endpoint that rejects invalid tokens")])
    run = ImplementRun(repo, [audit], issue_body=body)
    run.execute()

    assert "\nCloses #42\n" in run.pr_body
    assert "issue_42_audit.json" in run.pr_body


def test_nested_acceptance_sections_are_audited_except_skill_review_criteria(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """## Acceptance Criteria

- [ ] Add endpoint

### Security
- [ ] Reject invalid tokens

### Skill Review Criteria
- [ ] Run `tdd` review

### Validation
- [ ] Add regression tests
"""
    audit = _audit(acceptance_criteria=[_criterion(1, description="Add endpoint")])
    run = ImplementRun(repo, [audit], issue_body=body)
    run.execute()

    assert "\nPart of #42\n" in run.pr_body
    assert "covers 1 of the 3 open acceptance criteria" in run.pr_body
    assert "Run `tdd` review" not in run.pr_body
    assert "Issue left open" in capsys.readouterr().out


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
