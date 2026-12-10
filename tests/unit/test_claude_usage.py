from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard import claude_usage as cu
from antigravity_guard import telemetry

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "claude_pricing.md"


@pytest.fixture(autouse=True)
def _cache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTIGRAVITY_GUARD_CACHE_DIR", str(tmp_path / "cache"))


def test_pinned_pricing_fixture_matches_embedded_table() -> None:
    """Fails when the pricing page layout drifts or the embedded fallback goes stale."""
    table = cu.parse_pricing_markdown(FIXTURE.read_text(encoding="utf-8"))
    assert table is not None
    for key, tiers in cu.EMBEDDED_PRICES.items():
        assert table[key] == tiers


def test_model_key_and_normalize() -> None:
    assert cu.model_key("Claude Opus 5.5 ([note](https://x.y/z)) <sup>1</sup>") == "claude-opus-5-5"
    assert cu.normalize_model_id("claude-haiku-4-5-20251001[1m]") == "claude-haiku-4-5"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t.replace("Base input tokens", "Renamed column"),
        lambda t: t.replace("$8 / MTok", "$0 / MTok", 1),
        lambda t: t.replace("$40 / MTok", "$1 / MTok", 1),
        lambda t: t.replace("$8 / MTok", "free", 1),
        lambda t: "no table here",
    ],
)
def test_parse_rejects_invalid_tables(mutate: Any) -> None:
    assert cu.parse_pricing_markdown(mutate(FIXTURE.read_text(encoding="utf-8"))) is None


def test_haiku_tier_is_chosen_per_request() -> None:
    table = cu.EMBEDDED_PRICES
    low = cu.price_for(table, "claude-haiku-5-5", 100_000)
    high = cu.price_for(table, "claude-haiku-5-5", 100_001)
    assert low is not None and high is not None
    assert low.input == 0.10 and high.input == 0.50
    assert cu.price_for(table, "claude-gpt-6-luna[1m]", 10) is None


def test_load_prices_live_cache_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    calls = {"n": 0}

    def fetch() -> str | None:
        calls["n"] += 1
        return text

    monkeypatch.setattr(cu, "_fetch_pricing_markdown", fetch)
    _, src = cu.load_prices(now=1_000_000.0)
    assert src.startswith("live")
    _, src2 = cu.load_prices(now=1_000_000.0 + 60)
    assert src2.startswith("cached") and calls["n"] == 1
    # expired cache refetches
    cu.load_prices(now=1_000_000.0 + cu.CACHE_TTL_SEC + 1)
    assert calls["n"] == 2

    monkeypatch.setenv("ANTIGRAVITY_GUARD_CACHE_DIR", str(Path(cu._cache_path()).parent / "other"))
    monkeypatch.setattr(cu, "_fetch_pricing_markdown", lambda: None)
    table, src3 = cu.load_prices()
    assert src3.startswith("embedded") and table is cu.EMBEDDED_PRICES

    monkeypatch.setattr(cu, "_fetch_pricing_markdown", lambda: "garbage")
    assert cu.load_prices()[1].startswith("embedded")


def test_corrupt_cache_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    path = cu._cache_path()
    path.parent.mkdir(parents=True)
    path.write_text("{bad", encoding="utf-8")
    monkeypatch.setattr(cu, "_fetch_pricing_markdown", lambda: None)
    assert cu.load_prices(now=time.time())[1].startswith("embedded")


def _line(mid: str, rid: str, model: str, usage: dict[str, Any], kind: str = "assistant") -> str:
    return json.dumps({"type": kind, "requestId": rid, "message": {"id": mid, "model": model, "usage": usage}})


def _write_session(home: Path, sid: str) -> Path:
    proj = home / ".claude" / "projects" / "-repo"
    (proj / sid / "subagents").mkdir(parents=True)
    main = proj / f"{sid}.jsonl"
    usage = {
        "input_tokens": 10,
        "output_tokens": 100,
        "cache_creation_input_tokens": 1000,
        "cache_creation": {"ephemeral_5m_input_tokens": 400, "ephemeral_1h_input_tokens": 600},
        "cache_read_input_tokens": 5000,
    }
    main.write_text(
        "\n".join(
            [
                _line("m1", "r1", "claude-sonnet-5-5", {"input_tokens": 1, "output_tokens": 1}),  # superseded
                _line("m1", "r1", "claude-sonnet-5-5", usage),  # same request, later line wins
                _line("m2", "r2", "claude-gpt-6-luna[1m]", {"input_tokens": 5, "output_tokens": 5}),
                _line("m3", "r3", "<synthetic>", {"input_tokens": 9}),
                _line("m4", "r4", "claude-sonnet-5-5", usage, kind="user"),
                "not json",
                json.dumps({"type": "assistant", "message": {"model": "x", "usage": "bad"}}),
                json.dumps([1]),
            ]
        ),
        encoding="utf-8",
    )
    (proj / sid / "subagents" / "agent-0123456789abcdef0.jsonl").write_text(
        _line(
            "s1",
            "q1",
            "claude-haiku-4-5-20251001",
            {"input_tokens": 1000, "output_tokens": 200, "cache_creation_input_tokens": 50},
        ),
        encoding="utf-8",
    )
    return main


def test_session_estimated_spend_dedupes_and_prices(tmp_path: Path) -> None:
    _write_session(tmp_path, "sid-abc-123")
    est = cu.session_estimated_spend("sid-abc-123", cu.EMBEDDED_PRICES, home=tmp_path)
    assert est is not None
    assert est["requests"] == 3
    assert est["unpriced_models"] == ["claude-gpt-6-luna"]
    assert est["tokens"]["write_5m"] == 400 + 50 and est["tokens"]["write_1h"] == 600
    sonnet = (10 * 2 + 400 * 2.5 + 600 * 4 + 5000 * 0.10 + 100 * 10) / 1e6
    haiku = (1000 * 1 + 50 * 1.25 + 200 * 5) / 1e6
    assert est["estimated_cost_usd"] == pytest.approx(round(sonnet + haiku, 4), abs=1e-4)


def test_find_transcript_rejects_unsafe_and_missing(tmp_path: Path) -> None:
    assert cu.find_transcript("../etc/passwd", tmp_path) is None
    assert cu.find_transcript("missing-session", tmp_path) is None
    assert cu.session_estimated_spend("missing-session", cu.EMBEDDED_PRICES, home=tmp_path) is None
    assert cu.parse_transcript(tmp_path / "nope.jsonl") == {}


def test_estimate_section_and_receipt_in_report() -> None:
    est = [
        {
            "session_id": "sid-abc-123",
            "requests": 2,
            "models": ["claude-sonnet-5-5"],
            "unpriced_models": ["claude-gpt-6-luna"],
            "tokens": {"input": 1, "write_5m": 2, "write_1h": 3, "read": 4, "output": 5},
            "estimated_cost_usd": 1.5,
        }
    ]
    assert telemetry._build_estimated_spend_section([], "x") == ""
    md = telemetry._build_telemetry_markdown(
        7,
        "o/r",
        [],
        telemetry._aggregate_session_totals([]),
        external_sessions=[{"sha": "abc", "session_id": "sid-abc-123", "tool": "Claude Code"}],
        estimates=est,
        price_source="embedded list prices dated 2026-12-10",
    )
    assert "Claude Estimated Spend" in md and "Not Billed Tokens" in md and "unpriced: claude-gpt-6-luna" in md
    assert '"claude_estimated_spend_usd": 1.5' in md


def test_estimate_claude_sessions_only_prices_claude(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cu, "load_prices", lambda: (cu.EMBEDDED_PRICES, "src"))
    monkeypatch.setattr(cu, "session_estimated_spend", lambda sid, table: {"session_id": sid})
    assert telemetry._estimate_claude_sessions([{"sha": "a", "session_id": "x1x1", "tool": "Other"}]) == ([], "")
    got, src = telemetry._estimate_claude_sessions([{"sha": "a", "session_id": "abcd", "tool": "Claude Code"}])
    assert got == [{"session_id": "abcd"}] and src == "src"
