"""Claude Code transcript usage and list-price Estimated Spend (ADR-0010).

The transcript JSONL schema is undocumented, so parsing is defensive: assistant lines are split per content
block (dedupe by message id + request id), cache fields default to zero, and unknown models stay unpriced.
`post` stays offline-capable (ADR-0001): `read_claude_usage` is the transcript adapter returning normalized
`HarnessUsage`, and `estimate_spend` is a pure function over an injected static price table.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from antigravity_guard.skill_receipts import SESSION_ID_SAFE_RE

EMBEDDED_DATE = "2026-12-10"
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: float
    write_5m: float
    write_1h: float
    read: float
    output: float


# model key -> list of (max prompt tokens or None, Price); one tier unless the page splits a model by prompt size.
PriceTable = dict[str, list[tuple[int | None, Price]]]


def _p(i: float, w5: float, w1: float, r: float, o: float) -> list[tuple[int | None, Price]]:
    return [(None, Price(i, w5, w1, r, o))]


EMBEDDED_PRICES: PriceTable = {
    "claude-fable-5-2": _p(8, 10, 16, 0.20, 40),
    "claude-fable-5-1": _p(10, 12.5, 20, 0.25, 50),
    "claude-fable-5": _p(10, 12.5, 20, 1, 50),
    "claude-opus-5-5": _p(4, 5, 8, 0.20, 20),
    "claude-opus-5": _p(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-8": _p(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-7": _p(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-6": _p(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-5": _p(5, 6.25, 10, 0.50, 25),
    "claude-opus-4-1": _p(15, 18.75, 30, 1.50, 75),
    "claude-opus-4": _p(15, 18.75, 30, 1.50, 75),
    "claude-sonnet-5-5": _p(2, 2.5, 4, 0.10, 10),
    "claude-sonnet-5": _p(2, 2.5, 4, 0.20, 10),
    "claude-sonnet-4-6": _p(3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4-5": _p(3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4": _p(3, 3.75, 6, 0.30, 15),
    "claude-haiku-5-5": [
        (100_000, Price(0.10, 0.125, 0.20, 0.01, 0.50)),
        (None, Price(0.50, 0.625, 1, 0.05, 2.50)),
    ],
    "claude-haiku-4-5": _p(1, 1.25, 2, 0.10, 5),
}


def normalize_model_id(model: str) -> str:
    """`claude-haiku-4-5-20251001[1m]` -> `claude-haiku-4-5`."""
    return _DATE_SUFFIX_RE.sub("", model.split("[", 1)[0].strip().lower())


def load_prices() -> tuple[PriceTable, str]:
    """Returns the static price table and its source label; never touches the network."""
    return EMBEDDED_PRICES, f"embedded list prices dated {EMBEDDED_DATE}"


def price_for(table: PriceTable, model: str, prompt_tokens: int) -> Price | None:
    """Looks up a model's price for one request; tiered rows are chosen by that request's prompt size."""
    tiers = table.get(normalize_model_id(model))
    if not tiers:
        return None
    for limit, price in tiers:
        if limit is None or prompt_tokens <= limit:
            return price
    return None


def request_cost(price: Price, usage: dict[str, int]) -> float:
    """Standard-rate USD for one request's usage record."""
    return (
        usage["input"] * price.input
        + usage["write_5m"] * price.write_5m
        + usage["write_1h"] * price.write_1h
        + usage["read"] * price.read
        + usage["output"] * price.output
    ) / 1_000_000


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _usage_record(usage: dict[str, Any]) -> dict[str, int]:
    created = _int(usage.get("cache_creation_input_tokens"))
    breakdown = usage.get("cache_creation")
    w5 = w1 = 0
    if isinstance(breakdown, dict):
        w5 = _int(breakdown.get("ephemeral_5m_input_tokens"))
        w1 = _int(breakdown.get("ephemeral_1h_input_tokens"))
    if w5 + w1 == 0:
        w5 = created
    return {
        "input": _int(usage.get("input_tokens")),
        "write_5m": w5,
        "write_1h": w1,
        "read": _int(usage.get("cache_read_input_tokens")),
        "output": _int(usage.get("output_tokens")),
    }


def parse_transcript(path: Path) -> dict[tuple[str, str], tuple[str, dict[str, int]]]:
    """Returns `{(message.id, requestId): (model, usage)}`; later lines of one request replace earlier ones."""
    out: dict[tuple[str, str], tuple[str, dict[str, int]]] = {}
    try:
        handle = path.open(encoding="utf-8", errors="replace")
    except OSError:
        return out
    with handle:
        for raw in handle:
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                continue
            msg = row.get("message") if isinstance(row, dict) else None
            if not isinstance(msg, dict) or row.get("type") != "assistant" or not isinstance(msg.get("usage"), dict):
                continue
            model = str(msg.get("model") or "")
            if not model or model.startswith("<"):
                continue
            key = (str(msg.get("id") or row.get("uuid") or ""), str(row.get("requestId") or ""))
            out[key] = (model, _usage_record(msg["usage"]))
    return out


def find_transcript(session_id: str, home: Path | None = None) -> Path | None:
    """Locates `~/.claude/projects/*/<session>.jsonl`."""
    if not SESSION_ID_SAFE_RE.fullmatch(session_id):
        return None
    projects = (home or Path.home()) / ".claude" / "projects"
    for candidate in sorted(projects.glob(f"*/{session_id}.jsonl")):
        if candidate.is_file():
            return candidate
    return None


@dataclass(frozen=True)
class HarnessUsage:
    """Normalized per-request usage for one session: `{(message id, request id): (model, token_counters)}`."""

    session_id: str
    requests: dict[tuple[str, str], tuple[str, dict[str, int]]]


def read_claude_usage(session_id: str, home: Path | None = None) -> HarnessUsage | None:
    """UsageSource adapter: Claude transcript plus subagent logs; None if no transcript is found."""
    main = find_transcript(session_id, home)
    if main is None:
        return None
    files = [main, *sorted((main.parent / session_id / "subagents").glob("agent-*.jsonl"))]
    requests: dict[tuple[str, str], tuple[str, dict[str, int]]] = {}
    for f in files:
        requests.update(parse_transcript(f))
    return HarnessUsage(session_id, requests)


def estimate_spend(usage: HarnessUsage, table: PriceTable) -> dict[str, Any]:
    """Pure: Estimated Spend from normalized usage and an injected price table."""
    totals = {"input": 0, "write_5m": 0, "write_1h": 0, "read": 0, "output": 0}
    cost = 0.0
    unpriced: set[str] = set()
    models: set[str] = set()
    for model, counters in usage.requests.values():
        for k, v in counters.items():
            totals[k] += v
        models.add(normalize_model_id(model))
        prompt = counters["input"] + counters["write_5m"] + counters["write_1h"] + counters["read"]
        price = price_for(table, model, prompt)
        if price is None:
            unpriced.add(normalize_model_id(model))
        else:
            cost += request_cost(price, counters)
    return {
        "session_id": usage.session_id,
        "requests": len(usage.requests),
        "models": sorted(models),
        "unpriced_models": sorted(unpriced),
        "tokens": totals,
        "estimated_cost_usd": round(cost, 4),
    }


def session_estimated_spend(session_id: str, table: PriceTable, home: Path | None = None) -> dict[str, Any] | None:
    """Convenience composition of the adapter and the pure estimator."""
    usage = read_claude_usage(session_id, home)
    return None if usage is None else estimate_spend(usage, table)
