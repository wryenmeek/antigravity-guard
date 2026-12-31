"""Pre-`ready-for-agent` issue governance validator (`antigravity-guard lint-issue`)."""

from __future__ import annotations

import json
import re
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from antigravity_guard import _git
from antigravity_guard.github import (
    add_blocked_by_via_gh,
    fetch_all_ready_issue_numbers,
    fetch_blocked_by_via_gh,
    fetch_issue_via_gh,
    get_repo_owner_and_name,
)
from antigravity_guard.skill_discovery import discover_skills
from antigravity_guard.skill_receipts import (
    _pattern_matches,
    _read_required_skills_config,
    _resolve_repo_root,
    validate_required_skills_config,
)

_PATH_TOKEN_RE = re.compile(
    r"(?:^|[\s`\"'(=])([a-zA-Z0-9_.\-]+(?:/[a-zA-Z0-9_.\-*{}]+)+(?:\.[a-zA-Z0-9]+)?|[a-zA-Z0-9_.\-]+\.[a-zA-Z0-9]{1,6})(?=$|[\s`\"'),:;])"
)
# The bounded target-versus-reference convention (#58). A path counts as a deliverable unless every mention of it is
# excluded here, so an undeclared or ambiguous path still enforces its required skills.
_REFERENCE_ONLY_HEADING_RE = re.compile(r"^#{2,6}\s+reference[- ]only\s+paths\s*:?\s*$", re.IGNORECASE)
# A heading, a horizontal rule (or heading underline), or a checklist item.
_SECTION_END_RE = re.compile(r"^(?:\s*#{1,6}\s|\s*(?:[-*+]|\d+[.)])\s+\[[ xX]\]|\s*[-=*_]{3,}\s*$)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_CODE_SPAN_RE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_PYTEST_COMMAND_RE = re.compile(r"^(?:(?:uv|poetry)\s+run\s+(?:-\S+\s+)*)?(?:python3?\s+-m\s+)?pytest\s[^|&;<>$()]*$")
_WRITING_OPTION_RE = re.compile(
    r"\s-\S*(?:update|regen|overwrite|fix|create|writ|junitxml|junit-xml|log-file|result-log|basetemp)", re.IGNORECASE
)
_EDIT_WORD_RE = re.compile(
    r"\b(?:(?:add|writ|rewrit|creat|extend|expand|updat|modif|chang|edit|adjust|refactor|fix|remov|delet|renam|replac"
    r"|introduc|implement|migrat|mov|need|includ)\w*"
    r"|covers?|new|positive|negative|regression)\b",
    re.IGNORECASE,
)
_TEST_WORD_RE = re.compile(r"\b(?:(?:py)?test\w*|coverage)\b", re.IGNORECASE)
_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+)+$")
_BLAST_RADIUS_RE = re.compile(
    r"\b(?:blast[\s\-_]?radius|infigraph|file-deps|ripple\s+effects?|impact)\b", re.IGNORECASE
)
_DOC_CRITERION_RE = re.compile(
    r"\b(?:documentation|coding_standards\.md|glossary\.md|readme\.md|docs/|adr|n/a\s*[—\-–:]\s*no\s+doc|no\s+doc(?:umentation)?\s+changes)\b",
    re.IGNORECASE,
)
_BLOCKED_BY_SECTION_RE = re.compile(
    r"(?im)^#{2,3}\s+blocked\s+by\b.*?(?=^#{1,3}\s+|\Z)",
    re.DOTALL,
)
# Mask fenced examples in Markdown containers and indented code blocks.
_CODE_BLOCK_RE = re.compile(
    r"^(?:[ \t]{0,3}(?:>[ \t]?|(?:[-+*]|\d{1,9}[.)])[ \t]+))*[ \t]*"
    r"(?P<fence>`{3,}(?=[^`\n]*$)|~{3,})[^\n]*$.*?(?:"
    r"^(?:[ \t]{0,3}(?:>[ \t]?|(?:[-+*]|\d{1,9}[.)])[ \t]+))*[ \t]*(?P=fence)[`~]*[ \t]*$|\Z)"
    r"|^(?:[ \t]{0,3}>[ \t]?)*(?: {4,}|[ \t]*\t[ \t]*)"
    r"(?![-+*][ \t]+|\d{1,9}[.)][ \t]+)[^\n]+",
    re.DOTALL | re.MULTILINE,
)
# Inline code spans are visible; match them first so comment-like text inside them stays visible.
_HIDDEN_MARKDOWN_RE = re.compile(
    r"(?P<span>(?<!`)(?P<ticks>`+)(?!`)[^\n]*?(?<!`)(?P=ticks)(?!`))"
    r"|<!--.*?-->|<!--(?!.*?-->).*?\Z",
    re.DOTALL | re.MULTILINE,
)
_ISSUE_REF_RE = re.compile(r"(?:#|/issues/)(\d+)\b")
# `#12`, `owner/repo#12` or `.../owner/repo/issues/12`; group 1 is the repository when the reference names one.
_QUALIFIED_ISSUE_REF_RE = re.compile(r"(?:(?<![\w.-])([\w.-]{1,39}/[\w.-]{1,100})(?:#|/issues/)|(?<![\w./&-])#)(\d+)\b")
_SKILL_CRITERIA_SEC_RE = re.compile(
    r"(?im)^#{2,3}\s+skill\s+review\s+criteria\b(.*?)(?=^#{1,3}\s+|\Z)",
    re.DOTALL,
)
_AC_SEC_RE = re.compile(
    r"(?im)^#{2,3}\s+acceptance\s+criteria\b(.*?)(?=^#{1,2}\s+|\Z)",
    re.DOTALL,
)
_AC_CHECKLIST_RE = re.compile(r"(?m)^\s*-\s+\[\s*\]")
_SKILL_TOKEN_RE = re.compile(r"`([a-zA-Z0-9][a-zA-Z0-9_-]{1,63})`")
# Up to two adjectives may stand before "callers". A preposition there ("0 of 12 callers", "no impact on callers") gives
# the sentence another meaning.
_ZERO_CALLERS_RE = re.compile(
    r"(?<![\w.])(?:0|zero|no)[`*]*\s+(?:(?!(?:of|on|to|for|from|in|with|by|at)\s)[\w-]+\s+){0,2}callers?\b",
    re.IGNORECASE,
)
_IMPORT_GRAPH_TOOL_RE = re.compile(
    r"\b(?:file[-_]deps|find[-_]refs|infigraph[`*\s_-]+impact)\b|`impact\b", re.IGNORECASE
)
_SEARCH_CODE_EVIDENCE_RE = re.compile(
    r"\b(?:ran|used|checked|searched|queried|verified|confirmed|reviewed)\b[^.!?\n]{0,80}\bsearch[-_]code\b"
    r"|\bsearch[-_]code\b[^.!?\n]{0,80}\b(?:agrees|confirms|shows|reports|finds|found|returns|returned|"
    r"identifies|identified)\b"
    r"|\bsearch[-_]code\b[^.!?\n]{0,30}\b(?:was|were|has been|have been)\s+"
    r"(?:run|used|checked|searched|queried|verified|confirmed|reviewed)\b",
    re.IGNORECASE,
)
_SEARCH_CODE_NEGATION_RE = re.compile(
    r"\b(?:not|never|without|fail(?:s|ed)?\s+to|(?:did|does|is|was|has|have|will|can)\s+not|"
    r"\w+n['’]t|cannot)\b[^.!?\n]{0,40}"
    r"\b(?:run|use|check|search|query|verify|confirm|review|agree|show|report|find|return|identify)\w*\b"
    r"[^.!?\n]{0,40}\bsearch[-_]code\b"
    r"|\bsearch[-_]code\b[^.!?\n]{0,40}\b(?:not|never|without|fail(?:s|ed)?\s+to|"
    r"(?:did|does|is|was|has|have|will|can)\s+not|\w+n['’]t|cannot)\b"
    r"[^.!?\n]{0,40}\b(?:run|use|check|search|query|verify|confirm|review|agree|show|report|find|return|identify)"
    r"\w*\b"
    r"|\bwithout\b[^.!?\n]{0,40}\bsearch[-_]code\b",
    re.IGNORECASE,
)
_SEARCH_CODE_HYPOTHETICAL_RE = re.compile(
    r"\b(?:will|shall|would|could|might|may|should)\b[^.!?\n]{0,80}"
    r"\b(?:run|use|check|search|query|verify|confirm|review|agree|show|report|find|return|identify)\w*\b"
    r"[^.!?\n]{0,40}\bsearch[-_]code\b"
    r"|\bsearch[-_]code\b[^.!?\n]{0,40}\b(?:will|shall|would|could|might|may|should)\b"
    r"[^.!?\n]{0,40}\b(?:run|use|check|search|query|verify|confirm|review|agree|show|report|find|return|identify)"
    r"\w*\b"
    r"|\b(?:if|when|unless|assuming)\b[^.!?\n]{0,80}\bsearch[-_]code\b[^.!?\n]{0,80}"
    r"\b(?:run|use|check|search|query|verify|confirm|review|agree|show|report|find|return|identify)\w*\b",
    re.IGNORECASE,
)
_HITL_INDICATOR_RE = re.compile(
    r"\b(?:manual\s+(?:human\s+)?curation|human\s+(?:curation|approval|upload|testing\s+only)"
    r"|private\s+google\s+drive|live\s+paid[- ]tier\s+approval|requires\s+human)\b",
    re.IGNORECASE,
)
_HITL_OVERRIDE_RE = re.compile(r"<!--\s*lint-issue:\s*allow-hitl\s*-->", re.IGNORECASE)


def _normalize_skill(name: str) -> str:
    return name.strip().replace("-", "_").lower()


def _extract_referenced_paths(text: str) -> list[str]:
    """Extracts plausible repository-relative file paths or filenames from issue text.

    Skips a path that is the whole of a double-quoted literal (`"README.md"`), which is usually a fixture value.
    """
    seen: set[str] = set()
    paths: list[str] = []
    for match in _PATH_TOKEN_RE.finditer(text):
        if match.group(0).startswith('"') and text[match.end() : match.end() + 1] == '"':
            continue
        cleaned = match.group(1).removeprefix("./").lstrip("/")
        if not cleaned or _VERSION_RE.match(cleaned) or cleaned.startswith("http"):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            paths.append(cleaned)
    return paths


def _drop_hidden_reference_only_headings(comment: re.Match[str]) -> str:
    """Returns an HTML comment without the reference-only headings in it; every path in the comment stays."""
    return "\n".join(line for line in comment.group(0).splitlines() if not _REFERENCE_ONLY_HEADING_RE.match(line))


def _drop_reference_only_sections(body: str) -> str:
    """Removes each `### Reference-only paths` section, up to the next heading, horizontal rule, or checklist item.

    A heading inside a code fence or an HTML comment never opens a section, so a quoted example of the convention or an
    issue-template hint hides nothing.
    """
    body = _HTML_COMMENT_RE.sub(_drop_hidden_reference_only_headings, body)
    kept: list[str] = []
    fence = ""
    in_section = False
    for line in body.splitlines():
        marker = _FENCE_RE.match(line)
        if marker and not fence:
            fence = marker.group(1)
        elif marker and marker.group(1).startswith(fence) and not marker.group(2).strip():
            fence = ""
        if _SECTION_END_RE.match(line):
            in_section = not fence and _REFERENCE_ONLY_HEADING_RE.match(line) is not None
        if not in_section:
            kept.append(line)
    return "\n".join(kept)


def _only_runs_existing_tests(command: str, repo_root: Path) -> bool:
    """True for a plain `pytest` command that names existing files and has no option that rewrites them."""
    if not _PYTEST_COMMAND_RE.match(command.strip()) or _WRITING_OPTION_RE.search(command):
        return False
    return all((repo_root / path).exists() for path in _extract_referenced_paths(command))


def _mentions_test_edits(text: str) -> bool:
    """True when any single line pairs an editing word with a word for tests."""
    return any(_EDIT_WORD_RE.search(line) and _TEST_WORD_RE.search(line) for line in text.splitlines())


def _extract_deliverable_paths(body: str, repo_root: Path) -> list[str]:
    """Extracts the paths an issue may edit: all referenced paths minus the ones it only reads or runs.

    Fails closed: a path mentioned anywhere else counts, and `pytest` arguments count when any line of the issue
    talks about adding or changing tests.
    """
    text = _drop_reference_only_sections(body)
    if not _mentions_test_edits(text):
        text = _CODE_SPAN_RE.sub(lambda m: "" if _only_runs_existing_tests(m.group(1), repo_root) else m.group(0), text)
    return _extract_referenced_paths(text)


def _matching_required_skills(repo_root: Path, paths: list[str]) -> list[str]:
    """Maps referenced paths against `.github/required-skills.json` (both gate and advisory rules)."""
    cfg_path = repo_root / ".github" / "required-skills.json"
    if not cfg_path.is_file() or not paths:
        return []
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rules = cfg.get("rules", []) if isinstance(cfg, dict) else []
    matched: set[str] = set()
    for rule in rules if isinstance(rules, list) else []:
        pattern = str(rule.get("pattern") or "")
        if pattern and any(_pattern_matches(p, pattern) for p in paths):
            for skill in rule.get("required_skills", []):
                name = str(skill).strip()
                if name:
                    matched.add(name)
    return sorted(matched)


def _visible_markdown(body: str) -> str:
    """Returns rendered issue text with comments and Markdown code blocks blanked out."""
    without_code = _CODE_BLOCK_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), body)
    return _HIDDEN_MARKDOWN_RE.sub(
        lambda m: m.group(0) if m["span"] else re.sub(r"[^\n]", " ", m.group(0)),
        without_code,
    )


def _blocked_by_section(body: str) -> tuple[str, str]:
    """Returns reference and visible text for the `## Blocked by` section.

    Code blocks are blanked in both. HTML comments remain in the first value so they can be reported as un-linkable.
    """
    visible = _visible_markdown(body)
    match = _BLOCKED_BY_SECTION_RE.search(visible)
    if not match:
        return "", ""
    without_code = _CODE_BLOCK_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), body)
    return without_code[match.start() : match.end()], match.group(0)


def _extract_markdown_blocked_by(body: str) -> set[int]:
    """Extracts references outside code blocks; references in comments are reported but never linked."""
    return {int(n) for n in _ISSUE_REF_RE.findall(_blocked_by_section(body)[0])}


def _known_skills(repo_root: Path) -> frozenset[str]:
    """Normalized names of skills in `.github/required-skills.json` and `discover_skills(repo_root)`."""
    rules, _ = _read_required_skills_config(repo_root) or ([], [])
    names = (rule.get("required_skills") for rule in rules)
    known = {_normalize_skill(str(s)) for skills in names if isinstance(skills, list) for s in skills}
    catalog = discover_skills(repo_root)
    for entry in catalog.get("skills", []):
        for key in ("id", "name"):
            val = entry.get(key)
            if val:
                known.add(_normalize_skill(str(val)))
    return frozenset(known)


def _extract_skill_review_criteria(body: str, known_skills: frozenset[str] | None = None) -> list[str]:
    """Extracts skill names listed under `### Skill Review Criteria`.

    Keeps only tokens whose normalized name is in `known_skills` (the allowlist built from
    `discover_skills(repo_root)` and `.github/required-skills.json`). Without `known_skills`, every token counts.
    """
    match = _SKILL_CRITERIA_SEC_RE.search(body)
    if not match:
        return []
    skills: list[str] = []
    for tok in _SKILL_TOKEN_RE.findall(match.group(1)):
        if tok not in skills and (known_skills is None or _normalize_skill(tok) in known_skills):
            skills.append(tok)
    return skills


def _check_skill_ac_parity(body: str, listed: list[str]) -> list[str]:
    """Ensures every skill `listed` in `### Skill Review Criteria` appears in `## Acceptance criteria`."""
    if not listed:
        return []
    ac_match = _AC_SEC_RE.search(body)
    if not ac_match:
        return [f"Skill Review Criteria listed ({', '.join(listed)}) but `## Acceptance Criteria` section is missing."]
    ac_lower = ac_match.group(1).lower()
    missing = [s for s in listed if not _skill_mentioned_in_body(s, ac_lower)]
    if missing:
        return [f"Skill(s) in `### Skill Review Criteria` missing from `## Acceptance Criteria`: {', '.join(missing)}."]
    return []


def _check_hitl_mismatch(body: str, labels: list[str], *, strict: bool) -> tuple[list[str], list[str]]:
    """Checks for HITL prerequisites on `ready-for-agent` issues."""
    lower_labels = {lbl.strip().lower() for lbl in labels}
    if "ready-for-agent" not in lower_labels or _HITL_OVERRIDE_RE.search(body):
        return [], []
    if not _HITL_INDICATOR_RE.search(body):
        return [], []
    msg = (
        "Issue is labeled `ready-for-agent` but contains HITL prerequisites "
        "(relabel `ready-for-human` or add `<!-- lint-issue: allow-hitl -->`)."
    )
    return ([msg], []) if strict else ([], [msg])


def _hidden_import_style(repo_root: Path) -> str | None:
    """Names the import style, if the repository has one, whose callers an import graph does not resolve."""
    package = repo_root / "package.json"
    if package.is_file():
        try:
            data = json.loads(package.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None  # Node treats a package without a readable `"type": "module"` as CommonJS.
        if not isinstance(data, dict) or data.get("type") != "module":
            return "CommonJS `require()`"
    res = _git.run_git(repo_root, "grep", "-qE", r"sys\.path\.(insert|append)", "--", "*.py")
    return "`sys.path`-based Python" if res is not None and res.returncode == 0 else None


def _has_search_code_evidence(paragraph: str) -> bool:
    """True when a visible caller paragraph reports completed, affirmative `search-code` verification."""
    return bool(
        _SEARCH_CODE_EVIDENCE_RE.search(paragraph)
        and not _SEARCH_CODE_NEGATION_RE.search(paragraph)
        and not _SEARCH_CODE_HYPOTHETICAL_RE.search(paragraph)
    )


def _check_zero_caller_claim(body: str, repo_root: Path, *, strict: bool) -> tuple[list[str], list[str]]:
    """Flags a "0 callers" claim that cites only import-graph commands where they miss some imports."""
    visible = _visible_markdown(body)
    claim_paragraphs = [
        paragraph
        for paragraph in re.split(r"\n[ \t]*\n", visible)
        if _ZERO_CALLERS_RE.search(paragraph) and _IMPORT_GRAPH_TOOL_RE.search(paragraph)
    ]
    if not claim_paragraphs or all(_has_search_code_evidence(p) for p in claim_paragraphs):
        return [], []
    style = _hidden_import_style(repo_root)
    if style is None:
        return [], []
    msg = (
        f"Blast-radius note claims 0 callers, but `infigraph file-deps`, `find-refs`, and `impact` can miss {style} "
        "imports in this repository. Run `infigraph search-code` as well and cite it."
    )
    return ([msg], []) if strict else ([], [msg])


def _check_strict_structure(body: str, matched_skills: list[str], listed_skills: list[str]) -> list[str]:
    """Fails closed under `--strict` when AC checklist items or skill matches are missing."""
    errors: list[str] = []
    ac_match = _AC_SEC_RE.search(body)
    if not ac_match:
        errors.append(
            "Strict mode requires an `## Acceptance Criteria` section with at least one `- [ ]` checklist item."
        )
    elif not _AC_CHECKLIST_RE.search(ac_match.group(1)):
        errors.append("Strict mode requires at least one `- [ ]` checklist item inside `## Acceptance Criteria`.")

    if not matched_skills and not listed_skills:
        errors.append(
            "Strict mode requires at least one matched required skill (via concrete repo file paths) or an explicit "
            "`### Skill Review Criteria` section; keep unsliced specs in `ready-for-human` until sliced via `/to-issues`."
        )
    return errors


def _skill_mentioned_in_body(skill: str, body_lower: str) -> bool:
    norm = _normalize_skill(skill)
    return skill.lower() in body_lower or norm in body_lower.replace("-", "_")


def _detect_single_cycle(start_num: int, direct_blockers: set[int], repo_root: Path, repo_slug: str | None) -> bool:
    """Bounded BFS (`depth <= 10`) to detect a `blocked_by` cycle back to `start_num`."""
    if not direct_blockers or not repo_slug:
        return False
    visited: set[int] = set()
    queue: deque[tuple[int, int]] = deque((b, 1) for b in direct_blockers)
    while queue:
        curr, depth = queue.popleft()
        if curr == start_num:
            return True
        if curr in visited or depth >= 10:
            continue
        visited.add(curr)
        upstream = fetch_blocked_by_via_gh(curr, repo_root, repo_slug) or {}
        for nxt in upstream:
            queue.append((nxt, depth + 1))
    return False


def _detect_batch_cycles(graph: dict[int, set[int]]) -> list[str]:
    """Detects cycles in a batch `blocked_by` subgraph using 3-color DFS."""
    state: dict[int, int] = {}  # 0=unvisited, 1=visiting, 2=done
    cycles: list[str] = []

    def _dfs(node: int) -> None:
        state[node] = 1
        for nxt in sorted(graph.get(node, set())):
            if state.get(nxt, 0) == 1:
                cycles.append(f"Dependency cycle detected involving #{node} -> #{nxt}.")
            elif state.get(nxt, 0) == 0 and nxt in graph:
                _dfs(nxt)
        state[node] = 2

    for n in sorted(graph):
        if state.get(n, 0) == 0:
            _dfs(n)
    return cycles


def _check_blocked_by_consistency(
    issue_num: int,
    body: str,
    native_blockers: set[int] | None,
    repo_root: Path,
    repo_slug: str | None,
    *,
    check_single_cycle: bool = True,
) -> list[str]:
    """Cross-checks `## Blocked by` markdown links against native `blocked_by` edges."""
    if native_blockers is None:
        return []
    errors: list[str] = []
    md_blockers = _extract_markdown_blocked_by(body)
    if md_blockers != native_blockers:
        missing_in_md = sorted(native_blockers - md_blockers)
        missing_in_gh = sorted(md_blockers - native_blockers)
        if missing_in_md:
            errors.append(f"GitHub blocked_by {missing_in_md} missing from `## Blocked by` section.")
        if missing_in_gh:
            errors.append(f"`## Blocked by` references {missing_in_gh} missing from GitHub blocked_by edges.")
    if check_single_cycle and _detect_single_cycle(issue_num, native_blockers, repo_root, repo_slug):
        errors.append(f"Dependency cycle detected in `blocked_by` chain for #{issue_num}.")
    return errors


def _same_repo_blockers(body: str, repo_slug: str) -> set[int]:
    """Issue numbers under `## Blocked by` that certainly name an issue in `repo_slug`.

    Leaves out references in HTML comments and fenced blocks, and any number that is also used with another
    repository's name.
    """
    refs = _QUALIFIED_ISSUE_REF_RE.findall(_blocked_by_section(body)[1])
    foreign = {num for slug, num in refs if slug and slug.lower() != repo_slug.lower()}
    return {int(num) for _, num in refs if num not in foreign}


def _sync_blockers(
    issue_num: int, body: str, native: dict[int, str] | None, repo_root: Path, repo_slug: str | None
) -> tuple[dict[int, str] | None, list[int], list[str]]:
    """Creates the missing native edge for each `## Blocked by` reference, returning `(native, created, errors)`.

    Writes nothing when the existing edges are unknown, and skips references that may point at another repository.
    """
    listed = _extract_markdown_blocked_by(body)
    if not listed:
        return native, [], []
    if native is None or not repo_slug:
        return native, [], ["`--sync-blockers` created nothing: could not read the existing blocked_by edges."]
    missing = listed - native.keys()
    linkable = _same_repo_blockers(body, repo_slug) - {issue_num}
    errors = [
        f"`--sync-blockers` skipped #{num}: not a reference to another issue in {repo_slug}."
        for num in sorted(missing - linkable)
    ]
    created: list[int] = []
    for num in sorted(missing & linkable):
        try:
            add_blocked_by_via_gh(issue_num, num, repo_root, repo_slug)
        except RuntimeError as exc:
            errors.append(f"`--sync-blockers` could not create the blocked_by edge to #{num}: {exc}")
        else:
            created.append(num)
    if created:
        native = fetch_blocked_by_via_gh(issue_num, repo_root, repo_slug) or {**native, **dict.fromkeys(created, "")}
    return native, created, errors


def _format_issue_refs(nums: list[int]) -> str:
    return ", ".join(f"#{n}" for n in nums)


def _blocker_notes(created: list[int], native: dict[int, str] | None) -> list[str]:
    """Report lines for the edges that were created and for blockers that are already closed."""
    notes = [f"Created native blocked_by edge(s): {_format_issue_refs(created)}."] if created else []
    closed = sorted(num for num, state in (native or {}).items() if state == "closed")
    if closed:
        notes.append(
            f"Warning: blocker(s) already closed: {_format_issue_refs(closed)}. Check that `## Blocked by` is current."
        )
    return notes


def lint_issue_body(
    body: str,
    repo_root: Path,
    *,
    labels: list[str] | None = None,
    strict: bool = False,
) -> tuple[bool, str]:
    """Validates blast-radius, required-skill, doc ACs, skill-AC parity, and HITL alignment."""
    has_skills_cfg = (repo_root / ".github" / "required-skills.json").is_file()
    has_infigraph = (repo_root / ".infigraph").is_dir()
    if not has_skills_cfg and not has_infigraph:
        return True, f"Repository {repo_root.name} is not opted in to Pre-ready-for-agent governance."

    errors: list[str] = list(validate_required_skills_config(repo_root))
    if not _BLAST_RADIUS_RE.search(body):
        errors.append("Missing blast-radius / `infigraph` verification section or note.")

    matched_skills = _matching_required_skills(repo_root, _extract_deliverable_paths(body, repo_root))
    body_lower = body.lower()
    missing_skills = [s for s in matched_skills if not _skill_mentioned_in_body(s, body_lower)]
    if missing_skills:
        errors.append(f"Missing acceptance criteria for matching required skill(s): {', '.join(missing_skills)}.")

    listed_skills = _extract_skill_review_criteria(body, _known_skills(repo_root))
    errors.extend(_check_skill_ac_parity(body, listed_skills))
    if not _DOC_CRITERION_RE.search(body):
        errors.append(
            "Missing documentation acceptance criterion (e.g. `CODING_STANDARDS.md`, `GLOSSARY.md`, `docs/`, `README.md`, or `N/A — no doc changes`)."
        )

    hitl_errs, hitl_warns = _check_hitl_mismatch(body, labels or [], strict=strict)
    caller_errs, caller_warns = _check_zero_caller_claim(body, repo_root, strict=strict)
    errors.extend(hitl_errs + caller_errs)

    lower_labels = {lbl.strip().lower() for lbl in (labels or [])}
    if strict and not ("ready-for-human" in lower_labels and "ready-for-agent" not in lower_labels):
        errors.extend(_check_strict_structure(body, matched_skills, listed_skills))

    if errors:
        return False, "Pre-ready-for-agent lint failed:\n" + "\n".join(f"  - {e}" for e in errors)
    msg = f"Issue satisfies Pre-ready-for-agent governance gate (matched skills: {matched_skills or ['none']})."
    return True, "\n".join([msg, *(f"Warning: {w}" for w in hitl_warns + caller_warns)])


def _lint_single_remote_issue(
    issue_num: int,
    repo_root: Path,
    repo: str | None,
    repo_slug: str | None,
    *,
    strict: bool,
    check_single_cycle: bool,
    sync_blockers: bool,
) -> dict[str, Any]:
    """Fetches and lints one remote GitHub issue, returning a structured result dict."""
    try:
        data = fetch_issue_via_gh(issue_num, repo_root, repo)
    except Exception as exc:
        return {"issue": issue_num, "passed": False, "message": str(exc), "blockers": set()}

    body = f"{data.get('title', '')}\n\n{data.get('body', '')}"
    labels = [str(lbl.get("name", "")) for lbl in data.get("labels", []) if isinstance(lbl, dict)]
    ok, msg = lint_issue_body(body, repo_root, labels=labels, strict=strict)
    native_blockers = fetch_blocked_by_via_gh(issue_num, repo_root, repo_slug)
    created, sync_errors = [], []
    if sync_blockers:
        native_blockers, created, sync_errors = _sync_blockers(issue_num, body, native_blockers, repo_root, repo_slug)
    dag_errors = sync_errors + _check_blocked_by_consistency(
        issue_num,
        body,
        None if native_blockers is None else set(native_blockers),
        repo_root,
        repo_slug,
        check_single_cycle=check_single_cycle,
    )
    if dag_errors:
        ok = False
        prefix = "Pre-ready-for-agent lint failed:\n" if not msg.startswith("Pre-ready-for-agent") else msg + "\n"
        msg = prefix + "\n".join(f"  - {e}" for e in dag_errors)
    msg = "\n".join([msg, *_blocker_notes(created, native_blockers)])
    return {"issue": issue_num, "passed": ok, "message": msg, "blockers": set(native_blockers or ())}


def parse_issue_spec(spec: str) -> list[int]:
    """Parses comma-separated issue numbers and inclusive ranges (e.g. `10,12..14`)."""
    nums: set[int] = set()
    for part in spec.split(","):
        token = part.strip()
        if not token:
            continue
        if ".." in token:
            bounds = token.split("..", 1)
            start, end = int(bounds[0]), int(bounds[1])
            if start < 1 or end < start:
                raise ValueError(f"Invalid issue range: {token}")
            nums.update(range(start, end + 1))
        else:
            val = int(token)
            if val < 1:
                raise ValueError(f"Invalid issue number: {token}")
            nums.add(val)
    if not nums:
        raise ValueError("No valid issue numbers provided.")
    return sorted(nums)


def _resolve_repo_slug(repo: str | None, repo_root: Path) -> str | None:
    """Returns `repo`, else the repository of `repo_root`; `GITHUB_REPOSITORY` counts only when the path has none."""
    if repo:
        return repo
    try:
        for use_env in (False, True):
            owner, name = get_repo_owner_and_name(cwd=str(repo_root), use_env=use_env)
            if owner and name:
                return f"{owner}/{name}"
        return None
    except Exception:
        return None


def lint_issues_batch(
    cwd: str | Path | None = None,
    *,
    issue_nums: list[int] | None = None,
    all_ready: bool = False,
    repo: str | None = None,
    strict: bool = False,
    sync_blockers: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Lints a batch of GitHub issues concurrently using `ThreadPoolExecutor(max_workers=5)`.

    `sync_blockers` first creates missing native `blocked_by` edges on GitHub (see `_sync_blockers`).
    """
    repo_root = _resolve_repo_root(cwd)
    repo_slug = _resolve_repo_slug(repo, repo_root)
    if sync_blockers:
        repo = repo_slug  # read issues from the repository that the edges are written to
    targets = fetch_all_ready_issue_numbers(repo_root, repo) if all_ready else sorted(set(issue_nums or []))
    if not targets:
        return True, {"passed": True, "results": [], "cycle_errors": []}

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [
            pool.submit(
                _lint_single_remote_issue,
                num,
                repo_root,
                repo,
                repo_slug,
                strict=strict,
                check_single_cycle=False,
                sync_blockers=sync_blockers,
            )
            for num in targets
        ]
        results = sorted((f.result() for f in futures), key=lambda r: r["issue"])

    graph = {r["issue"]: r.pop("blockers") for r in results}
    cycle_errors = _detect_batch_cycles(graph)
    passed = all(r["passed"] for r in results) and not cycle_errors
    return passed, {"passed": passed, "results": results, "cycle_errors": cycle_errors}


def lint_issue(
    cwd: str | Path | None = None,
    *,
    issue_num: int | None = None,
    file_path: str | Path | None = None,
    repo: str | None = None,
    strict: bool = False,
    sync_blockers: bool = False,
) -> tuple[bool, str]:
    """Lints a GitHub issue (`--issue`) or local markdown file (`--file`) against governance rules.

    `sync_blockers` first creates missing native `blocked_by` edges on GitHub (see `_sync_blockers`).
    """
    repo_root = _resolve_repo_root(cwd)
    if file_path is not None:
        if sync_blockers:
            return False, "`--sync-blockers` needs a published issue; use it with --issue, --issues, or --all-ready."
        target = Path(file_path)
        if not target.is_file():
            return False, f"Issue markdown file not found: {target}"
        return lint_issue_body(target.read_text(encoding="utf-8"), repo_root, strict=strict)

    if issue_num is None:
        return False, "Specify either --issue <N>, --issues <SPEC>, --all-ready, or --file <PATH>."
    repo_slug = _resolve_repo_slug(repo, repo_root)
    res = _lint_single_remote_issue(
        issue_num,
        repo_root,
        repo_slug if sync_blockers else repo,  # read the issue from the repository that the edges are written to
        repo_slug,
        strict=strict,
        check_single_cycle=True,
        sync_blockers=sync_blockers,
    )
    return bool(res["passed"]), str(res["message"])
