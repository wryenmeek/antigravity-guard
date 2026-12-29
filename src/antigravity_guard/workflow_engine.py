"""Harness-neutral workflow protocol, state transitions, and run-state storage."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, cast

from antigravity_guard._git import run_git_stdout

PROTOCOL_VERSION = 1
STATE_SCHEMA_VERSION = 1
_ALLOWED_HARNESSES = frozenset({"antigravity", "claude"})
_STATE_FIELDS = frozenset(
    {
        "schema_version",
        "repository_id",
        "run_id",
        "workflow_id",
        "workflow_version",
        "arguments",
        "phases",
        "phase_index",
        "requests",
        "results",
        "status",
        "revision",
    }
)
PR_TRIAGE_WORKFLOW_ID = "pr-triage"
PR_TRIAGE_WORKFLOW_VERSION = "1"
PR_TRIAGE_PHASES = ("discover", "triage", "render")
_PR_TRIAGE_PRIORITIES = ("high", "medium", "low")
_PR_TRIAGE_ACTIONS = (
    "ready-to-merge",
    "fix-ci",
    "address-review-comments",
    "needs-review",
    "rebase-or-resolve-conflicts",
    "draft-skip",
    "close-stale",
)
PR_TRIAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "repo",
        "number",
        "title",
        "ci_status",
        "review_status",
        "priority",
        "recommended_action",
        "blockers",
    ],
    "properties": {
        "repo": {"type": "string"},
        "number": {"type": "integer"},
        "title": {"type": "string"},
        "ci_status": {"type": "string"},
        "review_status": {"type": "string"},
        "priority": {"type": "string", "enum": list(_PR_TRIAGE_PRIORITIES)},
        "recommended_action": {"type": "string", "enum": list(_PR_TRIAGE_ACTIONS)},
        "blockers": {"type": "array", "items": {"type": "string"}},
    },
}
_PR_TRIAGE_ARGUMENTS = frozenset(
    {
        "repos",
        "catalog_path",
        "project_ids",
        "area",
        "limit_per_repo",
        "max_prs",
        "include_drafts",
        "model",
        "dry_run",
    }
)


class WorkflowProtocolError(ValueError):
    """Raised when a workflow message or persisted state violates its contract."""


class WorkflowCapabilityError(WorkflowProtocolError):
    """Raised when a harness adapter lacks a capability required by a workflow."""


def check_adapter_capabilities(
    required_capabilities: tuple[str, ...] | list[str],
    available_capabilities: tuple[str, ...] | list[str] | set[str] | frozenset[str],
    *,
    harness: str | None = None,
    workflow_id: str | None = None,
) -> None:
    """Fail closed when an adapter is missing any required capability."""
    required = set(required_capabilities)
    available = set(available_capabilities)
    missing = sorted(required - available)
    if missing:
        target = f" for workflow '{workflow_id}'" if workflow_id else ""
        host = f" in harness '{harness}'" if harness else ""
        raise WorkflowCapabilityError(
            f"Missing required capabilities{target}{host}: {', '.join(missing)}. "
            "Execution stopped; do not fall back to a weaker check."
        )


def _strict_mapping(value: Any, fields: frozenset[str], name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise WorkflowProtocolError(f"{name} must be an object")
    missing = fields - value.keys()
    unexpected = value.keys() - fields
    if missing or unexpected:
        raise WorkflowProtocolError(
            f"{name} fields mismatch: missing={sorted(missing)}, unexpected={sorted(unexpected)}"
        )
    return value


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkflowProtocolError(f"{name} must be a non-empty string")
    return value


def _integer(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise WorkflowProtocolError(f"{name} must be a non-negative integer")
    return value


def _json_object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise WorkflowProtocolError(f"{name} must be an object")
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise WorkflowProtocolError(f"{name} must contain JSON-compatible values") from exc


def _string_tuple(value: Any, name: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise WorkflowProtocolError(f"{name} must be an array")
    return tuple(_string(item, name) for item in value)


def _array(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise WorkflowProtocolError(f"{name} must be an array")
    return value


def _bounded_integer(value: Any, name: str, maximum: int) -> int:
    parsed = _integer(value, name)
    if not 1 <= parsed <= maximum:
        raise WorkflowProtocolError(f"{name} must be between 1 and {maximum}")
    return parsed


def _boolean(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise WorkflowProtocolError(f"{name} must be a boolean")
    return value


def normalize_pr_triage_arguments(value: Any) -> dict[str, Any]:
    raw = _json_object(value, "PR triage arguments")
    unexpected = raw.keys() - _PR_TRIAGE_ARGUMENTS
    if unexpected:
        raise WorkflowProtocolError(f"unsupported PR triage arguments: {sorted(unexpected)}")
    repos = _string_tuple(raw.get("repos", []), "repos")
    project_ids = _string_tuple(raw.get("project_ids", []), "project_ids")
    catalog_path = raw.get("catalog_path")
    area = raw.get("area")
    if catalog_path is not None:
        catalog_path = _string(catalog_path, "catalog_path")
    if area is not None:
        area = _string(area, "area")
    model = _string(raw.get("model", "flash"), "model")
    if model not in {"flash_lite", "flash", "inherit", "pro"}:
        raise WorkflowProtocolError(f"unsupported PR triage model: {model}")
    return {
        "repos": list(repos),
        "catalog_path": catalog_path,
        "project_ids": list(project_ids),
        "area": area,
        "limit_per_repo": _bounded_integer(raw.get("limit_per_repo", 15), "limit_per_repo", 50),
        "max_prs": _bounded_integer(raw.get("max_prs", 25), "max_prs", 100),
        "include_drafts": _boolean(raw.get("include_drafts", False), "include_drafts"),
        "model": model,
        "dry_run": _boolean(raw.get("dry_run", False), "dry_run"),
    }


def _normalize_pr_snapshot(value: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = _json_object(dict(value), "PR snapshot")
    _string(snapshot.get("repo"), "PR snapshot repo")
    _bounded_integer(snapshot.get("number"), "PR snapshot number", 2**31 - 1)
    return snapshot


def build_pr_triage_prompt(pr: Mapping[str, Any]) -> str:
    snapshot = _normalize_pr_snapshot(pr)
    repo = snapshot["repo"]
    number = snapshot["number"]
    rendered = json.dumps(snapshot, indent=2, sort_keys=True)
    return (
        f"Triage {repo}#{number} from this pre-fetched PR snapshot.\n"
        "Do NOT call any tools—all required data is below. Immediately call `finish` with a structured result matching the schema.\n\n"
        f"```json\n{rendered}\n```"
    )


def validate_pr_triage_result(value: Any, *, expected_repo: str, expected_number: int) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise WorkflowProtocolError("PR triage result must be an object")
    required = PR_TRIAGE_SCHEMA["required"]
    missing = set(required) - value.keys()
    if missing:
        raise WorkflowProtocolError(f"PR triage result is missing fields: {sorted(missing)}")
    result = _json_object(value, "PR triage result")
    for field in ("repo", "title", "ci_status", "review_status"):
        _string(result[field], field)
    number = _bounded_integer(result["number"], "number", 2**31 - 1)
    if result["repo"] != expected_repo or number != expected_number:
        raise WorkflowProtocolError("PR triage result identifies a different pull request")
    priority = _string(result["priority"], "priority")
    if priority not in _PR_TRIAGE_PRIORITIES:
        raise WorkflowProtocolError("PR triage result has an invalid priority")
    action = _string(result["recommended_action"], "recommended_action")
    if action not in _PR_TRIAGE_ACTIONS:
        raise WorkflowProtocolError("PR triage result has an invalid recommended action")
    result["blockers"] = list(_string_tuple(result["blockers"], "blockers"))
    return result


@dataclass(frozen=True)
class WorkRequest:
    protocol_version: int
    request_id: str
    run_id: str
    workflow_id: str
    workflow_version: str
    phase_id: str
    sequence: int
    required_capabilities: tuple[str, ...]
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> WorkRequest:
        fields = frozenset(cls.__dataclass_fields__)
        raw = _strict_mapping(value, fields, "work request")
        if _integer(raw["protocol_version"], "protocol_version") != PROTOCOL_VERSION:
            raise WorkflowProtocolError("unsupported protocol version")
        return cls(
            protocol_version=PROTOCOL_VERSION,
            request_id=_string(raw["request_id"], "request_id"),
            run_id=_string(raw["run_id"], "run_id"),
            workflow_id=_string(raw["workflow_id"], "workflow_id"),
            workflow_version=_string(raw["workflow_version"], "workflow_version"),
            phase_id=_string(raw["phase_id"], "phase_id"),
            sequence=_integer(raw["sequence"], "sequence"),
            required_capabilities=_string_tuple(raw["required_capabilities"], "required_capabilities"),
            payload=_json_object(raw["payload"], "request payload"),
        )


@dataclass(frozen=True)
class WorkResult:
    protocol_version: int
    request_id: str
    run_id: str
    workflow_id: str
    workflow_version: str
    phase_id: str
    sequence: int
    harness: str
    agent_id: str
    capabilities: tuple[str, ...]
    evidence: dict[str, Any]
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> WorkResult:
        fields = frozenset(cls.__dataclass_fields__)
        raw = _strict_mapping(value, fields, "work result")
        if _integer(raw["protocol_version"], "protocol_version") != PROTOCOL_VERSION:
            raise WorkflowProtocolError("unsupported protocol version")
        harness = _string(raw["harness"], "harness")
        if harness not in _ALLOWED_HARNESSES:
            raise WorkflowProtocolError(f"unsupported harness: {harness}")
        return cls(
            protocol_version=PROTOCOL_VERSION,
            request_id=_string(raw["request_id"], "request_id"),
            run_id=_string(raw["run_id"], "run_id"),
            workflow_id=_string(raw["workflow_id"], "workflow_id"),
            workflow_version=_string(raw["workflow_version"], "workflow_version"),
            phase_id=_string(raw["phase_id"], "phase_id"),
            sequence=_integer(raw["sequence"], "sequence"),
            harness=harness,
            agent_id=_string(raw["agent_id"], "agent_id"),
            capabilities=_string_tuple(raw["capabilities"], "capabilities"),
            evidence=_json_object(raw["evidence"], "result evidence"),
            payload=_json_object(raw["payload"], "result payload"),
        )


@dataclass(frozen=True)
class WorkflowState:
    schema_version: int
    repository_id: str
    run_id: str
    workflow_id: str
    workflow_version: str
    arguments: dict[str, Any]
    phases: tuple[str, ...]
    phase_index: int
    requests: tuple[WorkRequest, ...]
    results: tuple[WorkResult, ...]
    status: str
    revision: int

    @property
    def current_phase(self) -> str:
        return self.phases[self.phase_index]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repository_id": self.repository_id,
            "run_id": self.run_id,
            "workflow_id": self.workflow_id,
            "workflow_version": self.workflow_version,
            "arguments": self.arguments,
            "phases": list(self.phases),
            "phase_index": self.phase_index,
            "requests": [request.to_dict() for request in self.requests],
            "results": [result.to_dict() for result in self.results],
            "status": self.status,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, value: Any) -> WorkflowState:
        raw = _strict_mapping(value, _STATE_FIELDS, "workflow state")
        if _integer(raw["schema_version"], "schema_version") != STATE_SCHEMA_VERSION:
            raise WorkflowProtocolError("unsupported state schema version")
        phases = _string_tuple(raw["phases"], "phases")
        phase_index = _integer(raw["phase_index"], "phase_index")
        if not phases or len(set(phases)) != len(phases) or phase_index >= len(phases):
            raise WorkflowProtocolError("workflow phases or phase index are invalid")
        status = _string(raw["status"], "status")
        if status not in {"active", "completed"}:
            raise WorkflowProtocolError("workflow state status is invalid")
        requests = tuple(WorkRequest.from_dict(item) for item in _array(raw["requests"], "requests"))
        results = tuple(WorkResult.from_dict(item) for item in _array(raw["results"], "results"))
        request_ids = [request.request_id for request in requests]
        result_ids = [result.request_id for result in results]
        if len(set(request_ids)) != len(request_ids) or len(set(result_ids)) != len(result_ids):
            raise WorkflowProtocolError("workflow state contains duplicate request or result IDs")
        if not set(result_ids).issubset(request_ids):
            raise WorkflowProtocolError("workflow state contains an uncorrelated result")
        state = cls(
            schema_version=STATE_SCHEMA_VERSION,
            repository_id=_string(raw["repository_id"], "repository_id"),
            run_id=_string(raw["run_id"], "run_id"),
            workflow_id=_string(raw["workflow_id"], "workflow_id"),
            workflow_version=_string(raw["workflow_version"], "workflow_version"),
            arguments=_json_object(raw["arguments"], "workflow arguments"),
            phases=phases,
            phase_index=phase_index,
            requests=requests,
            results=results,
            status=status,
            revision=_integer(raw["revision"], "revision"),
        )
        _validate_state_consistency(state)
        return state


def _validate_state_consistency(state: WorkflowState) -> None:
    for sequence, request in enumerate(state.requests):
        if (
            request.run_id != state.run_id
            or request.workflow_id != state.workflow_id
            or request.workflow_version != state.workflow_version
            or request.sequence != sequence
            or request.phase_id not in state.phases
            or state.phases.index(request.phase_id) > state.phase_index
        ):
            raise WorkflowProtocolError("workflow state contains an inconsistent request")

    request_ids = [request.request_id for request in state.requests]
    if [result.request_id for result in state.results] != request_ids[: len(state.results)]:
        raise WorkflowProtocolError("workflow state results are not a completed request prefix")
    for result, request in zip(state.results, state.requests, strict=False):
        if not _same_request(result, request):
            raise WorkflowProtocolError("workflow state result does not match its request")

    if state.status == "completed" and (
        state.phase_index != len(state.phases) - 1 or len(state.results) != len(state.requests)
    ):
        raise WorkflowProtocolError("completed workflow state has unfinished work")


def pending_request_for_result(state: WorkflowState, result: WorkResult) -> WorkRequest:
    request = next((item for item in state.requests if item.request_id == result.request_id), None)
    if request is None:
        raise WorkflowProtocolError("result has no matching request correlation")
    if any(item.request_id == result.request_id for item in state.results):
        raise WorkflowProtocolError("result was already accepted")
    completed_ids = {item.request_id for item in state.results}
    pending = [item for item in state.requests if item.request_id not in completed_ids]
    if not pending or pending[0].request_id != request.request_id:
        raise WorkflowProtocolError("result arrived out of order")
    return request


class WorkflowEngine:
    """Apply shared phase-ordering and request/result correlation rules."""

    @staticmethod
    def create_state(
        *,
        repository_id: str,
        workflow_id: str,
        workflow_version: str,
        arguments: dict[str, Any],
        phases: tuple[str, ...],
    ) -> WorkflowState:
        phase_ids = _string_tuple(phases, "phases")
        if not phase_ids or len(set(phase_ids)) != len(phase_ids):
            raise WorkflowProtocolError("workflow phases must be non-empty and unique")
        return WorkflowState(
            schema_version=STATE_SCHEMA_VERSION,
            repository_id=_string(repository_id, "repository_id"),
            run_id=uuid.uuid4().hex,
            workflow_id=_string(workflow_id, "workflow_id"),
            workflow_version=_string(workflow_version, "workflow_version"),
            arguments=_json_object(arguments, "workflow arguments"),
            phases=phase_ids,
            phase_index=0,
            requests=(),
            results=(),
            status="active",
            revision=0,
        )

    @staticmethod
    def issue_request(
        state: WorkflowState,
        payload: dict[str, Any],
        *,
        required_capabilities: tuple[str, ...] = (),
    ) -> tuple[WorkflowState, WorkRequest]:
        _validate_state_consistency(state)
        if state.status != "active":
            raise WorkflowProtocolError("cannot issue a request for an inactive run")
        capabilities = _string_tuple(required_capabilities, "required_capabilities")
        request = WorkRequest(
            protocol_version=PROTOCOL_VERSION,
            request_id=uuid.uuid4().hex,
            run_id=state.run_id,
            workflow_id=state.workflow_id,
            workflow_version=state.workflow_version,
            phase_id=state.current_phase,
            sequence=len(state.requests),
            required_capabilities=capabilities,
            payload=_json_object(payload, "request payload"),
        )
        return replace(state, requests=(*state.requests, request)), request

    @staticmethod
    def accept_result(
        state: WorkflowState,
        result: WorkResult,
        *,
        validate_payload: Callable[[dict[str, Any]], None] | None = None,
    ) -> WorkflowState:
        _validate_state_consistency(state)
        result = WorkResult.from_dict(result.to_dict())
        request = pending_request_for_result(state, result)
        if state.status != "active" or request.phase_id != state.current_phase:
            raise WorkflowProtocolError("result does not match the active workflow phase")
        if not _same_request(result, request):
            raise WorkflowProtocolError("result correlation fields do not match its request")
        if not set(request.required_capabilities).issubset(result.capabilities):
            raise WorkflowProtocolError("result is missing a required Harness capability")
        if validate_payload is not None:
            try:
                validate_payload(result.payload)
            except (TypeError, ValueError) as exc:
                raise WorkflowProtocolError(f"result payload failed validation: {exc}") from exc
        return replace(state, results=(*state.results, result))

    @staticmethod
    def advance_phase(state: WorkflowState) -> WorkflowState:
        _validate_state_consistency(state)
        if state.status != "active":
            raise WorkflowProtocolError("cannot advance an inactive run")
        completed = {result.request_id for result in state.results}
        current = [request for request in state.requests if request.phase_id == state.current_phase]
        if any(request.request_id not in completed for request in current):
            raise WorkflowProtocolError("cannot advance while requests are pending")
        if state.phase_index == len(state.phases) - 1:
            return replace(state, status="completed")
        return replace(state, phase_index=state.phase_index + 1)


def _same_request(result: WorkResult, request: WorkRequest) -> bool:
    return (
        result.protocol_version == request.protocol_version
        and result.request_id == request.request_id
        and result.run_id == request.run_id
        and result.workflow_id == request.workflow_id
        and result.workflow_version == request.workflow_version
        and result.phase_id == request.phase_id
        and result.sequence == request.sequence
    )


@contextmanager
def _state_lock(path: Path) -> Generator[None, None, None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock_file:
        if _is_windows():
            import msvcrt

            lock_file.seek(0)
            if lock_file.read(1) == b"":
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            locking = cast(Any, msvcrt)
            locking.locking(lock_file.fileno(), locking.LK_LOCK, 1)

            def unlock() -> None:
                locking.locking(lock_file.fileno(), locking.LK_UNLCK, 1)

        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)

            def unlock() -> None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

        try:
            yield
        finally:
            unlock()


def _is_windows() -> bool:
    return os.name == "nt"


def _write_state_atomic(path: Path, state: WorkflowState) -> None:
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temp_path = Path(handle.name)
            os.chmod(temp_path, 0o600)
            json.dump(state.to_dict(), handle, sort_keys=True, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except (OSError, TypeError, ValueError) as exc:
        raise WorkflowProtocolError(f"could not persist workflow state: {exc}") from exc
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink(missing_ok=True)


class WorkflowRunStore:
    """Persist versioned run state beneath the shared Git directory."""

    def __init__(self, repo_root: str | Path) -> None:
        root = Path(repo_root).resolve()
        common_dir_value = run_git_stdout(root, "rev-parse", "--git-common-dir", timeout=5)
        if common_dir_value is None:
            raise WorkflowProtocolError("could not resolve the repository's shared Git directory")
        common_dir = Path(common_dir_value.strip())
        if not common_dir.is_absolute():
            common_dir = root / common_dir
        common_dir = common_dir.resolve()
        self.repository_id = os.path.normcase(str(common_dir))
        self.directory = common_dir / "antigravity-guard" / "workflow-runs"

    def path_for(self, run_id: str) -> Path:
        try:
            parsed = uuid.UUID(run_id)
        except (ValueError, AttributeError) as exc:
            raise WorkflowProtocolError("run_id must be a UUID") from exc
        return self.directory / f"{parsed.hex}.json"

    def create(self, state: WorkflowState) -> WorkflowState:
        _validate_state_consistency(state)
        if state.repository_id != self.repository_id:
            raise WorkflowProtocolError("workflow state belongs to another repository")
        path = self.path_for(state.run_id)
        with _state_lock(self.directory / ".state.lock"):
            if path.exists():
                raise WorkflowProtocolError("workflow run already exists")
            _write_state_atomic(path, state)
        return state

    def load(self, run_id: str) -> WorkflowState:
        path = self.path_for(run_id)
        with _state_lock(self.directory / ".state.lock"):
            state = _read_state(path)
        if state.repository_id != self.repository_id or state.run_id != uuid.UUID(run_id).hex:
            raise WorkflowProtocolError("workflow state identity does not match this repository or run")
        return state

    def save(self, state: WorkflowState) -> WorkflowState:
        _validate_state_consistency(state)
        if state.repository_id != self.repository_id:
            raise WorkflowProtocolError("workflow state belongs to another repository")
        path = self.path_for(state.run_id)
        with _state_lock(self.directory / ".state.lock"):
            current = _read_state(path)
            if current.revision != state.revision:
                raise WorkflowProtocolError("stale workflow state revision")
            updated = replace(state, revision=state.revision + 1)
            if updated.status == "completed":
                path.unlink(missing_ok=True)
            else:
                _write_state_atomic(path, updated)
        return updated


def _read_state(path: Path) -> WorkflowState:
    try:
        with path.open(encoding="utf-8") as handle:
            return WorkflowState.from_dict(json.load(handle))
    except FileNotFoundError as exc:
        raise WorkflowProtocolError("workflow run state was not found") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WorkflowProtocolError(f"workflow state contains invalid JSON or cannot be read: {exc}") from exc


# ---------------------------------------------------------------------------
# Canonical contracts for remaining three Bundled Workflows
# ---------------------------------------------------------------------------

_ALLOWED_MODELS = frozenset({"flash_lite", "flash", "inherit", "pro"})

ISSUE_READINESS_WORKFLOW_ID = "issue-readiness-audit"
ISSUE_READINESS_WORKFLOW_VERSION = "1"
ISSUE_READINESS_PHASES = ("discover", "audit", "render")
_ISSUE_READINESS_ARGUMENTS = frozenset(
    {"repo_path", "repo_slug", "label", "issues", "limit", "fast_fail_lint", "model", "dry_run"}
)
ISSUE_READINESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "number",
        "title",
        "readiness",
        "lint_passed",
        "already_landed",
        "gaps",
        "recommended_labels",
    ],
    "properties": {
        "number": {"type": "integer"},
        "title": {"type": "string"},
        "readiness": {
            "type": "string",
            "enum": ["ready-for-agent", "needs-fixes", "ready-for-human", "close-already-landed"],
        },
        "lint_passed": {"type": "boolean"},
        "already_landed": {"type": "boolean"},
        "gaps": {"type": "array", "items": {"type": "string"}},
        "recommended_labels": {"type": "array", "items": {"type": "string"}},
    },
}

PRE_COMMIT_REVIEW_WORKFLOW_ID = "pre-commit-review"
PRE_COMMIT_REVIEW_WORKFLOW_VERSION = "1"
PRE_COMMIT_REVIEW_PHASES = ("precheck", "review", "reverify")
_PRE_COMMIT_REVIEW_ARGUMENTS = frozenset(
    {
        "repo_path",
        "pre_checks",
        "extra_skills",
        "light_skills",
        "heavy_skills",
        "heavy_model",
        "light_model",
        "fix_and_reverify",
        "issue",
        "dry_run",
    }
)
PRE_COMMIT_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["skill", "enforcement", "verdict", "findings"],
    "properties": {
        "skill": {"type": "string"},
        "enforcement": {"type": "string", "enum": ["gate", "advisory"]},
        "verdict": {"type": "string", "enum": ["pass", "changes_requested", "error"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "file", "issue", "suggested_fix"],
                "properties": {
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "file": {"type": "string"},
                    "line": {"type": ["integer", "null"]},
                    "issue": {"type": "string"},
                    "suggested_fix": {"type": "string"},
                },
            },
        },
    },
}

ISSUE_IMPLEMENT_WORKFLOW_ID = "issue-implement"
ISSUE_IMPLEMENT_WORKFLOW_VERSION = "1"
ISSUE_IMPLEMENT_PHASES = ("select", "implement", "review", "audit", "commit", "push", "pr")
_ISSUE_IMPLEMENT_ARGUMENTS = frozenset(
    {
        "repo_path",
        "repo_slug",
        "issue",
        "label",
        "base_branch",
        "branch_prefix",
        "pre_checks",
        "extra_skills",
        "light_skills",
        "heavy_skills",
        "heavy_model",
        "light_model",
        "max_fix_rounds",
        "fail_on_lint",
        "write_audit_ledger",
        "draft",
        "post_telemetry",
        "cleanup_worktree",
        "bootstrap_env",
        "dry_run",
    }
)
ISSUE_IMPLEMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["summary_bullets", "files_changed", "tests_run"],
    "properties": {
        "summary_bullets": {"type": "array", "items": {"type": "string"}},
        "files_changed": {"type": "array", "items": {"type": "string"}},
        "tests_run": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "string"},
    },
}


AC_AUDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["verdict", "acceptance_criteria", "findings", "issue_complete", "remaining_work"],
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "changes_requested", "error"]},
        "issue_complete": {"type": "boolean"},
        "remaining_work": {"type": "array", "items": {"type": "string"}},
        "acceptance_criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "description", "status", "artifact", "symbols"],
                "properties": {
                    "id": {"type": "string"},
                    "description": {"type": "string"},
                    "status": {"type": "string", "enum": ["IMPLEMENTED", "PARTIAL", "MISSING"]},
                    "artifact": {"type": "string"},
                    "symbols": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "severity", "file", "issue", "suggested_fix"],
                "properties": {
                    "id": {"type": "string"},
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "file": {"type": "string"},
                    "line": {"type": ["integer", "null"]},
                    "issue": {"type": "string"},
                    "suggested_fix": {"type": "string"},
                },
            },
        },
    },
}


def _optional_string(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _string(value, name)


def _model(value: Any, default: str, name: str) -> str:
    chosen = _string(default if value is None else value, name)
    if chosen not in _ALLOWED_MODELS:
        raise WorkflowProtocolError(f"unsupported {name}: {chosen}")
    return chosen


def normalize_issue_readiness_arguments(value: Any) -> dict[str, Any]:
    raw = _json_object(value, "issue-readiness-audit arguments")
    unexpected = raw.keys() - _ISSUE_READINESS_ARGUMENTS
    if unexpected:
        raise WorkflowProtocolError(f"unsupported issue-readiness-audit arguments: {sorted(unexpected)}")
    issues_raw = raw.get("issues", [])
    if not isinstance(issues_raw, (list, tuple)):
        raise WorkflowProtocolError("issues must be an array")
    issues = [_bounded_integer(item, "issues", 2**31 - 1) for item in issues_raw]
    return {
        "repo_path": _optional_string(raw.get("repo_path"), "repo_path"),
        "repo_slug": _optional_string(raw.get("repo_slug"), "repo_slug"),
        "label": _optional_string(raw.get("label"), "label"),
        "issues": issues,
        "limit": _bounded_integer(raw.get("limit", 15), "limit", 50),
        "fast_fail_lint": _boolean(raw.get("fast_fail_lint", False), "fast_fail_lint"),
        "model": _model(raw.get("model"), "flash", "model"),
        "dry_run": _boolean(raw.get("dry_run", False), "dry_run"),
    }


def normalize_pre_commit_review_arguments(value: Any) -> dict[str, Any]:
    raw = _json_object(value, "pre-commit-review arguments")
    unexpected = raw.keys() - _PRE_COMMIT_REVIEW_ARGUMENTS
    if unexpected:
        raise WorkflowProtocolError(f"unsupported pre-commit-review arguments: {sorted(unexpected)}")
    issue_val = raw.get("issue")
    return {
        "repo_path": _optional_string(raw.get("repo_path"), "repo_path"),
        "pre_checks": list(_string_tuple(raw.get("pre_checks", []), "pre_checks")),
        "extra_skills": list(_string_tuple(raw.get("extra_skills", []), "extra_skills")),
        "light_skills": list(_string_tuple(raw.get("light_skills", []), "light_skills")),
        "heavy_skills": list(_string_tuple(raw.get("heavy_skills", []), "heavy_skills")),
        "heavy_model": _model(raw.get("heavy_model"), "inherit", "heavy_model"),
        "light_model": _model(raw.get("light_model"), "flash", "light_model"),
        "fix_and_reverify": _boolean(raw.get("fix_and_reverify", False), "fix_and_reverify"),
        "issue": None if issue_val is None else _bounded_integer(issue_val, "issue", 2**31 - 1),
        "dry_run": _boolean(raw.get("dry_run", False), "dry_run"),
    }


def normalize_issue_implement_arguments(value: Any) -> dict[str, Any]:
    raw = _json_object(value, "issue-implement arguments")
    unexpected = raw.keys() - _ISSUE_IMPLEMENT_ARGUMENTS
    if unexpected:
        raise WorkflowProtocolError(f"unsupported issue-implement arguments: {sorted(unexpected)}")
    issue_val = raw.get("issue")
    max_fix_rounds = _integer(raw.get("max_fix_rounds", 2), "max_fix_rounds")
    if max_fix_rounds > 4:
        raise WorkflowProtocolError("max_fix_rounds must be between 0 and 4")
    return {
        "repo_path": _optional_string(raw.get("repo_path"), "repo_path"),
        "repo_slug": _optional_string(raw.get("repo_slug"), "repo_slug"),
        "issue": None if issue_val is None else _bounded_integer(issue_val, "issue", 2**31 - 1),
        "label": _string(raw.get("label", "ready-for-agent"), "label"),
        "base_branch": _optional_string(raw.get("base_branch"), "base_branch"),
        "branch_prefix": _optional_string(raw.get("branch_prefix"), "branch_prefix"),
        "pre_checks": list(_string_tuple(raw.get("pre_checks", []), "pre_checks")),
        "extra_skills": list(_string_tuple(raw.get("extra_skills", []), "extra_skills")),
        "light_skills": list(_string_tuple(raw.get("light_skills", []), "light_skills")),
        "heavy_skills": list(_string_tuple(raw.get("heavy_skills", []), "heavy_skills")),
        "heavy_model": _model(raw.get("heavy_model"), "inherit", "heavy_model"),
        "light_model": _model(raw.get("light_model"), "flash", "light_model"),
        "max_fix_rounds": max_fix_rounds,
        "fail_on_lint": _boolean(raw.get("fail_on_lint", False), "fail_on_lint"),
        "write_audit_ledger": _boolean(raw.get("write_audit_ledger", True), "write_audit_ledger"),
        "draft": _boolean(raw.get("draft", False), "draft"),
        "post_telemetry": _boolean(raw.get("post_telemetry", True), "post_telemetry"),
        "cleanup_worktree": _boolean(raw.get("cleanup_worktree", True), "cleanup_worktree"),
        "bootstrap_env": _boolean(raw.get("bootstrap_env", True), "bootstrap_env"),
        "dry_run": _boolean(raw.get("dry_run", False), "dry_run"),
    }


def validate_issue_readiness_result(value: Any) -> dict[str, Any]:
    result = _json_object(value, "issue-readiness-audit result")
    missing = set(ISSUE_READINESS_SCHEMA["required"]) - result.keys()
    if missing:
        raise WorkflowProtocolError(f"issue-readiness-audit result is missing fields: {sorted(missing)}")
    _bounded_integer(result["number"], "number", 2**31 - 1)
    _string(result["title"], "title")
    readiness = _string(result["readiness"], "readiness")
    if readiness not in {"ready-for-agent", "needs-fixes", "ready-for-human", "close-already-landed"}:
        raise WorkflowProtocolError(f"invalid issue-readiness-audit readiness: {readiness}")
    _boolean(result["lint_passed"], "lint_passed")
    _boolean(result["already_landed"], "already_landed")
    result["gaps"] = list(_string_tuple(result["gaps"], "gaps"))
    result["recommended_labels"] = list(_string_tuple(result["recommended_labels"], "recommended_labels"))
    return result


def validate_pre_commit_review_result(value: Any) -> dict[str, Any]:
    result = _json_object(value, "pre-commit-review result")
    missing = set(PRE_COMMIT_REVIEW_SCHEMA["required"]) - result.keys()
    if missing:
        raise WorkflowProtocolError(f"pre-commit-review result is missing fields: {sorted(missing)}")
    _string(result["skill"], "skill")
    enforcement = _string(result["enforcement"], "enforcement")
    if enforcement not in {"gate", "advisory"}:
        raise WorkflowProtocolError(f"invalid pre-commit-review enforcement: {enforcement}")
    verdict = _string(result["verdict"], "verdict")
    if verdict not in {"pass", "changes_requested", "error"}:
        raise WorkflowProtocolError(f"invalid pre-commit-review verdict: {verdict}")
    findings = _array(result["findings"], "findings")
    for finding in findings:
        if not isinstance(finding, dict):
            raise WorkflowProtocolError("pre-commit-review findings must be objects")
        f_missing = {"severity", "file", "issue", "suggested_fix"} - finding.keys()
        if f_missing:
            raise WorkflowProtocolError(f"pre-commit-review finding is missing fields: {sorted(f_missing)}")
        severity = _string(finding["severity"], "finding.severity")
        if severity not in {"high", "medium", "low"}:
            raise WorkflowProtocolError(f"invalid pre-commit-review finding severity: {severity}")
        _string(finding["file"], "finding.file")
        line = finding.get("line")
        if line is not None:
            _integer(line, "finding.line")
        _string(finding["issue"], "finding.issue")
        _string(finding["suggested_fix"], "finding.suggested_fix")
    return result


def validate_issue_implement_result(value: Any) -> dict[str, Any]:
    result = _json_object(value, "issue-implement result")
    missing = set(ISSUE_IMPLEMENT_SCHEMA["required"]) - result.keys()
    if missing:
        raise WorkflowProtocolError(f"issue-implement result is missing fields: {sorted(missing)}")
    result["summary_bullets"] = list(_string_tuple(result["summary_bullets"], "summary_bullets"))
    result["files_changed"] = list(_string_tuple(result["files_changed"], "files_changed"))
    result["tests_run"] = list(_string_tuple(result["tests_run"], "tests_run"))
    if "notes" in result and result["notes"] is not None:
        _string(result["notes"], "notes")
    return result


def resolve_required_capabilities(workflow_id: str, arguments: Any = None) -> tuple[str, ...]:
    """Return required adapter capabilities, accounting for conditional arguments."""
    spec = get_workflow_spec(workflow_id)
    caps = list(spec.required_capabilities)
    if workflow_id == PRE_COMMIT_REVIEW_WORKFLOW_ID and arguments is not None:
        canonical = spec.normalize_arguments(arguments)
        if canonical.get("fix_and_reverify"):
            for extra in ("agent.edit", "host.git_mutation"):
                if extra not in caps:
                    caps.append(extra)
    return tuple(caps)


def _validate_pr_triage_payload(payload: dict[str, Any], request: WorkRequest) -> dict[str, Any]:
    return validate_pr_triage_result(
        payload,
        expected_repo=str(request.payload.get("repo")),
        expected_number=int(request.payload.get("number") or 0),
    )


@dataclass(frozen=True)
class Phase:
    id: str
    mutates: bool = False
    validate: Callable[[dict[str, Any], WorkRequest], dict[str, Any]] | None = None


@dataclass(frozen=True)
class WorkflowSpec:
    workflow_id: str
    workflow_version: str
    phases: tuple[str, ...]
    required_capabilities: tuple[str, ...]
    harness_targets: tuple[str, ...]
    result_schema: dict[str, Any]
    normalize_arguments: Callable[[Any], dict[str, Any]]
    host_scoped_reason: str | None = None
    phase_specs: tuple[Phase, ...] = ()

    def phase(self, phase_id: str) -> Phase:
        for spec in self.phase_specs:
            if spec.id == phase_id:
                return spec
        return Phase(id=phase_id)


WORKFLOW_SPECS: dict[str, WorkflowSpec] = {
    PR_TRIAGE_WORKFLOW_ID: WorkflowSpec(
        workflow_id=PR_TRIAGE_WORKFLOW_ID,
        workflow_version=PR_TRIAGE_WORKFLOW_VERSION,
        phases=PR_TRIAGE_PHASES,
        required_capabilities=("agent.research",),
        harness_targets=("antigravity", "claude"),
        result_schema=PR_TRIAGE_SCHEMA,
        normalize_arguments=normalize_pr_triage_arguments,
        phase_specs=(Phase(id="triage", validate=_validate_pr_triage_payload),),
    ),
    ISSUE_READINESS_WORKFLOW_ID: WorkflowSpec(
        workflow_id=ISSUE_READINESS_WORKFLOW_ID,
        workflow_version=ISSUE_READINESS_WORKFLOW_VERSION,
        phases=ISSUE_READINESS_PHASES,
        required_capabilities=("agent.research",),
        harness_targets=("antigravity", "claude"),
        result_schema=ISSUE_READINESS_SCHEMA,
        normalize_arguments=normalize_issue_readiness_arguments,
        phase_specs=(Phase(id="audit", validate=lambda p, _r: validate_issue_readiness_result(p)),),
    ),
    PRE_COMMIT_REVIEW_WORKFLOW_ID: WorkflowSpec(
        workflow_id=PRE_COMMIT_REVIEW_WORKFLOW_ID,
        workflow_version=PRE_COMMIT_REVIEW_WORKFLOW_VERSION,
        phases=PRE_COMMIT_REVIEW_PHASES,
        required_capabilities=("agent.review",),
        harness_targets=("antigravity", "claude"),
        result_schema=PRE_COMMIT_REVIEW_SCHEMA,
        normalize_arguments=normalize_pre_commit_review_arguments,
        phase_specs=(
            Phase(id="review", validate=lambda p, _r: validate_pre_commit_review_result(p)),
            Phase(id="reverify", validate=lambda p, _r: validate_pre_commit_review_result(p)),
        ),
    ),
    ISSUE_IMPLEMENT_WORKFLOW_ID: WorkflowSpec(
        workflow_id=ISSUE_IMPLEMENT_WORKFLOW_ID,
        workflow_version=ISSUE_IMPLEMENT_WORKFLOW_VERSION,
        phases=ISSUE_IMPLEMENT_PHASES,
        required_capabilities=("agent.edit", "agent.review", "host.git_mutation"),
        harness_targets=("antigravity", "claude"),
        result_schema=ISSUE_IMPLEMENT_SCHEMA,
        normalize_arguments=normalize_issue_implement_arguments,
        phase_specs=(
            Phase(id="implement", validate=lambda p, _r: validate_issue_implement_result(p)),
            Phase(id="commit", mutates=True),
            Phase(id="push", mutates=True),
            Phase(id="pr", mutates=True),
        ),
    ),
}


def get_workflow_spec(workflow_id: str) -> WorkflowSpec:
    spec = WORKFLOW_SPECS.get(workflow_id)
    if spec is None:
        raise WorkflowProtocolError(f"unknown workflow_id: {workflow_id}")
    return spec


def build_workflow_state(repository_id: str, workflow_id: str, arguments: Any) -> WorkflowState:
    spec = get_workflow_spec(workflow_id)
    canonical_args = spec.normalize_arguments(arguments)
    return WorkflowEngine.create_state(
        repository_id=repository_id,
        workflow_id=spec.workflow_id,
        workflow_version=spec.workflow_version,
        arguments=canonical_args,
        phases=spec.phases,
    )
