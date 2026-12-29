"""Adversarial issue completion audit verification and Stop hook gate."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import re
import sys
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
_BOOTSTRAP_PREFIXES = ("tests/", ".infigraph/", "docs/", "references/")
_BOOTSTRAP_FILES = frozenset(
    {".github/required-skills.json", ".github/labeler.yml", "AGENTS.md", "README.md", "SKILL.md", "CONTRIBUTING.md"}
)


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


_COMMIT_SEP, _FIELD_SEP = "\x1e", "\x1f"
_SQUASH_PR_RE = re.compile(r"\(#(\d+)\)$")


def _is_reverted(repo_dir: str | Path, ref: str, sha: str, subject: str, timeout: int) -> bool:
    """True when a commit on `ref` after `sha` reverts `sha`, or reverts the PR that `subject` names as `(#<PR>)`."""
    patterns = [f"This reverts commit {sha}"]
    pr = _SQUASH_PR_RE.search(subject)
    if pr:
        patterns.append(f"Reverts [^ ]*#{pr.group(1)}([^0-9]|$)")
    args = ["--extended-regexp", f"--grep={'|'.join(patterns)}", "-n", "1", "--format=%H", f"{sha}..{ref}", "--"]
    return bool((_git.run_git_stdout(repo_dir, "log", *args, timeout=timeout) or "").strip())


def find_closing_commits(repo_dir: str | Path, issue_nums: list[int], ref: str, *, timeout: int = 5) -> dict[int, str]:
    """Maps issue numbers to the newest commit on the local `ref` that closes them, as `<short sha> <subject>`.

    Only a Closing Keyword counts, so `Refs #<N>` and `Part of #<N>` do not match. Reverted commits do not count.
    Reads local history only. An unknown `ref` or a failed git call gives no matches.
    """
    found: dict[int, str] = {}
    if not issue_nums:
        return found
    numbers = "|".join(str(int(num)) for num in issue_nums)
    grep = f"--grep=#({numbers})([^0-9]|$)"
    fmt = f"--format=%H{_FIELD_SEP}%s{_FIELD_SEP}%B{_COMMIT_SEP}"
    args = ("log", "--extended-regexp", grep, fmt, ref, "--")
    log = _git.run_git_stdout(repo_dir, *args, timeout=timeout, errors="replace")
    for entry in (log or "").split(_COMMIT_SEP):
        sha, _, rest = entry.strip().partition(_FIELD_SEP)
        subject, _, message = rest.partition(_FIELD_SEP)
        closed = [n for n in extract_closed_issue_numbers(message) if n in issue_nums and n not in found]
        if closed and not subject.startswith('Revert "') and not _is_reverted(repo_dir, ref, sha, subject, timeout):
            found.update(dict.fromkeys(closed, f"{sha[:8]} {subject}"))
    return found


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


def _python_ast_has_symbol(py_file: Path, symbol: str) -> bool:
    """Checks via Python AST whether top-level function, class, or Class.method exists."""
    try:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=py_file.name)
    except (OSError, SyntaxError):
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


def _symbol_exists_in_repo(repo_root: Path, rel_artifact: str, symbol: str) -> bool:
    """Checks symbol presence using AST for `.py` files and bounded regex/substring otherwise."""
    target = (repo_root.resolve() / rel_artifact).resolve()
    if not target.is_relative_to(repo_root.resolve()) or not target.is_file():
        return False
    if target.suffix == ".py":
        return _python_ast_has_symbol(target, symbol)
    return symbol in target.read_text(encoding="utf-8", errors="ignore")


def _verify_regression_test(repo_root: Path, test_ref: str) -> bool:
    """Verifies a `file.py::test_name` or `test_name` regression test exists via Python AST."""
    if "::" in test_ref:
        rel_path, fn_name = test_ref.split("::", 1)
        return _symbol_exists_in_repo(repo_root, rel_path, fn_name)
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return False
    return any(_python_ast_has_symbol(py_file, test_ref) for py_file in tests_dir.rglob("*.py"))


def _verify_finding(finding: dict[str, Any], repo_root: Path) -> list[str]:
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
    if reg_test and not _verify_regression_test(repo_root, reg_test):
        errors.append(f"VERIFIED finding {fid} regression test not found in AST: {reg_test}")
    return errors


def _verify_acceptance_criterion(ac: dict[str, Any], repo_root: Path) -> list[str]:
    """Validates every acceptance criterion is IMPLEMENTED with fresh hash and existing AST symbols."""
    ac_id = ac.get("id", "AC")
    status = str(ac.get("status") or "").upper()
    if status != "IMPLEMENTED":
        return [f"Acceptance criterion {ac_id} is not IMPLEMENTED (status={status!r})"]

    rel_artifact = str(ac.get("artifact") or "").strip()
    if not rel_artifact:
        return [f"AC {ac_id} is IMPLEMENTED but names no artifact to verify"]
    artifact = (repo_root.resolve() / rel_artifact).resolve()
    if not artifact.is_relative_to(repo_root.resolve()) or not artifact.is_file():
        return [f"AC {ac_id} references missing artifact: {rel_artifact}"]

    errors: list[str] = []
    expected_sha = str(ac.get("artifact_sha256") or "").strip()
    if expected_sha:
        actual_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            errors.append(
                f"AC {ac_id} stale artifact_sha256 for {rel_artifact}: expected {actual_sha}, got {expected_sha}"
            )
    for sym in ac.get("symbols", []):
        if not _symbol_exists_in_repo(repo_root, rel_artifact, str(sym)):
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


def _validate_ledger_entries(ledger_name: str, data: dict[str, Any], repo_root: Path) -> list[str]:
    errors: list[str] = []
    findings = data.get("findings", [])
    if isinstance(findings, list):
        for finding in findings:
            if isinstance(finding, dict):
                errors.extend(_verify_finding(finding, repo_root))

    criteria = data.get("acceptance_criteria", [])
    if not isinstance(criteria, list) or not criteria:
        errors.append(f"{ledger_name} must contain non-empty acceptance_criteria")
    else:
        for ac in criteria:
            if isinstance(ac, dict):
                errors.extend(_verify_acceptance_criterion(ac, repo_root))
    return errors


def validate_audit_ledger(
    ledger_path: Path,
    repo_root: Path,
    *,
    allow_seeded: bool,
    verify_transcripts: bool,
    parent_transcript: Path | None,
) -> list[str]:
    """Validates one `.infigraph/reviews/issue_<N>_audit.json` ledger file."""
    if not ledger_path.is_file():
        return [f"Missing issue audit ledger: {ledger_path.relative_to(repo_root)}"]
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"Malformed JSON in {ledger_path.name}: {exc}"]
    if not isinstance(data, dict):
        return [f"Audit ledger {ledger_path.name} must be a JSON object"]

    phase = str(data.get("audit_phase") or "VERIFIED_COMPLETE").upper()
    if phase == "SEEDED_OPEN":
        return [] if allow_seeded else [f"{ledger_path.name} is still in `SEEDED_OPEN` phase"]
    if phase != "VERIFIED_COMPLETE":
        return [f"{ledger_path.name} has unknown audit_phase: {phase!r}"]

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


def _select_target_ledgers(
    repo_root: Path, issue_num: int | None, closed_ids: list[int], *, mode: str = "commit"
) -> list[Path]:
    """Picks ledgers to verify. Closing keywords add targets; in strict mode they never narrow the full scan."""
    reviews_dir = repo_root / ".infigraph" / "reviews"
    if issue_num is not None:
        return [reviews_dir / f"issue_{issue_num}_audit.json"]
    closed = [reviews_dir / f"issue_{num}_audit.json" for num in closed_ids]
    if closed and mode != "strict":
        return closed
    active = (
        [
            ledger
            for ledger in sorted(reviews_dir.glob("issue_*_audit.json"))
            if _read_ledger_phase(ledger) != "VERIFIED_COMPLETE"
            or _is_ledger_dirty_or_branch_changed(repo_root, ledger)
        ]
        if reviews_dir.is_dir()
        else []
    )
    return list(dict.fromkeys([*active, *closed]))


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
) -> tuple[bool, str]:
    """Enforces `.infigraph/reviews/issue_<N>_audit.json` completeness per 3-rule activation.

    `closing_text` is any text that may carry GitHub closing keywords (a commit message, a PR body, or both).
    Its `Closes|Fixes|Resolves #<N>` references add target ledgers, and in `commit` mode it also carries the
    `Gate-3-Red: true` bootstrap marker. In `strict` mode it never narrows the full active-ledger scan.
    """
    repo_root = _resolve_repo_root(cwd)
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
    targets = _select_target_ledgers(repo_root, issue_num, closed_ids, mode=mode)
    if not targets:
        if existing_ledgers and issue_num is None and not closed_ids:
            return True, "All active issue audit ledgers verified (clean historical ledgers skipped)."
        return False, "Strict issue audit enabled, but no .infigraph/reviews/issue_<N>_audit.json files found."

    parent_log = Path(transcript_path).resolve() if transcript_path else None
    all_errors: list[str] = []
    for ledger in targets:
        all_errors.extend(
            validate_audit_ledger(
                ledger,
                repo_root,
                allow_seeded=allow_seeded,
                verify_transcripts=verify_transcripts,
                parent_transcript=parent_log,
            )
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
