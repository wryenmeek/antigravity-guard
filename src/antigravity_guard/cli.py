"""Unified CLI entrypoint and public symbol namespace for `antigravity-guard`."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from antigravity_guard import __version__
from antigravity_guard.git_worktree import prune_merged_branches_and_worktrees, resolve_trusted_cwd
from antigravity_guard.github import (
    get_all_pr_commits_and_head,
    get_pr_body,
    get_pr_comments,
    get_pr_commits,
    get_repo_owner_and_name,
    get_unresolved_review_threads,
    post_commit_status,
    resolve_pr_number,
)
from antigravity_guard.hooks import (
    handle_post_tool_hook,
    handle_pre_tool_hook,
    handle_stop_hook_cli,
    is_direct_push_to_main,
)
from antigravity_guard.issue_audit import handle_stop_hook, verify_issue_audits
from antigravity_guard.issue_lint import lint_issue, lint_issues_batch, parse_issue_spec
from antigravity_guard.model_eval import (
    DEFAULT_MIN_QUALITY,
    Selector,
    evaluate_models,
    format_model_report,
    parse_selector,
)
from antigravity_guard.plugin_sync import (
    find_agy,
    installed_plugin_version_drift,
    sync_plugin_local,
    validate_plugin_bundle,
)
from antigravity_guard.skill_audit import audit_skills, format_audit_report, init_required_skills
from antigravity_guard.skill_discovery import discover_skills, format_discovery_report
from antigravity_guard.skill_receipts import verify_skills
from antigravity_guard.telemetry import (
    DEFAULT_TIMEOUT_SEC,
    RECEIPT_END,
    RECEIPT_START,
    calc_usd_cost,
    commit_message_text,
    extract_session_ids_from_text,
    generate_and_post_telemetry,
    get_session_telemetry,
    is_missing_report,
    parse_varints,
    verify_pr_telemetry,
)
from antigravity_guard.workflow_cli import add_workflow_parser, run_workflow_command

__all__ = [
    "DEFAULT_TIMEOUT_SEC",
    "RECEIPT_END",
    "RECEIPT_START",
    "audit_skills",
    "calc_usd_cost",
    "discover_skills",
    "extract_session_ids_from_text",
    "generate_and_post_telemetry",
    "get_all_pr_commits_and_head",
    "get_pr_comments",
    "get_pr_commits",
    "get_repo_owner_and_name",
    "get_session_telemetry",
    "get_unresolved_review_threads",
    "handle_post_tool_hook",
    "handle_pre_tool_hook",
    "handle_stop_hook",
    "handle_stop_hook_cli",
    "init_required_skills",
    "is_direct_push_to_main",
    "lint_issue",
    "main",
    "parse_varints",
    "post_commit_status",
    "prune_merged_branches_and_worktrees",
    "resolve_pr_number",
    "resolve_trusted_cwd",
    "sync_plugin_local",
    "validate_plugin_bundle",
    "verify_issue_audits",
    "verify_pr_telemetry",
    "verify_skills",
]


def _add_pr_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_post = subparsers.add_parser("post", help="Calculate and post PR token telemetry report with receipt")
    p_post.add_argument("--pr", type=int, required=True, help="GitHub Pull Request number")
    p_post.add_argument("--repo", type=str, default=None, help="Optional owner/repo")
    p_post.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SEC, help="Subprocess timeout in seconds")

    p_ver = subparsers.add_parser("verify", help="Verify PR telemetry receipt coverage and optional CI audit gates")
    p_ver.add_argument("--pr", type=int, required=True, help="GitHub Pull Request number")
    p_ver.add_argument("--repo", type=str, default=None, help="Optional owner/repo")
    p_ver.add_argument("--post-status", action="store_true", help="Post commit status check to PR head commit")
    p_ver.add_argument(
        "--pending-when-missing-report",
        action="store_true",
        help=(
            "With --post-status: when the only failure is a missing Telemetry Report comment, post a pending"
            " status and exit 0 instead of failing; an incomplete or invalid report, or a status that cannot"
            " be posted, still fails"
        ),
    )
    p_ver.add_argument(
        "--ignore-unresolved-comments",
        action="store_true",
        help="Skip checking for unresolved PR review comments",
    )
    p_ver.add_argument(
        "--verify-issue-audits",
        action="store_true",
        help="Validate .infigraph/reviews/issue_<N>_audit.json completeness",
    )
    p_ver.add_argument(
        "--verify-skill-receipts",
        action="store_true",
        help="Validate .github/required-skills.json skill receipts",
    )
    p_ver.add_argument(
        "--trusted-base-ref",
        type=str,
        default=None,
        metavar="REF",
        help="With --verify-skill-receipts, also enforce REF's Enforcement Gates that this change weakens or removes",
    )
    p_ver.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SEC, help="Subprocess timeout in seconds")


def _add_gate_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_skills = subparsers.add_parser("verify-skills", help="Verify skill receipts against .github/required-skills.json")
    p_skills.add_argument("--cwd", type=Path, default=None, help="Target repository directory")
    p_skills.add_argument("--staged-only", action="store_true", help="Inspect only git-staged files")
    p_skills.add_argument("--session-id", type=str, default=None, help="Filter fallback receipts by session ID")
    p_skills.add_argument(
        "--trusted-base-ref",
        type=str,
        default=None,
        metavar="REF",
        help="Also enforce REF's Enforcement Gates that this change weakens or removes (e.g. origin/main)",
    )

    p_issue = subparsers.add_parser("verify-issue", help="Verify adversarial issue audit ledgers")
    p_issue.add_argument("--cwd", type=Path, default=None, help="Target repository directory")
    p_issue.add_argument("--issue", type=int, default=None, help="Specific issue number to verify")
    p_issue.add_argument("--mode", choices=("commit", "strict"), default="commit", help="Enforcement mode")
    p_issue.add_argument(
        "--commit-msg",
        type=str,
        default="",
        help="Commit message or any text carrying Closes #N (passed as closing_text)",
    )
    p_issue.add_argument("--transcript-path", type=Path, default=None, help="Parent Antigravity transcriptPath JSONL")
    p_issue.add_argument(
        "--no-verify-transcripts", action="store_true", help="Skip local ~/.gemini transcript checks (CI)"
    )

    p_lint = subparsers.add_parser("lint-issue", help="Validate issue readiness against Pre-ready-for-agent gate")
    p_lint.add_argument("--cwd", type=Path, default=None, help="Target repository directory")
    p_lint.add_argument("--issue", type=int, default=None, help="GitHub issue number")
    p_lint.add_argument("--issues", type=str, default=None, help="Range or CSV of issue numbers (e.g. 47..67)")
    p_lint.add_argument("--all-ready", action="store_true", help="Lint all open ready-for-agent/human issues")
    p_lint.add_argument("--file", type=Path, default=None, help="Local issue markdown file")
    p_lint.add_argument("--repo", type=str, default=None, help="Optional owner/repo")
    p_lint.add_argument("--strict", action="store_true", help="Fail closed on HITL warnings")
    p_lint.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    p_audit = subparsers.add_parser(
        "audit-skills", help="Audit skill adoption and promotion readiness over git history"
    )
    p_audit.add_argument(
        "--cwd", "--repo-root", dest="cwd", type=Path, default=None, help="Target repository directory"
    )
    p_audit.add_argument("--limit", type=int, default=30, help="Number of recent commits to inspect")
    p_audit.add_argument("--check-promotion", action="store_true", help="Fail if any active gate degraded")
    p_audit.add_argument("--strict", action="store_true", help="Fail on dead globs, unlinked skills, or missing deps")
    p_audit.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    p_init = subparsers.add_parser("init-skills", help="Create starter .github/required-skills.json configuration")
    p_init.add_argument("--cwd", type=Path, default=None, help="Target repository directory")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing .github/required-skills.json")
    p_init.add_argument("--auto", action="store_true", help="Tailor rules from git ls-files and discovered skills")

    p_disc = subparsers.add_parser("discover-skills", help="Discover local skills and inter-skill dependencies")
    p_disc.add_argument("--cwd", type=Path, default=None, help="Target repository directory")
    p_disc.add_argument("--link-missing", action="store_true", help="Symlink unlinked ~/.agents/skills entries")
    p_disc.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")


def _quality_ratio(raw: str) -> float:
    value = float(raw)
    if not 0 < value <= 1:
        raise argparse.ArgumentTypeError("must be more than 0 and at most 1")
    return value


def _compare_side(raw: str) -> Selector:
    try:
        return parse_selector(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _add_eval_models_command(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_eval = subparsers.add_parser(
        "eval-models", help="Score skills and agents by model and effort, and suggest cheaper tiers"
    )
    p_eval.add_argument("--cwd", type=Path, default=None, help="Target repository directory")
    p_eval.add_argument("--skill", type=str, default=None, help="Score only this skill or agent label")
    p_eval.add_argument(
        "--min-quality",
        type=_quality_ratio,
        default=DEFAULT_MIN_QUALITY,
        help="Share of the baseline first-pass rate that a cheaper tier must keep (default: 0.95)",
    )
    p_eval.add_argument(
        "--compare",
        nargs=2,
        type=_compare_side,
        default=None,
        metavar=("BASELINE", "CANDIDATE"),
        help="Diff two MODEL[:EFFORT] tiers or two START..END date windows",
    )
    p_eval.add_argument("--routes", type=Path, default=None, metavar="PATH", help="Router request-routes.jsonl file")
    p_eval.add_argument("--strict", action="store_true", help="Exit 1 when required inputs are missing or invalid")
    p_eval.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")


def _add_maintenance_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_prune = subparsers.add_parser("prune", help="Prune merged branches and attached git worktrees")
    p_prune.add_argument("--cwd", type=str, default=None, help="Target repository directory")
    p_prune.add_argument("--quiet", action="store_true", help="Suppress verbose output")

    for hook_cmd, hook_help in (
        ("hook-pre-tool", "PreToolUse hook handler"),
        ("hook-post-tool", "PostToolUse hook handler"),
        ("hook-stop", "Stop hook handler"),
    ):
        p_hook = subparsers.add_parser(hook_cmd, help=hook_help)
        p_hook.add_argument(
            "--harness",
            choices=("antigravity", "claude"),
            default="antigravity",
            help="Payload dialect of the calling harness (default: antigravity)",
        )

    p_val = subparsers.add_parser("validate-plugin", help="Validate plugin manifest and assets")
    p_val.add_argument("--repo-root", type=Path, default=None, help="Repository root containing plugin/")
    p_val.add_argument("--strict", action="store_true", help="Enforce strict Marketplace/agy checks")
    p_val.add_argument(
        "--skip-agy",
        action="store_true",
        help="With --strict, skip `agy plugin validate` instead of failing when the agy CLI is not installed",
    )

    p_sync = subparsers.add_parser("sync-plugin", help="Sync plugin/ locally and remove legacy plugin copy")
    p_sync.add_argument("--repo-root", type=Path, default=None, help="Repository root containing plugin/")
    p_sync.add_argument("--clean-legacy", action="store_true", default=True, help="Remove legacy plugin dir")

    add_workflow_parser(subparsers)
    subparsers.add_parser("version", help="Show version information")


def build_parser() -> argparse.ArgumentParser:
    """Builds the CLI argument parser."""
    parser = argparse.ArgumentParser(description="Antigravity Guard CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_pr_commands(subparsers)
    _add_gate_commands(subparsers)
    _add_eval_models_command(subparsers)
    _add_maintenance_commands(subparsers)
    return parser


def _status_description(state: str, receipt_data: dict[str, object] | None, pr: int) -> str:
    if state == "success":
        if receipt_data:
            return (
                f"Verified: {receipt_data.get('total_billed_tokens', 0):,} billed"
                f" ({receipt_data.get('cache_hit_pct', 0)}% cache)"
            )
        return "Verified Antigravity session telemetry & guards"
    if state == "pending":
        return f"Waiting for telemetry report: run antigravity-guard post --pr {pr} where the PR was authored"
    return "Unresolved review comments, audit failure, or missing telemetry"


def _post_pr_status(
    args: argparse.Namespace, state: str, receipt_data: dict[str, object] | None, head_sha: str | None
) -> bool:
    """Posts the Pre-Merge Guard status; returns True only when GitHub accepted it."""
    if not (args.post_status and head_sha):
        return False
    desc = _status_description(state, receipt_data, args.pr)
    repo_env, run_env = os.getenv("GITHUB_REPOSITORY"), os.getenv("GITHUB_RUN_ID")
    target_url = f"https://github.com/{repo_env}/actions/runs/{run_env}" if repo_env and run_env else None
    ok, status_msg = post_commit_status(
        head_sha, state, desc, repo=args.repo, target_url=target_url, timeout=args.timeout
    )
    if not ok:
        sys.stderr.write(f"Warning: {status_msg}\n")
    return ok


def _hold_pending(
    args: argparse.Namespace, full_msg: str, receipt_data: dict[str, object] | None, head_sha: str | None
) -> int:
    """Leaves the guard pending while the Telemetry Report is missing; fails closed if it cannot post."""
    if not _post_pr_status(args, "pending", receipt_data, head_sha):
        # Exit 0 is only safe while a pending status visibly holds the PR; without one, fail closed.
        sys.stderr.write(full_msg + "\nCould not post the pending status; failing closed.\n")
        return 1
    if os.getenv("GITHUB_ACTIONS") == "true":
        sys.stdout.write(
            f"::warning title=Telemetry report pending::No Telemetry Report on PR #{args.pr} yet."
            f" Run 'antigravity-guard post --pr {args.pr}'; the guard status stays pending until then.\n"
        )
    sys.stdout.write(full_msg + "\nStatus left pending until the Telemetry Report comment is posted.\n")
    return 0


def _verify_pr_issue_audits(args: argparse.Namespace) -> tuple[bool, str]:
    """Runs the issue-audit gate against `Closes|Fixes|Resolves #<N>` in the PR body and commit messages.

    Fails closed when either cannot be read, since unknown closing keywords must not pass as none.
    """
    try:
        body = get_pr_body(args.pr, args.repo, timeout=args.timeout)
        commits, _ = get_all_pr_commits_and_head(args.pr, args.repo, timeout=args.timeout)
    except (RuntimeError, OSError, ValueError) as exc:
        return False, f"Could not inspect PR #{args.pr} body/commits for issue audit enforcement: {exc}"
    messages = [commit_message_text(c) for c in commits]
    closing_text = "\n".join([body, *messages])
    return verify_issue_audits(Path.cwd(), mode="strict", verify_transcripts=False, closing_text=closing_text)


def _run_verify(args: argparse.Namespace) -> int:
    if args.trusted_base_ref is not None and not args.verify_skill_receipts:
        sys.stderr.write("--trusted-base-ref requires --verify-skill-receipts.\n")
        return 2
    if args.pending_when_missing_report and not args.post_status:
        sys.stderr.write("--pending-when-missing-report requires --post-status.\n")
        return 2
    telemetry_ok, msg, receipt_data, head_sha = verify_pr_telemetry(
        args.pr,
        args.repo,
        timeout=args.timeout,
        check_comments=not args.ignore_unresolved_comments,
    )
    gates_ok = True
    extra_msgs: list[str] = []
    if args.verify_skill_receipts:
        ok_sk, sk_msg = verify_skills(Path.cwd(), staged_only=False, trusted_base_ref=args.trusted_base_ref)
        extra_msgs.append(sk_msg)
        gates_ok = gates_ok and ok_sk
    if args.verify_issue_audits:
        ok_iss, iss_msg = _verify_pr_issue_audits(args)
        extra_msgs.append(iss_msg)
        gates_ok = gates_ok and ok_iss

    passed = telemetry_ok and gates_ok
    full_msg = "\n".join([msg, *extra_msgs])
    # A PR whose report is simply not posted yet waits (pending) rather than fails, so a new PR
    # does not start red. Nothing here reports success without a covering report: an invalid or
    # incomplete report, unresolved threads, or a failed audit gate still fail.
    if args.pending_when_missing_report and not telemetry_ok and gates_ok and is_missing_report(msg):
        return _hold_pending(args, full_msg, receipt_data, head_sha)
    _post_pr_status(args, "success" if passed else "failure", receipt_data, head_sha)
    stream = sys.stdout if passed else sys.stderr
    stream.write(full_msg + "\n")
    return 0 if passed else 1


def _run_verify_skills(args: argparse.Namespace) -> int:
    ok, msg = verify_skills(
        args.cwd,
        staged_only=args.staged_only,
        session_id=args.session_id,
        trusted_base_ref=args.trusted_base_ref,
    )
    (sys.stdout if ok else sys.stderr).write(msg + "\n")
    return 0 if ok else 1


def _run_verify_issue(args: argparse.Namespace) -> int:
    ok, msg = verify_issue_audits(
        args.cwd,
        issue_num=args.issue,
        mode=args.mode,
        closing_text=args.commit_msg,
        transcript_path=args.transcript_path,
        verify_transcripts=not args.no_verify_transcripts,
    )
    (sys.stdout if ok else sys.stderr).write(msg + "\n")
    return 0 if ok else 1


def _run_lint_issue(args: argparse.Namespace) -> int:
    import json

    strict = getattr(args, "strict", False)
    as_json = getattr(args, "as_json", False)
    issues_spec = getattr(args, "issues", None)
    all_ready = getattr(args, "all_ready", False)
    if issues_spec or all_ready:
        return _run_lint_batch(args, issues_spec=issues_spec, all_ready=all_ready, strict=strict, as_json=as_json)

    ok, msg = lint_issue(args.cwd, issue_num=args.issue, file_path=args.file, repo=args.repo, strict=strict)
    if as_json:
        print(json.dumps({"passed": ok, "issue": args.issue, "message": msg}, indent=2))
    else:
        (sys.stdout if ok else sys.stderr).write(msg + "\n")
    return 0 if ok else 1


def _run_lint_batch(
    args: argparse.Namespace, *, issues_spec: str | None, all_ready: bool, strict: bool, as_json: bool
) -> int:
    import json

    try:
        nums = parse_issue_spec(issues_spec) if issues_spec else None
        ok, payload = lint_issues_batch(args.cwd, issue_nums=nums, all_ready=all_ready, repo=args.repo, strict=strict)
    except Exception as exc:
        if as_json:
            print(json.dumps({"passed": False, "error": str(exc)}, indent=2))
        else:
            sys.stderr.write(f"ERROR: {exc}\n")
        return 1
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        _print_lint_batch_text(payload)
    return 0 if ok else 1


def _print_lint_batch_text(payload: dict[str, Any]) -> None:
    results = payload.get("results", [])
    if not results:
        print("No matching issues to lint.")
    for entry in results if isinstance(results, list) else []:
        if isinstance(entry, dict):
            stream = sys.stdout if entry.get("passed") else sys.stderr
            stream.write(f"[#{entry.get('issue')}] {entry.get('message')}\n")
    cycle_errors = payload.get("cycle_errors", [])
    for err in cycle_errors if isinstance(cycle_errors, list) else []:
        sys.stderr.write(f"ERROR: {err}\n")


def _run_audit_skills(args: argparse.Namespace) -> int:
    import json

    ok, report = audit_skills(
        args.cwd,
        limit=args.limit,
        check_promotion=args.check_promotion,
        strict=getattr(args, "strict", False),
    )
    if args.as_json:
        print(json.dumps(report, indent=2))
    elif not report.get("opted_in", True):
        print("Repository is not opted in (no .github/required-skills.json).")
    elif report.get("errors"):
        for err in report["errors"]:
            sys.stderr.write(f"ERROR: {err}\n")
    else:
        print(format_audit_report(report))
    return 0 if ok else 1


def _run_eval_models(args: argparse.Namespace) -> int:
    import json

    report = evaluate_models(
        args.cwd,
        skill=args.skill,
        min_quality=args.min_quality,
        compare=tuple(args.compare) if args.compare else None,
        routes_path=args.routes,
    )
    failed = args.strict and bool(report["problems"])
    for problem in report["problems"]:
        sys.stderr.write(f"{'ERROR' if failed else 'WARNING'}: {problem}\n")
    print(json.dumps(report, indent=2) if args.as_json else format_model_report(report))
    return 1 if failed else 0


def _run_init_skills(args: argparse.Namespace) -> int:
    ok, msg = init_required_skills(args.cwd, force=args.force, auto=getattr(args, "auto", False))
    (sys.stdout if ok else sys.stderr).write(msg + "\n")
    return 0 if ok else 1


def _run_discover_skills(args: argparse.Namespace) -> int:
    import json

    catalog = discover_skills(args.cwd, link_missing=args.link_missing)
    if args.as_json:
        print(json.dumps(catalog, indent=2))
    else:
        print(format_discovery_report(catalog))
    return 0


def _run_validate_plugin(args: argparse.Namespace) -> int:
    ok, errors = validate_plugin_bundle(repo_root=args.repo_root, strict=args.strict, require_agy=not args.skip_agy)
    if ok:
        if args.strict and args.skip_agy and find_agy() is None:
            sys.stderr.write("NOTE: agy CLI not found; skipped `agy plugin validate --strict` (--skip-agy).\n")
        print(f"antigravity-guard plugin v{__version__} validated cleanly.")
        _warn_installed_plugin_drift()
        return 0
    for err in errors:
        sys.stderr.write(f"ERROR: {err}\n")
    return 1


def _run_sync_plugin(args: argparse.Namespace) -> int:
    res = sync_plugin_local(repo_root=args.repo_root, clean_legacy=args.clean_legacy)
    print(f"Synced antigravity-guard v{res['version']} -> {res['installed_dir']}")
    _warn_installed_plugin_drift(Path(res["installed_dir"]))
    return 0


def _warn_installed_plugin_drift(install_dir: Path | None = None) -> None:
    """Writes a non-blocking stderr warning when the installed plugin version differs from this CLI."""
    try:
        drift = installed_plugin_version_drift(install_dir)
    except Exception:  # noqa: BLE001 - a diagnostic must never break the command or hook it runs in
        return
    if drift:
        sys.stderr.write(drift + "\n")


def _run_hook(handler: Callable[[str | None], None], harness: str | None) -> int:
    """Runs a harness hook after the installed-plugin drift check; the check writes to stderr only."""
    _warn_installed_plugin_drift()
    handler(harness)
    return 0


def main() -> None:
    """Primary CLI entrypoint."""
    args = build_parser().parse_args()
    handlers: dict[str, Callable[[], int]] = {
        "version": lambda: (print(f"antigravity-guard v{__version__}"), 0)[1],
        "prune": lambda: (prune_merged_branches_and_worktrees(args.cwd, quiet=args.quiet), 0)[1],
        "post": lambda: 0 if generate_and_post_telemetry(args.pr, args.repo, timeout=args.timeout) else 1,
        "verify": lambda: _run_verify(args),
        "verify-skills": lambda: _run_verify_skills(args),
        "verify-issue": lambda: _run_verify_issue(args),
        "lint-issue": lambda: _run_lint_issue(args),
        "audit-skills": lambda: _run_audit_skills(args),
        "eval-models": lambda: _run_eval_models(args),
        "init-skills": lambda: _run_init_skills(args),
        "discover-skills": lambda: _run_discover_skills(args),
        "hook-pre-tool": lambda: _run_hook(handle_pre_tool_hook, args.harness),
        "hook-post-tool": lambda: _run_hook(handle_post_tool_hook, args.harness),
        "hook-stop": lambda: (handle_stop_hook_cli(args.harness), 0)[1],
        "validate-plugin": lambda: _run_validate_plugin(args),
        "sync-plugin": lambda: _run_sync_plugin(args),
        "workflow": lambda: run_workflow_command(args),
    }
    sys.exit(handlers[args.command]())


if __name__ == "__main__":
    main()
