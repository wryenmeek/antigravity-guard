"""Each merge in a command must be checked against the repository that the merge itself acts on."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard import hooks


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Checkouts `one` (o/one), `one-clone` (o/one), `two` (o/two), `no-remote`, and a plain directory `plain`."""
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    for name, remote in (("one", "o/one"), ("one-clone", "o/one"), ("two", "o/two"), ("no-remote", None)):
        (tmp_path / name).mkdir()
        subprocess.run(["git", "init", "-q", str(tmp_path / name)], env=clean_env, check=True)
        if remote:
            url = f"https://github.com/{remote}.git"
            subprocess.run(
                ["git", "-C", str(tmp_path / name), "remote", "add", "origin", url], env=clean_env, check=True
            )
    (tmp_path / "one" / "src").mkdir()
    (tmp_path / "plain").mkdir()
    for var in ("GITHUB_REPOSITORY", "GH_REPO", "GH_HOST"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("antigravity_guard.github._gh_repo_slug", lambda cwd, timeout: (None, None))
    return tmp_path


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str | None]]:
    """Accepts every telemetry check and records the `(pr, repo)` pairs it was asked about."""
    seen: list[tuple[int, str | None]] = []

    def _verify(pr: int, repo: str | None = None, timeout: int | None = None) -> tuple[bool, str, None, None]:
        seen.append((pr, repo))
        return True, "", None, None

    monkeypatch.setattr("antigravity_guard.cli.verify_pr_telemetry", _verify)
    return seen


def _eval_payload(payload: dict[str, Any]) -> dict[str, Any]:
    out = io.StringIO()
    old_stdin = sys.stdin
    sys.stdin = io.StringIO(json.dumps(payload))
    try:
        with contextlib.redirect_stdout(out):
            hooks.handle_pre_tool_hook()
    finally:
        sys.stdin = old_stdin
    return json.loads(out.getvalue())


def _decide(cmd: str, cwd: Path) -> dict[str, Any]:
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}, "cwd": str(cwd)}
    return _eval_payload(payload)


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ("gh pr merge 1 -R a/x && gh pr merge 2 -R b/y", [(1, "a/x"), (2, "b/y")]),
        ("gh pr merge 1 -R a/x; gh pr merge 2", [(1, "a/x"), (2, "o/one")]),
        ("gh pr merge 1; gh pr merge 2 -R b/y", [(1, "o/one"), (2, "b/y")]),
        ("gh pr view 9 -R a/x; gh pr merge 2", [(2, "o/one")]),
        ("echo '-R a/x'; gh pr merge 2", [(2, "o/one")]),
        ("gh pr merge 2 -b 'see -R a/x'", [(2, "o/one")]),
        ("gh pr merge 2 -t -Ra/x", [(2, "o/one")]),
        ("gh pr merge 2 -A -Ra/x", [(2, "o/one")]),
        ("gh pr merge 2 --repo=b/y", [(2, "b/y")]),
        ("gh pr merge 2 -Rb/y", [(2, "b/y")]),
        ("gh pr merge 2 -R=b/y", [(2, "b/y")]),
        ("gh pr merge 2 -sR b/y", [(2, "b/y")]),
        ("gh pr merge -sR b/y 2", [(2, "b/y")]),
        ("gh pr merge -sR a/x https://github.com/b/y/pull/2", [(2, "b/y")]),
        ("gh pr merge 2 -- -R b/y", [(2, "o/one")]),
        ("gh pr merge 2 -R a/x -R b/y", [(2, "b/y")]),
        ("gh -R b/y pr merge 2", [(2, "b/y")]),
        ("bash -c 'gh pr merge 1 -R a/x; gh pr merge 2 -R b/y'", [(1, "a/x"), (2, "b/y")]),
        ("gh pr merge https://github.com/b/y/pull/2", [(2, "b/y")]),
        ("gh pr merge https://github.com/b/y/pull/2/files -R a/x", [(2, "b/y")]),
        ("gh pr merge HTTPS://GitHub.com/b/y/pull/2", [(2, "b/y")]),
        ("gh pr merge https://ghe.example/b/y/pull/2", [(2, "ghe.example/b/y")]),
        ("gh pr merge 2 # merge the fix", [(2, "o/one")]),
    ],
)
def test_each_merge_is_checked_against_its_own_repo(
    cmd: str, expected: list[tuple[int, str]], repos: Path, checked: list[tuple[int, str | None]]
) -> None:
    assert _decide(cmd, repos / "one") == {"decision": "allow"}
    assert checked == expected


@pytest.mark.parametrize(
    ("cmd", "start", "expected"),
    [
        ("cd src && gh pr merge 2", "one", [(2, "o/one")]),
        ("cd ../one-clone && gh pr merge 2", "one", [(2, "o/one")]),
        ("cd one && cd src && gh pr merge 2", "plain/..", [(2, "o/one")]),
        ("cd ../two && gh pr merge 2 -R b/y", "one", [(2, "b/y")]),
        ("gh pr merge 1 && cd ../two", "one", [(1, "o/one")]),
    ],
)
def test_merge_after_cd_uses_the_repo_of_that_directory(
    cmd: str, start: str, expected: list[tuple[int, str]], repos: Path, checked: list[tuple[int, str | None]]
) -> None:
    assert _decide(cmd, repos / start) == {"decision": "allow"}
    assert checked == expected


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr merge 1 && cd ../two && gh pr merge 2",
        "(cd ../two); gh pr merge 2",
        "cd ../two || true; gh pr merge 2",
        "pushd ../two; popd; gh pr merge 2",
        "cd ../no-remote && gh pr merge 2",
        "cd ../new-clone && gh pr merge 2",
        'cd "$DIR" && gh pr merge 2',
        "cd - && gh pr merge 2",
        "GH_REPO=b/y gh pr merge 2",
        "export GH_REPO=b/y; gh pr merge 2",
        "gh pr merge 2 # -R b/y",
        "gh pr merge https://github.com//b/y/pull/2 -R a/x",
        "gh pr merge 2 --repo",
        "gh pr merge 2 --repo=",
        "gh pr merge 2 -R=",
    ],
)
def test_merge_is_denied_when_its_repo_is_not_certain(
    cmd: str, repos: Path, checked: list[tuple[int, str | None]]
) -> None:
    decision = _decide(cmd, repos / "one")
    assert decision["decision"] == "deny"
    assert "--repo" in decision["reason"]
    assert 2 not in [pr for pr, _ in checked]


def test_gh_repo_in_the_hook_environment_is_used_like_gh_does(
    repos: Path, checked: list[tuple[int, str | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_REPO", "b/y")
    assert _decide("gh pr merge 1 -R a/x; gh pr merge 2", repos / "one") == {"decision": "allow"}
    assert checked == [(1, "a/x"), (2, "b/y")]


def test_enterprise_host_is_the_default_host_when_gh_host_is_set(
    repos: Path, checked: list[tuple[int, str | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_HOST", "ghe.example")
    assert _decide("gh pr merge https://ghe.example/b/y/pull/2", repos / "one") == {"decision": "allow"}
    assert checked == [(2, "b/y")]


def test_too_many_directory_changes_are_denied(repos: Path, checked: list[tuple[int, str | None]]) -> None:
    dirs = [repos / "one" / f"d{i}" for i in range(hooks._MAX_MERGE_DIRS)]
    for path in dirs:
        path.mkdir()
    cmd = "; ".join(f"cd {path}" for path in dirs) + "; gh pr merge 2"
    assert _decide(cmd, repos / "one")["decision"] == "deny"
    assert checked == []


@pytest.mark.parametrize("cwd_name", ["no-remote", "plain", None])
def test_merge_from_unknown_repo_dir_or_no_cwd_is_denied(
    cwd_name: str | None, repos: Path, checked: list[tuple[int, str | None]]
) -> None:
    payload: dict[str, Any] = {"toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 2"}}}
    if cwd_name is not None:
        payload["cwd"] = str(repos / cwd_name)
    decision = _eval_payload(payload)
    assert decision["decision"] == "deny"
    assert "--repo" in decision["reason"]
    assert checked == []


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ("gh pr -R b/y merge 2", (2, "b/y")),
        ("gh pr --repo b/y merge 2", (2, "b/y")),
        ("gh pr --repo=b/y merge 2", (2, "b/y")),
        ("gh pr -Rb/y merge 2", (2, "b/y")),
        ("gh pr -sRb/y merge 2", (2, "b/y")),
        # `gh` finds "merge" first, then parses the rest as `-sR b/y 2` and `-sb 1 2`.
        ("gh pr -sR merge b/y 2", (2, "b/y")),
        ("gh pr -sb merge 1 2", (2, "o/one")),
        ("gh -sR pr merge b/y 2", (2, "b/y")),
        ("gh pr -R=b/y merge 2 -R a/x", (2, "a/x")),
        ("gh -R b/y pr merge 2", (2, "b/y")),
        ("gh pr -t subject merge 2", (2, "o/one")),
        ("gh pr --subject merge merge 2", (2, "o/one")),
        ("gh -t pr pr merge 2", (2, "o/one")),
        ("gh pr --squash=true merge 2", (2, "o/one")),
        ("gh pr -sd merge 2", (2, "o/one")),
        ("gh pr --help merge 2 --help=false", (2, "o/one")),
        ("sudo gh pr -R b/y merge 2", (2, "b/y")),
    ],
)
def test_merge_is_found_when_flags_come_before_the_command_names(
    cmd: str, expected: tuple[int, str], repos: Path, checked: list[tuple[int, str | None]]
) -> None:
    assert _decide(cmd, repos / "one") == {"decision": "allow"}
    assert checked == [expected]


@pytest.mark.parametrize(
    "cmd",
    [
        "gh",
        "gh pr",
        "gh pr -R",
        "gh pr -R b/y",
        "gh pr -R b/y view 2",
        "gh pr -R merge view 2",
        "gh pr -sR b/y merge 2",  # `gh` rejects this: it reads `b/y` as the command name
        "gh pr --search merge list",
        "gh pr -- merge 2",
        "gh pr view merge",
        "gh issue -R b/y list",
    ],
)
def test_other_gh_commands_are_not_treated_as_a_merge(
    cmd: str, repos: Path, checked: list[tuple[int, str | None]]
) -> None:
    assert _decide(cmd, repos / "one") == {"decision": "allow"}
    assert checked == []


def test_an_empty_argument_does_not_split_the_command() -> None:
    assert hooks._find_merge_segment(hooks._split_shell_segments("gh '' pr merge 2")) is not None
    assert hooks._split_shell_segments("gh pr merge 2 -b '' && ls") == [["gh", "pr", "merge", "2", "-b", ""], ["ls"]]


@pytest.fixture
def linked_worktree(repos: Path) -> Path:
    """A linked worktree `wt` of `one`."""
    git = ["git", "-C", str(repos / "one"), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], env=env, check=True)
    subprocess.run([*git, "worktree", "add", "-q", str(repos / "wt"), "-b", "feat"], env=env, check=True)
    return repos / "wt"


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        ("eval 'gh pr merge 2 -R b/y'", [(2, "b/y")]),
        ("eval gh pr merge 2", [(2, "o/one")]),
        ("eval -- 'gh pr' 'merge 2'", [(2, "o/one")]),
        ("""eval "eval 'gh pr merge 2'" """, [(2, "o/one")]),
        ("bash -c \"eval 'gh pr merge 2'\"", [(2, "o/one")]),
        ("eval 'gh pr merge 1; gh pr merge 2 -R b/y'", [(1, "o/one"), (2, "b/y")]),
    ],
)
def test_merge_inside_eval_is_checked(
    cmd: str, expected: list[tuple[int, str]], repos: Path, checked: list[tuple[int, str | None]]
) -> None:
    assert _decide(cmd, repos / "one") == {"decision": "allow"}
    assert checked == expected


@pytest.mark.parametrize("script", ["git push origin main", "git commit --no-verify -m x"])
def test_other_guards_also_read_eval(script: str, repos: Path) -> None:
    assert _decide(f"eval '{script}'", repos / "one")["decision"] == "deny"


@pytest.mark.parametrize("cmd", ["eval " * 40 + "gh pr merge 2", "eval " * 5000 + "x" * 20_000])
def test_shell_nesting_that_is_too_deep_is_denied_quickly(
    cmd: str, repos: Path, checked: list[tuple[int, str | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"tool_name": "Bash", "session_id": "s", "cwd": str(repos / "one"), "tool_input": {"command": cmd}}
    out = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr("sys.stdout", out)
    started = time.monotonic()
    hooks.handle_pre_tool_hook("claude")
    assert time.monotonic() - started < 5
    assert json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert checked == []


@pytest.mark.parametrize("cmd", ["gh pr merge 2", "cd src && gh pr merge 2"])
def test_github_repository_does_not_change_the_checked_repo(
    cmd: str, repos: Path, checked: list[tuple[int, str | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`gh` ignores `GITHUB_REPOSITORY`, so the guard must ignore it as well."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "x/y")
    assert _decide(cmd, repos / "one") == {"decision": "allow"}
    assert checked == [(2, "o/one")]


@pytest.mark.parametrize(
    "cmd",
    [
        "cd ../wt && gh pr merge 2",
        "cd ../wt && gh pr merge 2 -R o/one",
        "cd .. && cd wt && gh pr merge 2 -R o/one",
        "eval 'cd ../wt' && gh pr merge 2 -R o/one",
        "env -C ../wt gh pr merge 2 -R o/one",
    ],
)
def test_merge_after_a_change_into_a_linked_worktree_is_denied(
    cmd: str, repos: Path, linked_worktree: Path, checked: list[tuple[int, str | None]]
) -> None:
    decision = _decide(cmd, repos / "one")
    assert decision["decision"] == "deny"
    assert "WORKTREE GUARD" in decision["reason"]
    assert str(linked_worktree) in decision["reason"]
    assert checked == []


def test_merge_before_a_change_into_a_linked_worktree_is_allowed(
    repos: Path, linked_worktree: Path, checked: list[tuple[int, str | None]]
) -> None:
    assert _decide(f"gh pr merge 2 && cd {linked_worktree}", repos / "one") == {"decision": "allow"}
    assert checked == [(2, "o/one")]


@pytest.mark.parametrize("cd", ['cd "$DIR"', "cd -", "cd ../new-dir", 'env -C "$DIR"'])
def test_repo_flag_does_not_replace_a_known_directory(
    cd: str, repos: Path, checked: list[tuple[int, str | None]]
) -> None:
    sep = " " if cd.startswith("env") else " && "
    decision = _decide(f"{cd}{sep}gh pr merge 2 -R b/y", repos / "one")
    assert decision["decision"] == "deny"
    assert "literal path" in decision["reason"]
    assert checked == []


@pytest.mark.parametrize(
    "prefix",
    [
        "env -C ../two",
        "env -C../two",
        "env --chdir=../two",
        "env --chdir ../two",
        "env -iC ../two",
        "FOO=1 env -u X -C ../two B=2",
        "sudo -D ../two",
        "sudo --chdir=../two",
        "nohup env -C ../two",
    ],
)
def test_directory_option_of_a_wrapper_is_followed(
    prefix: str, repos: Path, checked: list[tuple[int, str | None]]
) -> None:
    assert _decide(f"{prefix} gh pr merge 2", repos / "one")["decision"] == "deny"
    assert _decide(f"{prefix} bash -c 'gh pr merge 2'", repos / "one")["decision"] == "deny"
    assert checked == []
    assert _decide(f"{prefix} gh pr merge 2 -R o/two", repos / "one") == {"decision": "allow"}
    assert _decide(f"{prefix.replace('../two', 'src')} gh pr merge 2", repos / "one") == {"decision": "allow"}
    assert checked == [(2, "o/two"), (2, "o/one")]


_INTO_WORKTREE = [
    "cd ../wt && git merge main",
    "cd .. && cd wt && git merge main",
    "pushd ../wt; git merge main",
    "(cd ../wt; git merge main)",
    "env -C ../wt git merge main",
    "sudo -D ../wt git merge main",
    "git -C ../wt merge main",
    "git -C .. -C wt merge main",
    "git -C .. -c user.name=t -C wt --no-pager merge main",
    "cd src && git -C ../../wt merge main",
    "eval 'cd ../wt && git merge main'",
    "bash -c 'cd ../wt && git merge main'",
    "bash -c 'git -C ../wt merge main'",
    "git merge main && git -C ../wt merge main",
]


@pytest.mark.parametrize("cmd", _INTO_WORKTREE)
def test_git_merge_after_a_change_into_a_linked_worktree_is_denied(
    cmd: str, repos: Path, linked_worktree: Path
) -> None:
    decision = _decide(cmd, repos / "one")
    assert decision["decision"] == "deny"
    assert "WORKTREE GUARD" in decision["reason"]
    assert str(linked_worktree) in decision["reason"]


@pytest.mark.parametrize("flag", ["--abort", "--continue", "--quit"])
@pytest.mark.parametrize("cmd", _INTO_WORKTREE[:-1])
def test_git_merge_can_be_ended_in_a_linked_worktree(cmd: str, flag: str, repos: Path, linked_worktree: Path) -> None:
    assert _decide(cmd.replace("merge main", f"merge {flag}"), repos / "one") == {"decision": "allow"}


@pytest.mark.parametrize(
    "cmd",
    [
        "git merge main",
        "cd src && git merge main",
        "cd src && cd .. && git merge main",
        "git -C src merge main",
        "git -C src -C .. merge main",
        "env -C src git merge main",
        "git merge main && cd ../wt",
        "git -C ../wt status && git merge main",
        "git -C ../wt merge --abort && git merge main",
        "git -C ../two merge main",
    ],
)
def test_git_merge_in_a_primary_checkout_is_allowed(cmd: str, repos: Path, linked_worktree: Path) -> None:
    assert _decide(cmd, repos / "one") == {"decision": "allow"}


@pytest.mark.parametrize(
    "cmd",
    [
        'cd "$DIR" && git merge main',
        "cd - && git merge main",
        "cd ../new-dir && git merge main",
        'env -C "$DIR" git merge main',
        'git -C "$DIR" merge main',
        "git -C `pwd` merge main",
        "git worktree add ../new-dir && git -C ../new-dir merge main",
    ],
)
def test_git_merge_in_an_unknown_directory_is_denied(cmd: str, repos: Path) -> None:
    decision = _decide(cmd, repos / "one")
    assert decision["decision"] == "deny"
    assert "`git merge` runs" in decision["reason"]
    assert "literal path" in decision["reason"]
    assert "--repo" not in decision["reason"]


@pytest.mark.parametrize("bad_cwd", [None, "", "relative/path", "/nonexistent/antigravity-guard-missing-dir"])
def test_git_merge_with_untrusted_or_omitted_cwd_is_denied(bad_cwd: str | None) -> None:
    payload: dict[str, Any] = {"toolCall": {"name": "run_command", "args": {"CommandLine": "git merge main"}}}
    if bad_cwd is not None:
        payload["cwd"] = bad_cwd
    decision = _eval_payload(payload)
    assert decision["decision"] == "deny"
    assert "`git merge` runs" in decision["reason"]


@pytest.mark.parametrize(
    "cmd",
    [
        "git --git-dir=../wt/.git merge main",
        "git --git-dir ../wt/.git merge main",
        "git --work-tree=../wt merge main",
        "git --work-tree ../wt merge main",
        "GIT_DIR=../wt/.git git merge main",
        "GIT_WORK_TREE=../wt git merge main",
    ],
)
def test_git_merge_with_git_dir_or_work_tree_override_is_denied(cmd: str, repos: Path) -> None:
    decision = _decide(cmd, repos / "one")
    assert decision["decision"] == "deny"
    assert "`git merge` runs" in decision["reason"]


def test_git_dash_c_merge_checks_issue_audits_in_target_repo(repos: Path) -> None:
    reviews = repos / "two" / ".infigraph" / "reviews"
    reviews.mkdir(parents=True)
    (reviews / "issue_99_audit.json").write_text('{"phase": "OPEN"}', encoding="utf-8")
    decision = _decide("git -C ../two merge main", repos / "one")
    assert decision["decision"] == "deny"
    assert "ISSUE MERGE GUARD BLOCKED" in decision["reason"]


def test_git_config_env_flag_is_skipped_when_finding_merge(repos: Path, linked_worktree: Path) -> None:
    decision = _decide("git -C ../wt --config-env foo.bar=ENV merge main", repos / "one")
    assert decision["decision"] == "deny"
    assert "WORKTREE GUARD" in decision["reason"]
