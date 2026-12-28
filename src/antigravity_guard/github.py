"""GitHub CLI & fail-closed GraphQL helpers for PR commits, review threads, and statuses."""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from antigravity_guard import _git
from antigravity_guard._git import clean_env as clean_hook_env
from antigravity_guard.git_worktree import resolve_trusted_cwd
from antigravity_guard.telemetry import DEFAULT_TIMEOUT_SEC

_REMOTE_SLUG_RE = re.compile(r"[:/]([^/]+/[^/]+?)(?:\.git)?$")
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{8,40}$")


def run_gh(
    args: list[str],
    *,
    cwd: Path | str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    """Run a `gh` CLI command with captured text output, git hook env stripped, and an explicit timeout."""
    return subprocess.run(
        ["gh", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=clean_hook_env(),
    )


class GhTimeoutError(RuntimeError):
    """A `gh` call did not finish within its timeout."""


class GhJsonError(RuntimeError):
    """A `gh` call succeeded but did not print one JSON document."""


def run_gh_json(cmd: list[str], *, cwd: Path | str | None = None, timeout: int = 15) -> Any:
    """Runs a `gh` command (`cmd[0]` is `"gh"`) through `run_gh` and parses its stdout as JSON, failing closed.

    Every failure raises `RuntimeError`; a timeout raises `GhTimeoutError` and unparseable output `GhJsonError`.
    """
    label = " ".join(cmd[:3])
    try:
        res = run_gh(cmd[1:], cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise GhTimeoutError(f"{label} timed out after {timeout}s") from exc
    except (OSError, ValueError) as exc:  # gh missing, or output that is not valid text
        raise RuntimeError(f"{label} failed: {exc}") from exc
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"{label} failed with exit {res.returncode}")
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise GhJsonError(f"{label} returned invalid JSON: {exc}") from exc


_REVIEW_THREADS_QUERY = """
query($owner: String!, $repo: String!, $pr: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          isResolved
          isOutdated
          comments(first: 1) {
            nodes {
              author { login }
              body
              url
            }
          }
        }
      }
    }
  }
}
"""

_PR_COMMITS_QUERY = """
query($owner: String!, $repo: String!, $pr: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      headRefOid
      commits(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          commit {
            oid
            messageHeadline
            messageBody
          }
        }
      }
    }
  }
}
"""


def _cli_mod() -> Any:
    return importlib.import_module("antigravity_guard.cli")


def _parse_remote_slug(url_text: str) -> tuple[str | None, str | None]:
    match = _REMOTE_SLUG_RE.search(url_text.strip())
    if not match:
        return None, None
    slug = match.group(1)
    if "/" not in slug:
        return None, None
    owner, name = slug.split("/", 1)
    return owner, name


def _git_origin_slug(target_dir: str) -> tuple[str | None, str | None]:
    res = _git.run_git(target_dir, "config", "--get", "remote.origin.url", timeout=5)
    if res is None or res.returncode != 0:
        return None, None
    return _parse_remote_slug(res.stdout)


def _gh_repo_slug(cwd: str | None, timeout: int) -> tuple[str | None, str | None]:
    run_dir = cwd if cwd and os.path.isdir(cwd) else None
    with contextlib.suppress(RuntimeError, AttributeError):
        data = run_gh_json(["gh", "repo", "view", "--json", "owner,name"], cwd=run_dir, timeout=timeout)
        return data.get("owner", {}).get("login"), data.get("name")
    return None, None


def get_repo_owner_and_name(
    repo: str | None = None,
    cwd: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
    use_env: bool = True,
) -> tuple[str | None, str | None]:
    """Resolves owner and repo name from explicit arg, GITHUB_REPOSITORY (if `use_env`), git remote, or gh CLI."""
    if repo and "/" in repo:
        owner, name = repo.split("/", 1)
        return owner, name
    env_repo = os.getenv("GITHUB_REPOSITORY", "") if use_env else ""
    if "/" in env_repo:
        owner, name = env_repo.split("/", 1)
        return owner, name

    trusted_cwd = resolve_trusted_cwd(cwd) if cwd else None
    target_dir = trusted_cwd or os.getcwd()
    owner, name = _git_origin_slug(target_dir)
    if owner and name:
        return owner, name
    return _gh_repo_slug(trusted_cwd, timeout)


def resolve_pr_number(
    selector: str | None = None,
    repo: str | None = None,
    cwd: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> int | None:
    """Resolves the PR number `gh pr merge [<selector>]` would act on via `gh pr view`; None if unresolvable."""
    cmd = ["gh", "pr", "view"]
    if selector:
        cmd.append(selector)
    if repo:
        cmd += ["--repo", repo]
    cmd += ["--json", "number"]
    run_dir = cwd if cwd and os.path.isdir(cwd) else None
    with contextlib.suppress(RuntimeError, AttributeError):
        number = run_gh_json(cmd, cwd=run_dir, timeout=timeout).get("number")
        if isinstance(number, int) and not isinstance(number, bool):
            return number
    return None


def _run_graphql_page(
    owner: str,
    repo_name: str,
    pr_num: int,
    query: str,
    cursor: str | None,
    timeout: int,
    label: str,
) -> dict[str, Any] | None:
    """Executes one paginated GraphQL call via `gh api graphql`; only a failed first page returns None."""
    cmd = ["gh", "api", "graphql", "-F", f"owner={owner}", "-F", f"repo={repo_name}", "-F", f"pr={pr_num}"]
    if cursor:
        cmd.extend(["-F", f"cursor={cursor}"])
    cmd.extend(["-f", f"query={query}"])
    try:
        parsed = run_gh_json(cmd, timeout=timeout)
    except GhTimeoutError as exc:
        raise RuntimeError(
            f"GitHub CLI timed out after {timeout}s fetching PR #{pr_num} {label} (cursor: {cursor})"
        ) from exc
    except RuntimeError as exc:
        if cursor is None:
            return None
        problem = "Malformed GraphQL response" if isinstance(exc, GhJsonError) else "GraphQL pagination failed"
        scope = f"PR #{pr_num}" if label == "commits" else f"PR #{pr_num} {label}"
        raise RuntimeError(f"{problem} on {scope} (cursor {cursor}): {exc}") from exc
    return parsed if isinstance(parsed, dict) else None


def _extract_unresolved_from_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filters GraphQL reviewThread nodes down to open/unresolved items."""
    unresolved: list[dict[str, Any]] = []
    for node in nodes:
        if node.get("isResolved"):
            continue
        comments = (node.get("comments") or {}).get("nodes") or []
        first = comments[0] if comments else {}
        author_obj = first.get("author")
        author_login = author_obj.get("login", "unknown") if isinstance(author_obj, dict) else "unknown"
        unresolved.append(
            {
                "id": node.get("id", ""),
                "author": author_login,
                "url": first.get("url", ""),
                "body": first.get("body", ""),
            }
        )
    return unresolved


def get_unresolved_review_threads(
    pr_num: int,
    repo: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> list[dict[str, Any]]:
    """Fetches all PR review threads via GraphQL pagination and returns unresolved threads.

    Fails closed: an unresolvable repository, a failed or malformed page, or a missing `pullRequest` raises
    `RuntimeError`, because an empty list means "no unresolved threads" to the merge gate.
    """
    owner, repo_name = get_repo_owner_and_name(repo, timeout=timeout)
    if not owner or not repo_name:
        raise RuntimeError(f"Could not resolve the repository to inspect PR #{pr_num} review threads")

    unresolved: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        data = _run_graphql_page(owner, repo_name, pr_num, _REVIEW_THREADS_QUERY, cursor, timeout, "review threads")
        if data is None:
            raise RuntimeError(f"GitHub returned no usable response for PR #{pr_num} review threads")
        pr_obj = (data.get("data") or {}).get("repository", {}).get("pullRequest")
        if not pr_obj:
            raise RuntimeError(f"Missing pullRequest data in GraphQL response for PR #{pr_num} review threads")
        threads_obj = pr_obj.get("reviewThreads", {})
        unresolved.extend(_extract_unresolved_from_nodes(threads_obj.get("nodes", [])))
        page_info = threads_obj.get("pageInfo", {})
        cursor = page_info.get("endCursor") if page_info.get("hasNextPage") else None
        if not cursor:
            break
    return unresolved


def _fetch_commits_via_graphql(
    owner: str,
    repo_name: str,
    pr_num: int,
    timeout: int,
) -> tuple[list[dict[str, Any]], str | None] | None:
    """Paginates through PR commits via GraphQL; returns None only if initial query falls back cleanly."""
    commits: list[dict[str, Any]] = []
    head_sha: str | None = None
    cursor: str | None = None
    while True:
        data = _run_graphql_page(owner, repo_name, pr_num, _PR_COMMITS_QUERY, cursor, timeout, "commits")
        if data is None:
            return None if cursor is None and not commits else (commits, head_sha)
        pr_obj = data.get("data", {}).get("repository", {}).get("pullRequest")
        if not pr_obj:
            if cursor is None and not commits:
                return None
            raise RuntimeError(f"Missing pullRequest data in GraphQL response for PR #{pr_num}")
        head_sha = head_sha or pr_obj.get("headRefOid")
        commits_obj = pr_obj.get("commits", {})
        for node in commits_obj.get("nodes", []):
            commit = node.get("commit", {})
            commits.append(
                {
                    "oid": commit.get("oid", ""),
                    "messageHeadline": commit.get("messageHeadline", ""),
                    "messageBody": commit.get("messageBody", ""),
                }
            )
        page_info = commits_obj.get("pageInfo", {})
        cursor = page_info.get("endCursor") if page_info.get("hasNextPage") else None
        if not cursor:
            return commits, head_sha


def _view_pr_json(pr_num: int, fields: str, label: str, repo: str | None, timeout: int) -> dict[str, Any]:
    """Reads `gh pr view --json <fields>`, raising `RuntimeError` that names the PR and `label` on any failure."""
    cmd = ["gh", "pr", "view", str(pr_num), "--json", fields]
    if repo:
        cmd.extend(["-R", repo])
    try:
        data = run_gh_json(cmd, timeout=timeout)
    except GhTimeoutError as exc:
        raise RuntimeError(f"GitHub CLI timed out after {timeout}s fetching PR #{pr_num} {label}") from exc
    except RuntimeError as exc:
        raise RuntimeError(f"Failed to fetch PR #{pr_num} {label}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected gh pr view payload for PR #{pr_num} {label}")
    return data


def get_all_pr_commits_and_head(
    pr_num: int,
    repo: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetches all PR commits via paginated GraphQL, falling back to `gh pr view` upfront only."""
    owner, repo_name = get_repo_owner_and_name(repo, timeout=timeout)
    if owner and repo_name:
        gql = _fetch_commits_via_graphql(owner, repo_name, pr_num, timeout)
        if gql is not None:
            return gql

    data = _view_pr_json(pr_num, "commits,headRefOid,headRefName", "commits", repo, timeout)
    return data.get("commits", []), data.get("headRefOid")


def get_pr_commits(pr_num: int, repo: str | None = None, timeout: int = DEFAULT_TIMEOUT_SEC) -> list[dict[str, Any]]:
    """Returns all commits associated with PR #pr_num."""
    commits, _ = _cli_mod().get_all_pr_commits_and_head(pr_num, repo, timeout=timeout)
    return commits


def get_pr_comments(pr_num: int, repo: str | None = None, timeout: int = DEFAULT_TIMEOUT_SEC) -> list[dict[str, Any]]:
    """Fetches all comments on a PR via `gh pr view`."""
    return _view_pr_json(pr_num, "comments", "comments", repo, timeout).get("comments", [])


def get_pr_body(pr_num: int, repo: str | None = None, timeout: int = DEFAULT_TIMEOUT_SEC) -> str:
    """Fetches the body markdown of a PR via `gh pr view`."""
    return str(_view_pr_json(pr_num, "body", "body", repo, timeout).get("body") or "")


def post_commit_status(
    sha: str,
    state: str,
    description: str,
    repo: str | None = None,
    target_url: str | None = None,
    timeout: int = 30,
) -> tuple[bool, str]:
    """Posts a GitHub commit status check against the target PR head SHA."""
    if not sha or not _SHA_HEX_RE.match(sha):
        return False, "Invalid commit SHA for status check"
    target_repo = repo or os.getenv("GITHUB_REPOSITORY")
    endpoint = f"repos/{target_repo}/statuses/{sha}" if target_repo else f"repos/:owner/:repo/statuses/{sha}"
    cmd = [
        "gh",
        "api",
        "--method",
        "POST",
        endpoint,
        "-f",
        f"state={state}",
        "-f",
        "context=Antigravity Telemetry Pre-Merge Guard",
        "-f",
        f"description={description[:140]}",
    ]
    if target_url:
        cmd.extend(["-f", f"target_url={target_url}"])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except Exception as exc:
        return False, f"Error posting commit status: {exc}"
    if res.returncode != 0:
        return False, f"Failed to post commit status: {res.stderr.strip()}"
    return True, "Commit status posted successfully."


def fetch_issue_via_gh(
    issue_num: int,
    repo_root: Path,
    repo: str | None = None,
    *,
    timeout: int = 15,
) -> dict[str, Any]:
    """Fetches issue title, body, and labels via `gh issue view`."""
    cmd = ["gh", "issue", "view", str(issue_num), "--json", "title,body,labels"]
    if repo:
        cmd.extend(["-R", repo])
    data = run_gh_json(cmd, cwd=repo_root, timeout=timeout)
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected gh issue view payload for #{issue_num}")
    return data


def fetch_blocked_by_via_gh(
    issue_num: int,
    repo_root: Path,
    repo_slug: str | None,
    *,
    timeout: int = 15,
) -> dict[int, str] | None:
    """Maps native GitHub `blocked_by` issue numbers to their lowercase state, returning None if unavailable."""
    if not repo_slug:
        return None
    try:
        items = run_gh_json(
            ["gh", "api", f"repos/{repo_slug}/issues/{issue_num}/dependencies/blocked_by?per_page=100"],
            cwd=repo_root,
            timeout=timeout,
        )
    except RuntimeError:
        return None
    if not isinstance(items, list):
        return None
    return {
        int(item["number"]): str(item.get("state") or "").lower()
        for item in items
        if isinstance(item, dict) and "number" in item
    }


def add_blocked_by_via_gh(
    issue_num: int,
    blocker_num: int,
    repo_root: Path,
    repo_slug: str,
    *,
    timeout: int = 15,
) -> None:
    """Creates the native edge "#issue_num is blocked by #blocker_num" in `repo_slug`.

    GitHub wants the blocker's database ID, so the blocker is read first. Raises `RuntimeError` without writing when it
    is a pull request, was moved to another repository, or cannot be read.
    """
    blocker = run_gh_json(["gh", "api", f"repos/{repo_slug}/issues/{blocker_num}"], cwd=repo_root, timeout=timeout)
    if not isinstance(blocker, dict) or not isinstance(blocker.get("id"), int):
        raise RuntimeError(f"unexpected payload for #{blocker_num}")
    if blocker.get("pull_request"):
        raise RuntimeError(f"#{blocker_num} is a pull request, not an issue")
    if not str(blocker.get("repository_url") or "").lower().endswith(f"/repos/{repo_slug.lower()}"):
        raise RuntimeError(f"#{blocker_num} is not in {repo_slug}")
    endpoint = f"repos/{repo_slug}/issues/{issue_num}/dependencies/blocked_by"
    run_gh_json(
        ["gh", "api", "--method", "POST", endpoint, "-F", f"issue_id={blocker['id']}"], cwd=repo_root, timeout=timeout
    )


def fetch_all_ready_issue_numbers(
    repo_root: Path,
    repo: str | None = None,
    *,
    timeout: int = 15,
) -> list[int]:
    """Lists open issues labeled `ready-for-agent` or `ready-for-human`."""
    cmd = ["gh", "issue", "list", "--state", "open", "--json", "number,labels", "--limit", "200"]
    if repo:
        cmd.extend(["-R", repo])
    items = run_gh_json(cmd, cwd=repo_root, timeout=timeout)
    ready_labels = {"ready-for-agent", "ready-for-human"}
    numbers: list[int] = []
    for item in items if isinstance(items, list) else []:
        lbls = {str(lbl.get("name", "")).lower() for lbl in item.get("labels", []) if isinstance(lbl, dict)}
        if lbls & ready_labels and "number" in item:
            numbers.append(int(item["number"]))
    return sorted(set(numbers))
