"""#102: `eval-models` joins, first-pass and retry definitions, ranking rules, and option handling."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from antigravity_guard import model_eval
from antigravity_guard.model_eval import evaluate_models, format_model_report, parse_selector
from tests.conftest import GitWorktreeFixture
from tests.model_eval_fixtures import BIG, SKILL, SMALL, T0, EvalCli, EvalWorld, session_uuid
from tests.model_eval_fixtures import cli as cli
from tests.model_eval_fixtures import world as world


def _only_cell(report: dict[str, Any]) -> dict[str, Any]:
    assert len(report["cells"]) == 1
    return report["cells"][0]


# --- first-pass success ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ledger", "expected"),
    [
        ({}, 1.0),
        ({"findings": []}, 1.0),
        ({"clean": False}, 0.0),  # a VERIFIED finding needed a fix, even though it is remediated now
        ({"acceptance_criteria": [{"status": "IMPLEMENTED"}, {"status": "PARTIAL"}]}, 0.0),
        ({"phase": "SEEDED_OPEN"}, None),  # an open audit has no result yet
    ],
)
def test_first_pass_rate_follows_the_ledger(world: EvalWorld, ledger: dict[str, Any], expected: float | None) -> None:
    world.run("a", SKILL, BIG, clean=None)
    world.ledger("a", **ledger)
    assert _only_cell(evaluate_models(world.repo))["first_pass_rate"] == expected


@pytest.mark.parametrize("phase", ["COMPLETEE", 123])
def test_unknown_ledger_phase_is_reported_as_invalid(world: EvalWorld, phase: Any) -> None:
    world.run("valid", SKILL, BIG)
    world.ledger("invalid", phase=phase)
    report = evaluate_models(world.repo)
    assert report["problems"] == ["Unreadable Issue Audit Ledger: issue_2_audit.json"]
    assert _only_cell(report)["first_pass_rate"] == 1.0


def test_outcome_reaches_the_session_that_launched_the_auditor(world: EvalWorld) -> None:
    world.run("parent", "tdd", BIG, clean=None)
    world.run("unaudited", "tdd", BIG, clean=None)
    world.launched("parent", "auditor-1", "auditor-2")
    world.ledger("auditor-1")
    world.ledger("auditor-2", clean=False)
    world.ledger("someone-else", clean=False)
    cell = _only_cell(evaluate_models(world.repo))
    assert (cell["runs"], cell["outcomes"], cell["first_pass_rate"]) == (2, 2, 0.5)


def test_one_audit_counts_once_for_a_parent_and_its_auditor(world: EvalWorld) -> None:
    """Both sessions are runs of the same tier, but they share one ledger (#102)."""
    world.run("parent", SKILL, BIG, clean=None)
    world.run("auditor", SKILL, BIG, clean=None)
    world.launched("parent", "auditor")
    world.ledger("auditor", clean=False)
    cell = _only_cell(evaluate_models(world.repo))
    assert (cell["runs"], cell["outcomes"], cell["first_pass_rate"]) == (2, 1, 0.0)


@pytest.mark.parametrize("content", ["{bad", "[]", '{"findings": []}', '{"acceptance_criteria": ["x"]}'])
def test_invalid_ledger_is_named_as_a_problem(world: EvalWorld, content: str) -> None:
    world.run("a", SKILL, BIG)
    bad = world.repo / ".infigraph" / "reviews" / "issue_99_audit.json"
    bad.write_text(content, encoding="utf-8")
    report = evaluate_models(world.repo)
    assert report["problems"] == ["Unreadable Issue Audit Ledger: issue_99_audit.json"]
    assert _only_cell(report)["first_pass_rate"] == 1.0


# --- receipts, retries and agents --------------------------------------------------------------------------------


def test_plugin_data_copy_of_a_receipt_is_not_a_retry(world: EvalWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    row = world.receipt("a", SKILL)
    world.telemetry("a", BIG)
    plugin_data = world.home / "plugin-data"
    plugin_data.mkdir()
    (plugin_data / "skill-receipts.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data))
    report = evaluate_models(world.repo)
    assert report["inputs"]["skill_receipts"] == 1
    assert _only_cell(report)["mean_retries"] == 0.0


def test_receipts_without_session_or_measured_turns_are_not_scored(world: EvalWorld) -> None:
    world.receipt("a", "")
    world.receipt("no-usage", SKILL)
    world.telemetry("no-usage", BIG, uncached=0)  # a turn without tokens must not look like a free run
    report = evaluate_models(world.repo)
    assert report["cells"] == []
    assert report["inputs"]["unmeasured_sessions"] == 1
    assert report["problems"] == ["No session with a matching Skill Receipt has a readable conversation database"]


def test_agent_run_is_the_child_session_and_has_no_retry_count(world: EvalWorld) -> None:
    """The parent's model and tokens must not be charged to the agent that it launched."""
    world.receipt("parent", "subagent:research", tool="invoke_subagent")
    world.telemetry("parent", BIG, uncached=500_000)
    world.launched("parent", "child-1", "child-2")
    world.telemetry("child-1", SMALL, uncached=1_000)
    world.telemetry("child-2", SMALL, uncached=3_000)
    cell = _only_cell(evaluate_models(world.repo))
    assert (cell["subject"], cell["model"], cell["runs"]) == ("subagent:research", SMALL, 2)
    assert cell["mean_billed_tokens"] == 2000.0
    assert cell["mean_retries"] is None


def test_agent_children_use_their_own_creation_epochs(world: EvalWorld) -> None:
    boundary = datetime.fromtimestamp(T0, UTC).isoformat()
    world.receipt("parent", "subagent:research", epoch=T0 - 10, tool="invoke_subagent")
    world.telemetry("parent", BIG)
    world.launched("parent", "before", "after", "unknown", epochs={"before": T0 - 1, "after": T0 + 1})
    for child in ("before", "after", "unknown"):
        world.telemetry(child, SMALL)

    compared = evaluate_models(
        world.repo,
        compare=(parse_selector(f"..{boundary}"), parse_selector(f"{boundary}..")),
    )["compare"]
    entry = compared["subjects"][0]
    assert (entry["baseline"]["runs"], entry["candidate"]["runs"]) == (1, 1)


def test_child_creation_epochs_ignore_tool_calls_and_keep_undated_children_unknown(
    world: EvalWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_id = session_uuid("parent")
    created_id = session_uuid("created")
    undated_id = session_uuid("undated")
    unrelated_id = session_uuid("unrelated")
    brain_root = world.home / ".gemini" / "antigravity" / "brain"
    transcript = brain_root / parent_id / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    rows = [
        {
            "type": "GENERIC",
            "status": "DONE",
            "content": f'Created the following subagent:\n{{"conversationId": "{created_id}"}}',
            "tool_calls": [{"name": "invoke_subagent", "args": {"conversationId": unrelated_id}}],
            "epoch": T0,
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "content": f'Created the following subagent:\n{{"conversationId": "{undated_id}"}}',
            "tool_calls": None,
        },
    ]
    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    world.receipt("parent", "subagent:research", tool="invoke_subagent")
    for child in ("created", "undated", "unrelated"):
        world.telemetry(child, SMALL)
    monkeypatch.setattr(
        model_eval, "_discover_child_sessions", lambda _parent_ids: [created_id, undated_id, unrelated_id]
    )
    boundary = datetime.fromtimestamp(T0 - 1, UTC).isoformat()
    report = evaluate_models(world.repo, compare=(parse_selector(f"..{boundary}"), parse_selector(f"{boundary}..")))
    assert _only_cell(report)["runs"] == 3
    entry = report["compare"]["subjects"][0]
    assert entry["baseline"] is None
    assert entry["candidate"]["runs"] == 1


def test_unmeasured_child_sessions_are_counted(world: EvalWorld) -> None:
    world.receipt("parent", "subagent:research", tool="invoke_subagent")
    world.telemetry("parent", BIG)
    world.launched("parent", "measured", "unmeasured")
    world.telemetry("measured", SMALL)

    report = evaluate_models(world.repo)
    assert report["inputs"]["measured_sessions"] == 1
    assert report["inputs"]["unmeasured_sessions"] == 1


def test_children_of_a_session_with_two_agent_kinds_stay_unattributed(world: EvalWorld) -> None:
    for label in ("subagent:research", "workflow:pr-triage"):
        world.receipt("parent", label, tool="invoke_subagent")
    world.telemetry("parent", BIG)
    world.launched("parent", "child")
    world.telemetry("child", SMALL)
    for skill in (None, "subagent:research"):  # a filter must not hide the second kind
        report = evaluate_models(world.repo, skill=skill)
        assert report["cells"] == []
        assert report["inputs"]["unattributed_delegations"] == (2 if skill is None else 1)


def test_unmeasured_child_is_deduplicated_when_agent_kind_is_ambiguous(world: EvalWorld) -> None:
    for label in ("subagent:research", "workflow:pr-triage"):
        world.receipt("parent", label, tool="invoke_subagent")
    world.telemetry("parent", BIG)
    world.launched("parent", "unmeasured")

    inputs = evaluate_models(world.repo)["inputs"]
    assert inputs["unmeasured_sessions"] == 1
    assert inputs["unattributed_delegations"] == 2


def test_skill_filter_accepts_either_separator(world: EvalWorld) -> None:
    world.run("a", SKILL, BIG)
    world.run("b", "tdd", BIG)
    assert _only_cell(evaluate_models(world.repo, skill="CE_code_review"))["subject"] == SKILL
    assert evaluate_models(world.repo, skill="nope")["problems"] == ["No matching Skill Receipts found"]


def test_spellings_of_one_skill_share_a_run(world: EvalWorld) -> None:
    """A second receipt under the other separator is a retry of the same skill, not another skill."""
    world.run("a", SKILL, BIG)
    world.receipt("a", "ce_code_review", epoch=1.0)
    cell = _only_cell(evaluate_models(world.repo))
    assert (cell["subject"], cell["runs"], cell["mean_retries"]) == (SKILL, 1, 1)


# --- models, effort and ranking ----------------------------------------------------------------------------------


def test_sessions_with_several_models_or_efforts_are_never_ranked(world: EvalWorld) -> None:
    world.run("steady", SKILL, BIG, uncached=9_000)
    world.run("switched", SKILL, BIG, uncached=10)
    world.telemetry("switched", SMALL, uncached=10)
    world.run("two-efforts", SKILL, SMALL, uncached=10)
    world.route("two-efforts", effort="low")
    world.route("two-efforts", effort="high")
    world.run("unnamed", SKILL, "", uncached=10)
    report = evaluate_models(world.repo, routes_path=world.routes)
    ranks = {(c["model"], c["effort"]): c["pareto_optimal"] for c in report["cells"]}
    assert ranks == {
        (BIG, "unknown"): True,
        ("mixed", "unknown"): None,
        (SMALL, "mixed"): None,
        ("unknown", "unknown"): None,
    }
    assert report["recommendations"] == []


def _tier(world: EvalWorld, name: str, model: str, passed: int, total: int, **run: Any) -> None:
    for i in range(total):
        world.run(f"{name}{i}", SKILL, model, clean=i < passed, **run)


@pytest.mark.parametrize(("passed", "min_quality", "expected"), [(19, 0.95, 1), (18, 0.95, 0), (18, 0.9, 1)])
def test_quality_tolerance_boundary(world: EvalWorld, passed: int, min_quality: float, expected: int) -> None:
    _tier(world, "big", BIG, 20, 20, uncached=9_000)
    _tier(world, "small", SMALL, passed, 20, uncached=1_000)
    assert len(evaluate_models(world.repo, min_quality=min_quality)["recommendations"]) == expected


def test_tier_is_not_recommended_when_the_baseline_never_passed(world: EvalWorld) -> None:
    """Any tier keeps 95% of a first-pass rate of zero, so a tier that always fails could win on price."""
    world.run("big", SKILL, BIG, uncached=9_000, clean=False)
    world.run("small", SKILL, SMALL, uncached=1_000, clean=False)
    assert evaluate_models(world.repo)["recommendations"] == []


def test_better_quality_and_lower_cost_are_both_pareto_optimal(world: EvalWorld) -> None:
    """A tier is dominated only when another one is at least as good on every metric."""
    _tier(world, "big", BIG, 2, 2, uncached=9_000)
    _tier(world, "small", SMALL, 1, 2, uncached=1_000)
    _tier(world, "worst", "gemini-4-helium", 1, 2, uncached=9_000)
    ranks = {c["model"]: c["pareto_optimal"] for c in evaluate_models(world.repo)["cells"]}
    assert ranks == {BIG: True, SMALL: True, "gemini-4-helium": False}


def test_recommendation_skips_dominated_candidate_before_tie_break(world: EvalWorld) -> None:
    _tier(world, "baseline", BIG, 10, 10, uncached=10_000, turns=2)
    _tier(world, "dominated", "a-dominated", 9, 10, uncached=500, turns=2)
    _tier(world, "dominator", "z-dominator", 19, 20, uncached=1_000)

    report = evaluate_models(world.repo, min_quality=0.9)
    ranks = {c["model"]: c["pareto_optimal"] for c in report["cells"]}
    assert ranks["a-dominated"] is False
    assert report["recommendations"][0]["candidate"]["model"] == "z-dominator"


def test_cheaper_tier_with_more_turns_is_not_recommended(world: EvalWorld) -> None:
    world.run("big", SKILL, BIG, uncached=9_000)
    world.run("small", SKILL, SMALL, uncached=1_000, turns=2)
    assert evaluate_models(world.repo)["recommendations"] == []


def test_equal_cost_is_decided_by_fewer_retries(world: EvalWorld) -> None:
    world.run("big", SKILL, BIG, uncached=9_000)
    world.run("a", SKILL, "a-retries-more", uncached=1_000, receipts=3)
    world.run("b", SKILL, "b-retries-less", uncached=1_000, receipts=2)
    assert evaluate_models(world.repo)["recommendations"][0]["candidate"]["model"] == "b-retries-less"


def test_same_model_needs_known_effort_on_both_sides(world: EvalWorld) -> None:
    """`high -> unknown` names no setting that someone could choose."""
    world.run("high", SKILL, BIG, uncached=9_000)
    world.route("high", effort="high")
    world.run("unlogged", SKILL, BIG, uncached=1_000)
    assert evaluate_models(world.repo, routes_path=world.routes)["recommendations"] == []


def test_route_lines_without_a_session_are_reported(world: EvalWorld) -> None:
    world.run("a", SKILL, BIG)
    world.routes.write_text('{bad\n[1]\n\n{"effort": "low"}\n', encoding="utf-8")
    report = evaluate_models(world.repo, routes_path=world.routes)
    assert report["problems"] == ["3 line(s) of the router request log have no usable session ID"]
    assert report["inputs"]["route_requests"] == 0


def test_route_totals_stay_unknown_without_valid_integer_measurements(world: EvalWorld) -> None:
    world.run("a", SKILL, BIG)
    world.route("a", effort="high", cache_read_input_tokens=None, reasoning_tokens=True)
    world.route("a", effort="high", cache_read_input_tokens="9", reasoning_tokens=1.5)

    routes = _only_cell(evaluate_models(world.repo, routes_path=world.routes))["routes"]
    assert routes["cache_read_input_tokens"] is None
    assert routes["reasoning_tokens"] is None


def test_route_totals_preserve_measured_zero(world: EvalWorld) -> None:
    world.run("a", SKILL, BIG)
    world.route("a", effort="high", cache_read_input_tokens=0, reasoning_tokens=0)

    routes = _only_cell(evaluate_models(world.repo, routes_path=world.routes))["routes"]
    assert routes["cache_read_input_tokens"] == 0
    assert routes["reasoning_tokens"] == 0


def test_routes_auto_discovers_env_var(world: EvalWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    world.run("a", SKILL, BIG)
    world.route("a", effort="high")
    monkeypatch.setenv("CODEX_GATEWAY_REQUEST_LOG_PATH", str(world.routes))
    report = evaluate_models(world.repo)
    assert report["inputs"]["route_requests"] == 1
    assert _only_cell(report)["effort"] == "high"


def test_routes_auto_discovers_default_gateway_log(world: EvalWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_GATEWAY_REQUEST_LOG_PATH", raising=False)
    world.run("a", SKILL, BIG)
    world.route("a", effort="medium")
    default_log = world.home / ".claude" / "model-gateway" / "logs" / "request-routes.jsonl"
    default_log.parent.mkdir(parents=True, exist_ok=True)
    default_log.write_text(world.routes.read_text(encoding="utf-8"), encoding="utf-8")
    report = evaluate_models(world.repo)
    assert report["inputs"]["route_requests"] == 1
    assert _only_cell(report)["effort"] == "medium"


# --- options and text output -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "model", "effort"),
    [("gemini-4-carbon", "gemini-4-carbon", None), ("gemini-4-carbon:high", "gemini-4-carbon", "high")],
)
def test_parse_selector_reads_a_tier(text: str, model: str, effort: str | None) -> None:
    selector = parse_selector(text)
    assert (selector.model, selector.effort) == (model, effort)


@pytest.mark.parametrize(
    "text", ["", ":high", "model:", "..", "soon..later", "2026-12-02..2026-12-01", "2026-12-01..2026-12-01"]
)
def test_parse_selector_rejects_unusable_text(text: str) -> None:
    with pytest.raises(ValueError):
        parse_selector(text)


@pytest.mark.parametrize(
    "argv", [("--min-quality", "0"), ("--min-quality", "1.1"), ("--min-quality", "nan"), ("--compare", "..", "x")]
)
def test_cli_rejects_invalid_option_values(cli: EvalCli, argv: tuple[str, ...]) -> None:
    assert cli(*argv)[0] == 2


def test_strict_fails_when_a_compare_side_matches_nothing(world: EvalWorld, cli: EvalCli) -> None:
    world.run("a", SKILL, BIG)
    argv = ("--compare", BIG, "retired-model")
    assert cli(*argv)[0] == 0
    code, out, err = cli(*argv, "--strict")
    assert code == 1
    assert "ERROR: No run matches --compare retired-model" in err
    assert f"{SKILL}: only in baseline" in out


def test_compare_does_not_call_an_unknown_metric_a_regression(world: EvalWorld) -> None:
    world.run("a", SKILL, BIG)
    world.run("b", SKILL, SMALL, clean=None)
    comparison = evaluate_models(world.repo, compare=(parse_selector(BIG), parse_selector(SMALL)))["compare"]
    assert comparison["subjects"][0]["delta"]["first_pass_rate"] is None
    assert comparison["regressed"] is False


def test_text_report_shows_unknown_values_and_recommendation(world: EvalWorld, cli: EvalCli) -> None:
    world.run("big", SKILL, BIG, uncached=10_000)
    world.run("small", SKILL, SMALL, uncached=2_500)
    world.run("unaudited", "tdd", BIG, clean=None)
    code, out, err = cli("--compare", BIG, SMALL)
    assert code == 0
    assert err == ""
    assert (
        f"{SKILL}: {BIG}:unknown -> {SMALL}:unknown (first-pass 100% -> 100% of 1, billed 10,000 -> 2,500, -75.0%)"
        in out
    )
    assert f"tdd | {BIG}:unknown | runs 1 | first-pass unknown of 0" in out
    assert f"{SKILL}: ok: first_pass_rate 1 -> 1" in out


def test_text_comparison_prints_large_numbers_in_full(world: EvalWorld) -> None:
    world.run("a", SKILL, BIG, uncached=1_234_567)
    world.run("b", SKILL, SMALL, uncached=1_234_999)
    text = format_model_report(evaluate_models(world.repo, compare=(parse_selector(BIG), parse_selector(SMALL))))
    assert "mean_billed_tokens 1,234,567 -> 1,234,999" in text


def test_text_report_without_runs(world: EvalWorld) -> None:
    text = format_model_report(evaluate_models(world.repo, compare=(parse_selector("a"), parse_selector("b"))))
    assert "0 measured session(s)" in text
    assert text.count("none") == 1
    assert "no matching runs" in text


def test_window_starts_at_midnight_utc() -> None:
    selector = parse_selector("2026-12-01..2026-12-02")
    assert (selector.start, selector.end) == (1_796_083_200.0, 1_796_169_600.0)


def test_linked_worktree_also_reads_the_primary_checkout(
    world: EvalWorld, git_worktree_env: GitWorktreeFixture
) -> None:
    """Records may exist in both checkouts: the worktree's ledger wins and none is counted twice."""
    primary = EvalWorld(git_worktree_env.repo_dir, world.home)
    primary.run("a", SKILL, BIG, clean=False)
    primary.run("b", SKILL, BIG)
    worktree = EvalWorld(git_worktree_env.worktree_dir, world.home)
    worktree.ledger("a", clean=True)  # the same issue number as the primary checkout's failed ledger
    report = evaluate_models(worktree.repo)
    assert report["inputs"]["completed_ledgers"] == 2
    assert _only_cell(report)["first_pass_rate"] == 1.0
