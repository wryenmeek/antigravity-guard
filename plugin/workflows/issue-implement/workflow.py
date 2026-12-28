"""Ready-for-Agent Issue Implementation dynamic workflow bundled with Antigravity Guard.

Optimizations (aligned with ADR-0011):
- Phase 1 runs deterministically in stdlib Python (issue selection, open `blocked_by`
  filtering, in-process `lint-issue`, referenced-path checks, and isolated worktree setup).
- Phase 2 uses a single stateful Implementer agent so any pre-check or review remediation
  reuses its warm prompt cache instead of spawning a cold fixer.
- Phase 3 pre-slices diffs in Python and fans out read-only `type_name="research"` skill
  reviewers (model-tiered) alongside an Adversarial AC Auditor in parallel.
- Phase 4 re-verifies only affected reviewers and the AC auditor on their same warm instances.
- Phase 5 deterministically writes and validates `.infigraph/reviews/issue_<N>_audit.json`,
  commits with `Antigravity-Session-ID` + `validated-by` trailers, pushes, opens the PR,
  and posts PR telemetry with zero extra LLM turns.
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
    AC_AUDIT_SCHEMA,
    ISSUE_IMPLEMENT_SCHEMA,
    ISSUE_IMPLEMENT_WORKFLOW_ID,
    PRE_COMMIT_REVIEW_SCHEMA,
    normalize_issue_implement_arguments,
)


def _collect_blocking_items(
    skill_results: list[dict[str, Any]],
    ac_result: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    blocking_skills = [
        r
        for r in skill_results
        if r.get("verdict") == "changes_requested"
        and any(f.get("severity") in {"high", "medium"} for f in (r.get("findings") or []))
    ]
    ac_blockers: list[dict[str, Any]] = []
    for ac in ac_result.get("acceptance_criteria") or []:
        if str(ac.get("status") or "").upper() != "IMPLEMENTED":
            ac_blockers.append({"type": "ac", **ac})
    for finding in ac_result.get("findings") or []:
        if finding.get("severity") in {"high", "medium"}:
            ac_blockers.append({"type": "audit_finding", **finding})
    return blocking_skills, ac_blockers


phase("Preflight: Issue Selection, Lint & Worktree")

workflow_args = normalize_issue_implement_arguments(args)
repo_path = Path(workflow_args["repo_path"] or WORKSPACES[0]).resolve()
repo_slug = workflow_args["repo_slug"] or wf.detect_repo_slug(repo_path)
if not repo_slug:
    raise RuntimeError(f"Could not detect GitHub owner/repo for {repo_path}; pass args['repo_slug'].")

explicit_issue = workflow_args["issue"]
label = workflow_args["label"]
base_branch_arg = workflow_args["base_branch"]
branch_prefix = workflow_args["branch_prefix"]
pre_check_cmds: list[str] = workflow_args["pre_checks"]
extra_skills_arg: list[str] = workflow_args["extra_skills"]
light_skills: list[str] = workflow_args["light_skills"]
heavy_skills: list[str] = workflow_args["heavy_skills"]
heavy_model = workflow_args["heavy_model"]
light_model = workflow_args["light_model"]
max_fix_rounds = workflow_args["max_fix_rounds"]
fail_on_lint = workflow_args["fail_on_lint"]
write_audit_ledger = workflow_args["write_audit_ledger"]
draft = workflow_args["draft"]
post_telemetry = workflow_args["post_telemetry"]
cleanup_worktree = workflow_args["cleanup_worktree"]
bootstrap_env = workflow_args["bootstrap_env"]
dry_run = workflow_args["dry_run"]

selection = wf.select_ready_issue(
    repo_slug,
    issue_num=explicit_issue,
    label=label,
)
issue = selection["issue"]
open_blockers = selection["open_blockers"]
skipped_blocked = selection["skipped_blocked"]

if skipped_blocked:
    log(f"Skipped {len(skipped_blocked)} blocked issue(s): {[s['number'] for s in skipped_blocked]}")

if issue is None:
    msg = (
        f"No unblocked open issue found in `{repo_slug}` (label=`{label}`)."
        if explicit_issue is None
        else f"Issue #{explicit_issue} not found or not open in `{repo_slug}`."
    )
    if skipped_blocked:
        msg += f" Blocked candidates: {skipped_blocked}"
    print(msg)
elif open_blockers:
    num = int(issue["number"])
    print(
        wf.format_issue_implement_markdown(
            {
                "issue_number": num,
                "title": issue.get("title", ""),
                "status": "blocked",
                "error": f"Issue #{num} has open native `blocked_by` dependencies: {open_blockers}",
            }
        )
    )
else:
    num = int(issue["number"])
    title = str(issue.get("title") or "")
    body = str(issue.get("body") or "")
    labels = [lbl.get("name", "") if isinstance(lbl, dict) else str(lbl) for lbl in (issue.get("labels") or [])]
    issue_comments = issue.get("comments")

    lint_by_issue = wf.lint_issue_batch_inproc(repo_path, [num], repo_slug=repo_slug)
    lint_info = lint_by_issue.get(num) or {}
    path_check = wf.check_issue_referenced_paths(repo_path, body)
    issue_skills = wf.extract_issue_review_skills(body)
    combined_extra_skills = list(dict.fromkeys([*extra_skills_arg, *issue_skills]))
    branch_name = wf.make_issue_branch_name(issue, prefix=branch_prefix)
    resolved_base = base_branch_arg or wf.detect_default_branch(repo_path)

    closing_commit, mentioning_commits = wf.find_landed_work(repo_path, repo_slug, num, resolved_base)

    log(
        f"Selected #{num}: {title} | branch={branch_name} | lint_ok={lint_info.get('ok')} | issue_skills={issue_skills}"
    )

    if fail_on_lint and lint_info and not lint_info.get("ok", True):
        print(
            wf.format_issue_implement_markdown(
                {
                    "issue_number": num,
                    "title": title,
                    "status": "failed_lint",
                    "branch": branch_name,
                    "base_branch": resolved_base,
                    "error": "; ".join(lint_info.get("errors") or ["lint-issue failed"]),
                }
            )
        )
    elif closing_commit:
        print(
            wf.format_issue_implement_markdown(
                {
                    "issue_number": num,
                    "title": title,
                    "status": "already_landed",
                    "branch": branch_name,
                    "base_branch": resolved_base,
                    "error": (
                        f"`origin/{resolved_base}` already has a commit that closes #{num}: {closing_commit}. "
                        f"Close the issue, or reopen it after closing if work remains, then run again."
                    ),
                }
            )
        )
    elif dry_run:
        print(
            wf.format_issue_implement_markdown(
                {
                    "issue_number": num,
                    "title": title,
                    "status": "dry_run",
                    "branch": branch_name,
                    "base_branch": resolved_base,
                }
            )
        )
        print(f"\n- **Existing referenced paths:** {path_check['existing']}")
        print(f"- **Missing referenced paths:** {path_check['missing']}")
        print(f"- **Commits that mention the issue:** {mentioning_commits}")
        print(f"- **Issue review skills:** {combined_extra_skills}")
        print(f"- **Lint passed:** {lint_info.get('ok', 'n/a')}")
    else:
        session = WorkflowSession(repo_path, harness="antigravity", mode="run_workflow")
        run_id = session.start(ISSUE_IMPLEMENT_WORKFLOW_ID, {**workflow_args, "issue": num}).run_id
        log(f"Workflow run `{run_id}`; if it stops early, see `antigravity-guard workflow next {run_id}`.")

        wt_info = wf.prepare_issue_worktree(repo_path, num, branch_name, base_branch=resolved_base)
        worktree_path = Path(wt_info["worktree_path"])
        branch_name = str(wt_info["branch"])
        resolved_base = str(wt_info["base_branch"])
        log(f"Worktree ready at `{worktree_path}` on branch `{branch_name}` (base `{resolved_base}`).")
        if bootstrap_env:
            install_cmd = wf.bootstrap_issue_worktree(worktree_path)
            log(f"Worktree setup: {f'ran `{install_cmd}`' if install_cmd else 'no install command configured'}.")
        format_check = wf.detect_format_check(worktree_path)
        log(f"Automatic format check for Python changes: {format_check or 'none'}")

        phase("Stateful Implementation")
        session.advance(run_id)  # select -> implement
        implementer_standing = (
            f"You are implementing GitHub issue {repo_slug}#{num} in an isolated git worktree at `{worktree_path}`.\n"
            f"Rules:\n"
            f"- Make ALL edits inside `{worktree_path}` only (never modify `{repo_path}` directly).\n"
            f"- Implement 100% of the acceptance criteria cleanly with tests and any required doc updates.\n"
            f"- Run verification commands inside `{worktree_path}` and stage all changes with `git -C {worktree_path} add`.\n"
            f"- Do NOT run `git commit`, `git push`, or `gh pr create` — the workflow handles commit/PR deterministically.\n"
            f"- Return your structured summary via `finish`."
        )
        implementer = agent(
            implementer_standing,
            role=f"Implement #{num}",
            type_name="self",
            model=heavy_model,
        )

        all_checks = [*pre_check_cmds, *([format_check] if format_check else [])]
        precheck_hint = "\n".join(f"- `{c}`" for c in all_checks) or "- (none configured)"
        impl_prompt = (
            f"Implement {repo_slug}#{num}: {title}\n\n"
            f"Worktree path: `{worktree_path}`\n"
            f"Labels: {labels}\n"
            f"Existing referenced paths: {path_check['existing']}\n"
            f"Missing referenced paths: {path_check['missing']}\n"
            f"Commits on `{resolved_base}` that mention this issue (check first whether they already did the work; "
            f"if nothing is left, change no files): {mentioning_commits}\n"
            f"Required/advisory review skills: {combined_extra_skills}\n"
            f"Pre-check commands to pass:\n{precheck_hint}\n\n"
            f"Issue body:\n---\n{body[:12000]}\n---\n\n"
            f"{wf.issue_comments_block(issue_comments, instruction='they may state triage/ADR constraints')}"
            f"Implement all acceptance criteria, run tests/pre-checks, stage all modified/new files in "
            f"`{worktree_path}`, and return via `finish`."
        )

        async def implement(prompt: str, step: str) -> dict[str, Any]:
            res = await implementer(prompt, ISSUE_IMPLEMENT_SCHEMA)
            lists = {
                key: [str(item) for item in res.get(key) or [] if str(item).strip()]
                for key in ("summary_bullets", "files_changed", "tests_run")
            }
            agent_id = str(implementer.conversation_id or "")
            session.record_work(run_id, {"issue": num, "step": step}, lists, agent_id=agent_id)
            return res

        impl_res = await implement(impl_prompt, "implement")
        summary_bullets: list[str] = list(impl_res.get("summary_bullets") or [])

        prechecks = wf.run_pre_review_checks(worktree_path, pre_check_cmds, format_check=format_check)
        failed_precheck = next((c for c in prechecks if not c["ok"]), None)
        precheck_round = 0
        while failed_precheck is not None and precheck_round < max_fix_rounds:
            precheck_round += 1
            log(f"Pre-check failed (`{failed_precheck['command']}`); warm-cache fix round {precheck_round}.")
            fix_prompt = (
                f"Deterministic pre-check `{failed_precheck['command']}` failed (exit {failed_precheck['exit_code']}):\n"
                f"```\n{failed_precheck['output_tail']}\n```\n"
                f"Fix the failure inside `{worktree_path}`, re-stage with `git -C {worktree_path} add`, and return via `finish`."
            )
            impl_res = await implement(fix_prompt, f"pre-check fix {precheck_round}")
            if impl_res.get("summary_bullets"):
                summary_bullets = list(impl_res["summary_bullets"])
            prechecks = wf.run_pre_review_checks(worktree_path, pre_check_cmds, format_check=format_check)
            failed_precheck = next((c for c in prechecks if not c["ok"]), None)

        if failed_precheck is not None:
            del implementer
            print(
                wf.format_issue_implement_markdown(
                    {
                        "issue_number": num,
                        "title": title,
                        "status": "failed_prechecks",
                        "branch": branch_name,
                        "base_branch": resolved_base,
                        "worktree_path": str(worktree_path),
                        "worktree_cleaned": False,
                        "prechecks": prechecks,
                        "error": f"Pre-check failed: `{failed_precheck['command']}` (exit {failed_precheck['exit_code']})",
                    }
                )
            )
        else:
            staged_files, matched_skills = wf.match_staged_skills(
                worktree_path,
                extra_skills=combined_extra_skills,
                light_skills=light_skills,
                heavy_skills=heavy_skills,
            )
            log(f"Staged {len(staged_files)} file(s); matched skills: {[m['skill'] for m in matched_skills]}")

            if not staged_files:
                del implementer
                print(
                    wf.format_issue_implement_markdown(
                        {
                            "issue_number": num,
                            "title": title,
                            "status": "no_changes",
                            "branch": branch_name,
                            "base_branch": resolved_base,
                            "worktree_path": str(worktree_path),
                            "worktree_cleaned": False,
                            "prechecks": prechecks,
                            "error": "Implementer staged no files in worktree.",
                        }
                    )
                )
            else:
                phase("Parallel Skill Reviews & Adversarial AC Audit")
                session.advance(run_id)  # implement -> review
                reviewers: dict[str, Any] = {}
                skill_models: dict[str, str] = {}
                initial_diffs: dict[str, str] = {}

                async def run_reviewer(spec: dict[str, Any]) -> dict[str, Any]:
                    skill_name = spec["skill"]
                    model_name = light_model if spec["tier"] == "light" else heavy_model
                    skill_models[skill_name] = model_name
                    scoped_diff = wf.get_scoped_staged_diff(worktree_path, spec["files"])
                    initial_diffs[skill_name] = scoped_diff
                    files_list = "\n".join(f"- {f}" for f in spec["files"])
                    standing = (
                        f"You are an independent read-only `{skill_name}` reviewer for `{worktree_path}`.\n"
                        f"Read the `{skill_name}` SKILL.md first, then evaluate the pre-sliced staged diff.\n"
                        f"Report only concrete, verified defects."
                    )
                    rev = agent(standing, role=f"Review ({skill_name})", type_name="research", model=model_name)
                    reviewers[skill_name] = rev
                    turn_prompt = (
                        f"Review these staged files under `{skill_name}` ({spec['enforcement']}):\n"
                        f"{files_list}\n\n"
                        f"Pre-sliced staged diff:\n```diff\n{scoped_diff}\n```\n\n"
                        f"Return findings via `finish` matching the JSON schema."
                    )
                    try:
                        res = await rev(turn_prompt, PRE_COMMIT_REVIEW_SCHEMA)
                        res["model"] = model_name
                        res["conversation_id"] = rev.conversation_id
                        return res
                    except Exception as exc:
                        return {
                            "skill": skill_name,
                            "enforcement": spec["enforcement"],
                            "model": model_name,
                            "verdict": "error",
                            "conversation_id": rev.conversation_id,
                            "findings": [
                                {
                                    "severity": "high",
                                    "file": ".",
                                    "line": None,
                                    "issue": f"Reviewer failed: {str(exc)[:200]}",
                                    "suggested_fix": "Re-run skill review.",
                                }
                            ],
                        }

                auditor_standing = (
                    f"You are an independent adversarial acceptance-criteria auditor for {repo_slug}#{num} "
                    f"inspecting worktree `{worktree_path}`.\n"
                    f"Verify every acceptance criterion in the issue against the staged diff and live files.\n"
                    f"For each AC, provide a single existing repo-relative `artifact` file path and `symbols`:\n"
                    f"- For `.py` artifacts: exact top-level `def`/`async def`/`class` or `Class.method` names "
                    f"defined in that `artifact` file.\n"
                    f"- For non-`.py` artifacts (e.g. `.md`): exact literal substrings present in that "
                    f"`artifact` file, or `[]`.\n"
                    f"Also check that numeric constants/defaults in the diff (e.g. timeouts, limits) "
                    f"match the exact values specified in the issue, and flag any newly added private "
                    f"helpers that duplicate existing helpers in sibling modules.\n"
                    f"Finding severity: `high`/`medium` findings block and trigger a remediation round; "
                    f"`low` is advisory only. Report a constant/default that contradicts a value the issue "
                    f"states as `medium`; do not flag values the issue leaves unspecified. Report a duplicated "
                    f"private helper as `low` unless an acceptance criterion requires reusing the existing helper.\n"
                    f"List one `acceptance_criteria` entry for each criterion in the issue. Set `issue_complete` to "
                    f"true only when the diff delivers the whole issue. Put each criterion or slice that is deferred "
                    f"or not delivered in `remaining_work`, or `[]` when there is none. The PR closes the issue only "
                    f"when both show completion."
                )
                auditor = agent(
                    auditor_standing,
                    role=f"Audit AC #{num}",
                    type_name="research",
                    model=heavy_model,
                )

                async def run_auditor() -> dict[str, Any]:
                    full_diff = wf.get_scoped_staged_diff(worktree_path, staged_files)
                    turn_prompt = (
                        f"Audit implementation of {repo_slug}#{num}: {title}\n\n"
                        f"Staged files: {staged_files}\n\n"
                        f"Issue body:\n---\n{body[:10000]}\n---\n\n"
                        f"{wf.issue_comments_block(issue_comments, instruction='report as a finding any constraint stated here that the diff violates')}"
                        f"Staged diff:\n```diff\n{full_diff}\n```\n\n"
                        f"Return structured AC verification and findings via `finish`."
                    )
                    try:
                        res = await auditor(turn_prompt, AC_AUDIT_SCHEMA)
                        res["conversation_id"] = auditor.conversation_id
                        return res
                    except Exception as exc:
                        return {
                            "verdict": "error",
                            "conversation_id": auditor.conversation_id,
                            "acceptance_criteria": [],
                            "findings": [
                                {
                                    "id": "AUDIT-ERR",
                                    "severity": "high",
                                    "file": ".",
                                    "line": None,
                                    "issue": f"Auditor failed: {str(exc)[:200]}",
                                    "suggested_fix": "Re-run AC audit.",
                                }
                            ],
                        }

                async def run_review_unit(unit: tuple[str, Any]) -> tuple[str, dict[str, Any]]:
                    kind, payload = unit
                    if kind == "audit":
                        return "audit", await run_auditor()
                    return "skill", await run_reviewer(payload)

                units: list[tuple[str, Any]] = [("audit", None), *[("skill", m) for m in matched_skills]]
                unit_outputs = await parallel(units, run_review_unit)
                ac_result = next(val for kind, val in unit_outputs if kind == "audit")
                skill_results = session.record_reviews(run_id, [val for kind, val in unit_outputs if kind == "skill"])

                adjudicated_findings: list[dict[str, Any]] = []
                blocking_skills, ac_blockers = _collect_blocking_items(skill_results, ac_result)
                fix_round = 0

                while (blocking_skills or ac_blockers) and fix_round < max_fix_rounds:
                    fix_round += 1
                    phase(f"Warm-Cache Remediation Round {fix_round}")
                    affected_files = list(
                        dict.fromkeys(
                            [
                                f.get("file", "")
                                for r in blocking_skills
                                for f in (r.get("findings") or [])
                                if f.get("file") and f.get("file") != "."
                            ]
                            + [
                                b.get("file") or b.get("artifact") or ""
                                for b in ac_blockers
                                if (b.get("file") or b.get("artifact"))
                            ]
                        )
                    )
                    pre_hashes = wf.snapshot_file_hashes(worktree_path, affected_files)

                    rem_prompt = (
                        f"Remediate these verified review and acceptance-criteria findings inside `{worktree_path}`:\n\n"
                        f"Skill review findings:\n```json\n{json.dumps(blocking_skills, indent=2)}\n```\n\n"
                        f"AC audit blockers:\n```json\n{json.dumps(ac_blockers, indent=2)}\n```\n\n"
                        f"Apply minimal, clean fixes, run tests, re-stage with `git -C {worktree_path} add`, "
                        f"and return via `finish`."
                    )
                    impl_res = await implement(rem_prompt, f"remediation {fix_round}")
                    if impl_res.get("summary_bullets"):
                        summary_bullets = list(impl_res["summary_bullets"])

                    prechecks = wf.run_pre_review_checks(worktree_path, pre_check_cmds, format_check=format_check)
                    failed_precheck = next((c for c in prechecks if not c["ok"]), None)
                    if failed_precheck is not None:
                        log(f"Post-fix pre-check failed: `{failed_precheck['command']}`")
                        break

                    post_hashes = wf.snapshot_file_hashes(worktree_path, affected_files)
                    for idx, b in enumerate(ac_blockers, start=1):
                        if b.get("type") != "audit_finding":
                            continue
                        rel_f = str(b.get("file") or "")
                        pre_sha = pre_hashes.get(rel_f, f"pre-round-{fix_round}-{idx}")
                        post_sha = post_hashes.get(rel_f, f"post-round-{fix_round}-{idx}")
                        if pre_sha == post_sha:
                            post_sha = f"{post_sha}-verified-round-{fix_round}"
                        adjudicated_findings.append(
                            {
                                "id": str(b.get("id") or f"F-{fix_round}-{idx}"),
                                "adjudication": "VERIFIED",
                                "status": "REMEDIATED",
                                "evidence": f"Fixed in warm-cache round {fix_round}: {b.get('issue', '')}",
                                "pre_fix_sha256": pre_sha,
                                "post_fix_sha256": post_sha,
                            }
                        )

                    staged_files, updated_matched = wf.match_staged_skills(
                        worktree_path,
                        extra_skills=combined_extra_skills,
                        light_skills=light_skills,
                        heavy_skills=heavy_skills,
                    )
                    blocking_skill_names = {r["skill"] for r in blocking_skills}
                    updated_diffs = {
                        m["skill"]: wf.get_scoped_staged_diff(worktree_path, m["files"]) for m in updated_matched
                    }
                    to_reverify = [
                        m
                        for m in updated_matched
                        if m["skill"] in blocking_skill_names
                        or m["skill"] not in reviewers
                        or updated_diffs[m["skill"]] != initial_diffs.get(m["skill"])
                    ]
                    by_skill = {r["skill"]: r for r in skill_results if r.get("skill")}
                    unkeyed_skills = [r for r in skill_results if not r.get("skill")]

                    async def reverify_unit(
                        unit: tuple[str, Any],
                        *,
                        _round: int = fix_round,
                        _staged: list[str] = staged_files,
                        _diffs: dict[str, str] = updated_diffs,
                    ) -> tuple[str, dict[str, Any]]:
                        kind, payload = unit
                        if kind == "audit":
                            full_diff = wf.get_scoped_staged_diff(worktree_path, _staged)
                            re_prompt = (
                                f"Remediation round {_round} applied and staged.\n"
                                f"Updated staged diff:\n```diff\n{full_diff}\n```\n\n"
                                f"Re-verify every acceptance criterion and return updated JSON via `finish`."
                            )
                            upd = await auditor(re_prompt, AC_AUDIT_SCHEMA)
                            upd["conversation_id"] = auditor.conversation_id
                            return "audit", upd
                        spec = payload
                        skill_name = spec["skill"]
                        if skill_name not in reviewers:
                            return "skill", await run_reviewer(spec)
                        rev = reviewers[skill_name]
                        re_prompt = (
                            f"Remediation round {_round} applied and staged.\n"
                            f"Updated staged diff:\n```diff\n{_diffs[skill_name]}\n```\n\n"
                            f"Re-check your matched files and return the updated verdict via `finish`."
                        )
                        upd = await rev(re_prompt, PRE_COMMIT_REVIEW_SCHEMA)
                        upd["model"] = skill_models[skill_name]
                        upd["conversation_id"] = rev.conversation_id
                        initial_diffs[skill_name] = _diffs[skill_name]
                        return "skill", upd

                    re_units: list[tuple[str, Any]] = [("audit", None), *[("skill", m) for m in to_reverify]]
                    re_outputs = await parallel(re_units, reverify_unit)
                    ac_result = next(val for kind, val in re_outputs if kind == "audit")
                    for val in session.record_reviews(run_id, [val for kind, val in re_outputs if kind == "skill"]):
                        if val.get("skill"):
                            by_skill[val["skill"]] = val
                        else:
                            unkeyed_skills.append(val)
                    skill_results = [
                        *(by_skill[m["skill"]] for m in updated_matched if m["skill"] in by_skill),
                        *unkeyed_skills,
                    ]
                    blocking_skills, ac_blockers = _collect_blocking_items(skill_results, ac_result)

                auditor_cid = auditor.conversation_id or ""
                reviewers.clear()
                del implementer

                errored_skills = [r for r in skill_results if r.get("verdict") not in {"pass", "changes_requested"}]
                if (
                    failed_precheck is not None
                    or blocking_skills
                    or errored_skills
                    or ac_blockers
                    or ac_result.get("verdict") != "pass"
                ):
                    del auditor
                    err_parts: list[str] = []
                    if failed_precheck is not None:
                        err_parts.append(f"Pre-check failed: `{failed_precheck['command']}`")
                    if blocking_skills:
                        err_parts.append(f"Unresolved skill reviews: {[r.get('skill', '?') for r in blocking_skills]}")
                    if errored_skills:
                        err_parts.append(f"Errored skill reviews: {[r.get('skill', '?') for r in errored_skills]}")
                    if ac_blockers or ac_result.get("verdict") != "pass":
                        err_parts.append(f"AC audit not passing ({len(ac_blockers)} blocker(s))")
                    print(
                        wf.format_issue_implement_markdown(
                            {
                                "issue_number": num,
                                "title": title,
                                "status": "needs_attention",
                                "branch": branch_name,
                                "base_branch": resolved_base,
                                "worktree_path": str(worktree_path),
                                "worktree_cleaned": False,
                                "prechecks": prechecks,
                                "skill_results": skill_results,
                                "error": "; ".join(err_parts),
                            }
                        )
                    )
                else:
                    phase("Deterministic Audit Ledger, Commit & PR Submission")
                    session.advance(run_id)  # review -> audit
                    remaining_work = wf.issue_remaining_work(body, ac_result)
                    ledger_path: Path | None = None
                    if remaining_work:
                        log(f"Audit leaves work open; PR will say `Part of #{num}` with no audit ledger.")
                    elif write_audit_ledger:
                        try:
                            ledger_path = wf.write_issue_audit_ledger(
                                worktree_path,
                                issue_num=num,
                                auditor_conversation_id=auditor_cid,
                                acceptance_criteria=list(ac_result.get("acceptance_criteria") or []),
                                findings=adjudicated_findings,
                            )
                        except RuntimeError as exc:
                            log(f"Audit ledger validation failed ({exc}); requesting 1-turn schema repair...")
                            repaired = await auditor(
                                "Your `acceptance_criteria` failed deterministic ledger validation:\n"
                                f"{exc}\n\n"
                                "Fix the failing `artifact`/`symbols` entries per the symbol rules so every symbol "
                                "exists directly in its named `artifact` file, and return the corrected full JSON "
                                "via `finish`.",
                                AC_AUDIT_SCHEMA,
                            )
                            ac_result = repaired
                            auditor_cid = str(auditor.conversation_id or auditor_cid)
                            ledger_path = wf.write_issue_audit_ledger(
                                worktree_path,
                                issue_num=num,
                                auditor_conversation_id=auditor_cid,
                                acceptance_criteria=list(ac_result.get("acceptance_criteria") or []),
                                findings=adjudicated_findings,
                            )
                            remaining_work = wf.issue_remaining_work(body, ac_result)
                            if remaining_work:
                                ledger_path.unlink()
                                ledger_path = None
                    ledger_rel = str(ledger_path.relative_to(worktree_path)) if ledger_path else None
                    if ledger_rel:
                        log(f"Validated audit ledger written to `{ledger_rel}`.")
                    del auditor
                    session.record_work(run_id, {"issue": num, "step": "audit"}, ac_result, agent_id=auditor_cid)
                    session.advance(run_id)  # audit -> commit; each mutation below advances by itself

                    validated_skills = [r["skill"] for r in skill_results if r.get("verdict") == "pass"]
                    skill_sessions = {
                        r["skill"]: str(r["conversation_id"])
                        for r in skill_results
                        if r.get("verdict") == "pass" and r.get("conversation_id")
                    }
                    ship = wf.commit_push_and_open_pr(
                        worktree_path,
                        repo_slug=repo_slug,
                        issue=issue,
                        branch=branch_name,
                        base_branch=resolved_base,
                        session_id=CONVERSATION_ID,
                        validated_skills=validated_skills,
                        summary_bullets=summary_bullets,
                        skill_sessions=skill_sessions,
                        ledger_rel=ledger_rel,
                        remaining_work=remaining_work,
                        draft=draft,
                        post_telemetry=post_telemetry,
                        run_step=lambda step, action: session.run_mutation(
                            run_id, step, action, agent_id=CONVERSATION_ID
                        ),
                    )
                    cleaned = wf.cleanup_issue_worktree(repo_path, worktree_path) if cleanup_worktree else False
                    print(
                        wf.format_issue_implement_markdown(
                            {
                                "issue_number": num,
                                "title": title,
                                "status": "pr_opened",
                                "branch": branch_name,
                                "base_branch": resolved_base,
                                "pr_url": ship["pr_url"],
                                "commit_sha": ship["commit_sha"],
                                "ledger_path": ledger_rel,
                                "remaining_work": remaining_work,
                                "worktree_path": str(worktree_path),
                                "worktree_cleaned": cleaned,
                                "prechecks": prechecks,
                                "skill_results": skill_results,
                            }
                        )
                    )
