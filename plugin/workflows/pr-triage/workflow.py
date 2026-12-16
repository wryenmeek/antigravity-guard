"""Multi-PR Triage dynamic workflow bundled with Antigravity Guard.

Optimizations:
- Parallel Phase 1 `gh` discovery + compact detail pre-fetch in Python (`ThreadPoolExecutor`),
  keeping total runtime short so the parent conversation's prompt cache stays warm.
- Deterministic `draft-skip` short-circuiting in Python (0 LLM tokens).
- 1-turn `type_name="research"` + `model="flash"` fan-out agents (zero tool calls needed).
"""

from __future__ import annotations

import json
import shutil
import site
import sys
from pathlib import Path
from typing import Any


def _ensure_ag_importable() -> None:
    try:
        import antigravity_guard.workflows  # noqa: F401

        return
    except ImportError:
        pass
    exe = shutil.which("antigravity-guard")
    if exe:
        venv_lib = Path(exe).resolve().parent.parent / "lib"
        for sp in sorted(venv_lib.glob("python*/site-packages"), reverse=True):
            site.addsitedir(str(sp))
            try:
                import antigravity_guard.workflows  # noqa: F401

                return
            except ImportError:
                pass
    for ws in WORKSPACES:
        src_cand = Path(ws) / "src"
        if (src_cand / "antigravity_guard").is_dir():
            sys.path.insert(0, str(src_cand))
            return
    raise RuntimeError("Could not locate `antigravity_guard` Python package.")


_ensure_ag_importable()
from antigravity_guard import workflows as wf

PR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "repo",
        "number",
        "title",
        "ci_status",
        "review_status",
        "priority",
        "recommended_action",
        "blockers",
    ],
    "properties": {
        "repo": {"type": "string"},
        "number": {"type": "integer"},
        "title": {"type": "string"},
        "ci_status": {"type": "string"},
        "review_status": {"type": "string"},
        "priority": {"type": "string", "enum": ["high", "medium", "low"]},
        "recommended_action": {
            "type": "string",
            "enum": [
                "ready-to-merge",
                "fix-ci",
                "address-review-comments",
                "needs-review",
                "rebase-or-resolve-conflicts",
                "draft-skip",
                "close-stale",
            ],
        },
        "blockers": {"type": "array", "items": {"type": "string"}},
    },
}

phase("Discover & Pre-Fetch Open PRs")

explicit_repos: list[str] = list(args.get("repos") or [])
catalog_arg = args.get("catalog_path")
limit_per_repo = int(args.get("limit_per_repo", 15))
max_prs = int(args.get("max_prs", 25))
include_drafts = bool(args.get("include_drafts", False))
model_tier = str(args.get("model", "flash"))
dry_run = bool(args.get("dry_run", False))

if explicit_repos:
    repo_slugs = explicit_repos
elif catalog_arg:
    projects = wf.load_catalog_projects(
        Path(catalog_arg),
        project_ids=args.get("project_ids"),
        area=args.get("area"),
    )
    repo_slugs = [p["repo"] for p in projects]
else:
    detected = wf.detect_repo_slug(Path(WORKSPACES[0])) if WORKSPACES else None
    repo_slugs = [detected] if detected else []

if not repo_slugs:
    raise RuntimeError("No target repositories resolved; pass `repos` or `catalog_path`.")

log(f"Concurrently scanning {len(repo_slugs)} repository(ies)...")
all_prs, repo_errors = wf.fetch_open_prs_parallel(
    repo_slugs,
    limit_per_repo=limit_per_repo,
    max_prs=max_prs,
    include_details=not dry_run,
    skip_clean_draft_details=not include_drafts,
)
log(f"Discovered {len(all_prs)} open PR(s) (cap={max_prs}).")

if not all_prs:
    print("No open PRs found across the selected repositories.")
    if repo_errors:
        print(json.dumps({"repo_errors": repo_errors}, indent=2))
elif dry_run:
    preview = [
        {
            "repo": p["repo"],
            "number": p["number"],
            "title": p["title"],
            "ci_status": p["ci_status"],
            "review_status": p["review_decision"],
            "priority": "low" if p["is_draft"] else "medium",
            "recommended_action": "draft-skip" if p["is_draft"] else "needs-review",
            "blockers": p.get("failed_checks") or ["dry_run: LLM triage skipped"],
        }
        for p in all_prs
    ]
    print(wf.format_pr_triage_markdown(preview, repo_errors=repo_errors))
else:
    auto_skipped: list[dict[str, Any]] = []
    to_triage: list[dict[str, Any]] = []
    for pr in all_prs:
        if pr["is_draft"] and not include_drafts and not pr.get("failed_checks"):
            auto_skipped.append(
                {
                    "ok": True,
                    "repo": pr["repo"],
                    "number": pr["number"],
                    "title": pr["title"],
                    "ci_status": pr["ci_status"],
                    "review_status": pr["review_decision"],
                    "priority": "low",
                    "recommended_action": "draft-skip",
                    "blockers": ["draft PR"],
                }
            )
        else:
            to_triage.append(pr)

    if auto_skipped:
        log(f"Deterministically skipped {len(auto_skipped)} draft PR(s) (0 LLM tokens).")

    phase("Parallel 1-Turn PR Triage")

    async def triage_one(pr: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps(
            {
                "repo": pr["repo"],
                "number": pr["number"],
                "title": pr["title"],
                "branch": f"{pr['head']} -> {pr['base']}",
                "is_draft": pr["is_draft"],
                "ci_status": pr["ci_status"],
                "failed_checks": pr.get("failed_checks") or [],
                "review_decision": pr["review_decision"],
                "merge_state": pr["merge_state"],
                "files": pr.get("files") or [],
                "reviews": pr.get("reviews") or [],
                "recent_comments": pr.get("recent_comments") or [],
            },
            indent=2,
        )
        prompt = (
            f"Triage {pr['repo']}#{pr['number']} from this pre-fetched PR snapshot.\n"
            f"Do NOT call any tools—all required data is below. Immediately call `finish`.\n\n"
            f"```json\n{payload}\n```"
        )
        try:
            res = await agent(
                prompt,
                schema=PR_SCHEMA,
                role=f"Triage {pr['repo']}#{pr['number']}",
                type_name="research",
                model=model_tier,
            )
            res["ok"] = True
            return res
        except Exception as exc:
            return {"ok": False, "repo": pr["repo"], "number": pr["number"], "error": str(exc)[:200]}

    triaged = await parallel(to_triage, triage_one) if to_triage else []
    results = triaged + auto_skipped

    priority_rank = {"high": 0, "medium": 1, "low": 2}
    results.sort(
        key=lambda r: (
            0 if r.get("ok", True) else 1,
            priority_rank.get(str(r.get("priority", "medium")), 1),
            str(r.get("repo", "")),
            int(r.get("number", 0) or 0),
        )
    )
    print(wf.format_pr_triage_markdown(results, repo_errors=repo_errors))
