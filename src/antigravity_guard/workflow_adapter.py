"""Host-adapter seam over the shared workflow engine (ADR-0012).

Both Harness adapters (Antigravity `run_workflow` scripts and Claude Code native commands)
drive the same `start -> request -> submit` loop here. Policy (phase order, capability
gates, result validation, provenance corroboration, side-effect safety) lives in this
module and `workflow_engine`; adapters only execute agent work natively and report results.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from antigravity_guard.issue_audit import _validate_review_evidence, _verify_subagent_transcript
from antigravity_guard.workflow_engine import (
    ISSUE_IMPLEMENT_WORKFLOW_ID,
    ISSUE_READINESS_WORKFLOW_ID,
    PR_TRIAGE_WORKFLOW_ID,
    PRE_COMMIT_REVIEW_WORKFLOW_ID,
    WORKFLOW_SPECS,
    WorkflowEngine,
    WorkflowProtocolError,
    WorkflowRunStore,
    WorkflowState,
    WorkRequest,
    WorkResult,
    build_workflow_state,
    check_adapter_capabilities,
    get_workflow_spec,
    resolve_required_capabilities,
    validate_issue_implement_result,
    validate_issue_readiness_result,
    validate_pr_triage_result,
    validate_pre_commit_review_result,
)

_ALL_CAPABILITIES = ("agent.research", "agent.review", "agent.edit", "host.git_mutation")
# Capabilities a caller may attest at runtime (e.g. a Claude noninteractive run whose
# permission allowlist already covers git commit/push and PR creation).
GRANTABLE_CAPABILITIES = frozenset({"host.git_mutation"})

# (harness, mode) -> capabilities the adapter provides natively. Unknown pairs fail closed.
ADAPTER_CAPABILITIES: dict[tuple[str, str], frozenset[str]] = {
    ("antigravity", "run_workflow"): frozenset(_ALL_CAPABILITIES),
    ("claude", "terminal"): frozenset(_ALL_CAPABILITIES),
    ("claude", "ide"): frozenset(_ALL_CAPABILITIES),
    # Headless runs cannot prompt, so git mutation needs an explicit permission attestation.
    ("claude", "noninteractive"): frozenset(_ALL_CAPABILITIES) - {"host.git_mutation"},
}

# Phases that perform externally visible mutations; recovery must verify before repeating.
MUTATION_PHASES: dict[str, frozenset[str]] = {
    ISSUE_IMPLEMENT_WORKFLOW_ID: frozenset({"commit", "push", "pr"}),
}
_MUTATION_OUTCOMES = frozenset({"completed", "already_completed"})
_CLAUDE_MODES = ("terminal", "ide", "noninteractive")

# Phases whose agent results are schema-validated (others are deterministic or mutation-only).
_PayloadValidator = Callable[[dict[str, Any], WorkRequest], dict[str, Any]]


def _validate_pr_triage(payload: dict[str, Any], request: WorkRequest) -> dict[str, Any]:
    return validate_pr_triage_result(
        payload, expected_repo=str(request.payload.get("repo")), expected_number=int(request.payload.get("number") or 0)
    )


_PHASE_VALIDATORS: dict[tuple[str, str], _PayloadValidator] = {
    (PR_TRIAGE_WORKFLOW_ID, "triage"): _validate_pr_triage,
    (ISSUE_READINESS_WORKFLOW_ID, "audit"): lambda p, _r: validate_issue_readiness_result(p),
    (PRE_COMMIT_REVIEW_WORKFLOW_ID, "review"): lambda p, _r: validate_pre_commit_review_result(p),
    (PRE_COMMIT_REVIEW_WORKFLOW_ID, "reverify"): lambda p, _r: validate_pre_commit_review_result(p),
    (ISSUE_IMPLEMENT_WORKFLOW_ID, "implement"): lambda p, _r: validate_issue_implement_result(p),
}


def adapter_capabilities(harness: str, mode: str, granted: tuple[str, ...] | list[str] = ()) -> frozenset[str]:
    base = ADAPTER_CAPABILITIES.get((harness, mode))
    if base is None:
        raise WorkflowProtocolError(f"unsupported harness mode: {harness}/{mode}")
    extra = set(granted)
    if not extra <= GRANTABLE_CAPABILITIES:
        raise WorkflowProtocolError(f"capabilities cannot be granted: {sorted(extra - GRANTABLE_CAPABILITIES)}")
    return base | extra


def support_matrix() -> dict[str, dict[str, Any]]:
    """Workflow x host-mode support derived from declared targets and adapter capabilities."""
    matrix: dict[str, dict[str, Any]] = {}
    for workflow_id, spec in WORKFLOW_SPECS.items():
        required = set(resolve_required_capabilities(workflow_id))
        modes: dict[str, str] = {}
        for (harness, mode), caps in sorted(ADAPTER_CAPABILITIES.items()):
            if harness not in spec.harness_targets:
                modes[f"{harness}/{mode}"] = "unsupported (host-scoped)"
            elif required <= caps:
                modes[f"{harness}/{mode}"] = "supported"
            else:
                missing = ", ".join(sorted(required - caps))
                modes[f"{harness}/{mode}"] = f"requires grant: {missing}"
        matrix[workflow_id] = {"required_capabilities": sorted(required), "modes": modes}
    return matrix


def _mutation_phase(state: WorkflowState) -> bool:
    return state.current_phase in MUTATION_PHASES.get(state.workflow_id, frozenset())


def _corroborate(
    result: WorkResult,
    *,
    declared_harness: str,
    verify_transcripts: bool,
    parent_transcript: Path | None,
) -> None:
    if result.harness != declared_harness:
        raise WorkflowProtocolError(
            f"result harness {result.harness!r} does not match the run's declared harness {declared_harness!r}"
        )
    evidence = result.evidence
    if evidence.get("harness") != result.harness:
        raise WorkflowProtocolError("result evidence must carry an explicit harness tag matching the result harness")
    if evidence.get("agent_id") != result.agent_id:
        raise WorkflowProtocolError("result evidence agent_id does not match the result agent_id")
    if result.harness == "antigravity":
        if verify_transcripts:
            errors = _verify_subagent_transcript(result.agent_id, parent_transcript)
        else:
            errors = (
                [] if re.fullmatch(r"[0-9a-fA-F-]{36}", result.agent_id) else ["agent_id must be an Antigravity UUID"]
            )
    else:
        errors = _validate_review_evidence(dict(evidence), verify_transcripts, parent_transcript)
    if errors:
        raise WorkflowProtocolError("child agent evidence rejected: " + "; ".join(errors))


class WorkflowSession:
    """One adapter-facing handle on a persisted run (start, resume, request, submit)."""

    def __init__(self, repo_root: str | Path, *, harness: str, mode: str, granted: tuple[str, ...] = ()) -> None:
        self.store = WorkflowRunStore(repo_root)
        self.harness = harness
        self.mode = mode
        self.capabilities = adapter_capabilities(harness, mode, granted)

    def start(self, workflow_id: str, arguments: Any) -> WorkflowState:
        spec = get_workflow_spec(workflow_id)
        if self.harness not in spec.harness_targets:
            raise WorkflowProtocolError(
                f"workflow '{workflow_id}' is not targeted at harness '{self.harness}'"
                + (f": {spec.host_scoped_reason}" if spec.host_scoped_reason else "")
            )
        check_adapter_capabilities(
            resolve_required_capabilities(workflow_id, arguments),
            self.capabilities,
            harness=self.harness,
            workflow_id=workflow_id,
        )
        return self.store.create(build_workflow_state(self.store.repository_id, workflow_id, arguments))

    def load(self, run_id: str) -> WorkflowState:
        state = self.store.load(run_id)
        check_adapter_capabilities(
            resolve_required_capabilities(state.workflow_id, state.arguments),
            self.capabilities,
            harness=self.harness,
            workflow_id=state.workflow_id,
        )
        return state

    def next_action(self, run_id: str) -> dict[str, Any]:
        """Describe what the host must do next (pending request, or completion)."""
        state = self.load(run_id)
        done = {r.request_id for r in state.results}
        pending = [r for r in state.requests if r.request_id not in done]
        return {
            "run_id": state.run_id,
            "status": state.status,
            "phase": state.current_phase,
            "pending": [
                {
                    "request": r.to_dict(),
                    # Never repeat a completed external effect: check its outcome first.
                    "verify_prior_outcome": r.phase_id in MUTATION_PHASES.get(state.workflow_id, frozenset()),
                }
                for r in pending
            ],
        }

    def issue_request(
        self, run_id: str, payload: Mapping[str, Any], *, required_capabilities: tuple[str, ...] | None = None
    ) -> WorkRequest:
        state = self.load(run_id)
        done = {r.request_id for r in state.results}
        for existing in state.requests:
            if existing.phase_id == state.current_phase and existing.request_id not in done:
                # Resume path: hand back the outstanding request instead of duplicating it.
                return existing
        if _mutation_phase(state) and any(r.phase_id == state.current_phase for r in state.requests):
            raise WorkflowProtocolError("mutation phase already has a completed request; advance the run")
        spec = get_workflow_spec(state.workflow_id)
        caps = required_capabilities if required_capabilities is not None else spec.required_capabilities
        check_adapter_capabilities(caps, self.capabilities, harness=self.harness, workflow_id=state.workflow_id)
        updated, request = WorkflowEngine.issue_request(state, dict(payload), required_capabilities=tuple(caps))
        self.store.save(updated)
        return request

    def submit(
        self,
        run_id: str,
        result_value: Any,
        *,
        verify_transcripts: bool = False,
        parent_transcript: Path | None = None,
    ) -> dict[str, Any]:
        state = self.load(run_id)
        result = WorkResult.from_dict(result_value)
        if any(r.request_id == result.request_id for r in state.results):
            raise WorkflowProtocolError("duplicate result for an already completed request")
        _corroborate(
            result,
            declared_harness=self.harness,
            verify_transcripts=verify_transcripts,
            parent_transcript=parent_transcript,
        )
        request = next((r for r in state.requests if r.request_id == result.request_id), None)
        if request is None:
            raise WorkflowProtocolError("result has no matching request")
        payload = dict(result.payload)
        if request.phase_id in MUTATION_PHASES.get(state.workflow_id, frozenset()) and (
            payload.get("outcome") not in _MUTATION_OUTCOMES or payload.get("verified") is not True
        ):
            raise WorkflowProtocolError(
                "mutation result needs outcome 'completed'|'already_completed' with verified=true"
            )
        validator = _PHASE_VALIDATORS.get((state.workflow_id, request.phase_id))
        if validator is not None:
            try:
                payload = validator(payload, request)
            except WorkflowProtocolError as exc:
                raise WorkflowProtocolError(f"result payload failed validation: {exc}") from exc
        updated = WorkflowEngine.accept_result(state, replace(result, payload=payload))
        saved = self.store.save(updated)
        return {"run_id": saved.run_id, "accepted": result.request_id, "phase": saved.current_phase}

    def advance(self, run_id: str) -> dict[str, Any]:
        state = self.load(run_id)
        saved = self.store.save(WorkflowEngine.advance_phase(state))
        return {"run_id": saved.run_id, "status": saved.status, "phase": saved.current_phase}


def json_dumps(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True)
