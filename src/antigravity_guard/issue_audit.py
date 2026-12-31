"""Adversarial issue completion audit verification and Stop hook gate."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, overload

from antigravity_guard import _git
from antigravity_guard.skill_receipts import (
    SESSION_ID_SAFE_RE,
    SESSION_TRAILER_ALTERNATION,
    _extract_child_subagent_ids,
    _git_files,
    _resolve_repo_root,
    payload_is_claude,
)

_UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_CLAUDE_AGENT_ID_RE = re.compile(r"^[0-9a-f]{17}$")
_CLOSE_ISSUE_RE = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b")
_COMMIT_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$", re.IGNORECASE)
_BOOTSTRAP_PREFIXES = ("tests/", ".infigraph/", "docs/", "references/")
_BOOTSTRAP_FILES = frozenset(
    {".github/required-skills.json", ".github/labeler.yml", "AGENTS.md", "README.md", "SKILL.md", "CONTRIBUTING.md"}
)


class _IndeterminateAuditRevision(ValueError):
    """Raised when the pull request revision or its ledger scope cannot be established."""


def extract_closed_issue_numbers(text: str) -> list[int]:
    """Extracts unique integer issue IDs referenced by `Closes/Fixes/Resolves #<N>`."""
    seen: set[int] = set()
    nums: list[int] = []
    for raw in _CLOSE_ISSUE_RE.findall(text):
        num = int(raw)
        if num not in seen:
            seen.add(num)
            nums.append(num)
    return nums


def is_bootstrap_only_paths(paths: list[str]) -> bool:
    """Returns True when every path is test, audit ledger, config metadata, or Markdown docs."""
    if not paths:
        return False
    for path in paths:
        if path in _BOOTSTRAP_FILES or path.endswith(".md") or path.startswith(_BOOTSTRAP_PREFIXES):
            continue
        return False
    return True


def _parent_has_subagent_invocation(parent_log: Path, subagent_uuid: str) -> bool:
    """Confirms `subagent_uuid` appears inside an `invoke_subagent` or `run_workflow` step in `parent_log`."""
    return subagent_uuid.strip().lower() in _extract_child_subagent_ids(parent_log)


def _is_valid_subagent_id(subagent_id: Any) -> bool:
    """`subagent_conversation_id` is strictly an Antigravity conversation UUIDv4."""
    return isinstance(subagent_id, str) and bool(_UUID4_RE.match(subagent_id.strip().lower()))


def _entry_is_error(entry: dict[str, Any]) -> bool:
    """True when a Claude transcript line is an errored tool result (`is_error` on any content block)."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = content if isinstance(content, list) else []
    return any(isinstance(b, dict) and b.get("is_error") is True for b in blocks) or entry.get("is_error") is True


def _claude_parent_reports_agent(parent_log: Path, agent_id: str) -> bool:
    """Confirms a non-error tool-result line in the parent Claude transcript carries `toolUseResult.agentId`."""
    try:
        with parent_log.open(encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                if agent_id not in raw_line.lower():
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    entry = json.loads(raw_line)
                    result = entry.get("toolUseResult") if isinstance(entry, dict) else None
                    if (
                        isinstance(result, dict)
                        and str(result.get("agentId", "")).lower() == agent_id
                        and not _entry_is_error(entry)
                    ):
                        return True
    except OSError:
        return False
    return False


def _verify_claude_subagent(agent_id: str, parent_transcript: Path | None) -> list[str]:
    """Validates a Claude agent ID: `<session>/subagents/agent-<id>.jsonl` exists and the parent reports it."""
    if parent_transcript is None:
        return [f"Cannot verify Claude subagent {agent_id}: no parent transcript path was provided"]
    sub_dir = (parent_transcript.parent / parent_transcript.stem / "subagents").resolve()
    sub_log = (sub_dir / f"agent-{agent_id}.jsonl").resolve()
    if not sub_log.is_relative_to(sub_dir) or not sub_log.is_file():
        return [f"Missing Claude subagent transcript log for {agent_id} at {sub_log}"]
    if not _claude_parent_reports_agent(parent_transcript, agent_id):
        return [f"Subagent {agent_id} was not reported by active parent transcript {parent_transcript}"]
    return []


def _corroborate_claude(evidence: dict[str, Any], parent_transcript: Path | None) -> list[str]:
    """Corroborator for `harness: "claude"`: `agent_id` is a 17-hex Claude agent ID."""
    agent_id = evidence.get("agent_id")
    clean = agent_id.strip().lower() if isinstance(agent_id, str) else ""
    if not _CLAUDE_AGENT_ID_RE.match(clean):
        return [f"review_evidence (claude) needs a 17-hex agent_id: {agent_id!r}"]
    return _verify_claude_subagent(clean, parent_transcript)


# harness tag -> corroborator over one `review_evidence` object; other harnesses register here.
CORROBORATORS: dict[str, Callable[[dict[str, Any], Path | None], list[str]]] = {"claude": _corroborate_claude}


def _validate_review_evidence(evidence: Any, verify_transcripts: bool, parent_transcript: Path | None) -> list[str]:
    if not isinstance(evidence, dict):
        return [f"review_evidence must be an object, got {type(evidence).__name__}"]
    harness = str(evidence.get("harness") or "")
    corroborate = CORROBORATORS.get(harness)
    if corroborate is None:
        return [f"review_evidence has unknown harness {harness!r} (known: {sorted(CORROBORATORS)})"]
    if not verify_transcripts:
        # Shape only; corroboration against transcripts is deferred like the UUID path.
        agent_id = evidence.get("agent_id")
        return [] if isinstance(agent_id, str) and agent_id.strip() else ["review_evidence needs a non-empty agent_id"]
    return corroborate(evidence, parent_transcript)


def _verify_subagent_transcript(subagent_id: Any, parent_transcript: Path | None) -> list[str]:
    """Validates the Antigravity subagent UUIDv4, its local transcript file, and the parent invocation link (S2)."""
    if not _is_valid_subagent_id(subagent_id):
        return [f"Invalid subagent_conversation_id (need Antigravity UUIDv4): {subagent_id!r}"]
    clean_id = str(subagent_id).strip().lower()
    brain_root = Path(os.path.expanduser("~/.gemini/antigravity/brain")).resolve()
    sub_log = (brain_root / clean_id / ".system_generated" / "logs" / "transcript.jsonl").resolve()
    if not sub_log.is_relative_to(brain_root) or not sub_log.is_file():
        return [f"Missing Antigravity subagent transcript log for {clean_id} at {sub_log}"]
    if parent_transcript is not None and not _parent_has_subagent_invocation(parent_transcript, clean_id):
        return [f"Subagent {clean_id} was not invoked by active parent transcript {parent_transcript}"]
    return []


def _python_ast_has_symbol_content(content: bytes, symbol: str, filename: str) -> bool:
    """Checks via Python AST whether top-level function, class, or Class.method exists in pinned bytes."""
    try:
        tree = ast.parse(content.decode("utf-8"), filename=filename)
    except (UnicodeDecodeError, SyntaxError):
        return False
    cls_name, _, method_name = symbol.partition(".")
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not method_name and node.name == symbol:
                return True
            if method_name and isinstance(node, ast.ClassDef) and node.name == cls_name:
                return any(
                    isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == method_name
                    for child in node.body
                )
    return False


def _python_ast_has_symbol(py_file: Path, symbol: str) -> bool:
    """Checks a repository file via Python AST."""
    try:
        return _python_ast_has_symbol_content(py_file.read_bytes(), symbol, py_file.name)
    except OSError:
        return False


def _is_safe_revision_path(rel_path: str) -> bool:
    """True when a repository-relative Git tree path cannot escape or change path syntax."""
    return (
        bool(rel_path)
        and not rel_path.startswith("/")
        and "\\" not in rel_path
        and all(part not in {"", ".", ".."} for part in rel_path.split("/"))
    )


def _read_revision_file(repo_root: Path, revision: str, rel_path: str) -> bytes | None:
    """Reads a regular file from one commit without following symlinks or normalizing its bytes."""
    if not _is_safe_revision_path(rel_path):
        return None

    tree = _git.run_git_bytes(
        repo_root,
        "ls-tree",
        "-r",
        "-z",
        "--full-tree",
        revision,
        "--",
        f":(literal){rel_path}",
        timeout=5,
    )
    if tree is None or tree.returncode != 0:
        return None

    path_bytes = rel_path.encode("utf-8")
    entries = []
    for record in tree.stdout.split(b"\0"):
        if not record:
            continue
        metadata, separator, entry_path = record.partition(b"\t")
        if not separator or entry_path != path_bytes:
            continue
        fields = metadata.split()
        if len(fields) != 3 or fields[0] not in {b"100644", b"100755"} or fields[1] != b"blob":
            return None
        entries.append(entry_path)
    if len(entries) != 1:
        return None

    blob = _git.run_git_bytes(repo_root, "cat-file", "blob", f"{revision}:{rel_path}", timeout=5)
    return blob.stdout if blob is not None and blob.returncode == 0 else None


def _revision_test_sources(repo_root: Path, revision: str) -> list[tuple[str, bytes]] | None:
    """Reads Python tests from the pinned revision for unqualified regression-test references."""
    archive = _git.run_git_bytes(repo_root, "archive", "--format=tar", revision, "tests", timeout=10)
    if archive is None or archive.returncode != 0:
        return None
    try:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
            sources = []
            for member in tar:
                if not member.isfile() or not member.name.endswith(".py"):
                    continue
                if not member.name.startswith("tests/") or not _is_safe_revision_path(member.name):
                    return None
                source = tar.extractfile(member)
                if source is None:
                    return None
                with source:
                    sources.append((member.name, source.read()))
            return sources
    except (OSError, tarfile.TarError):
        return None


def _symbol_exists_in_content(content: bytes, rel_path: str, symbol: str) -> bool:
    if rel_path.endswith(".py"):
        return _python_ast_has_symbol_content(content, symbol, rel_path)
    return symbol in content.decode("utf-8", errors="ignore")


def _symbol_exists_in_repo(repo_root: Path, rel_artifact: str, symbol: str, *, revision: str | None = None) -> bool:
    """Checks symbol presence using AST for `.py` files and bounded regex/substring otherwise."""
    if revision is not None:
        content = _read_revision_file(repo_root, revision, rel_artifact)
        return content is not None and _symbol_exists_in_content(content, rel_artifact, symbol)

    target = (repo_root.resolve() / rel_artifact).resolve()
    if not target.is_relative_to(repo_root.resolve()) or not target.is_file():
        return False
    if target.suffix == ".py":
        return _python_ast_has_symbol(target, symbol)
    return symbol in target.read_text(encoding="utf-8", errors="ignore")


def _verify_regression_test(repo_root: Path, test_ref: str, *, revision: str | None = None) -> bool:
    """Verifies a `file.py::test_name` or `test_name` regression test exists via Python AST."""
    if "::" in test_ref:
        rel_path, fn_name = test_ref.split("::", 1)
        return _symbol_exists_in_repo(repo_root, rel_path, fn_name, revision=revision)
    if revision is not None:
        sources = _revision_test_sources(repo_root, revision)
        return sources is not None and any(
            _python_ast_has_symbol_content(content, test_ref, path) for path, content in sources
        )
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return False
    return any(_python_ast_has_symbol(py_file, test_ref) for py_file in tests_dir.rglob("*.py"))


def _verify_finding(finding: dict[str, Any], repo_root: Path, *, revision: str | None = None) -> list[str]:
    """Validates 100% finding adjudication (`VERIFIED`/`REJECTED`) and full remediation proof."""
    fid = finding.get("id", "unknown")
    adj = str(finding.get("adjudication") or "").upper()
    if adj not in {"VERIFIED", "REJECTED"}:
        return [f"Finding {fid} has unadjudicated state: {adj!r}"]
    if not str(finding.get("evidence") or "").strip():
        return [f"Finding {fid} missing supporting verification evidence"]
    if adj != "VERIFIED":
        return []

    errors: list[str] = []
    if str(finding.get("status") or "").upper() != "REMEDIATED":
        errors.append(f"VERIFIED finding {fid} is not REMEDIATED (status={finding.get('status')!r})")
    pre_sha = str(finding.get("pre_fix_sha256") or "")
    post_sha = str(finding.get("post_fix_sha256") or "")
    if not pre_sha or not post_sha or pre_sha == post_sha:
        errors.append(f"VERIFIED finding {fid} lacks distinct pre/post fix SHA-256 diff proof")
    reg_test = str(finding.get("regression_test") or "").strip()
    if reg_test and not _verify_regression_test(repo_root, reg_test, revision=revision):
        errors.append(f"VERIFIED finding {fid} regression test not found in AST: {reg_test}")
    return errors


def _verify_criterion_claim(ac: dict[str, Any]) -> list[str]:
    """Validates what a ledger says about a criterion, without the repository files: IMPLEMENTED, with an artifact."""
    ac_id = ac.get("id", "AC")
    status = str(ac.get("status") or "").upper()
    if status != "IMPLEMENTED":
        return [f"Acceptance criterion {ac_id} is not IMPLEMENTED (status={status!r})"]
    if not str(ac.get("artifact") or "").strip():
        return [f"AC {ac_id} is IMPLEMENTED but names no artifact to verify"]
    return []


def _verify_acceptance_criterion(ac: dict[str, Any], repo_root: Path, *, revision: str | None = None) -> list[str]:
    """Validates every acceptance criterion is IMPLEMENTED with fresh hash and existing AST symbols."""
    claim_errors = _verify_criterion_claim(ac)
    if claim_errors:
        return claim_errors
    ac_id = ac.get("id", "AC")
    rel_artifact = str(ac["artifact"]).strip()
    if revision is not None:
        artifact_content = _read_revision_file(repo_root, revision, rel_artifact)
        if artifact_content is None:
            return [f"AC {ac_id} references missing or unreadable artifact at pinned PR head: {rel_artifact}"]
    else:
        artifact = (repo_root.resolve() / rel_artifact).resolve()
        if not artifact.is_relative_to(repo_root.resolve()) or not artifact.is_file():
            return [f"AC {ac_id} references missing artifact: {rel_artifact}"]
        try:
            artifact_content = artifact.read_bytes()
        except OSError:
            return [f"AC {ac_id} references unreadable artifact: {rel_artifact}"]

    errors: list[str] = []
    expected_sha = str(ac.get("artifact_sha256") or "").strip()
    if expected_sha:
        actual_sha = hashlib.sha256(artifact_content).hexdigest()
        if actual_sha != expected_sha:
            errors.append(
                f"AC {ac_id} stale artifact_sha256 for {rel_artifact}: expected {actual_sha}, got {expected_sha}"
            )
    for sym in ac.get("symbols", []):
        if not _symbol_exists_in_content(artifact_content, rel_artifact, str(sym)):
            errors.append(f"AC {ac_id} missing AST symbol `{sym}` in {rel_artifact}")
    return errors


def _validate_subagent_field(
    ledger_name: str,
    data: dict[str, Any],
    verify_transcripts: bool,
    parent_transcript: Path | None,
) -> list[str]:
    """A ledger needs a strict Antigravity UUIDv4 and/or harness-tagged `review_evidence`."""
    sub_id = data.get("subagent_conversation_id")
    evidence = data.get("review_evidence")
    errors: list[str] = []
    if evidence is not None:
        errors.extend(_validate_review_evidence(evidence, verify_transcripts, parent_transcript))
        if not sub_id:
            return errors
    if verify_transcripts:
        return [*errors, *_verify_subagent_transcript(sub_id, parent_transcript)]
    if not _is_valid_subagent_id(sub_id):
        errors.append(f"{ledger_name} has invalid subagent_conversation_id (need Antigravity UUIDv4): {sub_id!r}")
    return errors


def _validate_ledger_entries(
    ledger_name: str, data: dict[str, Any], repo_root: Path, *, revision: str | None = None
) -> list[str]:
    """Validates findings and criteria against the checkout or one pinned commit."""
    errors: list[str] = []
    findings = data.get("findings", [])
    if isinstance(findings, list):
        for finding in findings:
            if isinstance(finding, dict):
                errors.extend(_verify_finding(finding, repo_root, revision=revision))

    criteria = data.get("acceptance_criteria", [])
    if not isinstance(criteria, list) or not criteria:
        errors.append(f"{ledger_name} must contain non-empty acceptance_criteria")
    else:
        for ac in criteria:
            if isinstance(ac, dict):
                errors.extend(_verify_acceptance_criterion(ac, repo_root, revision=revision))
    return errors


def _load_ledger(name: str, text: str, *, allow_seeded: bool) -> tuple[dict[str, Any] | None, list[str]]:
    """Parses a ledger and checks its phase; the data is None when nothing is left to validate."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, [f"Malformed JSON in {name}: {exc}"]
    if not isinstance(data, dict):
        return None, [f"Audit ledger {name} must be a JSON object"]

    phase = str(data.get("audit_phase") or "VERIFIED_COMPLETE").upper()
    if phase == "SEEDED_OPEN":
        return None, [] if allow_seeded else [f"{name} is still in `SEEDED_OPEN` phase"]
    if phase != "VERIFIED_COMPLETE":
        return None, [f"{name} has unknown audit_phase: {phase!r}"]
    return data, []


def _validate_ledger_at_pr_head(
    ledger_path: Path,
    repo_root: Path,
    revision: str,
    *,
    verify_transcripts: bool,
    parent_transcript: Path | None,
) -> list[str]:
    """Validates a ledger and its file-backed evidence from the pull request's pinned head commit."""
    rel = ledger_path.relative_to(repo_root).as_posix()
    raw_ledger = _read_revision_file(repo_root, revision, rel)
    if raw_ledger is None:
        return [f"Missing or unreadable issue audit ledger at pinned PR head: {rel}"]
    try:
        text = raw_ledger.decode("utf-8")
    except UnicodeDecodeError:
        return [f"Issue audit ledger at pinned PR head is not UTF-8: {rel}"]
    data, errors = _load_ledger(ledger_path.name, text, allow_seeded=False)
    if data is None:
        return errors
    transcript_errors = _validate_subagent_field(ledger_path.name, data, verify_transcripts, parent_transcript)
    if verify_transcripts and parent_transcript is None:
        transcript_errors.append("Cannot corroborate issue-audit reviewer without a parent transcript.")
    return [
        *transcript_errors,
        *_validate_ledger_entries(ledger_path.name, data, repo_root, revision=revision),
    ]


def _resolve_pr_head(repo_root: Path, pr_head: str | None) -> str:
    """Requires the supplied full object ID to resolve to that exact commit."""
    if not isinstance(pr_head, str) or not _COMMIT_SHA_RE.fullmatch(pr_head):
        raise _IndeterminateAuditRevision("PR head is missing or is not a full commit SHA")
    resolved = _git.run_git_stdout(
        repo_root, "rev-parse", "--verify", "--end-of-options", f"{pr_head}^{{commit}}", timeout=5
    )
    if resolved is None or resolved.strip().lower() != pr_head.lower():
        raise _IndeterminateAuditRevision(f"PR head {pr_head} is not available as a commit in this checkout")
    return resolved.strip()


def _pr_changed_ledgers(repo_root: Path, pr_head: str) -> set[str]:
    """Returns ledger paths changed between the checkout's merge base and the pinned PR head."""
    base = _find_default_merge_base(repo_root)
    if base is None:
        raise _IndeterminateAuditRevision("could not determine the checkout's merge base")
    diff = _git.run_git(repo_root, "diff", "--name-only", f"{base}...{pr_head}", "--", ".infigraph/reviews", timeout=5)
    if diff is None or diff.returncode != 0:
        raise _IndeterminateAuditRevision("could not determine which issue audit ledgers the PR changed")
    return set(diff.stdout.splitlines())


def validate_audit_ledger(
    ledger_path: Path,
    repo_root: Path,
    *,
    allow_seeded: bool,
    verify_transcripts: bool,
    parent_transcript: Path | None,
    pr_head: str | None = None,
) -> list[str]:
    """Validates one `.infigraph/reviews/issue_<N>_audit.json` ledger file, or its copy in commit `pr_head`."""
    if pr_head is not None:
        try:
            revision = _resolve_pr_head(repo_root, pr_head)
        except _IndeterminateAuditRevision as exc:
            return [f"Could not validate issue audit ledger at PR head: {exc}"]
        parent_log = Path(parent_transcript).resolve() if parent_transcript else None
        return _validate_ledger_at_pr_head(
            ledger_path,
            repo_root,
            revision,
            verify_transcripts=verify_transcripts,
            parent_transcript=parent_log,
        )

    if not ledger_path.is_file():
        return [f"Missing issue audit ledger: {ledger_path.relative_to(repo_root)}"]
    local_text = ledger_path.read_text(encoding="utf-8")
    data, errors = _load_ledger(ledger_path.name, local_text, allow_seeded=allow_seeded)
    if data is None:
        return errors

    return [
        *_validate_subagent_field(ledger_path.name, data, verify_transcripts, parent_transcript),
        *_validate_ledger_entries(ledger_path.name, data, repo_root),
    ]


def _find_default_merge_base(repo_root: Path) -> str | None:
    """Finds merge-base commit between HEAD and the repository's default branch, if any."""
    head_res = _git.run_git(repo_root, "rev-parse", "--abbrev-ref", "HEAD", timeout=5)
    if head_res is not None and head_res.returncode == 0 and head_res.stdout.strip() in {"main", "master"}:
        return "HEAD"
    for ref in ("main", "master", "origin/main", "origin/master"):
        res = _git.run_git(repo_root, "merge-base", "HEAD", ref, timeout=5)
        if res is not None and res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return None


def _is_ledger_dirty_or_branch_changed(repo_root: Path, ledger: Path) -> bool:
    """Returns True if ledger is untracked/modified in working tree or changed on current branch.

    Fails closed: if git cannot run, times out, or exits non-zero, the ledger is treated as changed so it is
    re-verified rather than skipped as a clean historical ledger.
    """
    rel = str(ledger.relative_to(repo_root))
    status = _git.run_git(repo_root, "status", "--porcelain", "--", rel, timeout=5)
    if status is None or status.returncode != 0 or status.stdout.strip():
        return True
    merge_base = _find_default_merge_base(repo_root)
    if not merge_base:
        return False
    diff = _git.run_git(repo_root, "diff", "--name-only", f"{merge_base}..HEAD", "--", rel, timeout=5)
    return diff is None or diff.returncode != 0 or bool(diff.stdout.strip())


def _read_ledger_phase(ledger: Path) -> str:
    """Reads `audit_phase` from a ledger file, returning `UNKNOWN` if unreadable."""
    try:
        data = json.loads(ledger.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("audit_phase") or "VERIFIED_COMPLETE").upper()
    except (OSError, json.JSONDecodeError):
        pass
    return "UNKNOWN"


def _is_active_ledger(repo_root: Path, ledger: Path) -> bool:
    """True unless the ledger is a historical one: committed, clean and `VERIFIED_COMPLETE`."""
    return _read_ledger_phase(ledger) != "VERIFIED_COMPLETE" or _is_ledger_dirty_or_branch_changed(repo_root, ledger)


def _ledgers_of_pr(
    repo_root: Path,
    ledgers: list[Path],
    changed_ledgers: set[str],
    closing_text: str,
    *,
    closes_issues: bool,
) -> tuple[list[Path], list[Path]]:
    """Returns `(local_candidates, pr_changed)` for a pull request with a determinate scope diff.

    `pr_changed` are the ledgers that the PR's commits add or modify. `local_candidates` are open local ledgers that
    can be the unfinished audit of this pull request: each one if it closes no issue, else those whose issue number is
    in `closing_text`.
    """
    pr_changed = [
        repo_root / rel for rel in sorted(changed_ledgers) if re.fullmatch(r"issue_\d+_audit\.json", Path(rel).name)
    ]
    named = {f"issue_{num}_audit.json" for num in re.findall(r"\d+", closing_text)}
    local_candidates = [
        ledger
        for ledger in ledgers
        if (not closes_issues or ledger.name in named) and _read_ledger_phase(ledger) != "VERIFIED_COMPLETE"
    ]
    return local_candidates, pr_changed


def _select_target_ledgers(
    repo_root: Path,
    issue_num: int | None,
    closed_ids: list[int],
    *,
    mode: str = "commit",
    pr_head: str | None = None,
    closing_text: str = "",
    pr_changed_ledgers: set[str] | None = None,
) -> list[Path]:
    """Picks ledgers to verify. Closing keywords add targets; in strict mode only `pr_head` narrows the full scan."""
    reviews_dir = repo_root / ".infigraph" / "reviews"
    if issue_num is not None:
        return [reviews_dir / f"issue_{issue_num}_audit.json"]
    closed = [reviews_dir / f"issue_{num}_audit.json" for num in closed_ids]
    if closed and mode != "strict":
        return closed
    ledgers = sorted(reviews_dir.glob("issue_*_audit.json"))
    pr_changed: list[Path] = []
    if pr_head is not None:
        if pr_changed_ledgers is None:
            raise _IndeterminateAuditRevision("the PR ledger scope was not established")
        ledgers, pr_changed = _ledgers_of_pr(
            repo_root, ledgers, pr_changed_ledgers, closing_text, closes_issues=bool(closed)
        )
    active = [ledger for ledger in ledgers if _is_active_ledger(repo_root, ledger)]
    return list(dict.fromkeys([*active, *pr_changed, *closed]))


def _validate_selected_ledgers(
    targets: list[Path],
    repo_root: Path,
    *,
    allow_seeded: bool,
    verify_transcripts: bool,
    transcript_path: str | Path | None,
    pr_head: str | None,
) -> list[str]:
    parent_log = Path(transcript_path).resolve() if transcript_path else None
    errors: list[str] = []
    for ledger in targets:
        if pr_head is not None:
            errors.extend(
                _validate_ledger_at_pr_head(
                    ledger,
                    repo_root,
                    pr_head,
                    verify_transcripts=verify_transcripts,
                    parent_transcript=parent_log,
                )
            )
        else:
            errors.extend(
                validate_audit_ledger(
                    ledger,
                    repo_root,
                    allow_seeded=allow_seeded,
                    verify_transcripts=verify_transcripts,
                    parent_transcript=parent_log,
                )
            )
    return errors


def _prepare_pr_scope(repo_root: Path, pr_head: str | None) -> tuple[str | None, set[str] | None, str | None]:
    if pr_head is None:
        return None, None, None
    try:
        resolved = _resolve_pr_head(repo_root, pr_head)
        return resolved, _pr_changed_ledgers(repo_root, resolved), None
    except _IndeterminateAuditRevision as exc:
        return None, None, str(exc)


@overload
def verify_issue_audits(
    cwd: str | Path | None = None,
    *,
    issue_num: int | None = None,
    mode: Literal["commit"] = ...,
    closing_text: str,
    transcript_path: str | Path | None = None,
    verify_transcripts: bool = True,
    extra_staged_paths: list[str] | None = None,
) -> tuple[bool, str]: ...


@overload
def verify_issue_audits(
    cwd: str | Path | None = None,
    *,
    issue_num: int | None = None,
    mode: Literal["strict"],
    closing_text: str = "",
    transcript_path: str | Path | None = None,
    verify_transcripts: bool = True,
    extra_staged_paths: list[str] | None = None,
    pr_head: str | None = None,
) -> tuple[bool, str]: ...


def verify_issue_audits(
    cwd: str | Path | None = None,
    *,
    issue_num: int | None = None,
    mode: str = "commit",
    closing_text: str = "",
    transcript_path: str | Path | None = None,
    verify_transcripts: bool = True,
    extra_staged_paths: list[str] | None = None,
    pr_head: str | None = None,
) -> tuple[bool, str]:
    """Enforces `.infigraph/reviews/issue_<N>_audit.json` completeness per 3-rule activation.

    `closing_text` is any text that may carry GitHub closing keywords (a commit message, a PR body, or both).
    Its `Closes|Fixes|Resolves #<N>` references add target ledgers, and in `commit` mode it also carries the
    `Gate-3-Red: true` bootstrap marker. In `strict` mode, `pr_head` narrows validation to the ledgers of that PR.

    `pr_head` (`strict` mode only) is the full head commit SHA of one pull request whose text is in `closing_text`.
    The commit and ledger scope must be resolved. Each selected ledger and its file-backed evidence are read from that
    commit; an indeterminate revision or missing file blocks verification.
    """
    repo_root = _resolve_repo_root(cwd)
    if pr_head is not None and mode != "strict":
        return False, "A pinned PR head can only be used for strict issue-audit verification."
    closed_ids = extract_closed_issue_numbers(closing_text)
    existing_ledgers = sorted((repo_root / ".infigraph" / "reviews").glob("issue_*_audit.json"))

    if mode != "strict" and issue_num is None and not existing_ledgers and not closed_ids:
        return True, f"Repository {repo_root.name} is not opted in to issue audits."

    staged: list[str] = []
    if mode == "commit":
        git_staged = _git_files(repo_root, staged_only=True)
        if git_staged is None:
            return False, "Could not list staged files (git failed); refusing to treat unknown state as passing."
        staged = sorted(set(git_staged) | set(extra_staged_paths or []))
    if mode == "commit" and not closed_ids and ("Gate-3-Red: true" in closing_text or is_bootstrap_only_paths(staged)):
        return True, "Bootstrap / Gate-3-Red commit allowed without closing issue audits."

    allow_seeded = mode == "commit" and not closed_ids and issue_num is None
    resolved_pr_head, pr_changed_ledgers, scope_error = _prepare_pr_scope(repo_root, pr_head)
    if scope_error is not None:
        return False, f"Could not establish the pinned PR head and issue-audit scope: {scope_error}"

    targets = _select_target_ledgers(
        repo_root,
        issue_num,
        closed_ids,
        mode=mode,
        pr_head=resolved_pr_head,
        closing_text=closing_text,
        pr_changed_ledgers=pr_changed_ledgers,
    )
    if not targets:
        if existing_ledgers and issue_num is None and not closed_ids:
            return True, "All active issue audit ledgers verified (clean historical ledgers skipped)."
        return False, "Strict issue audit enabled, but no .infigraph/reviews/issue_<N>_audit.json files found."

    all_errors = _validate_selected_ledgers(
        targets,
        repo_root,
        allow_seeded=allow_seeded,
        verify_transcripts=verify_transcripts,
        transcript_path=transcript_path,
        pr_head=resolved_pr_head,
    )
    if all_errors:
        return False, "Issue completion audit failed:\n" + "\n".join(f"  - {e}" for e in all_errors)
    return True, f"Verified {len(targets)} issue audit ledger(s) cleanly."


def _session_commit_files(repo_root: Path, conv_id: str) -> list[str] | None:
    """Lists files touched in recent commits carrying an Antigravity/Claude/External session trailer.

    Returns None when git cannot run, times out, or exits non-zero, so callers can fail closed on unknown state.
    """
    if not conv_id or not SESSION_ID_SAFE_RE.fullmatch(conv_id):
        return []
    merge_base = _find_default_merge_base(repo_root)
    commit_range = f"{merge_base}..HEAD" if merge_base and merge_base != "HEAD" else "HEAD"
    res = _git.run_git(
        repo_root,
        "log",
        "-n",
        "20",
        "--extended-regexp",
        f"--grep=({SESSION_TRAILER_ALTERNATION})-Session-ID: {conv_id}",
        "--name-only",
        "--format=",
        commit_range,
        timeout=10,
    )
    if res is None or res.returncode != 0:
        return None
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def handle_stop_hook(stdin_text: str | None = None, harness: str | None = None) -> dict[str, Any]:
    """Stop hook reminding once if session commits leave SEEDED_OPEN/failing audits.

    Accepts Antigravity payloads (`conversationId`, `continuationActive`, `transcriptPath`, replies `continue`) and
    Claude Code payloads (`session_id`, `stop_hook_active`, `transcript_path`, replies `block`).
    """
    raw = stdin_text if stdin_text is not None else sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict) or payload.get("continuationActive") or payload.get("stop_hook_active"):
        return {}

    is_claude = payload_is_claude(payload, harness)
    conv_id = str(payload.get("conversationId") or payload.get("session_id") or "").strip()
    raw_cwd = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
    if not raw_cwd:
        return {}
    repo_root = _resolve_repo_root(str(raw_cwd))
    committed_files = _session_commit_files(repo_root, conv_id)
    # None means git failed: fail closed and fall through to the audit check instead of assuming no commits.
    if committed_files is not None and (not committed_files or is_bootstrap_only_paths(committed_files)):
        return {}

    ledgers = sorted((repo_root / ".infigraph" / "reviews").glob("issue_*_audit.json"))
    if not ledgers:
        return {}
    transcript = payload.get("transcriptPath") or payload.get("transcript_path")
    passed, detail = verify_issue_audits(
        repo_root,
        mode="strict",
        transcript_path=str(transcript) if transcript else None,
        verify_transcripts=True,
    )
    if passed:
        return {}
    return {
        "decision": "block" if is_claude else "continue",
        "reason": f"[ANTIGRAVITY STOP GUARD]\nSession {conv_id} made production commits while issue audits remain incomplete:\n{detail}",
    }
