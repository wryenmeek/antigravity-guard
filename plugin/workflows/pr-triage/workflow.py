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
from antigravity_guard.workflow_adapter import WorkflowSession
from antigravity_guard.workflow_engine import (
    PR_TRIAGE_SCHEMA,
    PR_TRIAGE_WORKFLOW_ID,
    build_pr_triage_prompt,
    normalize_pr_triage_arguments,
    validate_pr_triage_result,
)

phase("Discover & Pre-Fetch Open PRs")

workflow_args = normalize_pr_triage_arguments(args)
explicit_repos: list[str] = workflow_args["repos"]
catalog_arg = workflow_args["catalog_path"]
limit_per_repo = workflow_args["limit_per_repo"]
max_prs = workflow_args["max_prs"]
include_drafts = workflow_args["include_drafts"]
model_tier = workflow_args["model"]
dry_run = workflow_args["dry_run"]

if explicit_repos:
    repo_slugs = explicit_repos
elif catalog_arg:
    projects = wf.load_catalog_projects(
        Path(catalog_arg),
        project_ids=workflow_args["project_ids"],
        area=workflow_args["area"],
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

    session = WorkflowSession(Path(WORKSPACES[0]), harness="antigravity", mode="run_workflow") if WORKSPACES else None
    run_id: str | None = None
    if session is not None:
        state = session.start(PR_TRIAGE_WORKFLOW_ID, workflow_args)
        session.advance(state.run_id)
        run_id = state.run_id

    async def triage_one(pr: dict[str, Any]) -> dict[str, Any]:
        try:
            snapshot = {
                "repo": pr["repo"],
                "number": pr["number"],
                "title": pr["title"],
                "branch": f"{pr['head']} -> {pr['base']}",
                "is_draft": pr["is_draft"],
                "head_sha": pr.get("head_sha", ""),
                "ci_status": pr["ci_status"],
                "failed_checks": pr.get("failed_checks") or [],
                "not_started_checks": pr.get("not_started_checks") or [],
                "check_run_history": pr.get("check_run_history") or [],
                "check_run_history_error": pr.get("check_run_history_error") or "",
                "review_decision": pr["review_decision"],
                "merge_state": pr["merge_state"],
                "files": pr.get("files") or [],
                "reviews": pr.get("reviews") or [],
                "recent_comments": pr.get("recent_comments") or [],
            }
            request = session.issue_request(run_id, snapshot) if (session is not None and run_id is not None) else None
            prompt = build_pr_triage_prompt(snapshot)
            res = await agent(
                prompt,
                schema=PR_TRIAGE_SCHEMA,
                role=f"Triage {pr['repo']}#{pr['number']}",
                type_name="research",
                model=model_tier,
            )
            validated = validate_pr_triage_result(res, expected_repo=pr["repo"], expected_number=pr["number"])
            if session is not None and run_id is not None and request is not None:
                agent_id = str(res.get("agent_id") or "")
                if agent_id:
                    session.submit(
                        run_id,
                        {
                            "protocol_version": request.protocol_version,
                            "request_id": request.request_id,
                            "run_id": run_id,
                            "workflow_id": PR_TRIAGE_WORKFLOW_ID,
                            "workflow_version": request.workflow_version,
                            "phase_id": request.phase_id,
                            "sequence": request.sequence,
                            "capabilities": list(request.required_capabilities),
                            "harness": "antigravity",
                            "agent_id": agent_id,
                            "evidence": {"harness": "antigravity", "agent_id": agent_id},
                            "payload": validated,
                        },
                    )
            validated["ok"] = True
            validated["head_sha"] = snapshot["head_sha"]
            validated["ci_status"] = snapshot["ci_status"]
            validated["check_run_history"] = snapshot["check_run_history"]
            validated["check_run_history_error"] = snapshot["check_run_history_error"]
            validated["not_started_checks"] = snapshot["not_started_checks"]
            return validated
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
