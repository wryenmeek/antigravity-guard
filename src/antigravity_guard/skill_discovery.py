"""Local skill catalog discovery, dependency graph resolution, and symlink management."""

from __future__ import annotations

import json
import math
import os
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from antigravity_guard.skill_receipts import _normalize_skill_name

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_NEGATION_RE = re.compile(
    r"\b(?:not\s+for|don't\s+use|do\s+not\s+use|instead\s+of|never\s+use|rather\s+than|that\s+is)\b",
    re.IGNORECASE,
)
_SKILL_LINK_RE = re.compile(r"\[[^\]]+\]\([^)]*?/([a-zA-Z0-9_-]+)/SKILL\.md\)", re.IGNORECASE)
_SLASH_SKILL_RE = re.compile(r"(?:^|[\s`(])/([a-zA-Z0-9][a-zA-Z0-9_-]{1,63})(?=$|[\s`),.:;])")
_DIRECT_CALL_RE = re.compile(
    r"\b(?:use|run|invoke|call|depends\s+on|requires|Skill\s+tool[^.\n]{0,30})\s+`?([a-zA-Z0-9][a-zA-Z0-9_-]{1,63})`?",
    re.IGNORECASE,
)

# A clause that says when not to use a skill, up to the end of the sentence, bracket, or a following "but".
_NEGATIVE_CLAUSE_RE = re.compile(
    r"\b(?:not\s+(?:for|when|to\s+use|intended|meant|suitable|designed)"
    r"|(?:do\s+not|don['\u2019]t|never)\s+(?:use|trigger)|instead\s+of|rather\s+than|avoid)\b"
    r".*?(?=\bbut\b|(?<!\be\.g)(?<!\bi\.e)[.;](?:\s|$)|[)\n\u2014]|$)",
    re.IGNORECASE,
)
_WRITE_VERBS = r"(?:writ|creat|draft|author|produc|generat|synthesi|publish|turn)\w*"
# Cues for the issue discovery-to-refinement loop, with weights. One weak cue alone stays under the threshold.
_REFINEMENT_CUES: tuple[tuple[int, re.Pattern[str]], ...] = tuple(
    (weight, re.compile(pattern, re.IGNORECASE))
    for weight, pattern in (
        (2, r"(?<!\bPR )\btriag"),
        (2, r"\bgrill"),
        (2, r"\bdomain[ -]model|\bubiquitous language\b"),
        (2, rf"\bto (?:spec|prd)\b|\b{_WRITE_VERBS}\b[^.;]{{0,60}}\b(?:specs?|specifications?|prds?)\b"),
        (
            2,
            r"\bto (?:issues|tickets)\b|\b(?:break|split|slic|decompos)\w*\b[^.;]{0,80}\b(?:issues|tickets)\b"
            r"|\b(?:issue|ticket)[ -](?:slicing|breakdown)\b",
        ),
        (1, r"\bdiscovery\b"),
        (1, r"\b(?:refin(?:e|es|ing|ement)|interview|clarif(?:y|ies|ying)|requirements)\b"),
        (1, r"\b(?:issues?|tickets?|backlog)\b"),
    )
)
_REFINEMENT_THRESHOLD = 2

DEFAULT_SKILL_TOKEN_BUDGET = 4000
DEFAULT_SKILL_COUNT_BUDGET = 35


class SkillBudget(NamedTuple):
    """Limits for the frontmatter that global skills add to every session."""

    tokens: int
    skills: int


@dataclass(frozen=True)
class GlobalSkill:
    """One `SKILL.md` whose frontmatter Antigravity loads into every session."""

    name: str
    description: str
    path: Path  # the skill directory
    plugin: str | None  # None for a standalone skill in `~/.gemini/config/skills/`
    tokens: int


def _skill_roots(repo_root: Path | None, home: Path | None = None) -> list[tuple[str, Path]]:
    """Returns ordered `(source_kind, root_path)` pairs for local skill discovery."""
    base_home = home or Path.home()
    roots: list[tuple[str, Path]] = [
        ("config", base_home / ".gemini" / "config" / "skills"),
        ("builtin", base_home / ".gemini" / "antigravity" / "builtin" / "skills"),
        ("agents", base_home / ".agents" / "skills"),
        ("claude", base_home / ".claude" / "skills"),
    ]
    plugins_dir = base_home / ".gemini" / "config" / "plugins"
    if plugins_dir.is_dir():
        for plugin_dir in sorted(plugins_dir.iterdir()):
            skills_sub = plugin_dir / "skills"
            if skills_sub.is_dir():
                roots.append(("plugin", skills_sub))
    claude_cache = base_home / ".claude" / "plugins" / "cache"
    if claude_cache.is_dir():
        # Layout: cache/<marketplace>/<plugin>/<version>/skills
        roots.extend(("claude-plugin", p) for p in sorted(claude_cache.glob("*/*/*/skills")) if p.is_dir())
    if repo_root is not None:
        roots.append(("repo", repo_root / ".github" / "skills"))
        roots.append(("repo", repo_root / ".claude" / "skills"))
        roots.append(("repo", repo_root / "skills"))
    return roots


def _parse_yaml_list(raw_val: str, lines: list[str], start_idx: int) -> tuple[list[str], int]:
    """Parses inline `[a, b]` or multiline `- item` YAML list values."""
    val = raw_val.strip()
    if val.startswith("[") and val.endswith("]"):
        items = [x.strip().strip("\"'") for x in val[1:-1].split(",") if x.strip()]
        return items, start_idx + 1
    if val:
        items = [x.strip().strip("\"'") for x in val.split(",") if x.strip()]
        return items, start_idx + 1
    items: list[str] = []
    idx = start_idx + 1
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped.startswith("- "):
            break
        item = stripped[2:].strip().strip("\"'")
        if item:
            items.append(item)
        idx += 1
    return items, idx


_BLOCK_SCALARS = {">", ">-", ">+", "|", "|-", "|+"}


def _fold_yaml_lines(block_lines: list[str]) -> str:
    """Folds YAML `>` block lines into paragraphs, joining wrapped lines with spaces."""
    paragraphs: list[str] = []
    current: list[str] = []
    for line in block_lines:
        if not line:
            if current:
                paragraphs.append(" ".join(current))
                current = []
        else:
            current.append(line)
    if current:
        paragraphs.append(" ".join(current))
    return "\n\n".join(paragraphs)


def _parse_yaml_scalar(raw_val: str, lines: list[str], start_idx: int) -> tuple[str, int]:
    """Parses inline or multiline/folded YAML scalar values (`>-`, `|`, etc.)."""
    val = raw_val.strip()
    if val not in _BLOCK_SCALARS and val != "":
        return val.strip("\"'"), start_idx + 1
    if val == "" and (start_idx + 1 >= len(lines) or not lines[start_idx + 1].startswith((" ", "\t"))):
        return "", start_idx + 1

    block_lines: list[str] = []
    idx = start_idx + 1
    while idx < len(lines):
        line = lines[idx]
        if line.strip() and not line.startswith((" ", "\t")):
            break
        block_lines.append(line.strip())
        idx += 1

    while block_lines and not block_lines[-1]:
        block_lines.pop()
    if val.startswith("|"):
        return "\n".join(block_lines), idx
    return _fold_yaml_lines(block_lines), idx


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Extracts YAML frontmatter (`name`, `description`, `depends_on`/`requires`) and body."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict[str, Any] = {}
    lines = match.group(1).splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if ":" not in line or line.startswith((" ", "\t")):
            idx += 1
            continue
        key, raw_val = line.split(":", 1)
        k = key.strip().lower()
        if k in {"depends_on", "requires"}:
            items, idx = _parse_yaml_list(raw_val, lines, idx)
            meta["depends_on"] = meta.get("depends_on", []) + items
            continue
        meta[k], idx = _parse_yaml_scalar(raw_val, lines, idx)
    return meta, text[match.end() :]


def _line_has_negation(line: str, match_start: int, match_end: int) -> bool:
    """Checks whether the local clause preceding a skill mention negates its usage."""
    window = line[max(0, match_start - 60) : match_end]
    return bool(_NEGATION_RE.search(window))


def _extract_body_dependencies(body: str, skill_id: str, norm_to_id: dict[str, str]) -> list[str]:
    """Extracts direct inter-skill dependencies from strict invocation/link patterns."""
    found: set[str] = set()
    norm_self = _normalize_skill_name(skill_id)
    for line in body.splitlines():
        for regex in (_SKILL_LINK_RE, _SLASH_SKILL_RE, _DIRECT_CALL_RE):
            for match in regex.finditer(line):
                candidate = _normalize_skill_name(match.group(1))
                if (
                    candidate != norm_self
                    and candidate in norm_to_id
                    and not _line_has_negation(line, match.start(), match.end())
                ):
                    found.add(norm_to_id[candidate])
    return sorted(found)


def _scan_root_entries(source: str, root: Path, entries: dict[str, dict[str, Any]]) -> None:
    """Scans one skill root directory and merges skill metadata/status into `entries`."""
    if not root.is_dir():
        return
    for child in sorted(root.iterdir()):
        if child.name.startswith("."):
            continue
        if child.is_symlink() and not child.exists():
            norm_id = _normalize_skill_name(child.name)
            entries.setdefault(norm_id, _empty_entry(child.name, child))
            entries[norm_id]["status"] = "broken_symlink"
            entries[norm_id]["sources"].append(source)
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            continue
        _merge_skill_file(source, child, skill_md, entries)


def _empty_entry(sid: str, path: Path) -> dict[str, Any]:
    return {
        "id": sid,
        "name": sid,
        "description": "",
        "path": str(path),
        "sources": [],
        "status": "installed",
        "frontmatter_deps": [],
        "direct_dependencies": [],
        "transitive_dependencies": [],
        "body": "",
    }


def _merge_skill_file(source: str, skill_dir: Path, skill_md: Path, entries: dict[str, dict[str, Any]]) -> None:
    """Reads `SKILL.md` and updates or registers a skill entry."""
    text = skill_md.read_text(encoding="utf-8", errors="replace")
    meta, body = _parse_frontmatter(text)
    raw_name = str(meta.get("name") or skill_dir.name).strip()
    norm_id = _normalize_skill_name(raw_name)
    entry = entries.setdefault(norm_id, _empty_entry(raw_name, skill_dir))
    if source not in entry["sources"]:
        entry["sources"].append(source)
    if not entry["description"] and meta.get("description"):
        entry["description"] = str(meta["description"])
    if meta.get("depends_on"):
        deps = [_normalize_skill_name(d) for d in meta["depends_on"] if d.strip()]
        entry["frontmatter_deps"] = sorted(set(entry["frontmatter_deps"]) | set(deps))
    if not entry["body"]:
        entry["body"] = body
    if source == "config" and skill_dir.is_symlink():
        entry["status"] = "symlinked"
    elif source == "config":
        entry["status"] = "installed"
    elif source == "agents" and "config" not in entry["sources"] and entry["status"] != "broken_symlink":
        entry["status"] = "unlinked"


def require_positive_int(value: Any, name: str) -> int:
    """Returns `value` when it is a positive integer, else raises `ValueError` naming the argument."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _env_budget(name: str, default: int) -> int:
    """Reads a positive integer from the environment; an unset or unusable value gives the default."""
    try:
        value = int(os.getenv(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def resolve_skill_budget(token_budget: int | None = None, skill_budget: int | None = None) -> SkillBudget:
    """Resolves each limit from the argument, then the environment, then the default."""
    return SkillBudget(
        tokens=_env_budget("AGY_SKILL_TOKEN_BUDGET", DEFAULT_SKILL_TOKEN_BUDGET)
        if token_budget is None
        else require_positive_int(token_budget, "token_budget"),
        skills=_env_budget("AGY_SKILL_COUNT_BUDGET", DEFAULT_SKILL_COUNT_BUDGET)
        if skill_budget is None
        else require_positive_int(skill_budget, "skill_budget"),
    )


def estimate_frontmatter_tokens(skill_text: str) -> int:
    """Estimates the always-loaded cost of a `SKILL.md`: `ceil(len(frontmatter_text) / 4)`."""
    match = _FRONTMATTER_RE.match(skill_text)
    return math.ceil(len(match.group(1)) / 4) if match else 0


def _plugin_disabled(plugin_dir: Path) -> bool:
    """True when `plugin.json` sets `"disabled": true`, so that Antigravity does not load the plugin's skills."""
    try:
        manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and manifest.get("disabled") is True


def scan_global_skills(home: Path | None = None) -> list[GlobalSkill]:
    """Lists each always-loaded skill under `~/.gemini/config/skills/` and the enabled `~/.gemini/config/plugins/`.

    A skill that is installed twice is listed twice, because each copy adds its frontmatter.
    """
    found: list[GlobalSkill] = []
    for source, root in _skill_roots(None, home=home):
        plugin = root.parent if source == "plugin" else None
        if source not in {"config", "plugin"} or (plugin is not None and _plugin_disabled(plugin)):
            continue
        for skill_md in sorted(root.glob("*/SKILL.md")):
            if skill_md.parent.name.startswith("."):
                continue
            try:
                text = skill_md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, _ = _parse_frontmatter(text)
            found.append(
                GlobalSkill(
                    name=str(meta.get("name") or skill_md.parent.name).strip(),
                    description=str(meta.get("description") or ""),
                    path=skill_md.parent,
                    plugin=plugin.name if plugin is not None else None,
                    tokens=estimate_frontmatter_tokens(text),
                )
            )
    return found


def budget_summary(skills: list[GlobalSkill], budget: SkillBudget) -> dict[str, Any]:
    """Compares the global skills with the budget; `budget_exceeded` is true when either limit is passed."""
    tokens = sum(s.tokens for s in skills)
    return {
        "global_skills": len(skills),
        "estimated_frontmatter_tokens": tokens,
        "token_budget": budget.tokens,
        "skill_budget": budget.skills,
        "budget_exceeded": tokens > budget.tokens or len(skills) > budget.skills,
    }


def _compute_transitive_deps(sid: str, direct_map: dict[str, list[str]]) -> list[str]:
    """Resolves transitive skill dependencies in deterministic order, safely handling cycles."""
    visited: set[str] = set()
    queue: deque[str] = deque(direct_map.get(sid, []))
    while queue:
        dep = queue.popleft()
        if dep == sid or dep in visited:
            continue
        visited.add(dep)
        queue.extend(direct_map.get(dep, []))
    return sorted(visited)


def _refinement_score(name: str, description: str) -> int:
    """Scores how well skill metadata matches issue refinement; cues in "not for ..." clauses count against it."""
    title = re.sub(r"[-_:]+", " ", name)
    text = re.sub(r"\n\s*(?=\n|[-*]\s)", ". ", description).replace("\n", " ")
    excluded = " . ".join(_NEGATIVE_CLAUSE_RE.findall(text))
    included = _NEGATIVE_CLAUSE_RE.sub(" ", text)
    score = 0
    for weight, cue in _REFINEMENT_CUES:
        in_title = bool(cue.search(title))
        score += weight * (in_title or bool(cue.search(included)))
        score += in_title and weight > 1  # a strong cue in the name ranks above one in the description
        score -= weight * bool(cue.search(excluded))
    return score


def _suggest_refinement_skills(skills: list[dict[str, Any]]) -> list[str]:
    """Ranks usable skills that look like issue refinement skills, best score first, then by ID."""
    scored = [
        (-_refinement_score(s["id"], s["description"]), s["id"]) for s in skills if s["status"] != "broken_symlink"
    ]
    return [sid for score, sid in sorted(scored) if -score >= _REFINEMENT_THRESHOLD]


def discover_skills(
    cwd: str | Path | None = None,
    *,
    home: Path | None = None,
    link_missing: bool = False,
) -> dict[str, Any]:
    """Scans local skill roots, resolves inter-skill dependencies, and optionally links missing skills."""
    repo_root = Path(cwd).resolve() if cwd is not None else None
    entries: dict[str, dict[str, Any]] = {}
    for source, root in _skill_roots(repo_root, home=home):
        _scan_root_entries(source, root, entries)

    norm_to_id = {norm_k: entry["id"] for norm_k, entry in entries.items()}
    direct_map: dict[str, list[str]] = {}
    for norm_k, entry in entries.items():
        sid = entry["id"]
        body_deps = _extract_body_dependencies(entry.pop("body"), sid, norm_to_id)
        fm_deps = [norm_to_id.get(d, d) for d in entry.pop("frontmatter_deps") if d != norm_k]
        direct = sorted(set(fm_deps) | set(body_deps))
        entry["direct_dependencies"] = direct
        direct_map[sid] = direct

    for entry in entries.values():
        entry["transitive_dependencies"] = _compute_transitive_deps(entry["id"], direct_map)

    linked: list[str] = []
    if link_missing:
        linked = _link_unlinked_skills(entries, home=home)

    skills_list = sorted(entries.values(), key=lambda s: s["id"])
    return {
        "total": len(skills_list),
        "linked_now": linked,
        "broken_symlinks": [s["id"] for s in skills_list if s["status"] == "broken_symlink"],
        "unlinked": [s["id"] for s in skills_list if s["status"] == "unlinked"],
        "suggested_refinement_skills": _suggest_refinement_skills(skills_list),
        **budget_summary(scan_global_skills(home), resolve_skill_budget()),
        "skills": skills_list,
    }


def _link_unlinked_skills(entries: dict[str, dict[str, Any]], *, home: Path | None = None) -> list[str]:
    """Symlinks unlinked `~/.agents/skills/` entries and their transitive deps into `~/.gemini/config/skills/`."""
    base_home = home or Path.home()
    config_skills = base_home / ".gemini" / "config" / "skills"
    config_skills.mkdir(parents=True, exist_ok=True)
    to_link: set[str] = set()
    for entry in entries.values():
        if entry["status"] == "unlinked":
            to_link.add(_normalize_skill_name(entry["id"]))
            to_link.update(_normalize_skill_name(d) for d in entry["transitive_dependencies"])

    linked: list[str] = []
    for norm_k in sorted(to_link):
        entry = entries.get(norm_k)
        if not entry or entry["status"] != "unlinked":
            continue
        source_dir = Path(entry["path"])
        target = config_skills / source_dir.name
        if target.exists() or target.is_symlink():
            continue
        os.symlink(source_dir, target)
        entry["status"] = "symlinked"
        if "config" not in entry["sources"]:
            entry["sources"].append("config")
        linked.append(entry["id"])
    return sorted(linked)


def refinement_suggestion_note(names: list[str]) -> str:
    """Words suggested refinement skills as a proposal that the user still has to confirm."""
    return (
        f"Suggested issue refinement skills (not saved): {', '.join(names)}. "
        "Add the right ones to `issue_refinement_skills` in .github/required-skills.json, "
        "or pass `--refinement-skill NAME` to `init-skills` when you create that file."
    )


def format_discovery_report(catalog: dict[str, Any]) -> str:
    """Formats a `discover_skills` catalog dictionary for terminal output."""
    lines = [
        f"Discovered {catalog['total']} skill(s) "
        f"(unlinked={len(catalog['unlinked'])}, broken={len(catalog['broken_symlinks'])})"
    ]
    if catalog["linked_now"]:
        lines.append(f"Linked now: {', '.join(catalog['linked_now'])}")
    if catalog["budget_exceeded"]:
        lines.append(
            f"WARNING: global SKILL.md frontmatter adds ~{catalog['estimated_frontmatter_tokens']:,} tokens from "
            f"{catalog['global_skills']} skill(s) to every session, over the budget of {catalog['token_budget']:,} tokens / "
            f"{catalog['skill_budget']} skills (AGY_SKILL_TOKEN_BUDGET, AGY_SKILL_COUNT_BUDGET). "
            "Run the `skill-catalog-audit` Bundled Workflow for a reduction plan."
        )
    if catalog["suggested_refinement_skills"]:
        lines.append(refinement_suggestion_note(catalog["suggested_refinement_skills"]))
    for skill in catalog["skills"]:
        deps = ", ".join(skill["transitive_dependencies"]) or "none"
        lines.append(f"  - {skill['id']} [{skill['status']}] ({', '.join(skill['sources'])}) -> deps: {deps}")
    return "\n".join(lines)
