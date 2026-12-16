"""Deterministic, zero-token helpers for Antigravity Guard dynamic workflows.

Reuses canonical parsers from `skill_receipts`, `issue_lint`, and `github` so
workflow scripts stay thin, fast (parallel Phase 1 I/O to preserve parent prompt
cache TTL), and strictly aligned with Antigravity Guard schemas.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from antigravity_guard import github, issue_lint, skill_receipts

LIGHT_REVIEW_SKILLS: frozenset[str] = frozenset(
    {
        "writing-for-agents",
        "ce-doc-review",
        "pr",
        "antigravity-guard",
        "antigravity-telemetry",
        "agy-customizations",
        "plugin",
        "write-a-skill",
    }
)

_PR_LIST_FIELDS = (
    "number,title,author,headRefName,baseRefName,isDraft,"
    "updatedAt,url,reviewDecision,statusCheckRollup,mergeStateStatus"
)
_PR_DETAIL_FIELDS = "files,reviews,comments"
_ISSUE_FIELDS = "number,title,state,labels,updatedAt,url,body"


def parse_github_slug(remote_url: str | None) -> str | None:
    """Extract `owner/repo` from a GitHub HTTPS or SSH remote URL."""
    if not remote_url:
        return None
    owner, repo = github._parse_remote_slug(remote_url.strip())
    if not owner or not repo:
        return None
    return f"{owner}/{repo}"


def detect_repo_slug(repo_path: Path, timeout_sec: int = 15) -> str | None:
    """Detect `owner/repo` for a local git checkout using `github.get_repo_owner_and_name`."""
    owner, repo = github.get_repo_owner_and_name(cwd=str(repo_path), timeout=timeout_sec)
    if not owner or not repo:
        return None
    return f"{owner}/{repo}"


def load_catalog_projects(
    catalog_path: Path,
    *,
    project_ids: list[str] | None = None,
    area: str | None = None,
) -> list[dict[str, Any]]:
    """Load GitHub-backed projects from a repository catalog JSON file."""
    raw = json.loads(catalog_path.read_text(encoding="utf-8"))
    id_filter = set(project_ids) if project_ids else None
    result: list[dict[str, Any]] = []
    for proj in raw.get("projects", []):
        if id_filter is not None and proj.get("id") not in id_filter:
            continue
        if area is not None and proj.get("area") != area:
            continue
        slug = parse_github_slug(proj.get("remote"))
        if not slug:
            continue
        result.append(
            {
                "id": proj["id"],
                "name": proj.get("name", proj["id"]),
                "area": proj.get("area", ""),
                "checkout": proj.get("checkout", ""),
                "repo": slug,
            }
        )
    return result


_FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"})
_FAILED_STATUSES = frozenset({"FAILURE", "ERROR"})
_PENDING_STATUSES = frozenset({"IN_PROGRESS", "QUEUED", "PENDING", "EXPECTED"})
_PASSING_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})


def _classify_check_item(item: dict[str, Any]) -> tuple[str, str]:
    conclusion = (item.get("conclusion") or "").upper()
    status = (item.get("status") or item.get("state") or "").upper()
    name = str(item.get("name") or item.get("context") or "check")
    if conclusion in _FAILED_CONCLUSIONS or (not conclusion and status in _FAILED_STATUSES):
        return "failed", name
    if status in _PENDING_STATUSES or (not conclusion and status not in {"COMPLETED", "SUCCESS"}):
        return "pending", name
    if conclusion in _PASSING_CONCLUSIONS or status == "SUCCESS":
        return "passing", name
    return "unknown", name


def summarize_check_rollup(checks: list[dict[str, Any]] | None) -> tuple[str, list[str]]:
    """Collapse `statusCheckRollup` items into `(status_label, failed_check_names)`."""
    if not checks:
        return "none", []
    failed_names: list[str] = []
    pending = 0
    passing = 0
    for item in checks:
        kind, name = _classify_check_item(item)
        if kind == "failed":
            failed_names.append(name)
        elif kind == "pending":
            pending += 1
        elif kind == "passing":
            passing += 1
    if failed_names:
        return f"failing ({len(failed_names)} failed, {passing} ok)", failed_names[:8]
    if pending:
        return f"pending ({pending} running, {passing} ok)", []
    if passing:
        return f"passing ({passing})", []
    return "unknown", []


def _normalize_pr(repo_slug: str, pr: dict[str, Any]) -> dict[str, Any]:
    author = pr.get("author") or {}
    ci_status, failed_checks = summarize_check_rollup(pr.get("statusCheckRollup"))
    return {
        "repo": repo_slug,
        "number": pr.get("number"),
        "title": pr.get("title", ""),
        "author": author.get("login", "unknown"),
        "head": pr.get("headRefName", ""),
        "base": pr.get("baseRefName", ""),
        "is_draft": bool(pr.get("isDraft", False)),
        "updated_at": pr.get("updatedAt", ""),
        "url": pr.get("url", ""),
        "review_decision": pr.get("reviewDecision") or "NONE",
        "merge_state": pr.get("mergeStateStatus") or "UNKNOWN",
        "ci_status": ci_status,
        "failed_checks": failed_checks,
    }


def fetch_open_prs(
    repo_slug: str,
    *,
    limit: int = 15,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    """Fetch open PRs for one repository via `gh pr list`."""
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                repo_slug,
                "--state",
                "open",
                "--limit",
                str(limit),
                "--json",
                _PR_LIST_FIELDS,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"repo": repo_slug, "ok": False, "error": str(exc)[:300], "prs": []}
    if proc.returncode != 0:
        return {"repo": repo_slug, "ok": False, "error": (proc.stderr or proc.stdout).strip()[:300], "prs": []}
    try:
        raw_prs = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        return {"repo": repo_slug, "ok": False, "error": f"invalid JSON: {exc}"[:300], "prs": []}
    return {"repo": repo_slug, "ok": True, "error": None, "prs": [_normalize_pr(repo_slug, p) for p in raw_prs]}


def fetch_pr_details(repo_slug: str, pr_number: int, *, timeout_sec: int = 20) -> dict[str, Any]:
    """Pre-fetch compact PR file list, review states, and recent comments in Python."""
    empty: dict[str, Any] = {"files": [], "reviews": [], "recent_comments": []}
    try:
        proc = subprocess.run(
            ["gh", "pr", "view", str(pr_number), "--repo", repo_slug, "--json", _PR_DETAIL_FIELDS],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return empty
        raw = json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
        return empty
    files = [
        f"{f.get('path', '?')} (+{f.get('additions', 0)}/-{f.get('deletions', 0)})"
        for f in (raw.get("files") or [])[:25]
    ]
    reviews = [
        f"{(r.get('author') or {}).get('login', '?')}:{r.get('state', '?')}" for r in (raw.get("reviews") or [])[-8:]
    ]
    comments = [
        f"{(c.get('author') or {}).get('login', '?')}: {str(c.get('body') or '').strip()[:160]}"
        for c in (raw.get("comments") or [])[-5:]
    ]
    return {"files": files, "reviews": reviews, "recent_comments": comments}


def fetch_open_prs_parallel(
    repo_slugs: list[str],
    *,
    limit_per_repo: int = 15,
    max_prs: int = 25,
    include_details: bool = True,
    skip_clean_draft_details: bool = False,
    max_workers: int = 8,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Concurrently discover open PRs across repos and optionally pre-fetch compact details."""
    if not repo_slugs:
        return [], []
    workers = max(1, min(max_workers, len(repo_slugs)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fetched_list = list(pool.map(lambda slug: fetch_open_prs(slug, limit=limit_per_repo), repo_slugs))

    all_prs: list[dict[str, Any]] = []
    repo_errors: list[dict[str, Any]] = []
    for fetched in fetched_list:
        if not fetched["ok"]:
            repo_errors.append({"repo": fetched["repo"], "error": fetched["error"]})
        else:
            all_prs.extend(fetched["prs"])
    all_prs = all_prs[:max_prs]

    if include_details and all_prs:
        detail_targets = [
            p for p in all_prs if not (skip_clean_draft_details and p["is_draft"] and not p.get("failed_checks"))
        ]
        if detail_targets:
            detail_workers = max(1, min(max_workers, len(detail_targets)))
            with ThreadPoolExecutor(max_workers=detail_workers) as pool:
                details = list(pool.map(lambda p: fetch_pr_details(p["repo"], int(p["number"])), detail_targets))
            for pr, det in zip(detail_targets, details, strict=True):
                pr.update(det)

    return all_prs, repo_errors


def _resolve_light_skills(
    light_skills: list[str] | None,
    heavy_skills: list[str] | None,
) -> frozenset[str]:
    added = {s.strip() for s in (light_skills or ()) if s.strip()}
    removed = {s.strip() for s in (heavy_skills or ()) if s.strip()}
    return (LIGHT_REVIEW_SKILLS | added) - removed


def match_staged_skills(
    repo_path: Path,
    *,
    extra_skills: list[str] | None = None,
    light_skills: list[str] | None = None,
    heavy_skills: list[str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Match staged files against `.github/required-skills.json` via canonical `skill_receipts`."""
    staged = skill_receipts._git_files(repo_path, staged_only=True)
    if not staged:
        return [], []

    effective_light = _resolve_light_skills(light_skills, heavy_skills)
    config_path = repo_path / ".github" / "required-skills.json"
    matched: dict[str, dict[str, Any]] = {}
    if config_path.is_file():
        data = json.loads(config_path.read_text(encoding="utf-8"))
        rules = (data.get("rules") or []) if isinstance(data, dict) else []
        for rule in rules:
            _apply_skill_rule(rule, staged, matched, effective_light)

    for raw_skill in extra_skills or ():
        skill = str(raw_skill).strip()
        if skill and skill not in matched:
            _merge_skill_entry(matched, skill, "advisory", list(staged), effective_light)

    ordered = sorted(matched.values(), key=lambda m: (0 if m["enforcement"] == "gate" else 1, m["skill"]))
    return staged, ordered


def _merge_skill_entry(
    matched: dict[str, dict[str, Any]],
    skill: str,
    enforcement: str,
    hit_files: list[str],
    light_set: frozenset[str],
) -> None:
    entry = matched.setdefault(
        skill,
        {
            "skill": skill,
            "enforcement": enforcement,
            "files": [],
            "tier": "light" if skill in light_set else "heavy",
        },
    )
    if enforcement == "gate":
        entry["enforcement"] = "gate"
    for f in hit_files:
        if f not in entry["files"]:
            entry["files"].append(f)


def _apply_skill_rule(
    rule: Any,
    staged: list[str],
    matched: dict[str, dict[str, Any]],
    light_set: frozenset[str] = LIGHT_REVIEW_SKILLS,
) -> None:
    if not isinstance(rule, dict):
        return
    pattern = str(rule.get("pattern") or "").strip()
    if not pattern:
        return
    hit_files = [f for f in staged if skill_receipts._pattern_matches(f, pattern)]
    if not hit_files:
        return
    enforcement = str(rule.get("enforcement", "gate")).lower()
    for raw_skill in rule.get("required_skills") or []:
        skill = str(raw_skill).strip()
        if skill:
            _merge_skill_entry(matched, skill, enforcement, hit_files, light_set)


def get_scoped_staged_diff(repo_path: Path, files: list[str], *, max_chars: int = 24000, timeout_sec: int = 20) -> str:
    """Return inline staged diff for `files`, falling back to `--stat` if over `max_chars`."""
    if not files:
        return ""
    diff_text = skill_receipts._run_git(repo_path, "diff", "--cached", "--", *files, timeout=timeout_sec) or ""
    if len(diff_text) <= max_chars:
        return diff_text
    stat_text = (
        skill_receipts._run_git(repo_path, "diff", "--cached", "--stat", "--", *files, timeout=timeout_sec) or ""
    )
    return (
        f"[Diff truncated: {len(diff_text):,} chars > {max_chars:,} limit. "
        f"Inspect selectively with targeted reads.]\n{stat_text}"
    )


def _run_single_precheck(repo_path: Path, cmd: str, timeout_sec: int) -> dict[str, Any] | None:
    try:
        argv = shlex.split(cmd)
    except ValueError as exc:
        return {"command": cmd, "ok": False, "exit_code": 2, "output_tail": f"Invalid command syntax: {exc}"}
    if not argv:
        return None
    try:
        proc = subprocess.run(
            argv,
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"command": cmd, "ok": False, "exit_code": 124, "output_tail": str(exc)[-1200:]}
    tail = (proc.stdout + "\n" + proc.stderr).strip()[-1200:]
    return {"command": cmd, "ok": proc.returncode == 0, "exit_code": proc.returncode, "output_tail": tail}


def run_pre_review_checks(
    repo_path: Path,
    commands: list[str],
    *,
    timeout_sec: int = 120,
) -> list[dict[str, Any]]:
    """Run deterministic pre-review commands (no `shell=True`), failing fast on first error."""
    results: list[dict[str, Any]] = []
    for cmd in commands:
        item = _run_single_precheck(repo_path, cmd, timeout_sec)
        if item is None:
            continue
        results.append(item)
        if not item["ok"]:
            break
    return results


def _view_single_issue(repo_slug: str, issue_num: int, timeout_sec: int) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            ["gh", "issue", "view", str(issue_num), "--repo", repo_slug, "--json", _ISSUE_FIELDS],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return dict(json.loads(proc.stdout))
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
        return None
    return None


def fetch_candidate_issues(
    repo_slug: str,
    *,
    label: str | None = None,
    issues: list[int] | None = None,
    limit: int = 15,
    timeout_sec: int = 30,
    max_workers: int = 8,
) -> list[dict[str, Any]]:
    """Fetch candidate open GitHub issues (in parallel when explicit numbers are provided)."""
    if issues:
        workers = max(1, min(max_workers, len(issues)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fetched = list(pool.map(lambda n: _view_single_issue(repo_slug, n, timeout_sec), issues))
        return [item for item in fetched if item is not None]

    cmd = [
        "gh",
        "issue",
        "list",
        "--repo",
        repo_slug,
        "--state",
        "open",
        "--limit",
        str(limit),
        "--json",
        _ISSUE_FIELDS,
    ]
    if label:
        cmd.extend(["--label", label])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"gh issue list failed for {repo_slug}: {proc.stderr.strip()}")
    return list(json.loads(proc.stdout or "[]"))


def _path_or_glob_exists(repo_path: Path, ref: str) -> bool:
    rel = Path(ref)
    if rel.is_absolute() or ".." in rel.parts:
        return False
    if any(ch in ref for ch in ("*", "?", "[")):
        try:
            return any(repo_path.glob(ref))
        except (ValueError, OSError):
            return False
    return (repo_path / rel).exists()


def check_issue_referenced_paths(repo_path: Path, body: str) -> dict[str, list[str]]:
    """Pre-check file paths (or glob patterns) referenced in an issue body against live files on disk."""
    refs = issue_lint._extract_referenced_paths(body)
    existing: list[str] = []
    missing: list[str] = []
    for ref in refs:
        if _path_or_glob_exists(repo_path, ref):
            existing.append(ref)
        else:
            missing.append(ref)
    return {"existing": existing, "missing": missing}


def _split_lint_message(msg: str) -> list[str]:
    lines: list[str] = []
    for raw in msg.splitlines():
        cleaned = raw.strip().lstrip("-").strip()
        if not cleaned or cleaned.lower().startswith("pre-ready-for-agent lint failed"):
            continue
        lines.append(cleaned)
    return lines or ([msg.strip()] if msg.strip() else [])


def _normalize_lint_item(item: dict[str, Any], cycle_errors: list[str]) -> dict[str, Any]:
    num = int(item["issue"])
    passed = bool(item["passed"]) if "passed" in item else bool(item.get("ok", False))
    errors = [str(e) for e in (item.get("errors") or []) if str(e).strip()]
    msg = str(item.get("message") or "").strip()
    if not passed and msg and not errors:
        errors.extend(_split_lint_message(msg))
    issue_re = re.compile(rf"#{num}\b")
    for cerr in cycle_errors:
        if issue_re.search(cerr) and cerr not in errors:
            errors.append(cerr)
            passed = False
    return {**item, "passed": passed, "ok": passed, "errors": errors}


def lint_issue_batch_inproc(
    repo_path: Path,
    issue_numbers: list[int],
    *,
    repo_slug: str | None = None,
) -> dict[int, dict[str, Any]]:
    """Run canonical `issue_lint.lint_issues_batch` in-process and normalize results by issue number."""
    if not issue_numbers:
        return {}
    _ok, report = issue_lint.lint_issues_batch(
        cwd=repo_path,
        issue_nums=issue_numbers,
        repo=repo_slug,
        strict=False,
    )
    cycle_errors = [str(e) for e in (report.get("cycle_errors") or []) if str(e).strip()]
    by_issue: dict[int, dict[str, Any]] = {}
    for item in report.get("results", []):
        num = item.get("issue")
        if num is not None:
            by_issue[int(num)] = _normalize_lint_item(item, cycle_errors)
    return by_issue


def format_pr_triage_markdown(
    results: list[dict[str, Any]],
    *,
    repo_errors: list[dict[str, Any]] | None = None,
) -> str:
    """Format PR triage results as a compact Markdown table."""
    lines = [
        "### Multi-PR Triage Report",
        "",
        "| Repo | PR | Priority | CI | Review | Recommended Action | Blockers |",
        "|---|---:|---|---|---|---|---|",
    ]
    for item in results:
        if not item.get("ok", True):
            lines.append(
                f"| `{item.get('repo', '?')}` | #{item.get('number', '?')} | "
                f"error | — | — | retry | {item.get('error', 'failed')} |"
            )
            continue
        blockers = "; ".join(item.get("blockers") or []) or "none"
        lines.append(
            f"| `{item['repo']}` | #{item['number']} | {item.get('priority', 'medium')} | "
            f"{item.get('ci_status', '?')} | {item.get('review_status', '?')} | "
            f"{item.get('recommended_action', '?')} | {blockers} |"
        )
    if repo_errors:
        lines.append("")
        lines.append("**Repo discovery warnings:**")
        for err in repo_errors:
            lines.append(f"- `{err['repo']}`: {err['error']}")
    return "\n".join(lines)


def format_skill_review_markdown(
    prechecks: list[dict[str, Any]],
    skill_results: list[dict[str, Any]],
) -> str:
    """Format pre-commit check and skill-review outcomes into a compact Markdown table."""
    lines = ["### Pre-Commit Multi-Skill Review Report", ""]
    if prechecks:
        lines.append("**Deterministic pre-checks:**")
        for chk in prechecks:
            status = "PASS" if chk["ok"] else f"FAIL (exit {chk['exit_code']})"
            lines.append(f"- `{chk['command']}`: {status}")
        lines.append("")
    lines.extend(
        [
            "| Skill | Enforcement | Model | Verdict | Findings | Conversation |",
            "|---|---|---|---|---:|---|",
        ]
    )
    for item in skill_results:
        findings = item.get("findings") or []
        cid = str(item.get("conversation_id") or "—")[:8]
        lines.append(
            f"| `{item['skill']}` | {item.get('enforcement', 'gate')} | "
            f"{item.get('model', 'inherit')} | {item.get('verdict', 'unknown')} | "
            f"{len(findings)} | `{cid}` |"
        )
    for item in skill_results:
        findings = item.get("findings") or []
        if not findings:
            continue
        lines.append("")
        lines.append(f"**Findings from `{item['skill']}`:**")
        for finding in findings:
            loc = finding.get("file", "?")
            if finding.get("line"):
                loc = f"{loc}:{finding['line']}"
            lines.append(f"- [{finding.get('severity', 'medium')}] `{loc}` — {finding.get('issue', '')}")
    return "\n".join(lines)


def format_issue_audit_markdown(results: list[dict[str, Any]]) -> str:
    """Format batch issue readiness results as a compact Markdown table."""
    lines = [
        "### Batch Issue Readiness Report",
        "",
        "| Issue | Readiness | Lint | Already Landed | Key Gaps |",
        "|---:|---|---|---|---|",
    ]
    for item in results:
        if not item.get("ok", True):
            lines.append(f"| #{item.get('number', '?')} | error | — | — | {item.get('error', 'failed')} |")
            continue
        gaps = "; ".join(item.get("gaps") or []) or "none"
        lint_label = "pass" if item.get("lint_passed") else "fail/n-a"
        landed = "yes" if item.get("already_landed") else "no"
        lines.append(f"| #{item['number']} | {item.get('readiness', '?')} | {lint_label} | {landed} | {gaps} |")
    return "\n".join(lines)
