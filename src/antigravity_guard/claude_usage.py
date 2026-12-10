"""Claude Code transcript usage and list-price Estimated Spend (ADR-0010).

The transcript JSONL schema is undocumented, so parsing is defensive: assistant lines are split per content
block (dedupe by message id + request id), cache fields default to zero, and unknown models stay unpriced.
Anthropic publishes no price API, so list prices are scraped from the pricing docs markdown, validated,
cached for 24 hours, and replaced by an embedded dated table on any failure.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
CACHE_TTL_SEC = 24 * 3600
FETCH_TIMEOUT_SEC = 5
EMBEDDED_DATE = "2026-12-10"
_SAFE_SID_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")
_PRICE_RE = re.compile(r"\$\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*MTok", re.IGNORECASE)
_TIER_RE = re.compile(r"for prompts (up to|over) ([0-9,]+) tokens", re.IGNORECASE)
_SUP_RE = re.compile(r"<sup>.*?</sup>", re.IGNORECASE | re.DOTALL)
_PAREN_RE = re.compile(r"\s*\((?:[^()]|\([^()]*\))*\)")
_MODEL_COL = "model"
_COLUMNS = {
    "input": "base input tokens",
    "write_5m": "5m cache writes",
    "write_1h": "1h cache writes",
    "read": "cache hits and refreshes",
    "output": "output tokens",
}
_MAX_PRICE = 1000.0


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


def model_key(display_name: str) -> str:
    """`Claude Opus 5.5 (note)` -> `claude-opus-5-5`."""
    name = _PAREN_RE.sub("", _SUP_RE.sub("", display_name)).strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", name).strip("-")


def normalize_model_id(model: str) -> str:
    """`claude-haiku-4-5-20251001[1m]` -> `claude-haiku-4-5`."""
    return _DATE_SUFFIX_RE.sub("", model.split("[", 1)[0].strip().lower())


def _row_prices(cells: list[str], index: dict[str, int]) -> Price | None:
    """Cells must cover max(index.values()); `_parse_row` guarantees this."""
    vals: dict[str, float] = {}
    for field, col in _COLUMNS.items():
        match = _PRICE_RE.search(_SUP_RE.sub("", cells[index[col]]))
        if match is None:
            return None
        vals[field] = float(match.group(1))
    return Price(vals["input"], vals["write_5m"], vals["write_1h"], vals["read"], vals["output"])


def _price_is_sane(p: Price) -> bool:
    values = (p.input, p.write_5m, p.write_1h, p.read, p.output)
    return (
        all(0 < v <= _MAX_PRICE for v in values)
        and p.output >= p.input
        and p.read <= p.input
        and p.input <= p.write_5m <= p.write_1h
    )


def _parse_row(raw: list[str], index: dict[str, int]) -> tuple[str, int | None, Price] | None:
    """One table row -> `(model_key, tier_limit, Price)`; None if malformed or implausible."""
    if len(raw) <= max(index.values()):
        return None
    price = _row_prices(raw, index)
    if price is None or not _price_is_sane(price):
        return None
    tier = _TIER_RE.search(raw[0])
    if tier is None:
        return model_key(raw[0]), None, price
    limit = int(tier.group(2).replace(",", ""))
    return model_key(_TIER_RE.sub("", raw[0])), (limit if tier.group(1).lower() == "up to" else None), price


def _find_header(lines: list[str]) -> tuple[int, dict[str, int]] | None:
    for i, line in enumerate(lines):
        cells = [c.strip().lower() for c in line.strip().strip("|").split("|")]
        if line.lstrip().startswith("|") and cells[:1] == [_MODEL_COL] and all(c in cells for c in _COLUMNS.values()):
            return i, {**{col: cells.index(col) for col in _COLUMNS.values()}, _MODEL_COL: 0}
    return None


def parse_pricing_markdown(text: str) -> PriceTable | None:
    """Parses the first table whose header has the five price columns, by header name. None when invalid."""
    lines = text.splitlines()
    header = _find_header(lines)
    if header is None:
        return None
    start, index = header
    table: PriceTable = {}
    for row in lines[start + 2 :]:
        if not row.lstrip().startswith("|"):
            break
        parsed = _parse_row([c.strip() for c in row.strip().strip("|").split("|")], index)
        if parsed is None:
            return None
        key, limit, price = parsed
        table.setdefault(key, []).append((limit, price))
    return table if len(table) >= 3 else None


def _cache_path() -> Path:
    base = os.getenv("ANTIGRAVITY_GUARD_CACHE_DIR") or os.path.join(
        os.path.expanduser("~"), ".cache", "antigravity-guard"
    )
    return Path(base) / "claude-prices.json"


def _fetch_pricing_markdown() -> str | None:
    req = urllib.request.Request(PRICING_URL, headers={"Accept": "text/markdown", "User-Agent": "antigravity-guard"})  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SEC) as resp:  # noqa: S310
            return resp.read().decode("utf-8", errors="replace")
    except Exception:
        return None


def _serialize(table: PriceTable) -> dict[str, Any]:
    return {k: [[limit, vars(p)] for limit, p in tiers] for k, tiers in table.items()}


def _deserialize(raw: Any) -> PriceTable | None:
    try:
        return {k: [(lim, Price(**p)) for lim, p in tiers] for k, tiers in raw.items()}
    except Exception:
        return None


def _read_cache(now: float) -> tuple[PriceTable, str] | None:
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
        if now - float(data["fetched_at"]) > CACHE_TTL_SEC:
            return None
        table = _deserialize(data["prices"])
    except Exception:
        return None
    if not table:
        return None
    return table, f"cached list prices fetched {time.strftime('%Y-%m-%d', time.gmtime(float(data['fetched_at'])))}"


def load_prices(now: float | None = None) -> tuple[PriceTable, str]:
    """Returns `(table, source_label)`: fresh cache, else live scrape, else the embedded table."""
    ts = time.time() if now is None else now
    cached = _read_cache(ts)
    if cached is not None:
        return cached
    text = _fetch_pricing_markdown()
    table = parse_pricing_markdown(text) if text else None
    if table is not None:
        try:
            path = _cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"fetched_at": ts, "prices": _serialize(table)}), encoding="utf-8")
        except OSError:
            pass
        return table, f"live list prices fetched {time.strftime('%Y-%m-%d', time.gmtime(ts))}"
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
    if not _SAFE_SID_RE.match(session_id):
        return None
    projects = (home or Path.home()) / ".claude" / "projects"
    for candidate in sorted(projects.glob(f"*/{session_id}.jsonl")):
        if candidate.is_file():
            return candidate
    return None


def session_estimated_spend(session_id: str, table: PriceTable, home: Path | None = None) -> dict[str, Any] | None:
    """Estimated Spend for a Claude session including its subagent logs; None if no transcript is found."""
    main = find_transcript(session_id, home)
    if main is None:
        return None
    files = [main, *sorted((main.parent / session_id / "subagents").glob("agent-*.jsonl"))]
    requests: dict[tuple[str, str], tuple[str, dict[str, int]]] = {}
    for f in files:
        requests.update(parse_transcript(f))
    totals = {"input": 0, "write_5m": 0, "write_1h": 0, "read": 0, "output": 0}
    cost = 0.0
    unpriced: set[str] = set()
    models: set[str] = set()
    for model, usage in requests.values():
        for k, v in usage.items():
            totals[k] += v
        models.add(normalize_model_id(model))
        prompt = usage["input"] + usage["write_5m"] + usage["write_1h"] + usage["read"]
        price = price_for(table, model, prompt)
        if price is None:
            unpriced.add(normalize_model_id(model))
        else:
            cost += request_cost(price, usage)
    return {
        "session_id": session_id,
        "requests": len(requests),
        "models": sorted(models),
        "unpriced_models": sorted(unpriced),
        "tokens": totals,
        "estimated_cost_usd": round(cost, 4),
    }
