"""#60: `issue_refinement_skills` config, refinement-skill suggestions, confirmed init, and drift checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import cli, skill_audit, skill_discovery, skill_receipts

_RULE = {"pattern": "*.py", "required_skills": ["tdd"], "enforcement": "advisory"}


def _write_config(repo: Path, **extra: Any) -> Path:
    cfg = repo / ".github" / "required-skills.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"rules": [_RULE], **extra}), encoding="utf-8")
    return cfg


def _write_skill(home: Path, name: str, description: str, *, root: str = ".gemini/config/skills") -> Path:
    skill_dir = home / root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n", encoding="utf-8")
    return skill_dir


def _suggested(home: Path) -> list[str]:
    return skill_discovery.discover_skills(None, home=home)["suggested_refinement_skills"]


# --- config validation and the single reader ------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [{}, {"issue_refinement_skills": []}, {"issue_refinement_skills": ["triage", "x"]}])
def test_config_accepts_absent_empty_and_valid_refinement_skills(tmp_path: Path, extra: dict[str, Any]) -> None:
    _write_config(tmp_path, **extra)
    assert skill_receipts.validate_required_skills_config(tmp_path) == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("triage", "must be a list"),
        (None, "must be a list"),
        ({"triage": True}, "must be a list"),
        (["triage", "  "], "entry #2 must be a non-empty string"),
        ([7], "entry #1 must be a non-empty string"),
        (["to-issues", "grilling", "To_Issues"], "entry #3 duplicates skill 'To_Issues'"),
    ],
)
def test_config_rejects_malformed_refinement_skills(tmp_path: Path, value: Any, expected: str) -> None:
    _write_config(tmp_path, issue_refinement_skills=value)
    errors = skill_receipts.validate_required_skills_config(tmp_path)
    assert len(errors) == 1 and expected in errors[0]
    ok, report = skill_audit.audit_skills(tmp_path)
    assert not ok and report["errors"] == errors


def test_get_issue_refinement_skills_trims_and_removes_duplicates(tmp_path: Path) -> None:
    _write_config(tmp_path, issue_refinement_skills=[" to-issues ", "To_Issues", "", 3, "grilling"])
    assert skill_receipts.get_issue_refinement_skills(tmp_path) == ["to-issues", "grilling"]


def test_get_issue_refinement_skills_is_empty_when_absent_or_unusable(tmp_path: Path) -> None:
    assert skill_receipts.get_issue_refinement_skills(tmp_path) == []  # not opted in
    cfg = _write_config(tmp_path)
    assert skill_receipts.get_issue_refinement_skills(tmp_path) == []  # key absent
    for text in ("{bad json", '["a list"]', '{"issue_refinement_skills": "triage"}'):
        cfg.write_text(text, encoding="utf-8")
        assert skill_receipts.get_issue_refinement_skills(tmp_path) == []
    cfg.write_bytes(b"\xff\xfe\x00bad")
    assert skill_receipts.get_issue_refinement_skills(tmp_path) == []


# --- suggestions ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "description"),
    [
        ("helper-a", "Move incoming issues through triage states."),
        ("helper-b", "Grill the user about a plan."),
        ("helper-c", "Sharpen the domain model of a project."),
        ("helper-d", "Turn the conversation into a spec."),
        ("helper-e", "Break a plan into small, ordered tickets."),
        ("helper-f", "Run issue discovery with the user."),
        ("to-spec", "Synthesis only."),
    ],
)
def test_discover_suggests_each_refinement_cue(tmp_path: Path, name: str, description: str) -> None:
    _write_skill(tmp_path, name, description)
    assert _suggested(tmp_path) == [name]


@pytest.mark.parametrize(
    "description",
    [
        "Review code. Not for issue triage or writing specs.",
        "Review code. Do not use for triage; run the tests first.",
        "Review code (not for grilling) before a commit.",
        "Fix bugs instead of breaking a plan into tickets.",
        "Triage bug reports. Not for triage of issues.",  # the exclusion cancels the match
        "Review code. Not for multi-step work, e.g. issue triage.",  # "e.g." does not end the clause
        "Review code. Not for planning, i.e. splitting a spec into tickets.",
        "Review code. When NOT to use: issue triage.",
        "Review code. Not suitable for issue triage.",
        "Review code. Not designed for grilling a plan.",
        "Review code. Do NOT trigger for issue triage.",
        "Implement one issue.",  # a weak cue alone is not enough
        "Run multi-PR triage.",  # pull requests, not issues
        "Review a change against its spec.",  # reads a spec, does not write one
    ],
)
def test_discover_does_not_suggest_excluded_or_unrelated_skills(tmp_path: Path, description: str) -> None:
    _write_skill(tmp_path, "helper", description)
    assert _suggested(tmp_path) == []


@pytest.mark.parametrize(
    "description",
    [
        "Not for code review; use for issue triage.",
        "Not for code review but for grilling a plan.",
        "Not for code review. Break a spec into issues.",
        "|\n  - Not for code review\n  - Triage issues",
    ],
)
def test_negative_clause_ends_before_the_next_positive_clause(tmp_path: Path, description: str) -> None:
    _write_skill(tmp_path, "helper", description)
    assert _suggested(tmp_path) == ["helper"]


def test_suggestions_are_ranked_deterministically_and_skip_broken_links(tmp_path: Path) -> None:
    _write_skill(tmp_path, "zeta", "Triage issues.")
    _write_skill(tmp_path, "alpha", "Triage issues.")
    _write_skill(tmp_path, "triage", "Triage issues.")
    _write_skill(tmp_path, "partial", "Triage issues and write specs. Not for grilling.")
    (tmp_path / ".gemini" / "config" / "skills" / "to-spec").symlink_to(tmp_path / "gone")
    catalog = skill_discovery.discover_skills(None, home=tmp_path)
    # partial: triage 2 + spec 2 + issues 1 - grilling 2; the name match lifts `triage`; ties sort by ID.
    assert catalog["suggested_refinement_skills"] == ["triage", "alpha", "partial", "zeta"]
    assert catalog["broken_symlinks"] == ["to-spec"]
    assert "Suggested issue refinement skills (not saved): triage" in skill_discovery.format_discovery_report(catalog)


def test_discovery_report_has_no_suggestion_line_without_matches(tmp_path: Path) -> None:
    _write_skill(tmp_path, "helper", "Format code.")
    report = skill_discovery.format_discovery_report(skill_discovery.discover_skills(None, home=tmp_path))
    assert "Suggested" not in report


# --- confirmed init -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("auto", [False, True])
def test_init_never_writes_suggestions(tmp_path: Path, auto: bool) -> None:
    home, repo = tmp_path / "home", tmp_path / "repo"
    repo.mkdir()
    _write_skill(home, "triage", "Triage issues.")
    ok, msg = skill_audit.init_required_skills(repo, auto=auto, home=home)
    assert ok
    assert ("(not saved): triage" in msg) is auto
    cfg = json.loads((repo / ".github" / "required-skills.json").read_text(encoding="utf-8"))
    assert "issue_refinement_skills" not in cfg


def test_init_persists_only_confirmed_refinement_skills(tmp_path: Path) -> None:
    home, repo = tmp_path / "home", tmp_path / "repo"
    repo.mkdir()
    _write_skill(home, "triage", "Triage issues.")
    ok, msg = skill_audit.init_required_skills(repo, auto=True, refinement_skills=[" grilling "], home=home)
    assert ok and "Suggested" not in msg
    assert skill_receipts.get_issue_refinement_skills(repo) == ["grilling"]
    assert skill_receipts.validate_required_skills_config(repo) == []
    # The shared default payload is not changed by an earlier call.
    ok, _ = skill_audit.init_required_skills(repo, force=True, home=home)
    assert ok and skill_receipts.get_issue_refinement_skills(repo) == []


@pytest.mark.parametrize("names", [["triage", "Triage"], [" "]])
def test_init_rejects_invalid_confirmed_names_without_writing(tmp_path: Path, names: list[str]) -> None:
    ok, msg = skill_audit.init_required_skills(tmp_path, refinement_skills=names)
    assert not ok and "Nothing written" in msg
    assert not (tmp_path / ".github").exists()


def test_init_skills_cli_accepts_repeated_refinement_skill(tmp_path: Path) -> None:
    argv = ["antigravity-guard", "init-skills", "--cwd", str(tmp_path)]
    argv += ["--refinement-skill", "triage", "--refinement-skill", "to-spec"]
    with patch("sys.argv", argv), pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 0
    assert skill_receipts.get_issue_refinement_skills(tmp_path) == ["triage", "to-spec"]


# --- drift ----------------------------------------------------------------------------------------------------------


def test_audit_reports_missing_unlinked_and_broken_refinement_skills(tmp_path: Path) -> None:
    home, repo = tmp_path / "home", tmp_path / "repo"
    _write_skill(home, "tdd", "Test first.")
    _write_skill(home, "grilling", "Grill a plan.", root=".agents/skills")
    (home / ".gemini" / "config" / "skills" / "to-spec").symlink_to(tmp_path / "gone")
    _write_config(repo, issue_refinement_skills=["triage", "grilling", "to-spec"])
    ok, report = skill_audit.audit_skills(repo, home=home)
    assert not ok
    assert report["drift"]["missing_skills"] == ["to-spec", "triage"]
    assert report["drift"]["unlinked_skills"] == ["grilling"]


def test_audit_passes_for_linked_refinement_skills_without_rules_for_their_deps(tmp_path: Path) -> None:
    home, repo = tmp_path / "home", tmp_path / "repo"
    _write_skill(home, "tdd", "Test first.")
    _write_skill(home, "domain-modeling", "Domain model.")
    _write_skill(home, "triage", "Triage issues.\nrequires: [domain-modeling]")
    _write_config(repo, issue_refinement_skills=["Triage"])
    ok, report = skill_audit.audit_skills(repo, home=home)
    assert ok, report
    assert report["drift"]["missing_skills"] == report["drift"]["unlinked_skills"] == []
    assert report["drift"]["missing_transitive_deps"] == []
