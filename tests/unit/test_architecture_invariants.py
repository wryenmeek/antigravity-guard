"""AST architecture-invariant ratchet and `_git` fault-injection tests."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import _git

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "antigravity_guard"

# Pre-existing `_cli_mod` helpers tracked under issue #55 until consolidated.
_CLI_MOD_ALLOWLIST = frozenset({"github.py", "hooks.py", "telemetry.py", "workflows.py"})

# Pre-existing modules with direct `subprocess.run(["gh", ...])` calls; new modules and
# any allowlisted file modified on the current branch must migrate to `antigravity_guard.github.run_gh`.
_GH_SUBPROCESS_ALLOWLIST = frozenset({"github.py", "issue_lint.py", "telemetry.py"})


def _is_subprocess_call(node: ast.Call, binary: str) -> bool:
    """Return True if `node` is `subprocess.run([binary, ...])`."""
    func = node.func
    is_subproc_run = (
        isinstance(func, ast.Attribute)
        and func.attr == "run"
        and isinstance(func.value, ast.Name)
        and func.value.id == "subprocess"
    )
    if not is_subproc_run or not node.args:
        return False
    first_arg = node.args[0]
    if isinstance(first_arg, (ast.List, ast.Tuple)) and first_arg.elts:
        head = first_arg.elts[0]
        return isinstance(head, ast.Constant) and head.value == binary
    return False


def _is_git_subprocess_call(node: ast.Call) -> bool:
    """Return True if `node` is `subprocess.run(["git", ...])`."""
    return _is_subprocess_call(node, "git")


def _is_gh_subprocess_call(node: ast.Call) -> bool:
    """Return True if `node` is `subprocess.run(["gh", ...])`."""
    return _is_subprocess_call(node, "gh")


def find_architecture_violations(src_dir: Path) -> list[str]:
    """Scan `src_dir` for raw git/gh subprocess calls and duplicate git/cli wrappers."""
    violations: list[str] = []
    for py_file in sorted(src_dir.rglob("*.py")):
        rel = py_file.relative_to(src_dir).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in {"_run_git", "_clean_env"} and rel != "_git.py":
                violations.append(
                    f"{rel}:{node.lineno}: duplicate `{node.name}` definition; use `antigravity_guard._git.run_git` / `clean_env`"
                )
            elif isinstance(node, ast.FunctionDef) and node.name == "_cli_mod" and rel not in _CLI_MOD_ALLOWLIST:
                violations.append(f"{rel}:{node.lineno}: duplicate `_cli_mod` definition outside allowlist")
            elif isinstance(node, ast.Call) and rel != "_git.py" and _is_git_subprocess_call(node):
                violations.append(
                    f"{rel}:{node.lineno}: raw `subprocess.run(['git', ...])` call; use `antigravity_guard._git.run_git`"
                )
            elif isinstance(node, ast.Call) and rel not in _GH_SUBPROCESS_ALLOWLIST and _is_gh_subprocess_call(node):
                violations.append(
                    f"{rel}:{node.lineno}: raw `subprocess.run(['gh', ...])` call outside allowlist; use `antigravity_guard.github`"
                )
    return violations


def test_architecture_invariants_pass_on_repo() -> None:
    """The refactored codebase has zero git-boundary or duplicate-wrapper violations."""
    assert find_architecture_violations(SRC_ROOT) == []


def test_architecture_invariants_reject_synthetic_violations(tmp_path: Path) -> None:
    """Synthetic raw git subprocess calls and duplicate `_run_git`/`_clean_env` fail with `antigravity_guard._git.run_git`."""
    bad_mod = tmp_path / "bad_caller.py"
    bad_mod.write_text(
        "import subprocess\n"
        "def _clean_env():\n"
        "    return {}\n"
        "def _run_git():\n"
        "    return subprocess.run(['git', 'status'])\n",
        encoding="utf-8",
    )
    violations = find_architecture_violations(tmp_path)
    assert len(violations) == 3
    assert all("antigravity_guard._git.run_git" in msg for msg in violations)


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired(cmd=["git"], timeout=5), OSError("git missing")])
def test_run_git_returns_none_on_timeout_or_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    """`_git.run_git` returns `None` cleanly on TimeoutExpired/OSError and strips hook env vars."""
    for var in _git.GIT_HOOK_ENV_VARS:
        monkeypatch.setenv(var, "/tmp/poison")

    captured_env: dict[Any, Any] = {}

    def _fake_run(*_args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal captured_env
        env = kwargs.get("env")
        assert isinstance(env, dict)
        captured_env = env
        raise exc

    with patch.object(subprocess, "run", side_effect=_fake_run):
        res = _git.run_git(tmp_path, "status", timeout=5)

    assert res is None
    assert not any(var in captured_env for var in _git.GIT_HOOK_ENV_VARS)


def test_ledger_dirty_check_fails_closed_when_git_unavailable(tmp_path: Path) -> None:
    """A git timeout/OSError (`run_git` -> None) treats the ledger as changed instead of clean."""
    from antigravity_guard import issue_audit

    ledger = tmp_path / ".infigraph" / "reviews" / "issue_1_audit.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("{}", encoding="utf-8")
    with patch.object(_git, "run_git", return_value=None):
        assert issue_audit._is_ledger_dirty_or_branch_changed(tmp_path, ledger) is True


def test_ledger_dirty_check_fails_closed_on_nonzero_git_status(tmp_path: Path) -> None:
    """A non-zero `git status` exit treats the ledger as changed instead of clean."""
    from antigravity_guard import issue_audit

    ledger = tmp_path / ".infigraph" / "reviews" / "issue_1_audit.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("{}", encoding="utf-8")
    failed = subprocess.CompletedProcess(["git"], 128, "", "fatal: not a git repository")
    with patch.object(_git, "run_git", return_value=failed):
        assert issue_audit._is_ledger_dirty_or_branch_changed(tmp_path, ledger) is True


def test_session_commit_files_returns_none_when_git_unavailable(tmp_path: Path) -> None:
    """`_session_commit_files` reports unknown state (None) rather than "no commits" when git fails."""
    from antigravity_guard import issue_audit

    with patch.object(_git, "run_git", return_value=None):
        assert issue_audit._session_commit_files(tmp_path, "00000000-0000-4000-8000-000000000000") is None


def test_workflows_run_git_cmd_raises_on_timeout_or_oserror(tmp_path: Path) -> None:
    """`workflows._run_git_cmd` surfaces a git timeout/OSError instead of faking a non-zero exit."""
    from antigravity_guard import workflows

    with patch.object(_git, "run_git", return_value=None), pytest.raises(RuntimeError, match="could not run"):
        workflows._run_git_cmd(tmp_path, "worktree", "add", timeout_sec=5)


def test_architecture_invariants_reject_synthetic_gh_subprocess(tmp_path: Path) -> None:
    """Raw `subprocess.run(['gh', ...])` outside the allowlist is flagged."""
    bad_mod = tmp_path / "new_gh_caller.py"
    bad_mod.write_text(
        "import subprocess\ndef fetch():\n    return subprocess.run(['gh', 'pr', 'view', '1'])\n",
        encoding="utf-8",
    )
    violations = find_architecture_violations(tmp_path)
    assert len(violations) == 1
    assert "antigravity_guard.github" in violations[0]


def test_github_get_pr_body_fails_closed_on_faults() -> None:
    """`github.get_pr_body` raises on timeout, non-zero exit, or missing binary."""
    from antigravity_guard import github

    with (
        patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "boom")),
        pytest.raises(RuntimeError, match="Failed to fetch PR #169 body"),
    ):
        github.get_pr_body(169, "o/r")
    with (
        patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["gh"], timeout=5)),
        pytest.raises(RuntimeError, match="timed out"),
    ):
        github.get_pr_body(169, "o/r", timeout=5)


def test_bundled_issue_implement_workflow_avoids_raw_gh_calls() -> None:
    """The bundled `issue-implement` workflow delegates GitHub calls to shared helpers."""
    wf_path = Path(__file__).resolve().parents[2] / "plugin" / "workflows" / "issue-implement" / "workflow.py"
    source = wf_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(wf_path))
    raw_gh = [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Call) and _is_gh_subprocess_call(node)]
    assert raw_gh == [], f"Raw subprocess.run(['gh', ...]) in {wf_path.name} at lines {raw_gh}"


def test_modified_files_have_no_raw_gh_subprocess_calls() -> None:
    """Any `src/antigravity_guard/` file edited relative to `origin/main` must not retain raw `gh` calls."""
    repo_root = Path(__file__).resolve().parents[2]
    diff_res = _git.run_git(repo_root, "diff", "--name-only", "origin/main...HEAD", timeout=10)
    if diff_res is None or diff_res.returncode != 0:
        return
    violations: list[str] = []
    for raw_path in diff_res.stdout.splitlines():
        path = raw_path.strip()
        if not path.startswith("src/antigravity_guard/") or not path.endswith(".py"):
            continue
        rel = Path(path).relative_to("src/antigravity_guard").as_posix()
        if rel == "github.py":
            continue
        full_path = repo_root / path
        if not full_path.exists():
            continue
        tree = ast.parse(full_path.read_text(encoding="utf-8"), filename=str(full_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _is_gh_subprocess_call(node):
                violations.append(
                    f"{rel}:{node.lineno}: modified file contains raw `subprocess.run(['gh', ...])`; migrate to `github.run_gh`"
                )
    assert violations == [], "\n".join(violations)


def test_workflow_specs_and_commands_stay_in_sync() -> None:
    """Every `WorkflowSpec.phase_specs` ID belongs to `spec.phases` and `commands/*.md` matches `WORKFLOW_SPECS`."""
    from antigravity_guard.workflow_engine import WORKFLOW_SPECS

    repo_root = Path(__file__).resolve().parents[2]
    for workflow_id, spec in WORKFLOW_SPECS.items():
        phase_ids = {phase.id for phase in spec.phase_specs}
        assert phase_ids <= set(spec.phases), f"{workflow_id}: phase_specs {phase_ids} not subset of {spec.phases}"
    command_ids = {p.stem for p in (repo_root / "commands").glob("*.md")}
    assert command_ids == set(WORKFLOW_SPECS), f"commands/ {command_ids} != WORKFLOW_SPECS {set(WORKFLOW_SPECS)}"
