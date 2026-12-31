"""Scheduled compatibility watch for `.github/workflows/dependency-drift-watch.yml`.

Checks the GitHub interfaces that the guard uses and the locked development tools. On drift it keeps one tracking issue
up to date, found by a marker in its body. Without `--update-issue` it only prints the results.

Run it with `PYTHONPATH=src python3 -m antigravity_guard.drift_watch --repo owner/repo` from the repository root.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple

from antigravity_guard import github
from antigravity_guard.doctor import (
    FAIL,
    GITHUB_TIMEOUT_SEC,
    PASS,
    WARN,
    Check,
    check_gh,
    check_gh_json_fields,
    check_github_graphql,
    format_checks,
)

MARKER = "<!-- antigravity-guard:dependency-drift-watch:v1 -->"
ISSUE_TITLE = "Dependency drift: the scheduled compatibility watch found a problem"
# Anyone can open an issue that holds the marker, so only an issue that the workflow itself opened counts.
ISSUE_AUTHOR = "github-actions[bot]"
ISSUE_LIST_TIMEOUT_SEC = 60
TOOL_TIMEOUT_SEC = 180

REST_SURFACES = {"blocked_by": "dependencies/blocked_by", "sub_issues": "sub_issues"}
DEV_TOOLS: dict[str, tuple[tuple[str, ...], ...]] = {
    "ruff": (("ruff", "check", "."), ("ruff", "format", "--check", ".")),
    "ty": (("ty", "check"),),
    "actionlint": (("actionlint",),),
}

_NO_DRIFT = "none"
_FINGERPRINT_RE = re.compile(r"<!-- drift-fingerprint:([0-9a-z]+) -->")
_HTTP_GONE_RE = re.compile(r"\(HTTP (?:404|410)\)")


class IssueWrite(NamedTuple):
    """One GitHub write: an HTTP method, the path below `repos/<owner>/<repo>/`, and the fields to send."""

    method: str
    path: str
    fields: dict[str, str]


# --- probes --------------------------------------------------------------------------------------------------------


def list_issues(repo: str) -> list[dict[str, Any]] | None:
    """Every issue of `repo`, open and closed, oldest first and without pull requests; None when the list fails."""
    path = f"repos/{repo}/issues?state=all&sort=created&direction=asc&per_page=100"
    try:
        pages = github.run_gh_json(["gh", "api", "--paginate", "--slurp", path], timeout=ISSUE_LIST_TIMEOUT_SEC)
    except RuntimeError:
        return None
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        return None
    return [item for page in pages for item in page if isinstance(item, dict) and "pull_request" not in item]


def check_rest_surface(repo: str, issue_num: int, name: str) -> Check:
    """Reads one issue-relationship endpoint. Only a missing endpoint or another reply shape is drift."""
    label = f"github_rest_{name}"
    try:
        items = github.run_gh_json(
            ["gh", "api", f"repos/{repo}/issues/{issue_num}/{REST_SURFACES[name]}"], timeout=GITHUB_TIMEOUT_SEC
        )
    except RuntimeError as exc:
        if _HTTP_GONE_RE.search(str(exc)):
            return Check(label, FAIL, f"GitHub's REST endpoint for `{name}` was not found.")
        return Check(label, WARN, f"GitHub's REST endpoint for `{name}` could not be read, so it is not checked.")
    if not isinstance(items, list) or not all(isinstance(i, dict) and isinstance(i.get("number"), int) for i in items):
        return Check(label, FAIL, f"GitHub's REST endpoint for `{name}` no longer returns a list of numbered issues.")
    return Check(label, PASS, f"GitHub's REST endpoint for `{name}` returns a list of issues.")


def check_github(repo: str, issues: list[dict[str, Any]] | None) -> list[Check]:
    gh = check_gh()
    if gh.status != PASS:
        return [gh]
    checks = [gh, check_gh_json_fields(), check_github_graphql()]
    if not issues:
        detail = (
            f"There is no issue in {repo} to read, or the issue list failed, so the REST endpoints are not checked."
        )
        return [*checks, Check("github_rest", WARN, detail)]
    return [*checks, *(check_rest_surface(repo, issues[-1]["number"], name) for name in REST_SURFACES)]


def _run_tool(argv: tuple[str, ...]) -> int | None:
    """Runs one development tool with its output in the job log; None when it cannot start or times out."""
    print(f"$ {' '.join(argv)}", flush=True)
    try:
        return subprocess.run(argv, timeout=TOOL_TIMEOUT_SEC, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None


def _tool_check(name: str, commands: tuple[tuple[str, ...], ...]) -> Check:
    codes = [_run_tool(argv) for argv in commands]
    if None in codes:
        return Check(name, WARN, f"{name} could not start or did not finish within {TOOL_TIMEOUT_SEC}s.")
    failed = [" ".join(argv) for argv, code in zip(commands, codes, strict=True) if code]
    if failed:
        return Check(name, FAIL, f"These commands fail on this checkout: `{'`, `'.join(failed)}`.")
    return Check(name, PASS, f"The {name} commands pass on this checkout.")


def check_dev_tools() -> list[Check]:
    """Runs the locked tools on this checkout. They need the environment that `uv sync` builds."""
    uv = _tool_check("uv", (("uv", "sync", "--locked", "--dev"),))
    if uv.status != PASS:
        return [uv, Check("dev_tools", WARN, f"{', '.join(DEV_TOOLS)} are not checked, because `uv sync` failed.")]
    runs = {name: tuple(("uv", "run", "--no-sync", *argv) for argv in cmds) for name, cmds in DEV_TOOLS.items()}
    return [uv, *(_tool_check(name, commands) for name, commands in runs.items())]


# --- tracking issue ------------------------------------------------------------------------------------------------


def _fingerprint(drift: list[Check]) -> str:
    """Identifies a set of findings, so the same findings are recognised in a later run."""
    if not drift:
        return _NO_DRIFT
    return hashlib.sha256("\n".join(sorted(f"{c.name}: {c.detail}" for c in drift)).encode()).hexdigest()[:16]


def render_body(drift: list[Check], run_url: str | None) -> str:
    """The whole issue body. It holds only text from this module, `doctor`, and the run link."""
    if drift:
        findings = ["The watch found drift:", "", *(f"- **{check.name}**: {check.detail}" for check in drift)]
    else:
        findings = ["The last run found no drift. You can close this issue."]
    link = [f"Last run that changed this text: {run_url}", ""] if run_url else []
    return "\n".join(
        [
            MARKER,
            f"<!-- drift-fingerprint:{_fingerprint(drift)} -->",
            *findings,
            "",
            *link,
            "The dependency drift watch workflow rewrites this text, so put notes in comments. If you close the issue"
            " while the same findings remain, it stays closed. New findings reopen it.",
        ]
    )


def find_tracking_issue(issues: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The oldest issue, open or closed, that this workflow opened and that holds the marker."""
    ours = (
        i for i in issues if MARKER in str(i.get("body") or "") and (i.get("user") or {}).get("login") == ISSUE_AUTHOR
    )
    return min(ours, key=lambda issue: issue["number"], default=None)


def plan_issue_write(tracking: dict[str, Any] | None, checks: list[Check], run_url: str | None) -> IssueWrite | None:
    """Decides the one write, if any, that brings the tracking issue in line with this run."""
    drift = [check for check in checks if check.status == FAIL]
    if not drift and any(check.status == WARN for check in checks):
        return None  # an incomplete run cannot say that earlier drift is gone
    body = render_body(drift, run_url)
    if tracking is None:
        return IssueWrite("POST", "issues", {"title": ISSUE_TITLE, "body": body}) if drift else None
    recorded = _FINGERPRINT_RE.search(str(tracking.get("body") or ""))
    if recorded is not None and recorded.group(1) == _fingerprint(drift):
        return None
    fields = {"body": body, "state": "open"} if drift else {"body": body}
    return IssueWrite("PATCH", f"issues/{tracking['number']}", fields)


def _send(repo: str, write: IssueWrite) -> bool:
    """Sends one issue write; False when GitHub refuses it."""
    cmd = ["gh", "api", "--method", write.method, f"repos/{repo}/{write.path}"]
    for key, value in write.fields.items():
        cmd += ["--raw-field", f"{key}={value}"]
    try:
        reply = github.run_gh_json(cmd, timeout=GITHUB_TIMEOUT_SEC)
    except RuntimeError:
        sys.stderr.write("Could not write the tracking issue.\n")
        return False
    print(f"Tracking issue #{reply.get('number') if isinstance(reply, dict) else '?'} is up to date.")
    return True


def _update_tracking_issue(
    repo: str, issues: list[dict[str, Any]] | None, checks: list[Check], run_url: str | None
) -> bool:
    """Brings the tracking issue up to date; False when that is not possible."""
    if issues is None:
        # Without the list, an existing tracking issue cannot be found, and a second one must not be opened.
        sys.stderr.write("Could not list issues, so the tracking issue is not updated.\n")
        return False
    write = plan_issue_write(find_tracking_issue(issues), checks, run_url)
    return write is None or _send(repo, write)


# --- command -------------------------------------------------------------------------------------------------------


def _run_url(repo: str) -> str | None:
    run_id = os.getenv("GITHUB_RUN_ID")
    return f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com')}/{repo}/actions/runs/{run_id}" if run_id else None


def _publish_report(checks: list[Check]) -> None:
    report = format_checks(checks)
    print(report)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as fh:
            fh.write(f"## Dependency drift watch\n\n```text\n{report}\n```\n")


def main(argv: list[str] | None = None) -> int:
    """Exit code 1 means that a check could not run, the issue could not be written, or drift has no issue."""
    parser = argparse.ArgumentParser(prog="python3 -m antigravity_guard.drift_watch", description=__doc__)
    parser.add_argument(
        "--repo", default=os.getenv("GITHUB_REPOSITORY"), help="owner/repo (default: $GITHUB_REPOSITORY)"
    )
    parser.add_argument("--update-issue", action="store_true", help="Open or update the tracking issue (workflow only)")
    args = parser.parse_args(argv)
    if not args.repo:
        parser.error("--repo is required outside GitHub Actions")

    issues = list_issues(args.repo)
    checks = [*check_github(args.repo, issues), *check_dev_tools()]
    _publish_report(checks)
    statuses = {check.status for check in checks}
    if args.update_issue:
        recorded = _update_tracking_issue(args.repo, issues, checks, _run_url(args.repo))
    else:
        recorded = FAIL not in statuses
    return 0 if recorded and WARN not in statuses else 1


if __name__ == "__main__":
    sys.exit(main())
