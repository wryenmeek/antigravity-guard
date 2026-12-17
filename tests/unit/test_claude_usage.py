from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import antigravity_guard.cli as guard_cli
from antigravity_guard import claude_usage as cu
from antigravity_guard import telemetry


def test_normalize_model_id() -> None:
    assert cu.normalize_model_id("claude-haiku-4-5-20251001[1m]") == "claude-haiku-4-5"


def test_haiku_tier_is_chosen_per_request() -> None:
    table = cu.EMBEDDED_PRICES
    low = cu.price_for(table, "claude-haiku-5-5", 100_000)
    high = cu.price_for(table, "claude-haiku-5-5", 100_001)
    assert low is not None and high is not None
    assert low.input == 0.10 and high.input == 0.50
    assert cu.price_for(table, "claude-gpt-6-luna[1m]", 10) is None


def test_load_prices_is_static_and_offline() -> None:
    table, src = cu.load_prices()
    assert table is cu.EMBEDDED_PRICES and src.startswith("embedded")


def test_estimate_spend_is_pure_over_injected_table() -> None:
    usage = cu.HarnessUsage(
        "s",
        {("m", "r"): ("claude-sonnet-5-5", {"input": 1_000_000, "write_5m": 0, "write_1h": 0, "read": 0, "output": 0})},
    )
    assert cu.estimate_spend(usage, cu.EMBEDDED_PRICES)["estimated_cost_usd"] == 2.0
    custom = {"claude-sonnet-5-5": [(None, cu.Price(1, 1, 1, 1, 1))]}
    assert cu.estimate_spend(usage, custom)["estimated_cost_usd"] == 1.0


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


def _post_report(monkeypatch: pytest.MonkeyPatch, home: Path, trailer: str) -> str:
    """Runs the public report path for one commit trailer and returns the posted comment body."""
    monkeypatch.setenv("HOME", str(home))
    commits = [{"oid": "abcdef1234", "messageHeadline": "feat: estimate", "messageBody": trailer}]
    captured: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> MagicMock:
        captured.append(cmd)
        return MagicMock(returncode=0, stdout="https://github.com/o/r/pull/7#issuecomment-1", stderr="")

    with (
        patch.object(guard_cli, "get_pr_commits", return_value=commits),
        patch("subprocess.run", side_effect=fake_run),
    ):
        assert telemetry.generate_and_post_telemetry(7, repo="o/r") is True
    cmd = next(c for c in captured if c[:3] == ["gh", "pr", "comment"])
    return cmd[cmd.index("--body") + 1]


def test_report_includes_claude_estimate_and_receipt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_session(tmp_path, "sid-abc-123")
    body = _post_report(monkeypatch, tmp_path, "Claude-Session-ID: sid-abc-123")
    assert "Claude Estimated Spend" in body and "Not Billed Tokens" in body
    assert "unpriced: claude-gpt-6-luna" in body
    # sonnet 0.00492 + haiku 0.0020625 = 0.0069825, rounded to cents
    assert '"claude_estimated_spend_usd": 0.01' in body
    assert "embedded" in body


def test_report_omits_estimate_for_non_claude_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_session(tmp_path, "x1x1")
    body = _post_report(monkeypatch, tmp_path, "External-Session-ID: x1x1 (Other)")
    assert "Claude Estimated Spend" not in body
    assert "External / Non-Antigravity Session Attestation" in body


def test_report_omits_estimate_when_claude_transcript_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    body = _post_report(monkeypatch, tmp_path, "Claude-Session-ID: sid-abc-123")
    assert "Claude Estimated Spend" not in body
    assert "External / Non-Antigravity Session Attestation" in body
