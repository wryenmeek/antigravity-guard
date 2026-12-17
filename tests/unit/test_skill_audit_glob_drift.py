"""#122: `audit-skills --strict` flags overly broad wildcards and overlapping same-skill rules."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard import skill_audit
from tests.conftest import _clean_git_env


def _make_repo(tmp_path: Path, files: list[str], rules: list[dict[str, Any]]) -> Path:
    """Commits `files` to a fresh repo and writes an untracked `.github/required-skills.json`."""
    repo = tmp_path / "repo"
    env = _clean_git_env()
    subprocess.run(["git", "init", "--initial-branch=main", str(repo)], check=True, capture_output=True, env=env)
    for rel in files:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "chore: init"],
        check=True,
        capture_output=True,
        env=env,
    )
    cfg = repo / ".github" / "required-skills.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"rules": rules}), encoding="utf-8")
    return repo


def _audit(repo: Path, tmp_path: Path, *, strict: bool) -> tuple[bool, dict[str, Any]]:
    return skill_audit.audit_skills(repo, strict=strict, home=tmp_path / "home")


def _rule(pattern: str, *skills: str, enforcement: str = "gate") -> dict[str, Any]:
    return {"pattern": pattern, "required_skills": list(skills), "enforcement": enforcement}


@pytest.mark.parametrize("pattern", ["*", "**", "**/*", "**/*.*"])
def test_root_catch_alls_flagged_even_in_small_repos(tmp_path: Path, pattern: str) -> None:
    """Syntactic root catch-alls are flagged regardless of tracked file count, and fail only under --strict."""
    repo = _make_repo(tmp_path, ["a.py", "b.md"], [_rule(pattern, "tdd")])
    ok_plain, report = _audit(repo, tmp_path, strict=False)
    assert ok_plain
    assert report["drift"]["broad_wildcards"] == [f"{pattern} (root-level catch-all)"]

    ok_strict, _ = _audit(repo, tmp_path, strict=True)
    assert not ok_strict


def test_coverage_heuristic_exempts_repos_under_ten_files(tmp_path: Path) -> None:
    """A pattern matching every tracked file is not flagged when the repo has fewer than 10 tracked files."""
    repo = _make_repo(tmp_path, [f"m{i}.py" for i in range(9)], [_rule("*.py", "tdd")])
    ok, report = _audit(repo, tmp_path, strict=True)
    assert ok, report
    assert report["drift"]["broad_wildcards"] == []


@pytest.mark.parametrize(("py_files", "flagged"), [(8, True), (7, False)])
def test_coverage_threshold_is_eighty_percent(tmp_path: Path, py_files: int, flagged: bool) -> None:
    """With 10 tracked files, 8/10 (80%) is flagged and 7/10 (70%) is not."""
    files = [f"src/m{i}.py" for i in range(py_files)] + [f"docs/d{i}.txt" for i in range(10 - py_files)]
    repo = _make_repo(tmp_path, files, [_rule("src/*.py", "tdd")])
    ok, report = _audit(repo, tmp_path, strict=True)
    expected = ["src/*.py (matches 8/10 tracked files, 80%)"] if flagged else []
    assert report["drift"]["broad_wildcards"] == expected
    assert ok is not flagged


def test_overlapping_same_skill_rules_flagged(tmp_path: Path) -> None:
    """Rules sharing a normalized skill on an identical pattern or a common tracked file are reported."""
    files = ["src/app.py", "src/util.py", "tests/test_app.py", "README.md"]
    rules = [
        _rule("src/*.py", "ce-code-review"),
        _rule("src/*.py", "ce_code_review", enforcement="advisory"),
        _rule("src/app.py", "CE-CODE-REVIEW", "tdd"),
        _rule("tests/*.py", "tdd"),
    ]
    repo = _make_repo(tmp_path, files, rules)
    ok_plain, report = _audit(repo, tmp_path, strict=False)
    assert ok_plain
    assert report["drift"]["overlapping_rules"] == [
        "rule #1 src/*.py / rule #2 src/*.py: ce-code-review",
        "rule #1 src/*.py / rule #3 src/app.py: ce-code-review",
        "rule #2 src/*.py / rule #3 src/app.py: ce_code_review",
    ]
    ok_strict, _ = _audit(repo, tmp_path, strict=True)
    assert not ok_strict


def test_identical_pattern_overlap_flagged_without_tracked_matches(tmp_path: Path) -> None:
    """Identical patterns with a shared skill overlap even when no tracked file matches yet."""
    repo = _make_repo(tmp_path, ["README.md"], [_rule("lib/*.rs", "tdd"), _rule("lib/*.rs", "tdd")])
    _, report = _audit(repo, tmp_path, strict=False)
    assert report["drift"]["overlapping_rules"] == ["rule #1 lib/*.rs / rule #2 lib/*.rs: tdd"]


def test_disjoint_gate_and_advisory_rules_on_same_glob_pass(tmp_path: Path) -> None:
    """Separate gate and advisory rules on one glob with disjoint skills (this repo's layout) are valid."""
    files = ["src/app.py", "src/util.py", "tests/test_app.py", "README.md"]
    rules = [
        _rule("src/**/*.py", "ce-code-review", "ce-simplify-code"),
        _rule("src/**/*.py", "tdd", "antigravity-guard", enforcement="advisory"),
        _rule("tests/**/*.py", "ce-code-review", "tdd", enforcement="advisory"),
        _rule("*.md", "ce-doc-review", enforcement="advisory"),
    ]
    repo = _make_repo(tmp_path, files, rules)
    ok, report = _audit(repo, tmp_path, strict=True)
    assert ok, report
    assert report["drift"]["overlapping_rules"] == []
    assert report["drift"]["broad_wildcards"] == []


def test_format_audit_report_renders_new_drift_sections() -> None:
    """The human-readable report lists both new drift categories when present."""
    text = skill_audit.format_audit_report(
        {
            "limit": 30,
            "commits_analyzed": 0,
            "rules": [],
            "drift": {
                "broad_wildcards": ["** (root-level catch-all)"],
                "overlapping_rules": ["rule #1 a / rule #2 a: tdd"],
            },
        }
    )
    assert "! Overly broad wildcards: ** (root-level catch-all)" in text
    assert "! Overlapping same-skill rules: rule #1 a / rule #2 a: tdd" in text


def test_audit_skills_cli_strict_exits_nonzero_with_json_and_text(tmp_path: Path) -> None:
    """`audit-skills --strict` exits 1 on the new drift and surfaces it in --json and text output."""
    repo = _make_repo(tmp_path, ["a.py"], [_rule("**", "tdd"), _rule("*.py", "tdd")])
    env = dict(_clean_git_env(), HOME=str(tmp_path / "home"), USERPROFILE=str(tmp_path / "home"))
    base = [sys.executable, "-m", "antigravity_guard.cli", "audit-skills", "--cwd", str(repo)]

    def run(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*base, *extra], capture_output=True, text=True, check=False, timeout=30, env=env, cwd=os.getcwd()
        )

    assert run().returncode == 0
    as_json = run("--strict", "--json")
    assert as_json.returncode == 1
    drift = json.loads(as_json.stdout)["drift"]
    assert drift["broad_wildcards"] == ["** (root-level catch-all)"]
    assert drift["overlapping_rules"] == ["rule #1 ** / rule #2 *.py: tdd"]

    as_text = run("--strict")
    assert as_text.returncode == 1
    assert "Overly broad wildcards" in as_text.stdout
    assert "Overlapping same-skill rules" in as_text.stdout
