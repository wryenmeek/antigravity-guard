"""Each merge in a command must be checked against the repository that the merge itself acts on."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard import hooks


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Checkouts `one` (o/one), `one-clone` (o/one), `two` (o/two), `no-remote`, and a plain directory `plain`."""
    import os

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


def _decide(cmd: str, cwd: Path) -> dict[str, Any]:
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}, "cwd": str(cwd)}
    return hooks._evaluate_pre_tool_payload(payload)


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
    decision = hooks._evaluate_pre_tool_payload(payload)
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
