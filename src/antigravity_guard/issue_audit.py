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


def _verify_criterion_claim(ac: dict[str, Any]) -> list[str]:
    """Validates what a ledger says about a criterion, without the repository files: IMPLEMENTED, with an artifact."""
    ac_id = ac.get("id", "AC")
    status = str(ac.get("status") or "").upper()
    if status != "IMPLEMENTED":
        return [f"Acceptance criterion {ac_id} is not IMPLEMENTED (status={status!r})"]
    if not str(ac.get("artifact") or "").strip():
        return [f"AC {ac_id} is IMPLEMENTED but names no artifact to verify"]
    return []


def _verify_acceptance_criterion(ac: dict[str, Any], repo_root: Path) -> list[str]:
    """Validates every acceptance criterion is IMPLEMENTED with fresh hash and existing AST symbols."""
    claim_errors = _verify_criterion_claim(ac)
    if claim_errors:
        return claim_errors
    ac_id = ac.get("id", "AC")
    rel_artifact = str(ac["artifact"]).strip()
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


def _validate_ledger_entries(
    ledger_name: str, data: dict[str, Any], repo_root: Path, *, claims_only: bool = False
) -> list[str]:
    """Validates findings and criteria; `claims_only` skips every check that reads repository files."""
    errors: list[str] = []
    findings = data.get("findings", [])
    if isinstance(findings, list):
        for finding in findings:
            if isinstance(finding, dict):
                checked = {**finding, "regression_test": ""} if claims_only else finding
                errors.extend(_verify_finding(checked, repo_root))

    criteria = data.get("acceptance_criteria", [])
    if not isinstance(criteria, list) or not criteria:
        errors.append(f"{ledger_name} must contain non-empty acceptance_criteria")
    else:
        for ac in criteria:
            if isinstance(ac, dict):
                errors.extend(
                    _verify_criterion_claim(ac) if claims_only else _verify_acceptance_criterion(ac, repo_root)
                )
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


def _validate_committed_ledger(ledger_path: Path, repo_root: Path, pr_head: str | None) -> list[str]:
    """Validates a ledger from `pr_head`, the head commit of a pull request.

    The checkout does not hold the pull request's files, so the checks that read files or transcripts are left out.
    """
    rel = ledger_path.relative_to(repo_root).as_posix()
    text = _git.run_git_stdout(repo_root, "show", f"{pr_head}:{rel}") if pr_head else None
    if text is None:
        return [f"Missing issue audit ledger: {rel}"]
    data, errors = _load_ledger(ledger_path.name, text, allow_seeded=False)
    if data is None:
        return errors
    return [
        *_validate_subagent_field(ledger_path.name, data, False, None),
        *_validate_ledger_entries(ledger_path.name, data, repo_root, claims_only=True),
    ]


def _pr_changed_ledgers(repo_root: Path, pr_head: str, rel: str = ".infigraph/reviews") -> set[str] | None:
    """Returns ledger paths changed between the default merge-base and `pr_head`, or `None` if git cannot run."""
    base = _find_default_merge_base(repo_root) or "HEAD"
    diff = _git.run_git(repo_root, "diff", "--name-only", f"{base}...{pr_head}", "--", rel, timeout=5)
    if diff is None:
        return None
    return set(diff.stdout.splitlines()) if diff.returncode == 0 else set()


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
    if not ledger_path.is_file():
        return _validate_committed_ledger(ledger_path, repo_root, pr_head)
    local_text = ledger_path.read_text(encoding="utf-8")
    if pr_head is not None:
        rel = ledger_path.relative_to(repo_root).as_posix()
        if _pr_changed_ledgers(repo_root, pr_head, rel):
            committed_text = _git.run_git_stdout(repo_root, "show", f"{pr_head}:{rel}")
            if committed_text is not None and committed_text != local_text:
                return _validate_committed_ledger(ledger_path, repo_root, pr_head)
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
    repo_root: Path, ledgers: list[Path], pr_head: str, closing_text: str, *, closes_issues: bool
) -> tuple[list[Path], list[Path]]:
    """Returns `(local_candidates, pr_changed)` for the pull request with head commit `pr_head`.

    `pr_changed` are the ledgers that the PR's commits add or modify (even if absent or clean/`VERIFIED_COMPLETE` on
    local disk). `local_candidates` are local open ledgers that can be the unfinished audit of this pull request: each
    one if it closes no issue, else those whose issue number is in `closing_text`. A `pr_head` that is not in the
    local object store changes no ledger here; a git call that cannot run keeps every local ledger.
    """
    changed = _pr_changed_ledgers(repo_root, pr_head)
    if changed is None:
        return ledgers, []
    pr_changed = [repo_root / rel for rel in sorted(changed) if re.fullmatch(r"issue_\d+_audit\.json", Path(rel).name)]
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
        ledgers, pr_changed = _ledgers_of_pr(repo_root, ledgers, pr_head, closing_text, closes_issues=bool(closed))
    active = [ledger for ledger in ledgers if _is_active_ledger(repo_root, ledger)]
    return list(dict.fromkeys([*active, *pr_changed, *closed]))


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
    `Gate-3-Red: true` bootstrap marker. In `strict` mode it never narrows the full active-ledger scan.

    `pr_head` (`strict` mode only) is the head commit of one pull request whose text is in `closing_text`. It limits
    the scan to the ledgers of that pull request: see `_ledgers_of_pr`. A closed issue's ledger that is not in the
    checkout is then read from that commit.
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
    targets = _select_target_ledgers(
        repo_root, issue_num, closed_ids, mode=mode, pr_head=pr_head, closing_text=closing_text
    )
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
                pr_head=pr_head,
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
