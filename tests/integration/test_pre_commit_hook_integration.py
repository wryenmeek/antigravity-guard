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
        self.stub_dir = root / "bin"
        self.stub_dir.mkdir()
        stub = self.stub_dir / "uv"
        stub.write_text(STUB_UV, encoding="utf-8")
        stub.chmod(0o755)
        self.env = clean_git_env()
        self.env.update(PATH=f"{self.stub_dir}:{self.env['PATH']}", UV_STUB_LOG=str(self.log))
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


FULL_PYTEST = "pytest -q --cov=antigravity_guard --cov-fail-under=90"
MARKDOWN_PYTEST = (
    "pytest -q tests/unit/test_architecture_invariants.py tests/unit/test_cli_doc_parity.py"
    " tests/unit/test_release_workflow.py"
)


def test_markdown_tests_named_by_the_hook_exist() -> None:
    paths = MARKDOWN_PYTEST.split()[2:]
    assert [rel for rel in paths if not (HOOK.parents[1] / rel).is_file()] == []


def _tools(repo: HookRepo) -> list[str]:
    return [args.removeprefix("run --locked ") for _, args in repo.calls()]


def _pytest_call(repo: HookRepo) -> str:
    (call,) = [args for args in _tools(repo) if args.startswith("pytest ")]
    return call


def test_markdown_commit_runs_only_the_markdown_tests_and_every_other_check(hook_repo: HookRepo) -> None:
    hook_repo.write("README.md", "# Changed\n")
    hook_repo.write("commands/new command.md", "text\n")
    hook_repo.write("docs/adr/0099-caf\u00e9.md", "text\n")
    hook_repo.git("add", "-A")
    hook_repo.git("commit", "-q", "-m", "docs: change text")

    *checks, validate = _tools(hook_repo)
    assert checks == ["ruff check .", "ruff format --check .", "ty check", "actionlint", MARKDOWN_PYTEST]
    assert validate.startswith("antigravity-guard validate-plugin --strict")


@pytest.mark.parametrize(
    "path",
    [
        "src/antigravity_guard/notes.md",
        "tests/fixtures/sample.md",
        "plugin/skills/antigravity-guard/SKILL.md",
        "pyproject.toml",
        "action.yml",
        "docs/diagram.svg",
        "docs/markdown",
        ".githooks/pre-commit",
    ],
)
def test_any_other_path_beside_markdown_runs_the_full_suite(hook_repo: HookRepo, path: str) -> None:
    hook_repo.write("README.md", "# Changed\n")
    hook_repo.write(path, "text\n")
    hook_repo.git("add", "-A")
    hook_repo.git("commit", "-q", "-m", "docs: change text")
    assert _pytest_call(hook_repo) == FULL_PYTEST


@pytest.mark.parametrize(
    "change",
    [("rm", "-q", "extra.md"), ("mv", "extra.md", "renamed.md"), ("mv", "tool.py", "tool.md")],
    ids=["deletion", "rename", "rename-from-code"],
)
def test_deletions_and_renames_run_the_full_suite(hook_repo: HookRepo, change: tuple[str, ...]) -> None:
    hook_repo.write("extra.md", "one\ntwo\nthree\n")
    hook_repo.write("tool.py", "one = 1\ntwo = 2\n")
    hook_repo.git("add", "-A")
    hook_repo.git("commit", "-q", "--no-verify", "-m", "docs: add files")
    hook_repo.git(*change)
    hook_repo.git("commit", "-q", "-m", "docs: move text")
    assert _pytest_call(hook_repo) == FULL_PYTEST


def test_empty_staged_list_runs_the_full_suite(hook_repo: HookRepo) -> None:
    hook_repo.git("commit", "-q", "--allow-empty", "-m", "docs: nothing")
    assert _pytest_call(hook_repo) == FULL_PYTEST


@pytest.mark.parametrize("partial_output", ["", r"M\0README.md\0"], ids=["no-output", "partial-output"])
def test_unreadable_staged_list_runs_the_full_suite(hook_repo: HookRepo, partial_output: str) -> None:
    """A `git diff-index` that fails, even after it listed a Markdown file, does not count as a Markdown commit."""
    real_git = shutil.which("git")
    stub = hook_repo.stub_dir / "git"
    stub.write_text(
        f"#!/usr/bin/env bash\n[[ \"$1\" == diff-index ]] && {{ printf '{partial_output}'; exit 128; }}\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    hook_repo.write("README.md", "# Changed\n")
    hook_repo.git("add", "-A")
    subprocess.run(
        ["bash", str(HOOK)], cwd=hook_repo.repo, env=hook_repo.env, check=True, capture_output=True, timeout=30
    )
    assert _pytest_call(hook_repo) == FULL_PYTEST
