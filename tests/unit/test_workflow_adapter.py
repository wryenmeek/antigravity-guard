from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import pytest

from antigravity_guard._git import clean_env
from antigravity_guard.cli import build_parser, run_workflow_command
from antigravity_guard.workflow_adapter import WorkflowSession, adapter_capabilities, support_matrix
from antigravity_guard.workflow_engine import WORKFLOW_SPECS, WorkflowProtocolError

CLAUDE_ID = "a" * 17
PR = {"repo": "org/repo", "number": 7, "title": "T", "ci_status": "pass", "review_status": "APPROVED"}
TRIAGE = {**PR, "priority": "low", "recommended_action": "needs-review", "blockers": []}


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, env=clean_env(), capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "--allow-empty", "-qm", "init")
    return path


def _result(request, harness="claude", agent_id=None, payload=None, evidence=None):
    agent_id = agent_id or (CLAUDE_ID if harness == "claude" else str(uuid.uuid4()))
    return {
        "protocol_version": 1,
        "request_id": request.request_id,
        "run_id": request.run_id,
        "workflow_id": request.workflow_id,
        "workflow_version": request.workflow_version,
        "phase_id": request.phase_id,
        "sequence": request.sequence,
        "harness": harness,
        "agent_id": agent_id,
        "capabilities": list(request.required_capabilities),
        "evidence": evidence if evidence is not None else {"harness": harness, "agent_id": agent_id},
        "payload": TRIAGE if payload is None else payload,
    }


def _run_pr_triage(repo: Path, harness: str, mode: str):
    session = WorkflowSession(repo, harness=harness, mode=mode)
    state = session.start("pr-triage", {"repos": ["org/repo"]})
    phases = []
    # discover (deterministic: no agent work), triage (agent), render (deterministic)
    assert session.advance(state.run_id)["phase"] == "triage"
    request = session.issue_request(state.run_id, PR)
    session.submit(state.run_id, _result(request, harness))
    phases.append(session.advance(state.run_id)["phase"])
    done = session.advance(state.run_id)
    return phases, done["status"]


def test_equivalent_runs_across_harnesses_reach_same_outcome(repo):
    claude = _run_pr_triage(repo, "claude", "noninteractive")
    antigravity = _run_pr_triage(repo, "antigravity", "run_workflow")
    assert claude == antigravity == (["render"], "completed")


def test_all_workflows_target_both_harnesses_and_matrix_reports_support():
    matrix = support_matrix()
    assert (
        set(matrix)
        == set(WORKFLOW_SPECS)
        == {
            "pr-triage",
            "issue-readiness-audit",
            "pre-commit-review",
            "issue-implement",
        }
    )
    for spec in WORKFLOW_SPECS.values():
        assert set(spec.harness_targets) == {"antigravity", "claude"}
    assert matrix["pr-triage"]["modes"]["claude/noninteractive"] == "supported"
    assert matrix["issue-implement"]["modes"]["claude/noninteractive"].startswith("requires grant")


def test_missing_capability_fails_closed_and_grant_is_limited(repo):
    session = WorkflowSession(repo, harness="claude", mode="noninteractive")
    with pytest.raises(WorkflowProtocolError, match="host.git_mutation"):
        session.start("issue-implement", {})
    granted = WorkflowSession(repo, harness="claude", mode="noninteractive", granted=("host.git_mutation",))
    assert granted.start("issue-implement", {}).workflow_id == "issue-implement"
    with pytest.raises(WorkflowProtocolError, match="cannot be granted"):
        adapter_capabilities("claude", "terminal", ("agent.edit",))
    with pytest.raises(WorkflowProtocolError, match="unsupported harness mode"):
        adapter_capabilities("claude", "desktop")


def test_malformed_stale_duplicate_and_mismatched_results_cannot_advance(repo):
    session = WorkflowSession(repo, harness="claude", mode="terminal")
    state = session.start("pr-triage", {"repos": ["org/repo"]})
    session.advance(state.run_id)
    request = session.issue_request(state.run_id, PR)
    with pytest.raises(WorkflowProtocolError, match="payload failed validation"):
        session.submit(state.run_id, _result(request, payload={"repo": "org/repo"}))
    with pytest.raises(WorkflowProtocolError, match="different pull request"):
        session.submit(state.run_id, _result(request, payload={**TRIAGE, "number": 8}))
    with pytest.raises(WorkflowProtocolError):
        session.submit(state.run_id, {**_result(request), "request_id": "nope"})
    with pytest.raises(WorkflowProtocolError, match="cannot advance while requests are pending"):
        session.advance(state.run_id)
    session.submit(state.run_id, _result(request))
    with pytest.raises(WorkflowProtocolError, match="already accepted"):
        session.submit(state.run_id, _result(request))


def test_provenance_requires_matching_harness_tagged_evidence(repo):
    session = WorkflowSession(repo, harness="claude", mode="terminal")
    state = session.start("pr-triage", {"repos": ["org/repo"]})
    session.advance(state.run_id)
    request = session.issue_request(state.run_id, PR)
    with pytest.raises(WorkflowProtocolError, match="declared harness"):
        session.submit(state.run_id, _result(request, harness="antigravity"))
    with pytest.raises(WorkflowProtocolError, match="harness tag"):
        session.submit(state.run_id, _result(request, evidence={"agent_id": CLAUDE_ID}))
    with pytest.raises(WorkflowProtocolError, match="agent_id does not match"):
        session.submit(state.run_id, _result(request, evidence={"harness": "claude", "agent_id": "b" * 17}))
    with pytest.raises(WorkflowProtocolError, match="evidence rejected"):
        session.submit(
            state.run_id,
            _result(request, agent_id="agent-xyz", evidence={"harness": "claude", "agent_id": "agent-xyz"}),
            verify_transcripts=True,
        )
    # Missing transcript fails closed when corroboration is requested.
    with pytest.raises(WorkflowProtocolError, match="evidence rejected"):
        session.submit(state.run_id, _result(request), verify_transcripts=True, parent_transcript=None)
    # Antigravity UUIDs are never accepted from Claude-shaped IDs.
    ag = WorkflowSession(repo, harness="antigravity", mode="run_workflow")
    with pytest.raises(WorkflowProtocolError, match="Antigravity UUID"):
        ag.submit(state.run_id, _result(request, harness="antigravity", agent_id=CLAUDE_ID))


def test_resume_from_linked_worktree_without_tracked_files(repo, tmp_path):
    session = WorkflowSession(repo, harness="claude", mode="terminal")
    state = session.start("pr-triage", {"repos": ["org/repo"]})
    session.advance(state.run_id)
    request = session.issue_request(state.run_id, PR)
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", str(linked), "-b", "side")
    other = WorkflowSession(linked, harness="antigravity", mode="run_workflow")
    action = other.next_action(state.run_id)
    assert action["pending"][0]["request"]["request_id"] == request.request_id
    # Re-issuing returns the outstanding request instead of duplicating it.
    assert other.issue_request(state.run_id, PR).request_id == request.request_id
    other.submit(state.run_id, _result(request, "antigravity"))
    assert not subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, env=clean_env()
    ).stdout


def test_mutation_phases_require_verified_outcome_and_are_never_reissued(repo):
    session = WorkflowSession(repo, harness="claude", mode="terminal")
    state = session.start("issue-implement", {})
    run = state.run_id
    for expected in ("implement", "review", "audit", "commit"):
        assert session.advance(run)["phase"] == expected
    request = session.issue_request(run, {"step": "commit"})
    assert session.next_action(run)["pending"][0]["verify_prior_outcome"] is True
    with pytest.raises(WorkflowProtocolError, match="verified=true"):
        session.submit(run, _result(request, payload={"outcome": "completed"}))
    session.submit(run, _result(request, payload={"outcome": "already_completed", "verified": True}))
    with pytest.raises(WorkflowProtocolError, match="completed request"):
        session.issue_request(run, {"step": "commit"})


def test_record_work_is_one_state_change_and_a_rejected_result_changes_nothing(repo):
    session = WorkflowSession(repo, harness="antigravity", mode="run_workflow")
    run = session.start("pr-triage", {"repos": ["org/repo"]}).run_id
    session.advance(run)
    before = session.load(run)
    with pytest.raises(WorkflowProtocolError, match="different pull request"):
        session.record_work(run, PR, {**TRIAGE, "number": 8}, agent_id=str(uuid.uuid4()))
    with pytest.raises(WorkflowProtocolError, match="Antigravity UUID"):
        session.record_work(run, PR, TRIAGE, agent_id="agent-1")
    assert session.record_work(run, PR, TRIAGE, agent_id="") is False
    assert session.load(run) == before

    agent_id = str(uuid.uuid4())
    assert session.record_work(run, PR, TRIAGE, agent_id=agent_id) is True
    result = session.load(run).results[0]
    assert (result.protocol_version, result.sequence, result.agent_id) == (1, 0, agent_id)
    assert result.capabilities == ("agent.research",)
    session.issue_request(run, PR)
    with pytest.raises(WorkflowProtocolError, match="open request"):
        session.record_work(run, PR, TRIAGE, agent_id=agent_id)


def test_run_mutation_runs_each_step_once_and_in_order(repo):
    session = WorkflowSession(repo, harness="antigravity", mode="run_workflow")
    run = session.start("issue-implement", {}).run_id
    agent_id = str(uuid.uuid4())
    done: list[str] = []
    with pytest.raises(WorkflowProtocolError, match="not in mutation phase 'commit'"):
        session.run_mutation(run, "commit", lambda: done.append("early"), agent_id=agent_id)
    for _ in ("implement", "review", "audit", "commit"):
        session.advance(run)
    with pytest.raises(WorkflowProtocolError, match="use run_mutation"):
        session.record_work(run, {}, {}, agent_id=agent_id)
    assert session.run_mutation(run, "commit", lambda: "sha", agent_id=agent_id) == "sha"

    def failing_push():
        done.append("push")
        raise RuntimeError("network lost")

    with pytest.raises(RuntimeError, match="network lost"):
        session.run_mutation(run, "push", failing_push, agent_id=agent_id)
    assert session.next_action(run)["pending"][0]["verify_prior_outcome"] is True
    with pytest.raises(WorkflowProtocolError, match="verify its outcome"):
        session.run_mutation(run, "push", failing_push, agent_id=agent_id)
    assert done == ["push"]


def test_record_reviews_never_turns_a_rejected_review_into_a_pass(repo):
    session = WorkflowSession(repo, harness="antigravity", mode="run_workflow")
    run = session.start("pre-commit-review", {}).run_id
    session.advance(run)
    finding = {"severity": "high", "file": "a.py", "issue": "bug", "suggested_fix": ""}
    review = {"skill": "tdd", "enforcement": "gate", "conversation_id": str(uuid.uuid4())}
    blocking, unknown, numeric_findings, passed = session.record_reviews(
        run,
        [
            {**review, "verdict": "changes_requested", "findings": [finding]},
            {**review, "verdict": "pass", "findings": "none"},
            {**review, "verdict": "pass", "findings": 123},
            {**review, "verdict": "pass", "findings": []},
        ],
    )
    assert blocking["verdict"] == "changes_requested" and blocking["findings"][0] == finding
    assert "suggested_fix" in blocking["findings"][1]["issue"]
    assert unknown["verdict"] == "error" and "findings must be an array" in unknown["findings"][-1]["issue"]
    assert (
        numeric_findings["verdict"] == "error"
        and "findings must be an array" in numeric_findings["findings"][-1]["issue"]
    )
    assert passed["verdict"] == "pass"
    assert [r.payload["verdict"] for r in session.load(run).results] == ["pass"]


def test_cli_matrix_start_and_error_exit(repo, capsys):
    args = build_parser().parse_args(["workflow", "matrix"])
    assert run_workflow_command(args) == 0
    assert "pr-triage" in json.loads(capsys.readouterr().out)
    args = build_parser().parse_args(
        ["workflow", "start", "issue-implement", "--repo-root", str(repo), "--mode", "noninteractive"]
    )
    assert run_workflow_command(args) == 1
    assert "host.git_mutation" in capsys.readouterr().err
    args = build_parser().parse_args(
        ["workflow", "start", "pr-triage", "--repo-root", str(repo), "--args", '{"repos":["o/r"]}']
    )
    assert run_workflow_command(args) == 0
    assert json.loads(capsys.readouterr().out)["phase"] == "discover"


def test_antigravity_manifests_remain_compatible_with_canonical_arguments():
    root = Path(__file__).parents[2] / "plugin/workflows"
    for workflow_id, spec in WORKFLOW_SPECS.items():
        manifest = json.loads((root / workflow_id / "workflow.json").read_text(encoding="utf-8"))
        assert manifest["name"] == workflow_id
        assert manifest["entry"] == "workflow.py"
        canonical = spec.normalize_arguments({})
        assert set(canonical) <= set(manifest["args"]["properties"])
