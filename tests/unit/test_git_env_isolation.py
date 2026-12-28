"""#200: `GIT_*` variables inherited from a git hook must not reach the repositories that tests create."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.conftest import clean_git_env


def _init(path: Path, env: dict[str, str] | None = None) -> None:
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True, timeout=15, env=env)


def _snapshot(git_dir: Path) -> dict[str, bytes]:
    return {str(p.relative_to(git_dir)): p.read_bytes() for p in sorted(git_dir.rglob("*")) if p.is_file()}


def _poison(outer: Path) -> dict[str, str]:
    """The variables that git exports to a hook of the repository `outer`."""
    return {"GIT_DIR": str(outer / ".git"), "GIT_INDEX_FILE": str(outer / ".git" / "index")}


@pytest.fixture(scope="module")
def outer_repo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """A throwaway repository whose hook environment surrounds the test (module scope: set before function fixtures)."""
    outer = tmp_path_factory.mktemp("outer")
    _init(outer, clean_git_env())
    with pytest.MonkeyPatch.context() as patcher:
        for name, value in _poison(outer).items():
            patcher.setenv(name, value)
        yield outer


def test_git_with_the_inherited_env_leaves_the_outer_repo_alone(outer_repo: Path, tmp_path: Path) -> None:
    """No `env=` here: this is the call that a test author can forget to protect."""
    before = _snapshot(outer_repo / ".git")
    inner = tmp_path / "inner"
    _init(inner)
    (inner / "a.txt").write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(inner), "add", "a.txt"], check=True, capture_output=True, timeout=15)

    assert (inner / ".git" / "index").is_file()
    assert _snapshot(outer_repo / ".git") == before
    assert [name for name in os.environ if name.startswith("GIT_")] == []


def test_hook_env_does_redirect_an_unprotected_git(tmp_path: Path) -> None:
    """Negative control: with the same variables set, `git init <inner>` re-initializes the outer repository instead."""
    outer, inner = tmp_path / "outer", tmp_path / "inner"
    _init(outer)
    _init(inner, {**os.environ, **_poison(outer)})
    assert not (inner / ".git").exists()


def test_clean_git_env_removes_only_git_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_AUTHOR_NAME", "GIT_CONFIG_COUNT"):
        monkeypatch.setenv(name, "poison")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    env = clean_git_env()
    assert not [name for name in env if name.startswith("GIT_")]
    assert env["GITHUB_REPOSITORY"] == "o/r"
    assert os.environ["GIT_DIR"] == "poison", "a variable that the test sets stays in the process environment"
