from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from antigravity_guard._git import clean_env
from antigravity_guard.workflow_engine import (
    PR_TRIAGE_PHASES,
    PR_TRIAGE_SCHEMA,
    PR_TRIAGE_WORKFLOW_ID,
    PR_TRIAGE_WORKFLOW_VERSION,
    PROTOCOL_VERSION,
    WorkflowEngine,
    WorkflowProtocolError,
    WorkflowRunStore,
    WorkResult,
    accept_pr_triage_result,
    build_pr_triage_prompt,
    issue_pr_triage_request,
    new_pr_triage_state,
    normalize_pr_triage_arguments,
    validate_pr_triage_result,
)


def _state(repository_id: str = "repo-id"):
    return WorkflowEngine.create_state(
        repository_id=repository_id,
        workflow_id="pr-triage",
        workflow_version="1",
        arguments={"repos": ["org/repo"]},
        phases=("discover", "triage", "render"),
    )


def _result(request, **overrides):
    values = {
        "protocol_version": PROTOCOL_VERSION,
        "request_id": request.request_id,
        "run_id": request.run_id,
        "workflow_id": request.workflow_id,
        "workflow_version": request.workflow_version,
        "phase_id": request.phase_id,
        "sequence": request.sequence,
        "harness": "claude",
        "agent_id": "agent-abc123",
        "capabilities": list(request.required_capabilities),
        "evidence": {"source": "native-agent"},
        "payload": {"priority": "high"},
    }
    values.update(overrides)
    return WorkResult.from_dict(values)


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, env=clean_env())


def _repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-q")
    return path


def test_pr_triage_contract_normalizes_defaults_and_validates_bounds():
    arguments = normalize_pr_triage_arguments({"repos": ["org/repo"]})

    assert arguments == {
        "repos": ["org/repo"],
        "catalog_path": None,
        "project_ids": [],
        "area": None,
        "limit_per_repo": 15,
        "max_prs": 25,
        "include_drafts": False,
        "model": "flash",
        "dry_run": False,
    }
    with pytest.raises(WorkflowProtocolError, match="limit_per_repo"):
        normalize_pr_triage_arguments({"limit_per_repo": 0})
    with pytest.raises(WorkflowProtocolError, match="boolean"):
        normalize_pr_triage_arguments({"dry_run": 1})
    with pytest.raises(WorkflowProtocolError, match="unsupported PR triage arguments"):
        normalize_pr_triage_arguments({"extra": True})


def test_pr_triage_contract_matches_workflow_manifest():
    manifest_path = Path(__file__).parents[2] / "plugin/workflows/pr-triage/workflow.json"
    properties = json.loads(manifest_path.read_text(encoding="utf-8"))["args"]["properties"]
    defaults = normalize_pr_triage_arguments({})

    assert set(properties) == set(defaults)
    assert properties["model"]["enum"] == ["flash_lite", "flash", "inherit", "pro"]
    assert properties["limit_per_repo"]["minimum"] == 1
    assert properties["limit_per_repo"]["maximum"] == 50
    assert properties["max_prs"]["minimum"] == 1
    assert properties["max_prs"]["maximum"] == 100
    for name, property_schema in properties.items():
        if "default" in property_schema:
            assert defaults[name] == property_schema["default"]


def test_pr_triage_contract_builds_stable_prompt_and_validates_results():
    pr = {"repo": "org/repo", "number": 42, "title": "Fix it", "ci_status": "pass"}
    prompt = build_pr_triage_prompt(pr)
    assert "Do NOT call any tools" in prompt
    assert "finish" not in prompt
    assert prompt.index('"ci_status": "pass"') < prompt.index('"number": 42')

    result = {
        "repo": "org/repo",
        "number": 42,
        "title": "Fix it",
        "ci_status": "pass",
        "review_status": "approved",
        "priority": "high",
        "recommended_action": "ready-to-merge",
        "blockers": [],
    }
    state = new_pr_triage_state("repo-id", {"repos": ["org/repo"]})
    state = WorkflowEngine.advance_phase(state)
    state, request = issue_pr_triage_request(state, {"repo": "org/repo", "number": 42, "title": "Fix it"})
    assert request.required_capabilities == ("agent.research",)
    assert request.payload["number"] == 42
    ant_result = _result(
        request,
        harness="antigravity",
        agent_id="a3d30b89-8e0d-4eeb-9e4f-ec0f3d764a73",
        payload=result,
    )
    claude_result = WorkResult.from_dict({**ant_result.to_dict(), "harness": "claude", "agent_id": "claude-task-9"})
    ant_state = accept_pr_triage_result(state, ant_result)
    claude_state = accept_pr_triage_result(state, claude_result)
    assert ant_state.results[0].payload == claude_state.results[0].payload == result
    assert ant_state.results[0].harness != claude_state.results[0].harness

    with pytest.raises(WorkflowProtocolError, match="different pull request"):
        validate_pr_triage_result(result, expected_repo="org/other", expected_number=42)
    with pytest.raises(WorkflowProtocolError, match="invalid priority"):
        validate_pr_triage_result({**result, "priority": "urgent"}, expected_repo="org/repo", expected_number=42)

    assert PR_TRIAGE_WORKFLOW_ID == "pr-triage"
    assert PR_TRIAGE_WORKFLOW_VERSION == "1"
    assert PR_TRIAGE_PHASES == ("discover", "triage", "render")
    assert PR_TRIAGE_SCHEMA["type"] == "object"


def test_engine_correlates_results_and_advances_phases_in_order():
    state = WorkflowEngine.advance_phase(_state())
    state, first = WorkflowEngine.issue_request(state, {"pr": 1}, required_capabilities=("agent.review",))
    state, second = WorkflowEngine.issue_request(state, {"pr": 2}, required_capabilities=("agent.review",))

    with pytest.raises(WorkflowProtocolError, match="out of order"):
        WorkflowEngine.accept_result(state, _result(second))

    state = WorkflowEngine.accept_result(state, _result(first))
    state = WorkflowEngine.accept_result(state, _result(second))
    state = WorkflowEngine.advance_phase(state)
    assert state.current_phase == "render"
    assert state.status == "active"
    assert len(state.results) == 2

    state = WorkflowEngine.advance_phase(state)
    assert state.status == "completed"


def test_engine_rejects_mismatched_result_and_missing_capabilities():
    state = WorkflowEngine.advance_phase(_state())
    state, request = WorkflowEngine.issue_request(state, {"pr": 1}, required_capabilities=("agent.review",))

    with pytest.raises(WorkflowProtocolError, match="correlation"):
        WorkflowEngine.accept_result(state, _result(request, request_id="wrong-request"))
    with pytest.raises(WorkflowProtocolError, match="capability"):
        WorkflowEngine.accept_result(state, _result(request, capabilities=[]))


def test_engine_rejects_duplicate_result_and_incomplete_phase_advance():
    state = WorkflowEngine.advance_phase(_state())
    state, request = WorkflowEngine.issue_request(state, {"pr": 1})

    with pytest.raises(WorkflowProtocolError, match="pending"):
        WorkflowEngine.advance_phase(state)

    result = _result(request)
    state = WorkflowEngine.accept_result(state, result)
    with pytest.raises(WorkflowProtocolError, match="already accepted"):
        WorkflowEngine.accept_result(state, result)


def test_request_and_state_round_trip_are_versioned_and_strict():
    state = WorkflowEngine.advance_phase(_state())
    state, request = WorkflowEngine.issue_request(state, {"pr": 1})

    assert type(state).from_dict(state.to_dict()) == state
    assert type(request).from_dict(request.to_dict()) == request

    broken = state.to_dict()
    broken["schema_version"] = 999
    with pytest.raises(WorkflowProtocolError, match="schema version"):
        type(state).from_dict(broken)


@pytest.mark.parametrize("field", ["requests", "results"])
@pytest.mark.parametrize("invalid_value", [None, 7])
def test_persisted_state_rejects_non_array_requests_and_results(field, invalid_value):
    state = _state().to_dict()
    state[field] = invalid_value

    with pytest.raises(WorkflowProtocolError, match=field):
        type(_state()).from_dict(state)


def test_persisted_state_rejects_inconsistent_request_and_result_invariants():
    state, request = WorkflowEngine.issue_request(_state(), {"pr": 1})

    broken_request = state.to_dict()
    broken_request["requests"][0]["sequence"] = 2
    with pytest.raises(WorkflowProtocolError, match="inconsistent request"):
        type(state).from_dict(broken_request)

    broken_request = state.to_dict()
    broken_request["requests"][0]["workflow_version"] = "other"
    with pytest.raises(WorkflowProtocolError, match="inconsistent request"):
        type(state).from_dict(broken_request)

    broken_result = state.to_dict()
    result = _result(request).to_dict()
    result["workflow_id"] = "other-workflow"
    broken_result["results"] = [result]
    with pytest.raises(WorkflowProtocolError, match="does not match its request"):
        type(state).from_dict(broken_result)


def test_persisted_state_rejects_completed_run_with_unfinished_work():
    state = _state().to_dict()
    state["status"] = "completed"

    with pytest.raises(WorkflowProtocolError, match="unfinished work"):
        type(_state()).from_dict(state)


def test_run_store_persists_state_across_linked_worktrees(tmp_path):

    main = _repo(tmp_path / "main")
    _git(main, "config", "user.email", "test@example.com")
    _git(main, "config", "user.name", "Test")
    (main / "README.md").write_text("seed\n", encoding="utf-8")
    _git(main, "add", "README.md")
    _git(main, "commit", "-m", "seed")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "--detach", "-q", str(linked))

    main_store = WorkflowRunStore(main)
    linked_store = WorkflowRunStore(linked)
    state = _state(main_store.repository_id)
    created = main_store.create(state)

    assert linked_store.load(state.run_id) == created
    updated = main_store.save(WorkflowEngine.advance_phase(created))
    assert linked_store.load(state.run_id) == updated


def test_run_store_prunes_completed_state(tmp_path):
    repo = _repo(tmp_path / "repo")
    store = WorkflowRunStore(repo)
    state = store.create(_state(store.repository_id))

    for _ in range(3):
        state = WorkflowEngine.advance_phase(state)
    completed = store.save(state)

    assert completed.status == "completed"
    assert not store.path_for(state.run_id).exists()
    assert list(store.directory.glob("*.lock")) == [store.directory / ".state.lock"]
    with pytest.raises(WorkflowProtocolError, match="not found"):
        store.load(state.run_id)


def test_run_store_rejects_stale_writes_and_corrupt_state(tmp_path):
    repo = _repo(tmp_path / "repo")
    store = WorkflowRunStore(repo)
    state = store.create(_state(store.repository_id))
    store.save(WorkflowEngine.advance_phase(state))

    with pytest.raises(WorkflowProtocolError, match="stale"):
        store.save(state)

    store.path_for(state.run_id).write_text("{broken", encoding="utf-8")
    with pytest.raises(WorkflowProtocolError, match="invalid JSON"):
        store.load(state.run_id)

    store.path_for(state.run_id).write_bytes(b"\xff")
    with pytest.raises(WorkflowProtocolError, match="invalid JSON"):
        store.load(state.run_id)
