"""Each bundled script drives `WorkflowSession`: phases, correlated results, and the state it leaves behind."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard.workflow_adapter import WorkflowSession
from antigravity_guard.workflow_engine import WorkflowState
from tests.unit.test_issue_implement_workflow import ImplementRun
from tests.unit.workflow_harness import PARENT_SESSION, WorkflowRun, git, make_repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path)


def _assert_completed(run: WorkflowRun) -> WorkflowState:
    """The run completed, removed its state file, and every result has the protocol fields of its request."""
    final = run.states[-1]
    assert final.status == "completed" and run.run_files == []
    assert [r.sequence for r in final.results] == list(range(len(final.results)))
    for request, result in zip(final.requests, final.results, strict=True):
        assert result.protocol_version == 1 and result.harness == "antigravity"
        assert result.capabilities == request.required_capabilities != ()
        assert result.evidence == {"harness": "antigravity", "agent_id": result.agent_id}
    return final


def _phases(state: WorkflowState) -> list[str]:
    return [result.phase_id for result in state.results]


# --- pr-triage -----------------------------------------------------------------------------------------------------


def test_pr_triage_records_every_pr_of_a_parallel_fan_out(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    prs = [
        {"number": n, "title": f"PR {n}", "headRefName": "x", "baseRefName": "main", "isDraft": False}
        for n in (1, 2, 3)
    ]

    def reply(role: str, _prompt: str) -> dict[str, Any]:
        number = int(role.rsplit("#", 1)[1])
        return {
            "repo": "o/r",
            "number": number,
            "title": f"PR {number}",
            "ci_status": "passing",
            "review_status": "NONE",
            "priority": "low",
            "recommended_action": "needs-review",
            "blockers": [],
        }

    class Triage(WorkflowRun):
        def gh(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(prs) if cmd[1:3] == ["pr", "list"] else "", "")

    run = Triage("pr-triage", repo, reply)
    run.execute({"repos": ["o/r"]})
    final = _assert_completed(run)
    assert [r.payload["number"] for r in final.results] == [1, 2, 3]
    assert [r.agent_id for r in final.results] == [a.conversation_id for a in run.agents]
    assert "error" not in capsys.readouterr().out


# --- issue-readiness-audit -----------------------------------------------------------------------------------------


class ReadinessRun(WorkflowRun):
    def __init__(self, repo: Path, overrides: dict[int, dict[str, Any]] | None = None) -> None:
        super().__init__("issue-readiness-audit", repo, self._reply)
        self.overrides = overrides or {}

    def _reply(self, role: str, _prompt: str) -> dict[str, Any]:
        number = int(role.removeprefix("Audit #"))
        base = {
            "number": number,
            "title": f"Issue {number}",
            "readiness": "ready-for-agent",
            "lint_passed": True,
            "already_landed": False,
            "gaps": [],
            "recommended_labels": [],
        }
        return base | self.overrides.get(number, {})

    def execute(self, args: dict[str, Any]) -> None:
        issues = [{"number": n, "title": f"Issue {n}", "body": "b", "labels": [], "comments": []} for n in (4, 5)]
        with (
            patch("antigravity_guard.workflows.fetch_candidate_issues", return_value=issues),
            patch("antigravity_guard.workflows.lint_issue_batch_inproc", return_value={}),
        ):
            super().execute({"repo_slug": "o/r", **args})


def test_issue_readiness_audit_records_each_issue(repo: Path) -> None:
    run = ReadinessRun(repo)
    run.execute({"issues": [4, 5]})
    final = _assert_completed(run)
    assert _phases(final) == ["audit", "audit"]
    assert [r.payload["number"] for r in final.results] == [4, 5]
    assert final.arguments["issues"] == [4, 5]


def test_issue_readiness_audit_rejects_a_malformed_result(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = ReadinessRun(repo, {4: {"readiness": "maybe"}})
    run.execute({})
    assert [r.payload["number"] for r in _assert_completed(run).results] == [5]
    out = capsys.readouterr().out
    assert "| #4 | error |" in out and "maybe" in out
    assert "| #5 | ready-for-agent |" in out


def test_issue_readiness_audit_works_when_the_host_gives_no_agent_id(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = ReadinessRun(repo)
    with patch("tests.unit.workflow_harness.CONVERSATION_ID_FORMAT", ""):
        run.execute({})
    assert _assert_completed(run).results == ()
    assert "| #4 | ready-for-agent |" in capsys.readouterr().out


def test_dry_run_starts_no_session(repo: Path) -> None:
    run = ReadinessRun(repo)
    run.execute({"dry_run": True})
    assert run.states == [] and run.agents == []


# --- pre-commit-review ---------------------------------------------------------------------------------------------


class ReviewRun(WorkflowRun):
    """`pre-commit-review` of a staged change; `verdicts` gives the replies of each skill, turn by turn."""

    def __init__(self, repo: Path, verdicts: dict[str, list[str]]) -> None:
        super().__init__("pre-commit-review", repo, self._reply)
        self.verdicts = verdicts
        (repo / "app.py").write_text("def run() -> int:\n    return 3\n", encoding="utf-8")
        git(repo, "add", "app.py")

    def _reply(self, role: str, _prompt: str) -> Any:
        if role == "Remediate review findings":
            return "fixed"
        skill = re.sub(r"^Review \((.*)\)$", r"\1", role)
        verdict = self.verdicts[skill].pop(0)
        finding = {"severity": "high", "file": "app.py", "line": 2, "issue": "bug", "suggested_fix": "fix it"}
        findings = [finding] if verdict == "changes_requested" else []
        return {"skill": skill, "enforcement": "advisory", "verdict": verdict, "findings": findings}


def test_pre_commit_review_records_each_review(repo: Path) -> None:
    run = ReviewRun(repo, {"tdd": ["pass"], "ce-code-review": ["pass"]})
    run.execute({"extra_skills": ["tdd", "ce-code-review"]})
    final = _assert_completed(run)
    assert _phases(final) == ["review", "review"]
    assert {r.payload["skill"] for r in final.results} == {"tdd", "ce-code-review"}


def test_pre_commit_review_records_the_second_review_in_reverify(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = ReviewRun(repo, {"tdd": ["changes_requested", "pass"], "ce-code-review": ["pass"]})
    run.execute({"extra_skills": ["tdd", "ce-code-review"], "fix_and_reverify": True})
    final = _assert_completed(run)
    assert [(r.phase_id, r.payload["verdict"]) for r in final.results if r.payload["skill"] == "tdd"] == [
        ("review", "changes_requested"),
        ("reverify", "pass"),
    ]
    first, second = (r.agent_id for r in final.results if r.payload["skill"] == "tdd")
    assert first == second  # the same warm reviewer
    assert "changes_requested" not in capsys.readouterr().out


# --- issue-implement -----------------------------------------------------------------------------------------------


def test_issue_implement_records_every_phase(repo: Path) -> None:
    run = ImplementRun(repo)
    run.execute()
    final = _assert_completed(run)
    assert _phases(final) == ["implement", "review", "audit", "commit", "push", "pr"]
    assert [r.payload for r in final.results[-3:]] == [{"outcome": "completed", "verified": True}] * 3
    assert {r.agent_id for r in final.results[-3:]} == {PARENT_SESSION}
    assert final.arguments["issue"] == 42


def test_issue_implement_records_remediation_and_reverification_before_the_audit(repo: Path) -> None:
    class OneFinding(ImplementRun):
        turns = 0

        def _reply(self, role: str, prompt: str) -> dict[str, Any]:
            reply = super()._reply(role, prompt)
            if role == "Review (tdd)":
                self.turns += 1
                if self.turns == 1:
                    finding = {"severity": "high", "file": "app.py", "issue": "bug", "suggested_fix": "fix"}
                    return reply | {"verdict": "changes_requested", "findings": [finding]}
            return reply

    run = OneFinding(repo)
    run.execute()
    final = _assert_completed(run)
    assert _phases(final) == ["implement", "review", "review", "review", "audit", "commit", "push", "pr"]
    assert [r.payload.get("step") for r in final.requests[1:4]] == [None, "remediation 1", None]


def test_issue_implement_keeps_the_run_when_the_pr_step_fails(repo: Path) -> None:
    class PrFails(ImplementRun):
        def gh(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")

    run = PrFails(repo)
    with pytest.raises(RuntimeError, match="gh pr create failed: HTTP 502"):
        run.execute()
    action = WorkflowSession(repo, harness="claude", mode="terminal").next_action(run.run_files[0].stem)
    assert action["phase"] == "pr"
    assert [p["verify_prior_outcome"] for p in action["pending"]] == [True]


def test_issue_implement_blocks_when_a_skill_review_is_rejected(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    class RejectedReview(ImplementRun):
        def _reply(self, role: str, prompt: str) -> dict[str, Any]:
            reply = super()._reply(role, prompt)
            if role == "Review (tdd)":
                return {"verdict": "pass", "findings": 123}
            return reply

    run = RejectedReview(repo)
    run.execute()
    out = capsys.readouterr().out
    assert run.gh_calls == []
    assert "needs_attention" in out and "Errored skill reviews" in out
    assert len(run.run_files) == 1


@pytest.mark.parametrize("args", [{"unknown": 1}, {"max_fix_rounds": 9}, {"draft": "yes"}])
def test_issue_implement_rejects_invalid_arguments_before_any_work(repo: Path, args: dict[str, Any]) -> None:
    run = ImplementRun(repo)
    with pytest.raises(ValueError, match="unsupported|must be"):
        run.execute(args)
    assert run.agents == [] and run.states == []
