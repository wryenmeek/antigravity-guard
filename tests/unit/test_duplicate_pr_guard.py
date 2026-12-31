"""`gh pr create` is denied when the base branch already has a commit that closes the same issue."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard import hooks, issue_audit
from tests.unit.workflow_harness import git, make_repo


def _land(repo: Path, message: str) -> str:
    """Commit on `origin/main` and leave the checkout on a feature branch, as after a fetch."""
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    git(repo, "push", "-q", "origin", "main")
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = make_repo(tmp_path)
    git(path, "config", "remote.origin.pushurl", str(tmp_path / "origin.git"))
    git(path, "remote", "set-url", "origin", "https://github.com/o/r.git")
    return path


@pytest.fixture
def decide(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Any:
    real_run = subprocess.run

    def no_network(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        assert cmd[0] == "git" and "fetch" not in cmd, f"the hook must stay offline: {cmd}"
        return real_run(cmd, *args, **kwargs)

    def run(command: str, cwd: Path) -> dict[str, Any]:
        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}, "cwd": str(cwd)}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        with monkeypatch.context() as patched:
            patched.setattr(subprocess, "run", no_network)
            hooks.handle_pre_tool_hook()
        return json.loads(capsys.readouterr().out)

    return run


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title x --body 'Closes #12'",
        "gh pr new -d -t x -b 'Fixes #3, resolves #12'",
        "gh --repo O/R pr create --body='Closes #12' --base main",
        "git push -u origin feat/x && gh pr create --body \"$(cat <<'EOF'\n## Summary\n\nCloses #12\nEOF\n)\"",
        "gh pr create --title x --body-file body.md",
        "gh pr create --title -b --body 'Closes #12'",
        "cd sub && gh pr create -F ../body.md",
        "cd {repo} && gh pr create -F body.md",
    ],
)
def test_pr_that_repeats_a_landed_closing_commit_is_denied(repo: Path, decide: Any, command: str) -> None:
    sha = _land(repo, "fix: handle x (#13)\n\nCloses #12")
    (repo / "sub").mkdir()
    (repo / "body.md").write_text("Summary\n\nCloses #12\n", encoding="utf-8")
    decision = decide(command.replace("{repo}", str(repo)), repo)
    assert decision["decision"] == "deny"
    assert "DUPLICATE PR GUARD" in decision["reason"]
    assert f"- #12: {sha[:8]} fix: handle x (#13)\n" in decision["reason"]
    assert "Refs #<N>" in decision["reason"]


@pytest.mark.parametrize(
    "landed",
    [
        "feat: slice one (#13)\n\nPart of #12",
        "fix: x (#12)\n\nRefs #12",
        "fix: y\n\nCloses #123",
        "fix: z\n\nCloses o/other#12",
    ],
)
def test_landed_commit_that_only_mentions_the_issue_is_allowed(repo: Path, decide: Any, landed: str) -> None:
    _land(repo, landed)
    assert decide("gh pr create --body 'Closes #12'", repo) == {"decision": "allow"}


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --body 'Refs #12'",
        "gh pr create --body 'Closes #14'",
        "gh pr create --fill",
        "gh pr create --body 'Closes #12' --repo o/other",
        "gh pr create --repo o/r -R o/other --body 'Closes #12'",
        "gh pr create --body 'Closes #12' --base release-1",
        "gh pr create --base main -B release-1 --body 'Closes #12'",
        "gh pr create --body 'Closes #12' -b 'Part of #12'",
        "gh pr create --body-file missing.md",
        "gh pr create --body-file - < body.md",
        "cd $SOMEWHERE && gh pr create --body 'Closes #12'",
        "gh pr view 12 --json body",
    ],
)
def test_other_pr_commands_are_allowed(repo: Path, decide: Any, command: str) -> None:
    _land(repo, "fix: handle x\n\nCloses #12")
    (repo / "-").write_text("Closes #12\n", encoding="utf-8")
    assert decide(command, repo) == {"decision": "allow"}


def test_gh_repo_env_pointing_elsewhere_is_allowed(repo: Path, decide: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _land(repo, "fix: handle x\n\nCloses #12")
    monkeypatch.setenv("GH_REPO", "o/other")
    assert decide("gh pr create --body 'Closes #12'", repo) == {"decision": "allow"}


@pytest.mark.parametrize(
    "command",
    [
        "GH_REPO=o/other gh pr create --body 'Closes #12'",
        "env GH_REPO=o/other gh pr create --body 'Closes #12'",
        "export GH_REPO=o/other && gh pr create --body 'Closes #12'",
    ],
)
def test_inline_gh_repo_pointing_elsewhere_is_allowed(repo: Path, decide: Any, command: str) -> None:
    _land(repo, "fix: handle x\n\nCloses #12")
    assert decide(command, repo) == {"decision": "allow"}


@pytest.mark.parametrize(
    "command",
    [
        "GH_REPO=o/r gh pr create --body 'Closes #12'",
        "GH_REPO='' gh pr create --body 'Closes #12'",
        "env -u GH_REPO gh pr create --body 'Closes #12'",
        "gh pr create --body 'See GH_REPO=o/other\n\nCloses #12'",
    ],
)
def test_inline_gh_repo_targeting_origin_still_denies(
    repo: Path, decide: Any, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    _land(repo, "fix: handle x\n\nCloses #12")
    if "GH_REPO=o/r" in command or "GH_REPO=''" in command or "-u GH_REPO" in command:
        monkeypatch.setenv("GH_REPO", "o/other")
    assert decide(command, repo)["decision"] == "deny"


@pytest.mark.parametrize("reverts", ["This reverts commit {sha}.", "Reverts o/r#13"])
def test_reverted_commit_does_not_count(repo: Path, decide: Any, reverts: str) -> None:
    sha = _land(repo, "fix: handle x, closes #12 (#13)")
    _land(repo, f'Revert "fix: handle x, closes #12 (#13)"\n\n{reverts.format(sha=sha)}')
    assert decide("gh pr create --body 'Closes #12'", repo) == {"decision": "allow"}
    _land(repo, "fix: handle x again (#15)\n\nCloses #12")
    assert decide("gh pr create --body 'Closes #12'", repo)["decision"] == "deny"


def test_repository_without_the_base_ref_is_allowed(tmp_path: Path, decide: Any) -> None:
    git(tmp_path, "init", "-q")
    assert decide("gh pr create --body 'Closes #12'", tmp_path) == {"decision": "allow"}


def test_find_closing_commits_returns_the_newest_match_for_each_issue(repo: Path) -> None:
    _land(repo, "fix: first\n\nCloses #12")
    second = _land(repo, "fix: second\n\nFixes #12, closes #14")
    found = issue_audit.find_closing_commits(repo, [12, 14, 15], "origin/main")
    assert found == {12: f"{second[:8]} fix: second", 14: f"{second[:8]} fix: second"}
    assert issue_audit.find_closing_commits(repo, [], "origin/main") == {}
    assert issue_audit.find_closing_commits(repo, [12], "origin/unknown") == {}
