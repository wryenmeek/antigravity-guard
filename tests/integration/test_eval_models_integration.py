"""#102: `eval-models` end to end through `antigravity_guard.cli.main` over real SQLite, JSONL and ledger files."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from tests.model_eval_fixtures import BIG, SKILL, SMALL, T0, EvalCli, EvalWorld, session_uuid
from tests.model_eval_fixtures import cli as cli
from tests.model_eval_fixtures import world as world


def _cells(report: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    return {(c["subject"], c["model"], c["effort"]): c for c in report["cells"]}


def test_scores_a_cell_from_every_source(world: EvalWorld, cli: EvalCli) -> None:
    """Telemetry, receipts, ledgers and router requests join by session ID into one cell."""
    world.run("a", SKILL, BIG, receipts=3, uncached=1000, cached=3000, output=500, turns=2)
    world.run("b", SKILL, BIG, clean=False, uncached=3000, cached=1000, output=100)
    world.route("a", effort="high", profile="review", cache_read_input_tokens=70, reasoning_tokens=5)
    world.route("a", effort="high", profile="review", cache_read_input_tokens=30, reasoning_tokens=None)
    world.route("b", effort="high", profile="deep")
    world.route("other", effort="low")
    report = cli.json("--routes", str(world.routes))

    assert report["schema_version"] == 1
    assert report["problems"] == []
    assert report["inputs"] == {
        "skill_receipts": 4,
        "measured_sessions": 2,
        "external_sessions": 0,
        "unmeasured_sessions": 0,
        "unattributed_delegations": 0,
        "completed_ledgers": 2,
        "route_requests": 4,
        "matched_route_requests": 3,
    }
    assert report["cells"] == [
        {
            "subject": SKILL,
            "model": BIG,
            "effort": "high",
            "runs": 2,
            "outcomes": 2,
            "first_pass_rate": 0.5,
            "mean_turns": 1.5,
            "mean_retries": 1.0,
            # a: 2 * (1000 + 0.25 * 3000 + 500) = 4500; b: 3000 + 250 + 100 = 3350
            "mean_billed_tokens": 3925.0,
            "cache_hit_pct": 58.3,  # 7000 / 12000
            "routes": {
                "requests": 3,
                "cache_read_input_tokens": 100,
                "reasoning_tokens": 5,
                "profiles": ["deep", "review"],
            },
            "pareto_optimal": True,
        }
    ]


def test_empty_history_is_reported_and_fails_only_in_strict_mode(world: EvalWorld, cli: EvalCli) -> None:
    report = cli.json()
    assert report["cells"] == report["recommendations"] == []
    assert report["problems"] == ["No matching Skill Receipts found"]
    assert cli()[0] == 0
    code, out, err = cli("--strict", "--json")
    assert code == 1
    assert json.loads(out)["problems"] == report["problems"]
    assert err == "ERROR: No matching Skill Receipts found\n"


def test_unknown_audit_phase_fails_strict_mode(world: EvalWorld, cli: EvalCli) -> None:
    world.run("valid", SKILL, BIG)
    world.ledger("invalid", phase="VERIFIED_COMPLTE")

    report = cli.json()
    assert report["inputs"]["completed_ledgers"] == 1
    assert report["problems"] == ["Unreadable Issue Audit Ledger: issue_2_audit.json"]
    code, _out, err = cli("--strict", "--json")
    assert code == 1
    assert "Unreadable Issue Audit Ledger: issue_2_audit.json" in err


def test_missing_route_log_leaves_effort_unknown(world: EvalWorld, cli: EvalCli) -> None:
    world.run("a", SKILL, BIG)
    report = cli.json()
    assert report["cells"][0]["effort"] == "unknown"
    assert report["cells"][0]["routes"] is None
    assert report["inputs"]["route_requests"] is None
    assert cli("--strict")[0] == 0  # the router log is optional

    code, _out, err = cli("--strict", "--routes", str(world.home / "missing.jsonl"))
    assert code == 1  # but a file that the caller names must exist
    assert "Cannot read the router request log: missing.jsonl" in err


def test_retry_trap_does_not_make_the_low_tier_look_cheap(world: EvalWorld, cli: EvalCli) -> None:
    """`low` is cheapest per turn, but it retries until it costs more than `medium`, so `medium` wins."""
    for i in range(2):
        world.run(f"high{i}", SKILL, SMALL, uncached=9_000)
        world.route(f"high{i}", effort="high")
        world.run(f"medium{i}", SKILL, SMALL, uncached=4_000)
        world.route(f"medium{i}", effort="medium")
        world.run(f"low{i}", SKILL, SMALL, uncached=1_000, turns=6, receipts=6)
        world.route(f"low{i}", effort="low")
    report = cli.json("--routes", str(world.routes))
    cells = _cells(report)
    low = cells[(SKILL, SMALL, "low")]
    assert (low["mean_retries"], low["mean_billed_tokens"]) == (5.0, 6000.0)
    assert low["pareto_optimal"] is False
    assert cells[(SKILL, SMALL, "medium")]["pareto_optimal"] is True
    assert report["recommendations"] == [
        {
            "subject": SKILL,
            "baseline": {
                "model": SMALL,
                "effort": "high",
                "outcomes": 2,
                "first_pass_rate": 1.0,
                "mean_billed_tokens": 9000.0,
            },
            "candidate": {
                "model": SMALL,
                "effort": "medium",
                "outcomes": 2,
                "first_pass_rate": 1.0,
                "mean_billed_tokens": 4000.0,
            },
            "billed_tokens_saved_pct": 55.6,
        }
    ]


def test_claude_sessions_are_excluded_from_billed_tokens(world: EvalWorld, cli: EvalCli) -> None:
    """A Claude Code session only has Estimated Spend: it is counted as external and never scored."""
    world.run("native", SKILL, BIG, uncached=2_000)
    baseline = cli.json()["cells"]
    world.receipt("claude", SKILL, tool="Skill")
    world.receipt("claude", "subagent:general-purpose", tool="Agent")
    world.ledger("claude", clean=False)
    transcript = world.home / ".claude" / "projects" / "p" / f"{session_uuid('claude')}.jsonl"
    transcript.parent.mkdir(parents=True)
    usage = {"input_tokens": 900_000, "output_tokens": 900_000}
    transcript.write_text(
        json.dumps({"type": "assistant", "message": {"id": "m", "model": "claude-opus-5", "usage": usage}}) + "\n",
        encoding="utf-8",
    )
    world.receipt("lost", SKILL)
    report = cli.json()
    assert report["cells"] == baseline
    assert report["inputs"]["external_sessions"] == 1
    assert report["inputs"]["unmeasured_sessions"] == 1
    assert report["inputs"]["unattributed_delegations"] == 0


def test_compare_tiers_reports_deltas_and_regressions(world: EvalWorld, cli: EvalCli) -> None:
    world.run("a", SKILL, BIG, uncached=1_000, cached=9_000)
    world.run("b", SKILL, SMALL, clean=False, receipts=2, uncached=5_000, cached=5_000)
    world.run("c", "tdd", BIG)
    code, out, _err = cli("--compare", BIG, f"{SMALL}:unknown", "--json")
    assert code == 0  # a regression is a finding, not a failed evaluation
    comparison = json.loads(out)["compare"]
    assert (comparison["baseline"], comparison["candidate"]) == (BIG, f"{SMALL}:unknown")
    assert comparison["regressed"] is True
    review, tdd = comparison["subjects"]
    assert review["delta"] == {
        "first_pass_rate": -1.0,
        "mean_turns": 0.0,
        "mean_retries": 1.0,
        "mean_billed_tokens": 3000.0,
        "cache_hit_pct": -40.0,
    }
    assert review["regressions"] == ["first_pass_rate", "mean_retries", "mean_billed_tokens", "cache_hit_pct"]
    assert (tdd["subject"], tdd["candidate"], tdd["delta"], tdd["regressions"]) == ("tdd", None, None, [])


def test_compare_windows_splits_runs_at_the_boundary(world: EvalWorld, cli: EvalCli) -> None:
    """A pre/post window diff catches cache loss after an update; the end of a window is exclusive."""
    day = 86_400
    for name, epoch, uncached, cached in (
        ("before", T0 - day, 100, 900),
        ("at-boundary", T0, 900, 100),
        ("after", T0 + day, 900, 100),
    ):
        world.receipt(name, SKILL, epoch=epoch)
        world.telemetry(name, BIG, uncached=uncached, cached=cached)
        world.ledger(name)
    world.telemetry("undated", BIG)
    world.receipt("undated", SKILL, epoch=None)
    cut = datetime.fromtimestamp(T0, UTC).isoformat()
    entry = cli.json("--compare", f"..{cut}", f"{cut}..")["compare"]["subjects"][0]
    assert (entry["baseline"]["runs"], entry["candidate"]["runs"]) == (1, 2)
    assert entry["regressions"] == ["mean_billed_tokens", "cache_hit_pct"]


def test_json_output_is_deterministic(world: EvalWorld, cli: EvalCli) -> None:
    for i, model in enumerate((SMALL, BIG, SMALL)):
        world.run(f"s{i}", SKILL, model, uncached=1000 + i)
        world.run(f"t{i}", "tdd", model, uncached=1000 + i)
    argv = ("--json", "--compare", BIG, SMALL)
    first = cli(*argv)
    assert first == cli(*argv)
    subjects = [(c["subject"], c["model"]) for c in json.loads(first[1])["cells"]]
    assert subjects == sorted(subjects)
