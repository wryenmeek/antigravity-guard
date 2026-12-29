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
from typing import Any, TypeVar

from antigravity_guard.issue_audit import _validate_review_evidence, _verify_subagent_transcript
from antigravity_guard.workflow_engine import (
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
    pending_request_for_result,
    resolve_required_capabilities,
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

_T = TypeVar("_T")
_MUTATION_OUTCOMES = frozenset({"completed", "already_completed"})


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


def _mutation_phase(workflow_id: str, phase_id: str) -> bool:
    return get_workflow_spec(workflow_id).phase(phase_id).mutates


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


def work_result(request: WorkRequest, payload: Mapping[str, Any], *, harness: str, agent_id: str) -> dict[str, Any]:
    """Build the `WorkResult` object that answers `request`, with every correlation field copied from it."""
    return {
        "protocol_version": request.protocol_version,
        "request_id": request.request_id,
        "run_id": request.run_id,
        "workflow_id": request.workflow_id,
        "workflow_version": request.workflow_version,
        "phase_id": request.phase_id,
        "sequence": request.sequence,
        "capabilities": list(request.required_capabilities),
        "harness": harness,
        "agent_id": agent_id,
        "evidence": {"harness": harness, "agent_id": agent_id},
        "payload": dict(payload),
    }


def agent_identity(handle: Any, result: Mapping[str, Any]) -> str:
    """The conversation id that the host gives for a finished agent, or "" when it gives none."""
    return str(getattr(handle, "conversation_id", None) or result.get("agent_id") or "")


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
                    "verify_prior_outcome": _mutation_phase(state.workflow_id, r.phase_id),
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
        if _mutation_phase(state.workflow_id, state.current_phase) and any(
            r.phase_id == state.current_phase for r in state.requests
        ):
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
        updated = self._accept(
            self.load(run_id),
            result_value,
            verify_transcripts=verify_transcripts,
            parent_transcript=parent_transcript,
        )
        saved = self.store.save(updated)
        return {"run_id": saved.run_id, "accepted": updated.results[-1].request_id, "phase": saved.current_phase}

    def _accept(
        self,
        state: WorkflowState,
        result_value: Any,
        *,
        verify_transcripts: bool = False,
        parent_transcript: Path | None = None,
    ) -> WorkflowState:
        """Check a result against its request, evidence and phase rules, and add it to `state` without saving."""
        result = WorkResult.from_dict(result_value)
        request = pending_request_for_result(state, result)
        _corroborate(
            result,
            declared_harness=self.harness,
            verify_transcripts=verify_transcripts,
            parent_transcript=parent_transcript,
        )
        phase_spec = get_workflow_spec(state.workflow_id).phase(request.phase_id)
        payload = dict(result.payload)
        if phase_spec.mutates and (
            payload.get("outcome") not in _MUTATION_OUTCOMES or payload.get("verified") is not True
        ):
            raise WorkflowProtocolError(
                "mutation result needs outcome 'completed'|'already_completed' with verified=true"
            )
        if phase_spec.validate is not None:
            try:
                payload = phase_spec.validate(payload, request)
            except WorkflowProtocolError as exc:
                raise WorkflowProtocolError(f"result payload failed validation: {exc}") from exc
        return WorkflowEngine.accept_result(state, replace(result, payload=payload))

    def record_work(
        self, run_id: str, request_payload: Mapping[str, Any], result_payload: Mapping[str, Any], *, agent_id: str
    ) -> bool:
        """Issue a request for finished agent work and submit its result, as one state change.

        A run has one open request at a time, so a script that runs agents in parallel records their results one by
        one afterwards. A rejected result raises and leaves the run unchanged, so the next result can still be
        recorded. Returns False when the host gave no agent id, because then there is no evidence to record.
        """
        if not agent_id:
            return False
        state = self.load(run_id)
        if len(state.results) != len(state.requests):
            raise WorkflowProtocolError("run has an open request; submit its result before recording other work")
        if _mutation_phase(state.workflow_id, state.current_phase):
            raise WorkflowProtocolError(f"phase '{state.current_phase}' changes external state; use run_mutation")
        caps = get_workflow_spec(state.workflow_id).required_capabilities
        requested, request = WorkflowEngine.issue_request(state, dict(request_payload), required_capabilities=caps)
        result = work_result(request, result_payload, harness=self.harness, agent_id=agent_id)
        self.store.save(self._accept(requested, result))
        return True

    def record_fan_out(self, run_id: str, items: list[dict[str, Any]], keys: tuple[str, ...]) -> list[dict[str, Any]]:
        """Record every `ok` item of a finished fan-out; `keys` name the item in its request.

        An item that the engine rejects comes back as `{"ok": False, "error": ...}`, so it cannot pass as a result.
        """
        checked: list[dict[str, Any]] = []
        for item in items:
            named = {key: item.get(key) for key in keys}
            try:
                if item.get("ok"):
                    self.record_work(run_id, named, item, agent_id=str(item.get("agent_id") or ""))
                checked.append(item)
            except WorkflowProtocolError as exc:
                checked.append({"ok": False, **named, "error": str(exc)[:200]})
        return checked

    def record_reviews(self, run_id: str, reviews: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Record every skill review; one that the engine rejects cannot pass and gets a finding that says why.

        A rejected review keeps the verdict `changes_requested`, because that verdict blocks; any other becomes `error`.
        """
        checked: list[dict[str, Any]] = []
        for review in reviews:
            named = {key: review.get(key) for key in ("skill", "enforcement")}
            try:
                validate_pre_commit_review_result(review)
                self.record_work(run_id, named, review, agent_id=str(review.get("conversation_id") or ""))
                checked.append(review)
            except WorkflowProtocolError as exc:
                finding = {
                    "severity": "high",
                    "file": ".",
                    "line": None,
                    "issue": f"Review result rejected: {str(exc)[:200]}",
                    "suggested_fix": "Re-run this skill review.",
                }
                verdict = "changes_requested" if review.get("verdict") == "changes_requested" else "error"
                raw_findings = review.get("findings")
                findings = [f for f in raw_findings if isinstance(f, dict)] if isinstance(raw_findings, list) else []
                checked.append({**review, "verdict": verdict, "findings": [*findings, finding]})
        return checked

    def run_mutation(self, run_id: str, phase_id: str, action: Callable[[], _T], *, agent_id: str) -> _T:
        """Run `action` as the single step of a mutation phase, then advance the run.

        The request is saved before `action` runs. If `action` raises or the process stops, the request stays open and
        `next_action` tells the host to verify the prior outcome before it repeats the step.
        """
        state = self.load(run_id)
        if state.current_phase != phase_id or not _mutation_phase(state.workflow_id, phase_id):
            raise WorkflowProtocolError(f"run is in phase '{state.current_phase}', not in mutation phase '{phase_id}'")
        if len(state.results) != len(state.requests):
            raise WorkflowProtocolError(f"'{phase_id}' was started before; verify its outcome instead of repeating it")
        request = self.issue_request(run_id, {"step": phase_id})
        value = action()
        outcome = {"outcome": "completed", "verified": True}
        self.submit(run_id, work_result(request, outcome, harness=self.harness, agent_id=agent_id))
        self.advance(run_id)
        return value

    def advance(self, run_id: str) -> dict[str, Any]:
        state = self.load(run_id)
        saved = self.store.save(WorkflowEngine.advance_phase(state))
        return {"run_id": saved.run_id, "status": saved.status, "phase": saved.current_phase}


def json_dumps(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True)
