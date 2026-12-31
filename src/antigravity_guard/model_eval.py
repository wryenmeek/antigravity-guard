"""`eval-models`: score `(skill or agent, model, effort)` cells from recorded local data and suggest cheaper tiers.

Everything is joined by session ID, and nothing is run or estimated:

- Skill Receipts say which session used which skill or delegated to which agent.
- The session's conversation database gives its model, turns and Billed Tokens. A session without one (for example a
  Claude Code session, which only has Estimated Spend) is counted as external or unmeasured and never scored.
- Issue Audit Ledgers give the outcome of the sessions that did or launched the audit.
- Router request logs (`request-routes.jsonl`, optional) are the only source of the effort level.

Facts that the records do not hold are reported as `unknown` (JSON `null` for numbers).
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from antigravity_guard.skill_receipts import (
    _normalize_skill_name,
    _parse_iso_epoch,
    _parse_row_epoch,
    _receipt_repo_roots,
    _resolve_repo_root,
    load_skill_receipts,
)
from antigravity_guard.telemetry import (
    _discover_child_session_epochs,
    _discover_child_sessions,
    get_session_telemetry,
)

SCHEMA_VERSION = 1
DEFAULT_MIN_QUALITY = 0.95
UNKNOWN = "unknown"
MIXED = "mixed"
_AGENT_PREFIXES = ("subagent:", "workflow:")
_CLAUDE_RECEIPT_TOOLS = frozenset({"Read", "Bash", "Skill", "Agent", "Task"})
_ROUTE_SESSION_KEYS = ("session_id", "sessionId", "conversation_id", "conversationId")
# Compared metrics, and whether a higher value is better.
_HIGHER_IS_BETTER = {
    "first_pass_rate": True,
    "mean_turns": False,
    "mean_retries": False,
    "mean_billed_tokens": False,
    "cache_hit_pct": True,
}
_DECIMALS = {"first_pass_rate": 4, "mean_turns": 2, "mean_retries": 2, "mean_billed_tokens": 1, "cache_hit_pct": 1}
_EPSILON = 1e-9

Row = dict[str, Any]


@dataclass(frozen=True)
class Selector:
    """One side of `--compare`: a `MODEL[:EFFORT]` tier or a `START..END` time window."""

    text: str
    model: str | None = None
    effort: str | None = None
    start: float | None = None
    end: float | None = None

    def matches(self, run: Run) -> bool:
        if self.model is not None:
            return run.model == self.model and self.effort in (None, run.effort)
        if run.epoch is None:
            return False
        return (self.start is None or run.epoch >= self.start) and (self.end is None or run.epoch < self.end)


def _window_edge(text: str) -> float | None:
    if not text.strip():
        return None
    parsed = datetime.fromisoformat(text.strip())
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


def parse_selector(text: str) -> Selector:
    """Parses `MODEL`, `MODEL:EFFORT`, or `START..END` (ISO dates, UTC, end exclusive, one side may be empty)."""
    if ".." in text:
        start, end = (_window_edge(edge) for edge in text.split("..", 1))
        if (start is None and end is None) or (start is not None and end is not None and start >= end):
            raise ValueError(f"empty time window: {text!r}")
        return Selector(text, start=start, end=end)
    model, sep, effort = text.strip().rpartition(":")
    if not sep:
        model, effort = effort, ""
    if not model or (sep and not effort):
        raise ValueError(f"expected MODEL[:EFFORT] or START..END, got {text!r}")
    return Selector(text, model=model, effort=effort or None)


# The file name of a completed Issue Audit Ledger, and whether that audit passed at once.
_Outcome = tuple[str, bool]


@dataclass(frozen=True)
class Run:
    """One use of a skill (a whole session) or of an agent (one child session)."""

    subject: str
    session_id: str
    model: str
    effort: str
    usage: Row
    retries: int | None
    outcomes: tuple[_Outcome, ...]
    epoch: float | None
    routes: list[Row]


@dataclass
class _Activations:
    """Every receipt of one subject in one session."""

    epochs: list[float | None] = field(default_factory=list)
    is_claude: bool = False


@dataclass
class _Evidence:
    """Session-keyed records that runs are joined against."""

    ledgers: dict[str, list[_Outcome]]
    routes: dict[str, list[Row]] | None
    _usage: dict[str, Row | None] = field(default_factory=dict)
    _children: dict[str, list[str]] = field(default_factory=dict)
    _child_epochs: dict[str, dict[str, float | None]] = field(default_factory=dict)

    def usage(self, sid: str) -> Row | None:
        """Session token metrics, or None when no readable conversation database records any tokens."""
        if sid not in self._usage:
            self._usage[sid] = None
            with contextlib.suppress(TypeError, ValueError):  # a corrupt row is not a measurement
                metrics = get_session_telemetry(sid)
                self._usage[sid] = metrics if metrics and metrics["gross_context"] else None
        return self._usage[sid]

    def children(self, sid: str) -> list[str]:
        """Child sessions that the session's transcript says it launched."""
        if sid not in self._children:
            self._children[sid] = _discover_child_sessions({sid})
        return self._children[sid]

    def child_epochs(self, sid: str) -> dict[str, float | None]:
        """Timestamps from transcript records that directly identify a child creation."""
        if sid not in self._child_epochs:
            self._child_epochs[sid] = _discover_child_session_epochs({sid})
        return self._child_epochs[sid]

    def run(self, subject: str, sid: str, *, retries: int | None, epoch: float | None) -> Run | None:
        usage = self.usage(sid)
        if usage is None:
            return None
        routes = (self.routes or {}).get(sid, [])
        audited = [sid, *self.children(sid)] if self.ledgers else []
        return Run(
            subject=subject,
            session_id=sid,
            model=_only(usage["models"]),
            effort=_only(r["effort"] for r in routes if isinstance(r.get("effort"), str) and r["effort"]),
            usage=usage,
            retries=retries,
            outcomes=tuple(o for cid in audited for o in self.ledgers.get(cid, [])),
            epoch=epoch,
            routes=routes,
        )


def _only(values: Iterable[str]) -> str:
    """The single distinct value, `unknown` when there is none, `mixed` when there are several."""
    distinct = set(values)
    if not distinct:
        return UNKNOWN
    return distinct.pop() if len(distinct) == 1 else MIXED


# --- loading -----------------------------------------------------------------------------------------------------


def _load_activations(repo_root: Path, skill: str | None) -> dict[tuple[str, str], _Activations]:
    """Groups receipts by `(session, subject)`; the copy in the plugin data directory is not a second receipt.

    Spellings of a skill that differ only in case or separators are one subject, shown as first recorded.
    """
    wanted = _normalize_skill_name(skill) if skill is not None else None
    seen: set[tuple[str, ...]] = set()
    grouped: dict[tuple[str, str], _Activations] = {}
    spelling: dict[str, str] = {}
    for row in load_skill_receipts(repo_root):
        sid, subject = str(row.get("sessionId") or "").strip().lower(), str(row.get("skill") or "").strip()
        key = (sid, subject, str(row.get("tool")), str(row.get("epoch")), str(row.get("timestamp")))
        if not sid or not subject or key in seen or wanted not in (None, _normalize_skill_name(subject)):
            continue
        seen.add(key)
        entry = grouped.setdefault((sid, spelling.setdefault(_normalize_skill_name(subject), subject)), _Activations())
        epoch = _parse_row_epoch(row)
        entry.epochs.append(epoch if epoch is not None else _parse_iso_epoch(str(row.get("timestamp") or "")))
        entry.is_claude = entry.is_claude or row.get("tool") in _CLAUDE_RECEIPT_TOOLS
    return grouped


def _first_pass(ledger: Row) -> bool | None:
    """True when the audit had nothing to fix, False when it had, None while the ledger is still open."""
    phase = str(ledger.get("audit_phase") or "VERIFIED_COMPLETE").upper()
    if phase == "SEEDED_OPEN":
        return None
    if phase != "VERIFIED_COMPLETE":
        raise ValueError(f"unknown audit_phase: {phase!r}")
    findings, criteria = ledger.get("findings") or [], ledger.get("acceptance_criteria")
    if not criteria:
        raise ValueError("no acceptance_criteria")
    return all(str(f.get("adjudication") or "").upper() == "REJECTED" for f in findings) and all(
        str(c.get("status") or "").upper() == "IMPLEMENTED" for c in criteria
    )


def _load_ledgers(repo_root: Path, problems: list[str]) -> dict[str, list[_Outcome]]:
    """Maps each auditor session to the first-pass results of its completed Issue Audit Ledgers."""
    paths: dict[str, Path] = {}
    for root in _receipt_repo_roots(repo_root):
        for path in (root / ".infigraph" / "reviews").glob("issue_*_audit.json"):
            paths.setdefault(path.name, path)
    ledgers: dict[str, list[_Outcome]] = {}
    for name, path in sorted(paths.items()):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            passed = _first_pass(data)
        except (OSError, ValueError, AttributeError, TypeError):
            problems.append(f"Unreadable Issue Audit Ledger: {name}")
            continue
        auditor = str(data.get("subagent_conversation_id") or "").strip().lower()
        if auditor and passed is not None:
            ledgers.setdefault(auditor, []).append((name, passed))
    return ledgers


def _discover_routes_path() -> Path | None:
    """Returns `$CODEX_GATEWAY_REQUEST_LOG_PATH` or `~/.claude/model-gateway/logs/request-routes.jsonl` if it exists."""
    env_path = os.environ.get("CODEX_GATEWAY_REQUEST_LOG_PATH")
    candidates = [
        Path(env_path).expanduser() if env_path else None,
        Path.home() / ".claude" / "model-gateway" / "logs" / "request-routes.jsonl",
    ]
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate
    return None


def _load_routes(path: Path | None, problems: list[str]) -> dict[str, list[Row]] | None:
    """Reads a router request log grouped by session; auto-discovers the default log when `path` is None."""
    if path is None:
        path = _discover_routes_path()
    if path is None:
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        problems.append(f"Cannot read the router request log: {path.name}")
        return None
    routes: dict[str, list[Row]] = {}
    skipped = 0
    for line in filter(str.strip, lines):
        row: Any = None
        with contextlib.suppress(json.JSONDecodeError):
            row = json.loads(line)
        sid = (
            next((str(row[k]).lower() for k in _ROUTE_SESSION_KEYS if row.get(k)), "") if isinstance(row, dict) else ""
        )
        if sid:
            routes.setdefault(sid, []).append(row)
        else:
            skipped += 1
    if skipped:
        problems.append(f"{skipped} line(s) of the router request log have no usable session ID")
    return routes


# --- runs --------------------------------------------------------------------------------------------------------


def _first_epoch(entry: _Activations) -> float | None:
    return min((e for e in entry.epochs if e is not None), default=None)


def _skill_runs(activations: dict[tuple[str, str], _Activations], evidence: _Evidence) -> list[Run]:
    """One run per `(session, skill)`; each further receipt of the skill in that session is a retry."""
    runs = [
        evidence.run(subject, sid, retries=len(entry.epochs) - 1, epoch=_first_epoch(entry))
        for (sid, subject), entry in sorted(activations.items())
        if not subject.startswith(_AGENT_PREFIXES)
    ]
    return [r for r in runs if r is not None]


def _agent_runs(
    activations: dict[tuple[str, str], _Activations], labels: dict[str, set[str]], evidence: _Evidence
) -> tuple[list[Run], int, set[str]]:
    """Returns measured child runs, unscored delegation count, and known children without telemetry.

    A receipt names the agent but not the child session, so children are attributed only when their parent session
    delegated to one kind of agent. Parallel children and retries look the same, so retries stay unknown.
    """
    runs: list[Run] = []
    unattributed = 0
    unmeasured_children: set[str] = set()
    for (sid, subject), entry in sorted(activations.items()):
        if not subject.startswith(_AGENT_PREFIXES) or entry.is_claude:
            continue
        children = evidence.children(sid)
        unmeasured_children.update(cid for cid in children if evidence.usage(cid) is None)
        epochs = evidence.child_epochs(sid)
        attributable_children = children if len(labels[sid]) == 1 else []
        found = [evidence.run(subject, cid, retries=None, epoch=epochs.get(cid)) for cid in attributable_children]
        measured = [r for r in found if r is not None]
        runs.extend(measured)
        unattributed += not measured
    return runs, unattributed, unmeasured_children


def _agent_labels(activations: dict[tuple[str, str], _Activations]) -> dict[str, set[str]]:
    labels: dict[str, set[str]] = {}
    for sid, subject in activations:
        if subject.startswith(_AGENT_PREFIXES):
            labels.setdefault(sid, set()).add(subject)
    return labels


# --- scoring -----------------------------------------------------------------------------------------------------


def _mean(values: list[int]) -> float | None:
    return sum(values) / len(values) if values else None


def _summarize(runs: list[Run]) -> Row:
    """Unrounded metrics over a non-empty group of runs."""
    # A parent and the auditor that it launched can both be runs of this group; their shared ledger counts once.
    outcomes = dict(outcome for r in runs for outcome in r.outcomes).values()
    cached = sum(r.usage["cached_prompt"] for r in runs)
    prompt = cached + sum(r.usage["uncached_prompt"] for r in runs)
    return {
        "runs": len(runs),
        "outcomes": len(outcomes),
        "first_pass_rate": _mean([int(ok) for ok in outcomes]),
        "mean_turns": _mean([r.usage["turns"] for r in runs]),
        "mean_retries": _mean([r.retries for r in runs if r.retries is not None]),
        "mean_billed_tokens": _mean([r.usage["billed_tokens_75"] for r in runs]),
        "cache_hit_pct": cached / prompt * 100 if prompt else None,
        "routes": _summarize_routes([row for r in runs for row in r.routes]),
    }


def _summarize_routes(rows: list[Row]) -> Row | None:
    """Router-side totals. They describe the same requests as Billed Tokens, so they are never added to them."""
    if not rows:
        return None

    def total(key: str) -> int | None:
        values = [v for row in rows if isinstance(v := row.get(key), int) and not isinstance(v, bool)]
        return sum(values) if values else None

    return {
        "requests": len(rows),
        "cache_read_input_tokens": total("cache_read_input_tokens"),
        "reasoning_tokens": total("reasoning_tokens"),
        "profiles": sorted({p for row in rows if isinstance(p := row.get("profile"), str) and p}),
    }


def _group(runs: list[Run], key: Callable[[Run], Any]) -> dict[Any, list[Run]]:
    groups: dict[Any, list[Run]] = {}
    for run in sorted(runs, key=lambda r: (key(r), r.session_id)):
        groups.setdefault(key(run), []).append(run)
    return groups


def _rankable(cell: Row) -> bool:
    """Only a tier someone can choose, with a measured outcome, can be ranked."""
    return cell["first_pass_rate"] is not None and cell["model"] not in (UNKNOWN, MIXED) and cell["effort"] != MIXED


def _dominates(a: Row, b: Row) -> bool:
    better = [
        a["first_pass_rate"] - b["first_pass_rate"],
        b["mean_billed_tokens"] - a["mean_billed_tokens"],
        b["mean_turns"] - a["mean_turns"],
    ]
    return min(better) >= 0 and max(better) > 0


def _score_cells(runs: list[Run]) -> list[Row]:
    cells = [
        {"subject": subject, "model": model, "effort": effort, **_summarize(group)}
        for (subject, model, effort), group in _group(runs, lambda r: (r.subject, r.model, r.effort)).items()
    ]
    for cell in cells:
        peers = [c for c in cells if c["subject"] == cell["subject"] and _rankable(c)]
        cell["pareto_optimal"] = not any(_dominates(p, cell) for p in peers) if _rankable(cell) else None
    return cells


def _is_step_down(baseline: Row, cell: Row, min_quality: float) -> bool:
    """Cheaper, no more turns, and within the quality tolerance; the same model needs two known effort levels."""
    if cell["model"] == baseline["model"] and UNKNOWN in (cell["effort"], baseline["effort"]):
        return False
    return (
        cell["first_pass_rate"] >= baseline["first_pass_rate"] * min_quality - _EPSILON
        and cell["mean_billed_tokens"] < baseline["mean_billed_tokens"]
        and cell["mean_turns"] <= baseline["mean_turns"]
    )


def _recommend(cells: list[Row], min_quality: float) -> list[Row]:
    """For each subject, the cheapest tier that keeps enough of the best tier's first-pass rate.

    When even the best tier never passed, there is no quality to keep, so nothing is recommended.
    """
    recommendations: list[Row] = []
    for subject in dict.fromkeys(c["subject"] for c in cells):
        tiers = [c for c in cells if c["subject"] == subject and _rankable(c)]
        if not tiers:
            continue
        # When tiers tie on quality, start from the most expensive one, because that is the one to step down from.
        baseline = max(tiers, key=lambda c: (c["first_pass_rate"], c["mean_billed_tokens"], c["model"], c["effort"]))
        cheaper = [c for c in tiers if c["pareto_optimal"] is True and _is_step_down(baseline, c, min_quality)]
        if cheaper and baseline["first_pass_rate"] > 0:
            best = min(
                cheaper, key=lambda c: (c["mean_billed_tokens"], c["mean_retries"] or 0, c["model"], c["effort"])
            )
            saved = 1 - best["mean_billed_tokens"] / baseline["mean_billed_tokens"]
            recommendations.append(
                {
                    "subject": subject,
                    "baseline": _tier(baseline),
                    "candidate": _tier(best),
                    "billed_tokens_saved_pct": round(saved * 100, 1),
                }
            )
    return recommendations


def _tier(cell: Row) -> Row:
    return {k: cell[k] for k in ("model", "effort", "outcomes", "first_pass_rate", "mean_billed_tokens")}


# --- compare -----------------------------------------------------------------------------------------------------


def _regressions(baseline: Row, candidate: Row, min_quality: float) -> list[str]:
    """Metrics that are worse than the baseline by more than the quality tolerance."""
    worse: list[str] = []
    for metric, higher_is_better in _HIGHER_IS_BETTER.items():
        before, after = baseline[metric], candidate[metric]
        if before is None or after is None:
            continue
        good, bad = (after, before) if higher_is_better else (before, after)
        if good < bad * min_quality - _EPSILON:
            worse.append(metric)
    return worse


def _compare(runs: list[Run], sides: tuple[Selector, Selector], min_quality: float) -> Row:
    """Per-subject metric differences between two tiers or two time windows."""
    before, after = (_group([r for r in runs if side.matches(r)], lambda r: r.subject) for side in sides)
    subjects: list[Row] = []
    for subject in sorted(before.keys() | after.keys()):
        old = _summarize(before[subject]) if subject in before else None
        new = _summarize(after[subject]) if subject in after else None
        entry: Row = {"subject": subject, "baseline": old, "candidate": new, "delta": None, "regressions": []}
        if old and new:
            entry["delta"] = {
                m: None if old[m] is None or new[m] is None else new[m] - old[m] for m in _HIGHER_IS_BETTER
            }
            entry["regressions"] = _regressions(old, new, min_quality)
        subjects.append(entry)
    return {
        "baseline": sides[0].text,
        "candidate": sides[1].text,
        "regressed": any(s["regressions"] for s in subjects),
        "subjects": subjects,
    }


# --- report ------------------------------------------------------------------------------------------------------


def _rounded(value: Any, key: str = "") -> Any:
    """Rounds metric values for output only, so that ranking and tolerance checks use exact numbers."""
    if isinstance(value, dict):
        return {k: _rounded(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_rounded(v) for v in value]
    return round(value, _DECIMALS[key]) if key in _DECIMALS and value is not None else value


def _missing_inputs(receipts: int, runs: list[Run], sides: tuple[Selector, Selector] | None) -> list[str]:
    if not receipts:
        return ["No matching Skill Receipts found"]
    if not runs:
        return ["No session with a matching Skill Receipt has a readable conversation database"]
    missing = [
        f"No run matches --compare {side.text}" for side in sides or () if not any(side.matches(r) for r in runs)
    ]
    if not any(r.outcomes for r in runs):
        missing.append("No completed Issue Audit Ledger links to a measured session, so first-pass rates are unknown")
    return missing


def evaluate_models(
    cwd: str | Path | None = None,
    *,
    skill: str | None = None,
    min_quality: float = DEFAULT_MIN_QUALITY,
    compare: tuple[Selector, Selector] | None = None,
    routes_path: Path | None = None,
) -> Row:
    """Builds the deterministic `eval-models` report; `problems` lists missing or invalid inputs."""
    repo_root = _resolve_repo_root(cwd)
    problems: list[str] = []
    evidence = _Evidence(_load_ledgers(repo_root, problems), _load_routes(routes_path, problems))
    activations = _load_activations(repo_root, skill)
    labels = _agent_labels(_load_activations(repo_root, None) if skill is not None else activations)
    agent_runs, unattributed, unmeasured_children = _agent_runs(activations, labels, evidence)
    runs = [*_skill_runs(activations, evidence), *agent_runs]

    unscored = {sid: e.is_claude for (sid, _subject), e in activations.items() if evidence.usage(sid) is None}
    measured = {r.session_id for r in runs}
    external = {sid for sid, is_claude in unscored.items() if is_claude}
    unmeasured = {sid for sid, is_claude in unscored.items() if not is_claude}
    unmeasured.update(unmeasured_children)
    unmeasured.difference_update(measured | external)
    routes = evidence.routes
    receipts = sum(len(e.epochs) for e in activations.values())
    problems += _missing_inputs(receipts, runs, compare)
    cells = _score_cells(runs)
    return _rounded(
        {
            "schema_version": SCHEMA_VERSION,
            "skill": skill,
            "min_quality": min_quality,
            "inputs": {
                "skill_receipts": receipts,
                "measured_sessions": len(measured),
                "external_sessions": len(external),
                "unmeasured_sessions": len(unmeasured),
                "unattributed_delegations": unattributed,
                "completed_ledgers": sum(len(v) for v in evidence.ledgers.values()),
                "route_requests": None if routes is None else sum(len(v) for v in routes.values()),
                "matched_route_requests": None if routes is None else sum(len(routes.get(s, [])) for s in measured),
            },
            "problems": problems,
            "cells": cells,
            "recommendations": _recommend(cells, min_quality),
            "compare": _compare(runs, compare, min_quality) if compare else None,
        }
    )


def _number(value: float | None, spec: str = ",.1f", suffix: str = "") -> str:
    return UNKNOWN if value is None else f"{value:{spec}}{suffix}"


def _rate(value: float | None) -> str:
    return UNKNOWN if value is None else f"{value * 100:.0f}%"


def _cell_line(cell: Row) -> str:
    return (
        f"  {cell['subject']} | {cell['model']}:{cell['effort']} | runs {cell['runs']}"
        f" | first-pass {_rate(cell['first_pass_rate'])} of {cell['outcomes']}"
        f" | turns {_number(cell['mean_turns'])} | retries {_number(cell['mean_retries'])}"
        f" | billed {_number(cell['mean_billed_tokens'], ',.0f')} | cache {_number(cell['cache_hit_pct'], '.1f', '%')}"
        + (" | Pareto" if cell["pareto_optimal"] else "")
    )


def _recommendation_line(rec: Row) -> str:
    old, new = rec["baseline"], rec["candidate"]
    return (
        f"  {rec['subject']}: {old['model']}:{old['effort']} -> {new['model']}:{new['effort']}"
        f" (first-pass {_rate(old['first_pass_rate'])} -> {_rate(new['first_pass_rate'])} of {new['outcomes']},"
        f" billed {old['mean_billed_tokens']:,.0f} -> {new['mean_billed_tokens']:,.0f},"
        f" -{rec['billed_tokens_saved_pct']}%)"
    )


def _comparison_line(entry: Row) -> str:
    if entry["delta"] is None:
        side = "baseline" if entry["baseline"] else "candidate"
        return f"  {entry['subject']}: only in {side}"
    changes = ", ".join(
        f"{metric} {_number(entry['baseline'][metric], ',.10g')} -> {_number(entry['candidate'][metric], ',.10g')}"
        for metric in _HIGHER_IS_BETTER
    )
    verdict = f"REGRESSED ({', '.join(entry['regressions'])})" if entry["regressions"] else "ok"
    return f"  {entry['subject']}: {verdict}: {changes}"


def format_model_report(report: Row) -> str:
    """Renders the `eval-models` terminal summary."""
    inputs = report["inputs"]
    lines = [
        f"Model evaluation (min quality {report['min_quality']}): {inputs['measured_sessions']} measured session(s);"
        f" not scored: {inputs['external_sessions']} external, {inputs['unmeasured_sessions']} unmeasured session(s),"
        f" {inputs['unattributed_delegations']} unattributed delegation(s)",
        *map(_cell_line, report["cells"]),
        "Tier-down recommendations:",
        *(map(_recommendation_line, report["recommendations"]) if report["recommendations"] else ["  none"]),
    ]
    if comparison := report["compare"]:
        lines.append(f"Compare {comparison['baseline']} -> {comparison['candidate']}:")
        lines.extend(
            map(_comparison_line, comparison["subjects"]) if comparison["subjects"] else ["  no matching runs"]
        )
    return "\n".join(lines)
