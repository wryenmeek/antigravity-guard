"""Native git-history skill adoption and promotion auditing (`antigravity-guard audit-skills`)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from antigravity_guard import _git
from antigravity_guard.skill_discovery import discover_skills, refinement_suggestion_note
from antigravity_guard.skill_receipts import (
    REFINEMENT_SKILLS_KEY,
    SESSION_TRAILER_ALTERNATION,
    _normalize_skill_name,
    _pattern_matches,
    _resolve_repo_root,
    get_issue_refinement_skills,
    validate_refinement_skills,
    validate_required_skills_config,
)

_VALIDATED_LINE_RE = re.compile(r"^validated-by:\s*(?P<skill>\S+)", re.IGNORECASE | re.MULTILINE)
_SESSION_TRAILER_RE = re.compile(rf"^(?:{SESSION_TRAILER_ALTERNATION})-Session-ID:\s*\S+", re.IGNORECASE | re.MULTILINE)
_UNBOUNDED_GLOBS = frozenset({"*", "**", "**/*", "./**/*"})
_ROOT_CATCH_ALLS = _UNBOUNDED_GLOBS | {"**/*.*"}
_BROAD_MIN_TRACKED_FILES = 10
_BROAD_COVERAGE_RATIO = 0.8
_STRICT_DRIFT_KEYS = (
    "unlinked_skills",
    "missing_transitive_deps",
    "dead_globs",
    "broad_wildcards",
    "overlapping_rules",
)


def _parse_recent_commits(repo_root: Path, limit: int) -> list[dict[str, Any]]:
    """Collects recent commit SHAs, bodies, and modified file lists in one git call."""
    res = _git.run_git(
        repo_root, "log", f"-n{limit}", "--name-only", "--format=__AGY_COMMIT__%n%H%x1f%B%x1f", timeout=15
    )
    if res is None or res.returncode != 0:
        return []

    commits: list[dict[str, Any]] = []
    for chunk in res.stdout.split("__AGY_COMMIT__\n"):
        if not chunk.strip() or "\x1f" not in chunk:
            continue
        parts = chunk.split("\x1f", 2)
        if len(parts) < 3:
            continue
        sha, body, files_raw = parts[0].strip(), parts[1], parts[2]
        files = [line.strip() for line in files_raw.splitlines() if line.strip()]
        validated = {_normalize_skill_name(m.group("skill")) for m in _VALIDATED_LINE_RE.finditer(body)}
        has_session = bool(_SESSION_TRAILER_RE.search(body))
        commits.append({"sha": sha[:8], "files": files, "validated": validated, "has_session": has_session})
    return commits


def _evaluate_rule(rule: dict[str, Any], commits: list[dict[str, Any]]) -> dict[str, Any]:
    """Computes adoption rate, override count, glob tightness, and promotion/health status for one rule."""
    pattern = str(rule.get("pattern") or "").strip()
    enforcement = str(rule.get("enforcement", "gate")).lower()
    req_skills = [str(s).strip() for s in rule.get("required_skills", []) if str(s).strip()]
    norm_req = {_normalize_skill_name(s) for s in req_skills}

    matching = [c for c in commits if any(_pattern_matches(f, pattern) for f in c["files"])]
    validated_count = sum(1 for c in matching if norm_req and norm_req.issubset(c["validated"]))
    overrides = sum(1 for c in matching if not c["has_session"] and not norm_req.issubset(c["validated"]))
    total = len(matching)
    adoption_rate = round((validated_count / total) * 100.0, 1) if total > 0 else 100.0
    tight_glob = pattern not in _UNBOUNDED_GLOBS

    promotion_ready = (
        enforcement == "advisory" and total >= 3 and adoption_rate >= 80.0 and overrides == 0 and tight_glob
    )
    gate_healthy = enforcement != "gate" or ((total == 0 or adoption_rate >= 80.0) and overrides == 0 and tight_glob)
    return {
        "pattern": pattern,
        "enforcement": enforcement,
        "required_skills": req_skills,
        "matching_commits": total,
        "validated_commits": validated_count,
        "adoption_rate_pct": adoption_rate,
        "manual_overrides": overrides,
        "tight_glob": tight_glob,
        "promotion_ready": promotion_ready,
        "gate_healthy": gate_healthy,
    }


def format_audit_report(report: dict[str, Any]) -> str:
    """Formats an `audit_skills` report dictionary as human-readable text."""
    lines = [f"Skill Governance Audit (window={report['limit']} commits, analyzed={report['commits_analyzed']}):"]
    for entry in report["rules"]:
        status = "HEALTHY" if entry["gate_healthy"] else "DEGRADED"
        if entry["enforcement"] == "advisory":
            status = "PROMOTION_READY" if entry["promotion_ready"] else "ADVISORY"
        lines.append(
            f"  - [{entry['enforcement']}:{status}] {entry['pattern']} -> {', '.join(entry['required_skills'])}: "
            f"{entry['validated_commits']}/{entry['matching_commits']} ({entry['adoption_rate_pct']}%), "
            f"overrides={entry['manual_overrides']}, tight_glob={entry['tight_glob']}"
        )
    drift = report.get("drift", {})
    for key, label in (
        ("missing_skills", "Missing skills"),
        ("unlinked_skills", "Unlinked skills"),
        ("missing_transitive_deps", "Missing transitive deps"),
        ("dead_globs", "Dead globs (0 tracked files)"),
        ("uncovered_groups", "Uncovered file groups"),
        ("broad_wildcards", "Overly broad wildcards"),
        ("overlapping_rules", "Overlapping same-skill rules"),
    ):
        vals = drift.get(key) or []
        if vals:
            lines.append(f"  ! {label}: {', '.join(vals)}")
    return "\n".join(lines)


def _git_tracked_files(repo_root: Path) -> list[str]:
    """Returns repository-relative tracked file paths via `git ls-files`."""
    res = _git.run_git(repo_root, "ls-files", timeout=15)
    if res is None or res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def _compute_drift(
    rules: list[dict[str, Any]],
    tracked_files: list[str],
    catalog: dict[str, Any],
    refinement_skills: list[str],
) -> dict[str, list[str]]:
    """Detects missing/unlinked skills, missing transitive deps, dead globs, and uncovered groups."""
    skill_map = {_normalize_skill_name(s["id"]): s for s in catalog.get("skills", [])}
    configured_raw = [str(s).strip() for r in rules for s in r.get("required_skills", []) if str(s).strip()]
    configured_norm = {_normalize_skill_name(s): s for s in configured_raw}
    missing, unlinked, missing_deps = _check_skill_availability(configured_norm, skill_map)
    # Refinement skills are labels, not review obligations, so their dependencies need no rule of their own.
    refinement_norm = {_normalize_skill_name(s): s for s in refinement_skills}
    refinement_missing, refinement_unlinked, _ = _check_skill_availability(refinement_norm, skill_map)
    dead_globs = [
        str(r.get("pattern", ""))
        for r in rules
        if tracked_files and not any(_pattern_matches(f, str(r.get("pattern", ""))) for f in tracked_files)
    ]
    uncovered = _find_uncovered_groups(rules, tracked_files)
    return {
        "missing_skills": sorted(missing | refinement_missing),
        "unlinked_skills": sorted(unlinked | refinement_unlinked),
        "missing_transitive_deps": sorted(missing_deps),
        "dead_globs": sorted(dead_globs),
        "uncovered_groups": sorted(uncovered),
        "broad_wildcards": _find_broad_wildcards(rules, tracked_files),
        "overlapping_rules": _find_overlapping_rules(rules, tracked_files),
    }


def _find_broad_wildcards(rules: list[dict[str, Any]], tracked_files: list[str]) -> list[str]:
    """Flags root-level catch-alls, and patterns matching >= 80% of tracked files in repos with >= 10 files."""
    flagged: dict[str, str] = {}
    total = len(tracked_files)
    for rule in rules:
        pattern = str(rule.get("pattern") or "").strip()
        if not pattern or pattern in flagged:
            continue
        if pattern in _ROOT_CATCH_ALLS:
            flagged[pattern] = f"{pattern} (root-level catch-all)"
            continue
        if total < _BROAD_MIN_TRACKED_FILES:
            continue
        matched = sum(1 for f in tracked_files if _pattern_matches(f, pattern))
        if matched / total >= _BROAD_COVERAGE_RATIO:
            flagged[pattern] = f"{pattern} (matches {matched}/{total} tracked files, {matched / total:.0%})"
    return sorted(flagged.values())


def _rule_skills(rule: dict[str, Any]) -> dict[str, str]:
    """Maps a rule's normalized required skill names to their declared spelling."""
    skills: dict[str, str] = {}
    for raw in rule.get("required_skills", []):
        name = str(raw).strip()
        if name:
            skills.setdefault(_normalize_skill_name(name), name)
    return skills


def _rules_share_files(pattern_a: str, pattern_b: str, tracked_files: list[str]) -> bool:
    """True when both patterns are identical or match at least one common tracked file."""
    return pattern_a == pattern_b or any(
        _pattern_matches(f, pattern_a) and _pattern_matches(f, pattern_b) for f in tracked_files
    )


def _find_overlapping_rules(rules: list[dict[str, Any]], tracked_files: list[str]) -> list[str]:
    """Flags rule pairs that require the same skill on an identical pattern or on shared tracked files."""
    overlaps: list[str] = []
    for i, rule_a in enumerate(rules):
        for j in range(i + 1, len(rules)):
            rule_b = rules[j]
            skills_a, skills_b = _rule_skills(rule_a), _rule_skills(rule_b)
            shared = sorted(skills_a[k] for k in skills_a.keys() & skills_b.keys())
            pattern_a = str(rule_a.get("pattern") or "").strip()
            pattern_b = str(rule_b.get("pattern") or "").strip()
            if shared and _rules_share_files(pattern_a, pattern_b, tracked_files):
                overlaps.append(f"rule #{i + 1} {pattern_a} / rule #{j + 1} {pattern_b}: {', '.join(shared)}")
    return overlaps


def _check_skill_availability(
    configured: dict[str, str], skill_map: dict[str, dict[str, Any]]
) -> tuple[set[str], set[str], set[str]]:
    if not skill_map:
        return set(), set(), set()
    missing: set[str] = set()
    unlinked: set[str] = set()
    missing_deps: set[str] = set()
    for norm_sid, raw_sid in configured.items():
        entry = skill_map.get(norm_sid)
        if entry is None or entry["status"] == "broken_symlink":
            missing.add(raw_sid)
            continue
        if entry["status"] == "unlinked":
            unlinked.add(entry["id"])
        for dep in entry.get("transitive_dependencies", []):
            if _normalize_skill_name(dep) not in configured:
                missing_deps.add(dep)
    return missing, unlinked, missing_deps


def _find_uncovered_groups(rules: list[dict[str, Any]], tracked_files: list[str]) -> list[str]:
    if not tracked_files:
        return []
    patterns = [str(r.get("pattern", "")) for r in rules if r.get("pattern")]
    uncovered_files = [f for f in tracked_files if not any(_pattern_matches(f, p) for p in patterns)]
    groups: set[str] = set()
    for path in uncovered_files:
        suffix = Path(path).suffix.lower()
        if suffix in {".py", ".ts", ".tsx", ".js", ".go", ".rs", ".md"}:
            groups.add(f"*{suffix}")
    return sorted(groups)


def audit_skills(
    cwd: str | Path | None = None,
    *,
    limit: int = 30,
    check_promotion: bool = False,
    strict: bool = False,
    home: Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Audits `.github/required-skills.json` adoption across recent git commits and skill drift."""
    if limit < 1:
        return False, {
            "opted_in": True,
            "limit": limit,
            "commits_analyzed": 0,
            "rules": [],
            "drift": {},
            "errors": ["--limit must be >= 1."],
        }
    repo_root = _resolve_repo_root(cwd)
    config_file = repo_root / ".github" / "required-skills.json"
    if not config_file.is_file():
        return True, {"opted_in": False, "limit": limit, "commits_analyzed": 0, "rules": [], "drift": {}, "errors": []}

    config_errors = validate_required_skills_config(repo_root)
    if config_errors:
        return False, {
            "opted_in": True,
            "limit": limit,
            "commits_analyzed": 0,
            "rules": [],
            "drift": {},
            "errors": config_errors,
        }

    rules = json.loads(config_file.read_text(encoding="utf-8")).get("rules", [])
    commits = _parse_recent_commits(repo_root, limit)
    results = [_evaluate_rule(rule, commits) for rule in rules]
    catalog = discover_skills(repo_root, home=home)
    drift = _compute_drift(rules, _git_tracked_files(repo_root), catalog, get_issue_refinement_skills(repo_root))

    passed = not drift["missing_skills"]
    if check_promotion:
        passed = passed and all(r["gate_healthy"] for r in results)
    if strict:
        passed = passed and not any(drift[k] for k in _STRICT_DRIFT_KEYS)

    return passed, {
        "opted_in": True,
        "limit": limit,
        "commits_analyzed": len(commits),
        "rules": results,
        "drift": drift,
        "errors": [],
    }


_DEFAULT_REQUIRED_SKILLS: dict[str, Any] = {
    "rules": [
        {"pattern": "src/**/*.py", "required_skills": ["ce-code-review", "ce-simplify-code"], "enforcement": "gate"},
        {"pattern": "*.md", "required_skills": ["ce-doc-review"], "enforcement": "advisory"},
    ]
}

_AUTO_STACK_RULES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("src/**/*.py", ("ce-code-review", "ce-simplify-code"), "gate"),
    ("tests/**/*.py", ("tdd",), "advisory"),
    (".github/workflows/*.{yml,yaml}", ("local-action-verification",), "advisory"),
    ("plugin/**", ("agy-customizations", "plugin", "write-a-skill"), "advisory"),
    ("*.md", ("ce-doc-review", "writing-for-agents"), "advisory"),
)


def _build_auto_rules(tracked_files: list[str], catalog: dict[str, Any]) -> dict[str, Any]:
    """Builds tailored `.github/required-skills.json` rules from tracked files and discovered skills."""
    skill_map = {_normalize_skill_name(s["id"]): s for s in catalog.get("skills", [])}
    rules: list[dict[str, Any]] = []
    for pattern, candidates, enforcement in _AUTO_STACK_RULES:
        if tracked_files and not any(_pattern_matches(f, pattern) for f in tracked_files):
            continue
        chosen = _resolve_candidate_skills(candidates, skill_map)
        rules.append({"pattern": pattern, "required_skills": chosen, "enforcement": enforcement})
    return {"rules": rules} if rules else _DEFAULT_REQUIRED_SKILLS


def _resolve_candidate_skills(candidates: tuple[str, ...], skill_map: dict[str, dict[str, Any]]) -> list[str]:
    if not skill_map:
        return list(candidates)
    available = [
        skill_map[_normalize_skill_name(s)]["id"]
        for s in candidates
        if _normalize_skill_name(s) in skill_map and skill_map[_normalize_skill_name(s)]["status"] != "broken_symlink"
    ]
    if not available:
        return list(candidates)
    expanded: list[str] = list(available)
    for sid in available:
        for dep in skill_map[_normalize_skill_name(sid)].get("transitive_dependencies", []):
            if _normalize_skill_name(dep) in skill_map and dep not in expanded:
                expanded.append(dep)
    return expanded


def init_required_skills(
    cwd: str | Path | None = None,
    *,
    force: bool = False,
    auto: bool = False,
    refinement_skills: list[str] | None = None,
    home: Path | None = None,
) -> tuple[bool, str]:
    """Creates a starter or repo-tailored (`--auto`) `.github/required-skills.json` in `cwd`.

    `refinement_skills` holds names the user confirmed. Suggested names are only listed in the message, never written.
    """
    errors = validate_refinement_skills(refinement_skills or [])
    if errors:
        return False, "Nothing written: " + " ".join(errors)
    repo_root = _resolve_repo_root(cwd)
    target = repo_root / ".github" / "required-skills.json"
    if target.exists() and not force:
        return False, f"{target} already exists (pass --force to overwrite)."
    payload = _DEFAULT_REQUIRED_SKILLS
    suggested: list[str] = []
    if auto:
        catalog = discover_skills(repo_root, home=home)
        payload = _build_auto_rules(_git_tracked_files(repo_root), catalog)
        suggested = catalog["suggested_refinement_skills"]
    if refinement_skills:
        payload = {**payload, REFINEMENT_SKILLS_KEY: [s.strip() for s in refinement_skills]}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    note = f"\n{refinement_suggestion_note(suggested)}" if suggested and not refinement_skills else ""
    return True, f"Created {target}.{note}"
