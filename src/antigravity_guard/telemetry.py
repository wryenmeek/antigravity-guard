"""Token protobuf decoding, SQLite extraction, and PR telemetry verification/reporting."""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from antigravity_guard import claude_usage, skill_receipts

RECEIPT_START = "<!-- ANTIGRAVITY-TELEMETRY-RECEIPT-START"
RECEIPT_END = "ANTIGRAVITY-TELEMETRY-RECEIPT-END -->"
DEFAULT_TIMEOUT_SEC = 60


class ClaudeSpend(NamedTuple):
    """Estimated Claude Code session spend paired with the price source that produced it."""

    estimates: list[dict[str, Any]]
    price_source: str


_METADATA_SQL = "SELECT idx, data FROM gen_metadata ORDER BY idx"
_STEPS_SQL = "SELECT idx, metadata FROM steps ORDER BY idx"
_SESSION_ID_RE = re.compile(r"Antigravity-Session-ID:\s*([a-f0-9\-]{36})", re.IGNORECASE)
_EXTERNAL_SESSION_RE = re.compile(
    r"^(?P<prefix>Claude|External)-Session-ID:\s*(?P<sid>[a-zA-Z0-9._\-]{4,128})(?:\s+\((?P<tool>[^)]+)\))?",
    re.IGNORECASE | re.MULTILINE,
)
_UUID_SAFE_RE = re.compile(r"^[a-f0-9\-]{8,64}$", re.IGNORECASE)
_DEFAULT_CONV_DIRS = (
    "~/.gemini/antigravity/conversations",
    "~/.gemini/antigravity-ide/conversations",
    "~/.gemini/antigravity-cli/conversations",
)
_DEFAULT_BRAIN_DIRS = (
    "~/.gemini/antigravity/brain",
    "~/.gemini/antigravity-ide/brain",
    "~/.gemini/antigravity-cli/brain",
)
_MAX_INDIVIDUAL_CHILD_ROWS = 8


def _cli_mod() -> Any:
    """Resolves `antigravity_guard.cli` dynamically so `@patch.object` on CLI aliases intercepts calls."""
    return importlib.import_module("antigravity_guard.cli")


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    """Reads one base-128 protobuf varint starting at offset."""
    value = 0
    shift = 0
    pos = offset
    limit = len(data)
    while pos < limit:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            break
        shift += 7
    return value, pos


def _append_wire_field(fields: dict[int, Any], field_num: int, val: bytes) -> None:
    """Stores repeated length-delimited fields as lists while keeping single fields scalar."""
    if field_num not in fields:
        fields[field_num] = val
        return
    if not isinstance(fields[field_num], list):
        fields[field_num] = [fields[field_num]]
    fields[field_num].append(val)


def parse_varints(data: bytes) -> dict[int, Any]:
    """Decodes top-level varint and length-delimited protobuf wire fields."""
    pos = 0
    fields: dict[int, Any] = {}
    limit = len(data)
    while pos < limit:
        tag, pos = _read_varint(data, pos)
        field_num = tag >> 3
        wire_type = tag & 0x7
        if wire_type == 0:
            fields[field_num], pos = _read_varint(data, pos)
        elif wire_type == 2:
            length, pos = _read_varint(data, pos)
            val = data[pos : pos + length]
            pos += length
            _append_wire_field(fields, field_num, val)
        elif wire_type in {1, 5}:
            pos += 8 if wire_type == 1 else 4
        else:
            break
    return fields


def _find_conversation_db(cid: str, conv_dirs: tuple[str, ...] | None = None) -> Path | None:
    """Locates the SQLite conversation database for a validated session ID."""
    clean_cid = cid.strip()
    if not _UUID_SAFE_RE.match(clean_cid):
        return None
    dirs = conv_dirs or _DEFAULT_CONV_DIRS
    for raw_dir in dirs:
        candidate = Path(os.path.expanduser(raw_dir)) / f"{clean_cid}.db"
        if candidate.is_file():
            return candidate
    return None


def _fetch_metadata_rows(db_path: Path) -> list[tuple[Any, bytes]] | None:
    """Reads protobuf blobs from gen_metadata using a read-only SQLite connection."""
    try:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            cursor = conn.cursor()
            cursor.execute(_METADATA_SQL)
            return list(cursor.fetchall())
    except sqlite3.Error as exc:
        sys.stderr.write(f"Warning: Failed to read {db_path}: {exc}\n")
        return None


def _decode_row_metrics(blob: bytes) -> tuple[int, int, int, int, str | None]:
    """Extracts token counts and optional model name from a single protobuf row."""
    top = parse_varints(blob)
    f1 = top.get(1)
    if not isinstance(f1, bytes):
        return 0, 0, 0, 0, None
    f1_fields = parse_varints(f1)
    model_raw = f1_fields.get(19)
    model = model_raw.decode("utf-8", errors="ignore") if isinstance(model_raw, bytes) else None
    f4 = f1_fields.get(4)
    if not isinstance(f4, bytes):
        return 0, 0, 0, 0, model
    f4_fields = parse_varints(f4)
    return (
        int(f4_fields.get(2, 0)),
        int(f4_fields.get(5, 0)),
        int(f4_fields.get(9, 0)),
        int(f4_fields.get(10, 0)),
        model,
    )


def get_session_telemetry(cid: str, conv_dirs: tuple[str, ...] | None = None) -> dict[str, Any] | None:
    """Extracts exact cached/uncached/thought/candidate token metrics from a session SQLite DB."""
    db_path = _find_conversation_db(cid, conv_dirs=conv_dirs)
    if db_path is None:
        return None
    rows = _fetch_metadata_rows(db_path)
    if rows is None:
        return None

    uncached = cached = thoughts = candidates = 0
    model_name = "gemini-3.8-flash-tiered"
    for _idx, data in rows:
        if not isinstance(data, bytes):
            continue
        u, c, th, ca, row_model = _decode_row_metrics(data)
        uncached += u
        cached += c
        thoughts += th
        candidates += ca
        if row_model:
            model_name = row_model

    output_total = thoughts + candidates
    gross_context = uncached + cached + output_total
    billed_75 = uncached + round(0.25 * cached) + output_total
    return {
        "cid": cid,
        "turns": len(rows),
        "model": model_name,
        "uncached_prompt": uncached,
        "cached_prompt": cached,
        "thoughts": thoughts,
        "candidates": candidates,
        "output_total": output_total,
        "gross_context": gross_context,
        "billed_tokens_75": billed_75,
    }


def calc_usd_cost(uncached: int, cached: int, output: int) -> float:
    """Gemini 3.8 Flash pricing: $0.30/M input, $0.075/M cached input, $1.20/M output."""
    return (uncached * 0.30 / 1_000_000) + (cached * 0.075 / 1_000_000) + (output * 1.20 / 1_000_000)


def extract_session_ids_from_text(text: str) -> list[str]:
    """Extracts unique lowercase `Antigravity-Session-ID: <UUID>` trailers in appearance order."""
    seen: set[str] = set()
    result: list[str] = []
    for raw_match in _SESSION_ID_RE.findall(text):
        lower = raw_match.lower()
        if lower not in seen:
            seen.add(lower)
            result.append(lower)
    return result


def extract_external_sessions_from_text(text: str) -> list[tuple[str, str]]:
    """Extracts unique `(session_id, source_tool)` pairs from `Claude-Session-ID:` / `External-Session-ID:` trailers."""
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for match in _EXTERNAL_SESSION_RE.finditer(text):
        sid = match.group("sid").strip().lower()
        if sid in seen:
            continue
        seen.add(sid)
        prefix = match.group("prefix").lower()
        explicit_tool = (match.group("tool") or "").strip()
        tool = explicit_tool or ("Claude Code" if prefix == "claude" else "External")
        result.append((sid, tool))
    return result


def commit_message_text(commit: dict[str, Any]) -> str:
    """Full message (headline and body) of a commit object from `gh pr view --json commits`."""
    return f"{commit.get('messageHeadline', '')}\n{commit.get('messageBody', '')}"


def _collect_pr_sessions(commits: list[dict[str, Any]]) -> tuple[list[tuple[str, str]], set[str]]:
    """Collects (short_sha, session_id) pairs and the unique session ID set from PR commits."""
    committed_sessions: list[tuple[str, str]] = []
    all_cids: set[str] = set()
    for commit in commits:
        sha = str(commit.get("oid", ""))[:8]
        msg = commit_message_text(commit)
        for cid in extract_session_ids_from_text(msg):
            committed_sessions.append((sha, cid))
            all_cids.add(cid)
    return committed_sessions, all_cids


def _collect_external_sessions(commits: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Collects external-tool session attestations (`sha`, `session_id`, `tool`) from PR commits."""
    entries: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for commit in commits:
        sha = str(commit.get("oid", ""))[:8]
        msg = commit_message_text(commit)
        for sid, tool in extract_external_sessions_from_text(msg):
            key = (sha, sid)
            if key not in seen:
                seen.add(key)
                entries.append({"sha": sha, "session_id": sid, "tool": tool})
    return entries


def _is_trusted_receipt_comment(comment: Any) -> bool:
    """Checks whether a PR comment was authored by a trusted collaborator or GitHub Actions bot."""
    if not isinstance(comment, dict):
        return True
    association = str(comment.get("authorAssociation") or "").upper()
    author_obj = comment.get("author") or {}
    author = str(author_obj.get("login", "")) if isinstance(author_obj, dict) else ""
    return association in {"OWNER", "MEMBER", "COLLABORATOR"} or author in {
        "github-actions",
        "github-actions[bot]",
    }


def _extract_receipt_from_comments(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Returns the most recent authenticated JSON telemetry receipt from PR comments."""
    pattern = re.compile(re.escape(RECEIPT_START) + r"\s*(\{.*\})\s*" + re.escape(RECEIPT_END), re.DOTALL)
    for comment in reversed(comments):
        if not _is_trusted_receipt_comment(comment):
            continue
        body = comment.get("body", "") if isinstance(comment, dict) else str(comment)
        match = pattern.search(body)
        if not match:
            continue
        with contextlib.suppress(json.JSONDecodeError, TypeError, ValueError):
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict) and "covered_session_ids" in parsed:
                return parsed
    return None


def _format_unresolved_threads_error(pr_num: int, unresolved: list[dict[str, Any]]) -> str:
    """Formats the fail-closed error report for open PR review conversation threads."""
    details = "\n".join(
        f"  - [{t.get('author')}] Thread {t.get('id')}: {t.get('url')}\n"
        f'    "{str(t.get("body", "")).replace(chr(10), " ")[:80]}..."'
        for t in unresolved
    )
    return (
        f"[ANTIGRAVITY MERGE GUARD FAILED: UNRESOLVED REVIEW COMMENTS]\n"
        f"PR #{pr_num} has {len(unresolved)} open unresolved review comment thread(s)!\n"
        f"{details}\n"
        f"Action Required: Resolve all review conversation threads on GitHub before merging."
    )


MISSING_REPORT_MARKER = "[ANTIGRAVITY MERGE GUARD FAILED: MISSING TELEMETRY REPORT]"


def is_missing_report(message: str) -> bool:
    """True when verification failed only because no Telemetry Report comment exists on the PR yet."""
    return message.startswith(MISSING_REPORT_MARKER)


def _evaluate_receipt_coverage(
    pr_num: int,
    commits: list[dict[str, Any]],
    all_committed_cids: set[str],
    committed_sessions: list[tuple[str, str]],
    receipt_data: dict[str, Any] | None,
    head_sha: str | None,
    external_cids: set[str] | None = None,
) -> tuple[bool, str, dict[str, Any] | None, str | None]:
    """Validates committed Antigravity and external session coverage against the PR receipt payload."""
    ext_cids = external_cids or set()
    if not all_committed_cids and not ext_cids:
        if receipt_data:
            billed = receipt_data.get("total_billed_tokens", 0)
            return (
                True,
                f"[ANTIGRAVITY MERGE GUARD PASSED]\nPR #{pr_num} verified via Antigravity telemetry receipt (Billed: {billed:,}).",
                receipt_data,
                head_sha,
            )
        return True, f"No Antigravity session commits detected on PR #{pr_num}; guard passed.", None, head_sha

    if not receipt_data:
        err = (
            f"{MISSING_REPORT_MARKER}\n"
            f"PR #{pr_num} contains {len(all_committed_cids)} Antigravity session(s) across {len(committed_sessions)} commit(s),\n"
            f"but NO authenticated Antigravity Telemetry Report comment was found on the PR.\n"
            f"Committed Sessions: {sorted(all_committed_cids)}\n"
            f"Action Required: Run 'antigravity-guard post --pr {pr_num}' (or 'antigravity-telemetry post --pr {pr_num}') to post verified telemetry."
        )
        return False, err, None, head_sha

    covered_cids = {str(cid).lower() for cid in (receipt_data.get("covered_session_ids") or [])}
    covered_ext = {str(cid).lower() for cid in (receipt_data.get("external_session_ids") or [])}
    missing_cids = all_committed_cids - covered_cids
    missing_ext = ext_cids - covered_ext
    if missing_cids or missing_ext:
        err = (
            f"[ANTIGRAVITY MERGE GUARD FAILED: INCOMPLETE SESSION PROVENANCE]\n"
            f"PR #{pr_num} has commits with Session IDs that are NOT included in the PR telemetry report!\n"
            f"Missing Session IDs: {sorted(missing_cids | missing_ext)}\n"
            f"Covered Session IDs in Report: {sorted(covered_cids | covered_ext)}\n"
            f"Action Required: Re-run 'antigravity-guard post --pr {pr_num}' to aggregate all sessions."
        )
        return False, err, receipt_data, head_sha

    billed = receipt_data.get("total_billed_tokens", 0)
    cache_pct = receipt_data.get("cache_hit_pct", 0)
    msg = (
        f"[ANTIGRAVITY MERGE GUARD PASSED]\n"
        f"All {len(all_committed_cids | ext_cids)} committed session IDs verified across {len(commits)} PR commits.\n"
        f"Billed Tokens: {billed:,} | Cache Hit: {cache_pct}%"
    )
    return True, msg, receipt_data, head_sha


def verify_pr_telemetry(
    pr_num: int,
    repo: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
    check_comments: bool = True,
) -> tuple[bool, str, dict[str, Any] | None, str | None]:
    """Validates PR review resolution and 100% Antigravity + external session provenance coverage."""
    cli = _cli_mod()
    try:
        commits, head_sha = cli.get_all_pr_commits_and_head(pr_num, repo, timeout=timeout)
    except Exception as exc:
        return False, f"Could not inspect PR commits: {exc}", None, None

    if check_comments:
        try:
            unresolved = cli.get_unresolved_review_threads(pr_num, repo=repo, timeout=timeout)
        except Exception as exc:
            return False, f"Could not inspect PR review threads: {exc}", None, head_sha
        if unresolved:
            return False, _format_unresolved_threads_error(pr_num, unresolved), None, head_sha

    committed_sessions, all_cids = _collect_pr_sessions(commits)
    external_cids = {e["session_id"] for e in _collect_external_sessions(commits)}
    try:
        comments = cli.get_pr_comments(pr_num, repo, timeout=timeout)
    except Exception as exc:
        return False, f"Could not inspect PR comments: {exc}", None, head_sha

    receipt_data = _extract_receipt_from_comments(comments)
    return _evaluate_receipt_coverage(
        pr_num, commits, all_cids, committed_sessions, receipt_data, head_sha, external_cids=external_cids
    )


def _aggregate_session_totals(covered_sessions: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregates billed tokens, prompt cache ratios, and estimated cost across session metrics."""
    if not covered_sessions:
        return {
            "uncached": 0,
            "cached": 0,
            "thoughts": 0,
            "candidates": 0,
            "output": 0,
            "gross": 0,
            "billed": 0,
            "turns": 0,
            "cost": 0.0,
            "savings_pct": 0.0,
            "cache_pct": 0.0,
            "model": "external",
        }
    uncached = sum(int(s["uncached_prompt"]) for s in covered_sessions)
    cached = sum(int(s["cached_prompt"]) for s in covered_sessions)
    thoughts = sum(int(s["thoughts"]) for s in covered_sessions)
    candidates = sum(int(s["candidates"]) for s in covered_sessions)
    output = sum(int(s["output_total"]) for s in covered_sessions)
    gross = sum(int(s["gross_context"]) for s in covered_sessions)
    billed = sum(int(s["billed_tokens_75"]) for s in covered_sessions)
    turns = sum(int(s["turns"]) for s in covered_sessions)
    cost = calc_usd_cost(uncached, cached, output)
    savings_pct = (1.0 - (billed / gross)) * 100.0 if gross > 0 else 0.0
    cache_pct = (cached / (uncached + cached) * 100.0) if (uncached + cached) > 0 else 0.0
    direct_models = [str(s["model"]) for s in covered_sessions if s.get("role") != "Child Agent" and s.get("model")]
    active_model = (
        direct_models[-1] if direct_models else str(covered_sessions[-1].get("model", "gemini-3.8-flash-tiered"))
    )
    return {
        "uncached": uncached,
        "cached": cached,
        "thoughts": thoughts,
        "candidates": candidates,
        "output": output,
        "gross": gross,
        "billed": billed,
        "turns": turns,
        "cost": cost,
        "savings_pct": savings_pct,
        "cache_pct": cache_pct,
        "model": active_model,
    }


def _build_external_attestation_section(external_sessions: list[dict[str, str]]) -> str:
    """Renders markdown attestation table for non-Antigravity/external tool commits."""
    if not external_sessions:
        return ""
    rows = "\n".join(f"| `{e['sha']}` | {e['tool']} | `{e['session_id']}` |" for e in external_sessions)
    return (
        "\n### External / Non-Antigravity Session Attestation\n\n"
        "| Commit | Source Tool | External Session ID |\n"
        "| :--- | :--- | :--- |\n"
        f"{rows}\n"
    )


def _build_estimated_spend_section(estimates: list[dict[str, Any]], source: str) -> str:
    """Renders the Claude Estimated Spend table. Never combined with Billed Tokens."""
    if not estimates:
        return ""
    rows: list[str] = []
    for e in estimates:
        t = e["tokens"]
        note = f" (unpriced: {', '.join(e['unpriced_models'])})" if e["unpriced_models"] else ""
        rows.append(
            f"| `{str(e['session_id'])[:8]}` | {', '.join(e['models']) or '-'} | {e['requests']} | "
            f"{t['input']:,} | {t['write_5m'] + t['write_1h']:,} | {t['read']:,} | {t['output']:,} | "
            f"${e['estimated_cost_usd']:.2f}{note} |"
        )
    total = sum(float(e["estimated_cost_usd"]) for e in estimates)
    return (
        "\n### Claude Estimated Spend\n\n"
        f"_Estimate at standard rates from {source}. Not Billed Tokens; batch and fast mode are not modeled._\n\n"
        "| Session | Models | Requests | Input | Cache Writes | Cache Reads | Output | Estimated USD |\n"
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |\n"
        + "\n".join(rows)
        + f"\n| **Total** | | | | | | | **${total:.2f}** |\n"
    )


def _format_single_session_row(role_html: str, model: str, metrics: dict[str, Any]) -> str:
    uncached = int(metrics["uncached_prompt"])
    cached = int(metrics["cached_prompt"])
    tot_prompt = uncached + cached
    hit_pct = (cached / tot_prompt * 100.0) if tot_prompt > 0 else 0.0
    return (
        f"| {role_html} | `{model}` | {int(metrics['turns'])} | "
        f"{uncached:,} | {cached:,} | {hit_pct:.1f}% | "
        f"{int(metrics['thoughts']):,} | {int(metrics['candidates']):,} | **{int(metrics['billed_tokens_75']):,}** |"
    )


def _format_child_session_rows(children: list[dict[str, Any]]) -> list[str]:
    if len(children) <= _MAX_INDIVIDUAL_CHILD_ROWS:
        return [
            _format_single_session_row(f"**Child Agent**<br><sub>`{str(s['cid'])[:8]}`</sub>", str(s["model"]), s)
            for s in children
        ]
    by_model: dict[str, list[dict[str, Any]]] = {}
    for s in children:
        by_model.setdefault(str(s["model"]), []).append(s)
    rows: list[str] = []
    for model_name, group in sorted(by_model.items()):
        agg = {
            "turns": sum(int(x["turns"]) for x in group),
            "uncached_prompt": sum(int(x["uncached_prompt"]) for x in group),
            "cached_prompt": sum(int(x["cached_prompt"]) for x in group),
            "thoughts": sum(int(x["thoughts"]) for x in group),
            "candidates": sum(int(x["candidates"]) for x in group),
            "billed_tokens_75": sum(int(x["billed_tokens_75"]) for x in group),
        }
        rows.append(
            _format_single_session_row(
                f"**Child Agents (×{len(group)})**<br><sub>subagents & workflows</sub>", model_name, agg
            )
        )
    return rows


def _format_session_breakdown_rows(covered_sessions: list[dict[str, Any]]) -> str:
    direct = [s for s in covered_sessions if s.get("role") != "Child Agent"]
    children = [s for s in covered_sessions if s.get("role") == "Child Agent"]
    rows = [
        _format_single_session_row(
            f"**{s.get('role', 'Agent')}**<br><sub>`{str(s['cid'])[:8]}`</sub>",
            str(s["model"]),
            s,
        )
        for s in direct
    ]
    rows.extend(_format_child_session_rows(children))
    return "\n".join(rows)


def _build_telemetry_markdown(
    pr_num: int,
    repo_slug: str,
    covered_sessions: list[dict[str, Any]],
    totals: dict[str, Any],
    external_sessions: list[dict[str, str]] | None = None,
    claude_spend: ClaudeSpend | None = None,
) -> str:
    """Renders deterministic markdown telemetry report and embedded JSON receipt without hardcoded data."""
    ext_list = external_sessions or []
    estimates = claude_spend.estimates if claude_spend else []
    price_source = claude_spend.price_source if claude_spend else ""
    covered_ids = sorted({str(s["cid"]).lower() for s in covered_sessions})
    external_ids = sorted({e["session_id"] for e in ext_list})
    direct_count = sum(1 for s in covered_sessions if s.get("role") != "Child Agent")
    child_count = len(covered_sessions) - direct_count
    receipt_obj = {
        "version": "2.0",
        "pr": pr_num,
        "repo": repo_slug,
        "covered_session_ids": covered_ids,
        "external_session_ids": external_ids,
        "direct_session_count": direct_count,
        **({"child_session_count": child_count} if child_count else {}),
        "external_session_count": len(ext_list),
        "total_billed_tokens": totals["billed"],
        "cache_hit_pct": round(float(totals["cache_pct"]), 1),
        "estimated_cost_usd": round(float(totals["cost"]), 2),
        "model": totals["model"],
        **(
            {
                "claude_estimated_spend_usd": round(sum(float(e["estimated_cost_usd"]) for e in estimates), 2),
                "claude_price_source": price_source,
            }
            if estimates
            else {}
        ),
        "verified_at": datetime.now(UTC).isoformat(),
    }
    receipt_block = f"{RECEIPT_START}\n{json.dumps(receipt_obj, indent=2)}\n{RECEIPT_END}"
    rows_text = _format_session_breakdown_rows(covered_sessions)
    ext_section = _build_external_attestation_section(ext_list) + _build_estimated_spend_section(
        estimates or [], price_source
    )
    return (
        f"## Antigravity Session Token Caching & Billed Usage Report\n\n"
        f"Repository: `{repo_slug}` | PR: `#{pr_num}`\n\n"
        f"- **Active Model:** `{totals['model']}`\n"
        f"- **Prompt Cache Hit Rate:** **{totals['cache_pct']:.1f}%**\n\n"
        f"### Session Breakdown\n\n"
        f"| Session Role | Model | Turns | Uncached Prompt | Cached Prompt | Cache Hit % | Thinking Tokens | Output Tokens | Billed Tokens |\n"
        f"| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |\n"
        f"{rows_text}\n"
        f"| **Total** | `{totals['model']}` | **{totals['turns']}** | **{totals['uncached']:,}** | "
        f"**{totals['cached']:,}** | **{totals['cache_pct']:.1f}%** | **{totals['thoughts']:,}** | "
        f"**{totals['candidates']:,}** | **{totals['billed']:,}** |\n"
        f"{ext_section}\n"
        f"### Expenditure Summary\n\n"
        f"| Metric | Value |\n| :--- | :---: |\n"
        f"| **Uncached Prompt Tokens** | {totals['uncached']:,} |\n"
        f"| **Cached Prompt Tokens** | {totals['cached']:,} |\n"
        f"| **Output Tokens (Thinking + Gen)** | {totals['output']:,} |\n"
        f"| **Gross Context Evaluated** | {totals['gross']:,} |\n"
        f"| **Net Billed Tokens (75% Cache Discount)** | **{totals['billed']:,}** |\n"
        f"| **Estimated API Cost (USD)** | **${totals['cost']:.2f}** |\n"
        f"| **Cache Savings** | **{totals['savings_pct']:.1f}%** |\n\n"
        f"{receipt_block}\n"
    )


def _resolve_repo_slug(repo: str | None, cwd: str | None, timeout: int) -> str:
    """Resolves owner/repo slug dynamically with no hardcoded project defaults."""
    if repo:
        return repo
    cli = _cli_mod()
    owner, name = cli.get_repo_owner_and_name(repo=repo, cwd=cwd, timeout=timeout)
    if owner and name:
        return f"{owner}/{name}"
    return os.getenv("GITHUB_REPOSITORY") or "unknown/repository"


def _estimate_claude_sessions(external_sessions: list[dict[str, str]]) -> ClaudeSpend:
    """Prices Claude Code sessions whose local transcripts are found; others stay attestation-only."""
    sids = sorted({e["session_id"] for e in external_sessions if e["tool"] == "Claude Code"})
    if not sids:
        return ClaudeSpend([], "")
    table, source = claude_usage.load_prices()
    found = [est for sid in sids if (est := claude_usage.session_estimated_spend(sid, table)) is not None]
    return ClaudeSpend(found, source)


def _find_transcript(cid: str, brain_dirs: tuple[str, ...] | None = None) -> Path | None:
    """Locates a session's `transcript.jsonl` for a validated session ID (`ANTIGRAVITY_BRAIN_DIR` overrides roots)."""
    if not _UUID_SAFE_RE.match(cid):
        return None
    env_dir = os.getenv("ANTIGRAVITY_BRAIN_DIR", "").strip()
    for root in brain_dirs or ((env_dir,) if env_dir else _DEFAULT_BRAIN_DIRS):
        transcript = Path(os.path.expanduser(root)) / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if transcript.is_file():
            return transcript
    return None


def _discover_child_sessions(
    direct_session_ids: set[str],
    brain_dirs: tuple[str, ...] | None = None,
) -> list[str]:
    """Discovers `invoke_subagent` and `run_workflow` child UUIDs from parent session transcripts."""
    direct_lower = {cid.lower() for cid in direct_session_ids}
    discovered: set[str] = set()
    for cid in sorted(direct_lower):
        transcript = _find_transcript(cid, brain_dirs)
        if transcript is not None:
            discovered.update(skill_receipts._extract_child_subagent_ids(transcript))
    return sorted(discovered - direct_lower)


def generate_and_post_telemetry(
    pr_num: int,
    repo: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
    cwd: str | None = None,
) -> bool:
    """Computes session token metrics for a PR directly from SQLite logs and posts the report."""
    cli = _cli_mod()
    print(f"Aggregating Antigravity session telemetry for PR #{pr_num}...")
    commits = cli.get_pr_commits(pr_num, repo, timeout=timeout)
    _, direct_session_ids = _collect_pr_sessions(commits)
    external_sessions = _collect_external_sessions(commits)

    covered_sessions: list[dict[str, Any]] = []
    missing: list[str] = []
    for cid in sorted(direct_session_ids):
        tel = cli.get_session_telemetry(cid)
        if tel:
            tel["role"] = "Session Agent"
            covered_sessions.append(tel)
        else:
            missing.append(cid)

    if missing or (not covered_sessions and not external_sessions):
        sys.stderr.write(f"Error: Could not resolve telemetry DBs for PR #{pr_num} sessions: {sorted(missing)}\n")
        return False

    for child_cid in _discover_child_sessions(direct_session_ids):
        child_tel = cli.get_session_telemetry(child_cid)
        if child_tel:
            child_tel["role"] = "Child Agent"
            covered_sessions.append(child_tel)

    repo_slug = _resolve_repo_slug(repo, cwd, timeout)
    totals = _aggregate_session_totals(covered_sessions)
    claude_spend = _estimate_claude_sessions(external_sessions)
    md = _build_telemetry_markdown(
        pr_num,
        repo_slug,
        covered_sessions,
        totals,
        external_sessions=external_sessions,
        claude_spend=claude_spend,
    )

    comment_cmd = ["gh", "pr", "comment", str(pr_num), "--body", md]
    if repo:
        comment_cmd.extend(["-R", repo])
    res = subprocess.run(comment_cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if res.returncode != 0:
        sys.stderr.write(f"Failed to post comment to PR #{pr_num}: {res.stderr.strip()}\n")
        return False
    print(f"Successfully posted verified telemetry report with receipt to PR #{pr_num} ({res.stdout.strip()})")
    return True


# --- cache-audit: local diagnostics only, never part of the PR Telemetry Receipt (ADR-0002) ---

CACHE_AUDIT_SCHEMA_VERSION = 1
DEFAULT_CACHE_AUDIT_DAYS = 14
_PREFIX_ONLY_MAX_CACHED = 35_000
_WARM_PRIOR_MIN_PROMPT = 50_000
_SHORT_GAP_SEC = 60
_SHORT_GAP_CACHED_RATIO = 0.5
# A protobuf `Timestamp`: field 1 = epoch seconds (a 5-byte varint for any current date), optional field 2 = nanos.
_PROTO_TIMESTAMP_RE = re.compile(rb"\x08[\x80-\xff]{4}[\x00-\x7f](?:\x10[\x80-\xff]{0,4}[\x00-\x7f])?", re.DOTALL)
_MIN_TURN_EPOCH = datetime(2020, 1, 1, tzinfo=UTC).timestamp()
_MAX_TURN_EPOCH = datetime(2100, 1, 1, tzinfo=UTC).timestamp()
_CACHE_BUST_COUNTERS = (
    "model_switch_uncached_tokens",
    "model_switch_full_misses",
    "model_switch_partial_misses",
    "system_message_prefix_busts",
    "system_message_short_gap_misses",
)
_CACHE_AUDIT_COUNTERS = (
    "turns",
    "turns_without_timestamp",
    "system_messages",
    "system_messages_unmatched",
    *_CACHE_BUST_COUNTERS,
)


class _Turn(NamedTuple):
    """One model request with recorded prompt usage."""

    uncached: int
    cached: int
    model: str | None
    started_at: float | None

    @property
    def prompt(self) -> int:
        return self.uncached + self.cached


def _proto_timestamp(value: Any) -> float | None:
    """Epoch seconds when `value` is exactly one plausible protobuf `Timestamp` message, else None."""
    if not isinstance(value, bytes) or not _PROTO_TIMESTAMP_RE.fullmatch(value):
        return None
    fields = parse_varints(value)
    seconds, nanos = fields[1], fields.get(2, 0)
    if not (_MIN_TURN_EPOCH <= seconds < _MAX_TURN_EPOCH and nanos < 1_000_000_000):
        return None
    return seconds + nanos / 1_000_000_000


def _unpack_varints(data: bytes) -> list[int]:
    """Unpacks a protobuf packed-varint payload into a list of integers."""
    values: list[int] = []
    pos = 0
    limit = len(data)
    while pos < limit:
        val, pos = _read_varint(data, pos)
        values.append(val)
    return values


def _fetch_step_timestamps(db_path: Path) -> dict[int, float]:
    """Reads step start timestamps from `steps.metadata` field 1; returns empty dict if unavailable."""
    timestamps: dict[int, float] = {}
    with contextlib.suppress(sqlite3.Error):
        uri = f"file:{db_path.as_posix()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            cursor = conn.cursor()
            cursor.execute(_STEPS_SQL)
            for idx, metadata in cursor.fetchall():
                if not isinstance(idx, int) or not isinstance(metadata, bytes):
                    continue
                with contextlib.suppress(TypeError, ValueError, KeyError):
                    ts = _proto_timestamp(parse_varints(metadata).get(1))
                    if ts is not None:
                        timestamps[idx] = ts
    return timestamps


def _row_started_at(blob: bytes, step_timestamps: dict[int, float] | None = None) -> float | None:
    """Finds a turn's start time from `gen_metadata.data` field 2 (packed step indices) and `steps.metadata` field 1."""
    if not step_timestamps:
        return None
    step_field = parse_varints(blob).get(2)
    if not isinstance(step_field, bytes):
        return None
    with contextlib.suppress(TypeError, ValueError):
        step_indices = _unpack_varints(step_field)
        return min((step_timestamps[i] for i in step_indices if i in step_timestamps), default=None)
    return None


def _load_turns(db_path: Path) -> list[_Turn] | None:
    """Reads a session's turns in order, leaving out rows that are corrupt or record no prompt usage."""
    rows = _fetch_metadata_rows(db_path)
    if rows is None:
        return None
    step_timestamps = _fetch_step_timestamps(db_path)
    turns: list[_Turn] = []
    for _idx, data in rows:
        if not isinstance(data, bytes):
            continue
        with contextlib.suppress(TypeError, ValueError):
            uncached, cached, _thoughts, _candidates, model = _decode_row_metrics(data)
            if uncached + cached > 0:
                turns.append(_Turn(uncached, cached, model, _row_started_at(data, step_timestamps)))
    return turns


def _transcript_epoch(entry: dict[str, Any]) -> float | None:
    """Epoch seconds of a transcript entry; a missing, malformed, or zone-less time is unusable."""
    with contextlib.suppress(TypeError, ValueError):
        parsed = datetime.fromisoformat(entry.get("created_at") or entry.get("timestamp") or "")
        return parsed.timestamp() if parsed.tzinfo else None
    return None


def _system_message_times(transcript: Path) -> list[float | None]:
    """The time of each `SYSTEM_MESSAGE` transcript entry, or None where the entry has no usable time."""
    times: list[float | None] = []
    with contextlib.suppress(OSError), transcript.open(encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if "SYSTEM_MESSAGE" not in line:
                continue
            with contextlib.suppress(json.JSONDecodeError):
                entry = json.loads(line)
                if isinstance(entry, dict) and entry.get("type") == "SYSTEM_MESSAGE":
                    times.append(_transcript_epoch(entry))
    return times


def _woken_turn(turns: list[_Turn], event_time: float | None) -> int | None:
    """Index of the first turn that starts at or after the event, or None when that turn cannot be identified."""
    if event_time is None:
        return None
    for i, turn in enumerate(turns):
        if turn.started_at is not None and turn.started_at >= event_time:
            # An undated turn just before this one could be the one the event woke.
            return None if i > 0 and turns[i - 1].started_at is None else i
    return None


def _wakeup_bust(prev: _Turn, turn: _Turn) -> str | None:
    """Classifies a woken turn into at most one counter; the prefix-only class wins when both apply."""
    if turn.cached <= _PREFIX_ONLY_MAX_CACHED and prev.prompt >= _WARM_PRIOR_MIN_PROMPT:
        return "system_message_prefix_busts"
    if prev.started_at is None or turn.started_at is None:
        return None
    if 0 <= turn.started_at - prev.started_at < _SHORT_GAP_SEC and turn.cached < _SHORT_GAP_CACHED_RATIO * prev.prompt:
        return "system_message_short_gap_misses"
    return None


def _count_model_switches(turns: list[_Turn], counts: dict[str, int]) -> None:
    for prev, turn in zip(turns, turns[1:], strict=False):
        if not (prev.model and turn.model) or prev.model == turn.model:
            continue
        counts["model_switch_uncached_tokens"] += turn.uncached
        counts["model_switch_partial_misses" if turn.cached else "model_switch_full_misses"] += 1


def _count_wakeups(turns: list[_Turn], event_times: list[float | None], counts: dict[str, int]) -> None:
    matches = [_woken_turn(turns, t) for t in event_times]
    counts["system_messages"] = len(matches)
    counts["system_messages_unmatched"] = matches.count(None)
    # A set: several messages that wake the same turn are one wakeup.
    for i in {m for m in matches if m}:
        if bust := _wakeup_bust(turns[i - 1], turns[i]):
            counts[bust] += 1


def _audit_session_cache(cid: str) -> dict[str, Any] | None:
    """Per-session cache-bust counters, or None when the session has no readable conversation database."""
    db_path = _find_conversation_db(cid)
    turns = _load_turns(db_path) if db_path else None
    if turns is None:
        return None
    counts = dict.fromkeys(_CACHE_AUDIT_COUNTERS, 0)
    counts["turns"] = len(turns)
    counts["turns_without_timestamp"] = sum(t.started_at is None for t in turns)
    _count_model_switches(turns, counts)
    transcript = _find_transcript(cid)
    _count_wakeups(turns, _system_message_times(transcript) if transcript else [], counts)
    return {"session_id": cid, "transcript_found": transcript is not None, **counts}


def _last_written(db_path: Path) -> float:
    """Newest modification time of a conversation database and its write-ahead log (0.0 if unreadable)."""
    times = [0.0]
    for path in (db_path, db_path.with_name(db_path.name + "-wal")):
        with contextlib.suppress(OSError):
            times.append(path.stat().st_mtime)
    return max(times)


def _recent_session_ids(days: int) -> list[str]:
    """Sorted IDs of the sessions whose conversation database was written in the last `days` days."""
    found = {p.stem for d in _DEFAULT_CONV_DIRS for p in Path(os.path.expanduser(d)).glob("*.db")}
    cutoff = datetime.now(UTC).timestamp() - days * 86_400
    dbs = {cid: _find_conversation_db(cid) for cid in sorted(found)}
    return [cid for cid, db in dbs.items() if db and _last_written(db) >= cutoff]


def audit_cache(days: int = DEFAULT_CACHE_AUDIT_DAYS, session_id: str | None = None) -> dict[str, Any]:
    """Attributes prompt-cache busts to model switches and `SYSTEM_MESSAGE` wakeups across local sessions.

    A named session is audited whatever its age; otherwise `days` selects sessions by last database write.
    """
    cids = _recent_session_ids(days) if session_id is None else [session_id.strip().lower()]
    sessions = [s for cid in cids if (s := _audit_session_cache(cid)) is not None]
    return {
        "schema_version": CACHE_AUDIT_SCHEMA_VERSION,
        "days": days if session_id is None else None,
        "session": session_id,
        "totals": {"sessions": len(sessions), **{k: sum(s[k] for s in sessions) for k in _CACHE_AUDIT_COUNTERS}},
        "sessions": sessions,
    }


def format_cache_audit(report: dict[str, Any]) -> str:
    """Renders the `cache-audit` terminal summary; sessions without a bust are left out of the table."""
    scope = f"last {report['days']} days" if report["session"] is None else f"session {report['session']}"
    if not report["sessions"]:
        return f"Cache audit ({scope}): no matching local sessions."
    t = report["totals"]
    lines = [
        f"Cache audit ({scope}): {t['sessions']} session(s), {t['turns']:,} turns",
        f"Model switches: {t['model_switch_uncached_tokens']:,} uncached tokens"
        f" ({t['model_switch_full_misses']} full misses, {t['model_switch_partial_misses']} partial misses)",
        f"SYSTEM_MESSAGE wakeups: {t['system_message_prefix_busts']} prefix-only busts,"
        f" {t['system_message_short_gap_misses']} short-gap misses"
        f" ({t['system_messages']} messages, {t['system_messages_unmatched']} not matched to a turn)",
    ]
    busted = [s for s in report["sessions"] if any(s[c] for c in _CACHE_BUST_COUNTERS)]
    if busted:
        lines += [
            "",
            f"{'Session':<36} {'Turns':>6} {'Switch uncached':>15} {'Full':>5} {'Partial':>7} {'Prefix':>6} {'Gap':>4}",
        ]
    for s in busted:
        uncached, full, partial, prefix, gap = (s[c] for c in _CACHE_BUST_COUNTERS)
        lines.append(
            f"{s['session_id']:<36} {s['turns']:>6} {uncached:>15,} {full:>5} {partial:>7} {prefix:>6} {gap:>4}"
        )
    missing = sum(not s["transcript_found"] for s in report["sessions"])
    if missing:
        lines += ["", f"Note: {missing} session(s) have no local transcript, so their wakeups are not counted."]
    if t["turns_without_timestamp"]:
        lines += [
            "",
            f"Note: {t['turns_without_timestamp']:,} turn(s) have no timestamp; wakeups near them stay unmatched.",
        ]
    return "\n".join(lines)
