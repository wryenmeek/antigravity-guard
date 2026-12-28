"""Run the repository's pre-commit hook through real commits in a disposable repository, with a stub `uv`."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import clean_git_env

HOOK = Path(__file__).resolve().parents[2] / ".githooks" / "pre-commit"

# Logs each call as `<GIT_* variable names, comma-separated>|<arguments>`.
STUB_UV = """#!/usr/bin/env bash
printf '%s|%s\\n' "$(compgen -e GIT_ | paste -sd, -)" "$*" >> "${UV_STUB_LOG}"
"""


class HookRepo:
    """A disposable repository with the real hook installed and a stub `uv` first on PATH."""

    def __init__(self, root: Path) -> None:
        self.repo, self.log = root / "repo", root / "uv.log"
        stub = root / "bin" / "uv"
        stub.parent.mkdir()
        stub.write_text(STUB_UV, encoding="utf-8")
        stub.chmod(0o755)
        self.env = clean_git_env()
        self.env.update(PATH=f"{stub.parent}:{self.env['PATH']}", UV_STUB_LOG=str(self.log))
        hooks = root / "hooks"
        hooks.mkdir()
        shutil.copy2(HOOK, hooks / "pre-commit")
        self.repo.mkdir()
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.name", "Test Agent")
        self.git("config", "user.email", "test@example.com")
        self.write("README.md", "# Demo\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "docs: base")
        self.git("config", "core.hooksPath", str(hooks))

    def git(self, *args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True, timeout=30
        )
        return res.stdout.strip()

    def write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def calls(self) -> list[tuple[str, str]]:
        """`(GIT_* names, arguments)` of every stub `uv` call so far."""
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [(names, args) for names, _, args in (line.partition("|") for line in lines)]


@pytest.fixture
def hook_repo(tmp_path: Path) -> HookRepo:
    return HookRepo(tmp_path)


def test_hook_drops_git_variables_before_it_runs_a_tool(hook_repo: HookRepo) -> None:
    """`git commit -a` gives the hook a temporary GIT_INDEX_FILE: the staged list uses it, the tools do not get it."""
    hook_repo.write("mod.py", "x = 1\n")
    hook_repo.git("add", "mod.py")
    hook_repo.git("commit", "-q", "--no-verify", "-m", "feat: add mod")
    hook_repo.write("mod.py", "x = 2\n")
    hook_repo.git("commit", "-q", "-a", "-m", "feat: change mod")

    calls = hook_repo.calls()
    assert "run --locked python -m py_compile mod.py" in [args for _, args in calls]
    assert any(args.startswith("run --locked pytest ") for _, args in calls)
    assert {names for names, _ in calls} == {""}
