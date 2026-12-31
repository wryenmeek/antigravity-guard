"""Unit tests for `.github/required-skills.json` schema validation and `audit-skills` CLI (#12)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pytest import MonkeyPatch

from antigravity_guard import issue_lint, skill_audit, skill_receipts
from tests.conftest import GitWorktreeFixture, _clean_git_env


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, timeout=15, env=_clean_git_env())


def _run_cli(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=_clean_git_env(),
    )


def test_validate_required_skills_config_catches_malformed_rules(tmp_path: Path) -> None:
    """Rejects unbalanced braces, missing required_skills, and invalid enforcement values."""
    cfg = tmp_path / ".github" / "required-skills.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        json.dumps(
            {
                "rules": [
                    {"pattern": "src/**/*.{js,ts", "required_skills": ["tdd"], "enforcement": "gate"},
                    {"pattern": "*.py", "required_skills": [], "enforcement": "bogus"},
                ]
            }
        ),
        encoding="utf-8",
    )
    errors = skill_receipts.validate_required_skills_config(tmp_path)
    assert any("brace expansion" in e for e in errors)
    assert any("required_skills" in e for e in errors)
    assert any("invalid enforcement" in e for e in errors)

    ok, msg = skill_receipts.verify_skills(tmp_path)
    assert not ok
    assert "Invalid .github/required-skills.json" in msg

    bad_cli = _run_cli(["audit-skills", "--cwd", str(tmp_path)])
    assert bad_cli.returncode == 1
    assert "ERROR:" in bad_cli.stderr

    # In-process coverage for malformed JSON, non-dict config, non-dict rule, missing pattern
    cfg.write_text("{bad", encoding="utf-8")
    assert "Malformed" in skill_receipts.validate_required_skills_config(tmp_path)[0]
    cfg.write_text(json.dumps({"rules": "not-a-list"}), encoding="utf-8")
    assert "rules" in skill_receipts.validate_required_skills_config(tmp_path)[0]
    cfg.write_text(json.dumps(["bad"]), encoding="utf-8")
    assert "rules" in skill_receipts.validate_required_skills_config(tmp_path)[0]
    cfg.write_text(json.dumps({"rules": ["not-a-dict", {"pattern": ""}]}), encoding="utf-8")
    errs = skill_receipts.validate_required_skills_config(tmp_path)
    assert any("JSON object" in e for e in errs)
    assert any("missing a non-empty `pattern`" in e for e in errs)
    assert not skill_audit.audit_skills(tmp_path)[0]


def test_audit_skills_computes_adoption_and_promotion(git_worktree_env: GitWorktreeFixture) -> None:
    """Computes adoption rates from `validated-by:` trailers and checks promotion/health."""
    repo = git_worktree_env.repo_dir

    # Non-opted-in repo passes cleanly
    unopted_text = _run_cli(["audit-skills", "--cwd", str(repo)])
    assert unopted_text.returncode == 0
    assert "not opted in" in unopted_text.stdout.lower()
    unopted_res = _run_cli(["audit-skills", "--cwd", str(repo), "--json"])
    assert unopted_res.returncode == 0
    assert json.loads(unopted_res.stdout)["opted_in"] is False

    cfg = repo / ".github" / "required-skills.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        json.dumps(
            {
                "rules": [
                    {"pattern": "src/**/*.py", "required_skills": ["tdd"], "enforcement": "gate"},
                    {"pattern": "docs/**/*.md", "required_skills": ["writing-for-agents"], "enforcement": "advisory"},
                ]
            }
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".github/required-skills.json")
    _git(repo, "commit", "-m", "chore: add required-skills")

    # 3 validated advisory docs commits -> promotion_ready=True
    docs_dir = repo / "docs"
    docs_dir.mkdir()
    for i in range(3):
        (docs_dir / f"d{i}.md").write_text(f"# Doc {i}\n", encoding="utf-8")
        _git(repo, "add", f"docs/d{i}.md")
        _git(
            repo,
            "commit",
            "-m",
            f"docs: add d{i}",
            "-m",
            "validated-by: writing-for-agents at 2026-11-26T00:00:00Z (sessionId s1, resultType read_file)\n"
            "Antigravity-Session-ID: aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        )

    # 1 unvalidated gate commit without session ID -> gate degraded (0% adoption, 1 override)
    src_dir = repo / "src"
    src_dir.mkdir()
    (src_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "src/mod.py")
    _git(repo, "commit", "-m", "feat: unvalidated src change")

    ok_pass, report = skill_audit.audit_skills(repo, limit=10, check_promotion=False)
    assert ok_pass
    assert report["rules"][0]["gate_healthy"] is False
    assert report["rules"][0]["manual_overrides"] == 1
    assert report["rules"][1]["promotion_ready"] is True
    assert report["rules"][1]["adoption_rate_pct"] == 100.0

    # --check-promotion exits 1 because active gate degraded
    fail_res = _run_cli(["audit-skills", "--cwd", str(repo), "--limit", "10", "--check-promotion"])
    assert fail_res.returncode == 1
    assert "DEGRADED" in fail_res.stdout
    assert "PROMOTION_READY" in fail_res.stdout

    # In-process CLI + report formatting coverage
    import argparse

    from antigravity_guard import cli

    assert "DEGRADED" in skill_audit.format_audit_report(report)
    assert cli._run_audit_skills(argparse.Namespace(cwd=repo, limit=10, check_promotion=True, as_json=False)) == 1
    assert cli._run_audit_skills(argparse.Namespace(cwd=repo, limit=10, check_promotion=False, as_json=True)) == 0
    assert (
        cli._run_audit_skills(argparse.Namespace(cwd=repo.parent, limit=10, check_promotion=False, as_json=False)) == 0
    )


def test_init_skills_creates_and_protects_config(tmp_path: Path) -> None:
    """init-skills creates starter .github/required-skills.json and refuses overwrite without --force."""
    import argparse

    from antigravity_guard import cli

    assert cli._run_init_skills(argparse.Namespace(cwd=tmp_path, force=False)) == 0
    cfg = tmp_path / ".github" / "required-skills.json"
    assert cfg.is_file()
    assert skill_receipts.validate_required_skills_config(tmp_path) == []
    assert cli._run_init_skills(argparse.Namespace(cwd=tmp_path, force=False)) == 1
    assert cli._run_init_skills(argparse.Namespace(cwd=tmp_path, force=True)) == 0


def test_parse_recent_commits_counts_claude_and_external_session_trailers(
    git_worktree_env: GitWorktreeFixture,
) -> None:
    """Claude- and External-Session-ID trailers count as session provenance, like Antigravity's."""
    repo = git_worktree_env.repo_dir
    bodies = {
        "antigravity": "Antigravity-Session-ID: aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        "claude": "Claude-Session-ID: 899eca35-811d-4b5d-925b-63f76a8db31b",
        "external": "External-Session-ID: ext-1234 (other-tool)",
        "none": "no trailer here",
    }
    for name, trailer in bodies.items():
        (repo / f"{name}.txt").write_text(name, encoding="utf-8")
        _git(repo, "add", f"{name}.txt")
        _git(repo, "commit", "-m", f"chore: {name}", "-m", trailer)

    by_file = {c["files"][0]: c["has_session"] for c in skill_audit._parse_recent_commits(repo, 10) if c["files"]}
    assert {f"{n}.txt": by_file[f"{n}.txt"] for n in bodies} == {
        "antigravity.txt": True,
        "claude.txt": True,
        "external.txt": True,
        "none.txt": False,
    }


def test_required_skills_cover_every_plugin_manifest_and_hook_file() -> None:
    """Both the Antigravity and Claude Code plugin bundles must be matched by a rule in required-skills.json."""
    from antigravity_guard.skill_receipts import _pattern_matches

    repo_root = Path(__file__).resolve().parents[2]
    rules = json.loads((repo_root / ".github" / "required-skills.json").read_text(encoding="utf-8"))["rules"]
    plugin_files = [
        "plugin/plugin.json",
        "plugin/hooks.json",
        ".claude-plugin/plugin.json",
        "hooks/hooks.json",
    ]
    uncovered = [f for f in plugin_files if not any(_pattern_matches(f, r["pattern"]) for r in rules)]
    assert uncovered == []


REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_SKILLS = ("agy-customizations", "plugin", "write-a-skill")
PLUGIN_RULE_MATCHES = (
    "plugin/plugin.json",
    "plugin/hooks.json",
    "plugin/rules/AGENTS.md",
    "plugin/skills/antigravity-guard/SKILL.md",
    "plugin/skills/antigravity-guard-retro/phases/01-harvest.md",
    "plugin/skills/antigravity-guard-retro/references/templates.md",
)
PLUGIN_RULE_NON_MATCHES = ("plugin/assets/logo.svg", "src/antigravity_guard/cli.py")


def _shipped_rules() -> list[dict[str, Any]]:
    """The rules in this repository's own `.github/required-skills.json`."""
    return json.loads((REPO_ROOT / ".github" / "required-skills.json").read_text(encoding="utf-8"))["rules"]


def _plugin_rule() -> dict[str, Any]:
    """The one shipped rule that requires the plugin-authoring skills."""
    [rule] = [r for r in _shipped_rules() if tuple(r["required_skills"]) == PLUGIN_SKILLS]
    return rule


def _opted_in_repo(root: Path, rules: list[dict[str, Any]], *staged: str) -> Path:
    """Creates a git repo with `rules` configured and each `staged` path added to the index."""
    subprocess.run(
        ["git", "init", "-b", "main", str(root)],
        check=True,
        capture_output=True,
        timeout=15,
        env=_clean_git_env(),
    )
    cfg = root / ".github" / "required-skills.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"rules": rules}), encoding="utf-8")
    for rel in staged:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n", encoding="utf-8")
        _git(root, "add", rel)
    return root


def test_shipped_required_skills_config_is_valid_with_nested_plugin_glob() -> None:
    """The shipped config validates and its plugin rule stays advisory with the depth-1-safe nested glob (#79)."""
    assert skill_receipts.validate_required_skills_config(REPO_ROOT) == []
    rule = _plugin_rule()
    assert rule["pattern"] == "plugin/{plugin.json,hooks.json,rules/**,skills/**}"
    assert rule["enforcement"] == "advisory"


@pytest.mark.parametrize("rel", PLUGIN_RULE_MATCHES)
def test_plugin_rule_requires_receipts_for_plugin_paths(tmp_path: Path, monkeypatch: MonkeyPatch, rel: str) -> None:
    """`verify_skills` asks for the plugin skills on depth-1 and nested paths when the shipped glob is a gate."""
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    repo = _opted_in_repo(tmp_path / "repo", [{**_plugin_rule(), "enforcement": "gate"}], rel)
    ok, msg = skill_receipts.verify_skills(repo, staged_only=True)
    assert not ok
    assert all(skill in msg for skill in PLUGIN_SKILLS), msg


@pytest.mark.parametrize("rel", PLUGIN_RULE_NON_MATCHES)
def test_plugin_rule_ignores_paths_outside_its_glob(tmp_path: Path, rel: str) -> None:
    """`verify_skills` does not apply the plugin rule to plugin assets or Python source."""
    repo = _opted_in_repo(tmp_path / "repo", [{**_plugin_rule(), "enforcement": "gate"}], rel)
    ok, msg = skill_receipts.verify_skills(repo, staged_only=True)
    assert ok, msg
    assert "No staged files require" in msg


@pytest.mark.parametrize(
    ("rel", "matched"), [(p, True) for p in PLUGIN_RULE_MATCHES] + [(p, False) for p in PLUGIN_RULE_NON_MATCHES]
)
def test_lint_issue_body_maps_paths_through_the_plugin_rule(tmp_path: Path, rel: str, matched: bool) -> None:
    """`lint_issue_body` demands the plugin skills only for issue bodies that name a path the glob covers."""
    repo = _opted_in_repo(tmp_path / "repo", [_plugin_rule()])
    body = f"## Blast Radius\n- `{rel}`\n\n## Acceptance criteria\n- [ ] Documentation: N/A — no doc changes.\n"
    ok, msg = issue_lint.lint_issue_body(body, repo)
    assert ok is not matched, msg
    assert ("missing acceptance criteria for matching required skill(s)" in msg.lower()) is matched


def test_shipped_rules_stay_clean_under_strict_audit_with_nested_skill_files(tmp_path: Path) -> None:
    """Nested skill Markdown matches both `*.md` and the plugin rule without strict overlap or breadth drift."""
    nested = [p for p in PLUGIN_RULE_MATCHES if "/skills/" in p]
    others = [
        "GLOSSARY.md",
        "action.yml",
        "tests/unit/test_a.py",
        "tests/unit/test_b.py",
        "src/antigravity_guard/cli.py",
        "hooks/hooks.json",
    ]
    repo = _opted_in_repo(tmp_path / "repo", _shipped_rules(), *nested, *others, ".github/workflows/ci.yml")
    ok, report = skill_audit.audit_skills(repo, strict=True, home=tmp_path / "home")
    drift = report["drift"]
    assert ok, drift
    assert drift["overlapping_rules"] == drift["broad_wildcards"] == drift["dead_globs"] == []
