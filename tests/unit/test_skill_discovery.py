"""Unit tests for skill catalog discovery, dependency graph resolution, `--auto` init, and drift audits (#23)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from antigravity_guard import skill_audit, skill_discovery
from tests.conftest import GitWorktreeFixture, _clean_git_env


def _write_skill(root: Path, name: str, content: str) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(content, encoding="utf-8")
    return d


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, timeout=15, env=_clean_git_env())


def test_discover_skills_graph_negation_cycles_and_link_missing(tmp_path: Path) -> None:
    """Discovers multi-root skills, filters negated mentions, resolves cycles, and links missing skills."""
    home = tmp_path / "home"
    cfg_skills = home / ".gemini" / "config" / "skills"
    agents_skills = home / ".agents" / "skills"
    plugin_skills = home / ".gemini" / "config" / "plugins" / "demo" / "skills"
    repo_skills = tmp_path / "repo" / ".github" / "skills"

    _write_skill(
        cfg_skills,
        "triage",
        "---\nname: triage\ndescription: Triage issues\ndepends_on: [grilling]\n---\n"
        "Use /domain-modeling when needed. Do not use bogus-negated here.\n",
    )
    _write_skill(
        agents_skills,
        "grilling",
        "---\nname: grilling\ndescription: Grill plan\nrequires:\n  - domain-modeling\n---\n",
    )
    _write_skill(
        agents_skills,
        "domain-modeling",
        "---\nname: domain-modeling\ndescription: Domain model\n---\nInvoke `grilling` if unclear.\n",
    )
    _write_skill(agents_skills, "bogus-negated", "---\nname: bogus-negated\ndescription: Negated\n---\n")
    _write_skill(plugin_skills, "ce-code-review", "---\nname: ce-code-review\ndescription: Review\n---\n")
    _write_skill(repo_skills, "local-helper", "---\nname: local-helper\ndescription: Local\n---\n")

    cfg_skills.mkdir(parents=True, exist_ok=True)
    os.symlink(tmp_path / "nonexistent-target", cfg_skills / "stale-link")

    catalog = skill_discovery.discover_skills(tmp_path / "repo", home=home, link_missing=False)
    by_id = {s["id"]: s for s in catalog["skills"]}

    assert "stale-link" in catalog["broken_symlinks"]
    assert set(catalog["unlinked"]) == {"bogus-negated", "domain-modeling", "grilling"}
    assert by_id["triage"]["direct_dependencies"] == ["domain-modeling", "grilling"]
    assert "bogus-negated" not in by_id["triage"]["direct_dependencies"]
    assert by_id["grilling"]["transitive_dependencies"] == ["domain-modeling"]
    assert by_id["domain-modeling"]["transitive_dependencies"] == ["grilling"]
    assert "repo" in by_id["local-helper"]["sources"]
    assert "plugin" in by_id["ce-code-review"]["sources"]

    report_text = skill_discovery.format_discovery_report(catalog)
    assert "Discovered" in report_text
    assert "triage" in report_text

    # Link missing symlinks unlinked ~/.agents/skills into ~/.gemini/config/skills
    linked_catalog = skill_discovery.discover_skills(tmp_path / "repo", home=home, link_missing=True)
    assert set(linked_catalog["linked_now"]) == {"bogus-negated", "domain-modeling", "grilling"}
    assert (cfg_skills / "grilling").is_symlink()
    assert linked_catalog["unlinked"] == []


def test_init_skills_auto_and_audit_drift(git_worktree_env: GitWorktreeFixture, tmp_path: Path) -> None:
    """`init-skills --auto` tailors rules from git ls-files; `audit-skills` detects drift & missing skills."""
    repo = git_worktree_env.repo_dir
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_app.py").write_text("def test_x(): pass\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: initial repo")

    home = tmp_path / "home"
    cfg_skills = home / ".gemini" / "config" / "skills"
    _write_skill(cfg_skills, "ce-code-review", "---\nname: ce-code-review\ndescription: Review\n---\n")
    _write_skill(cfg_skills, "ce-simplify-code", "---\nname: ce-simplify-code\ndescription: Simplify\n---\n")
    _write_skill(cfg_skills, "tdd", "---\nname: tdd\ndescription: TDD\n---\nRun `codebase-design` first.\n")
    _write_skill(
        home / ".agents" / "skills", "codebase-design", "---\nname: codebase-design\ndescription: Design\n---\n"
    )
    _write_skill(cfg_skills, "ce-doc-review", "---\nname: ce-doc-review\ndescription: Docs\n---\n")

    ok, msg = skill_audit.init_required_skills(repo, auto=True, home=home)
    assert ok, msg
    cfg = json.loads((repo / ".github" / "required-skills.json").read_text(encoding="utf-8"))
    patterns = {r["pattern"]: r for r in cfg["rules"]}
    assert "src/**/*.py" in patterns
    assert "tests/**/*.py" in patterns
    assert "codebase-design" in patterns["tests/**/*.py"]["required_skills"]
    assert "plugin/**" not in patterns

    # Add a dead glob and a missing skill to verify drift reporting
    cfg["rules"].append(
        {"pattern": "nonexistent/**/*.rs", "required_skills": ["ghost-skill"], "enforcement": "advisory"}
    )
    (repo / ".github" / "required-skills.json").write_text(json.dumps(cfg), encoding="utf-8")

    ok_audit, report = skill_audit.audit_skills(repo, limit=5, home=home)
    assert not ok_audit  # missing_skills fails closed
    assert "ghost-skill" in report["drift"]["missing_skills"]
    assert "nonexistent/**/*.rs" in report["drift"]["dead_globs"]
    assert "codebase-design" in report["drift"]["unlinked_skills"]
    formatted = skill_audit.format_audit_report(report)
    assert "Missing skills" in formatted
    assert "Dead globs" in formatted


def test_discover_skills_cli_json(tmp_path: Path) -> None:
    """CLI `discover-skills --json` and in-process `_run_discover_skills` output valid catalog."""
    import argparse

    from antigravity_guard import cli

    with patch("antigravity_guard.skill_discovery.Path.home", return_value=tmp_path):
        assert cli._run_discover_skills(argparse.Namespace(cwd=tmp_path, link_missing=False, as_json=False)) == 0
        proc = subprocess.run(
            [sys.executable, "-m", "antigravity_guard.cli", "discover-skills", "--cwd", str(tmp_path), "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            env=_clean_git_env(),
        )
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert "skills" in data and "total" in data


def test_claude_roots_are_discovered_and_never_linked(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    _write_skill(home / ".claude" / "skills", "personal", "---\nname: personal\ndescription: P\n---\n")
    _write_skill(
        home / ".claude" / "plugins" / "cache" / "mk" / "plug" / "1.0.0" / "skills",
        "from-plugin",
        "---\nname: from-plugin\ndescription: F\n---\n",
    )
    _write_skill(repo / ".claude" / "skills", "project", "---\nname: project\ndescription: R\n---\n")

    catalog = skill_discovery.discover_skills(repo, home=home, link_missing=True)
    by_id = {s["id"]: s for s in catalog["skills"]}

    assert by_id["personal"]["sources"] == ["claude"]
    assert by_id["from-plugin"]["sources"] == ["claude-plugin"]
    assert by_id["project"]["sources"] == ["repo"]
    assert catalog["unlinked"] == [] and catalog["linked_now"] == []
    assert not (home / ".gemini" / "config" / "skills").exists() or not any(
        (home / ".gemini" / "config" / "skills").iterdir()
    )


def test_parse_frontmatter_multiline_yaml_scalars(tmp_path: Path) -> None:
    """_parse_frontmatter and discover_skills parse folded (>-) and literal (|) YAML scalars cleanly."""
    folded_md = (
        "---\n"
        "name: folded-skill\n"
        "description: >-\n"
        "  First paragraph line one\n"
        "  line two.\n"
        "\n"
        "  Second paragraph.\n"
        "depends_on: [other-skill]\n"
        "---\n"
        "Body text.\n"
    )
    meta_folded, body_folded = skill_discovery._parse_frontmatter(folded_md)
    assert meta_folded["name"] == "folded-skill"
    assert meta_folded["description"] == "First paragraph line one line two.\n\nSecond paragraph."
    assert meta_folded["depends_on"] == ["other-skill"]
    assert body_folded.strip() == "Body text."

    literal_md = (
        "---\nname: literal-skill\ndescription: |\n  Line one.\n  Line two.\nempty_key:\nnext_key: value\n---\n"
    )
    meta_literal, _ = skill_discovery._parse_frontmatter(literal_md)
    assert meta_literal["description"] == "Line one.\nLine two."
    assert meta_literal["empty_key"] == ""
    assert meta_literal["next_key"] == "value"

    # End-to-end discovery surfaces complete folded description instead of ">-"
    home = tmp_path / "home"
    _write_skill(home / ".gemini" / "config" / "skills", "folded-skill", folded_md)
    catalog = skill_discovery.discover_skills(tmp_path, home=home, link_missing=False)
    by_id = {s["id"]: s for s in catalog["skills"]}
    assert by_id["folded-skill"]["description"] == "First paragraph line one line two.\n\nSecond paragraph."
