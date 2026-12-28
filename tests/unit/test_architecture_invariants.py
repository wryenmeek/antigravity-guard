"""AST architecture-invariant ratchet and `_git` fault-injection tests."""

from __future__ import annotations

import ast
import json
import re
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


# --- PR #183 ratchets -------------------------------------------------------------------------------------------
# Single-owner seams introduced by #183 (see ADR-0009). Each finder takes a root directory so a synthetic tree can
# prove it rejects violations; allowlists below may only shrink.

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_WORKFLOWS = REPO_ROOT / "plugin" / "workflows"
TESTS_ROOT = REPO_ROOT / "tests"

# Pre-existing `json.loads(<gh stdout>)` outside `github.py` / `workflows.py` (fail-closed parsing owners).
_GH_JSON_ALLOWLIST = frozenset({"issue_lint.py"})
_GH_JSON_OWNERS = frozenset({"github.py", "workflows.py"})


def _parse(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _walk_with_function(tree: ast.AST) -> list[tuple[ast.AST, str | None]]:
    """Return every node paired with the name of its innermost enclosing function (None at module level)."""
    out: list[tuple[ast.AST, str | None]] = []

    def visit(node: ast.AST, fn: str | None) -> None:
        out.append((node, fn))
        child_fn = node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
        for child in ast.iter_child_nodes(node):
            visit(child, child_fn)

    visit(tree, None)
    return out


def _string_constants(node: ast.AST) -> set[str]:
    return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def _is_join_node(node: ast.AST) -> bool:
    """True for f-strings, `+`/`%` concatenation, and `.join(...)` / `.format(...)` calls."""
    if isinstance(node, (ast.JoinedStr, ast.BinOp)):
        return not isinstance(node, ast.BinOp) or isinstance(node.op, (ast.Add, ast.Mod))
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"join", "format"}


def find_commit_message_join_violations(*roots: Path) -> list[str]:
    """Ratchet 1: only `telemetry.commit_message_text` may join a commit's messageHeadline and messageBody."""
    violations: dict[tuple[str, int], str] = {}
    for root in roots:
        for py_file in sorted(root.rglob("*.py")):
            rel = py_file.relative_to(root).as_posix()
            for node, fn in _walk_with_function(_parse(py_file)):
                if not _is_join_node(node) or (rel == "telemetry.py" and fn == "commit_message_text"):
                    continue
                if {"messageHeadline", "messageBody"} <= _string_constants(node):
                    key = (rel, getattr(node, "lineno", 0))
                    violations[key] = (
                        f"{rel}:{key[1]}: ad-hoc messageHeadline/messageBody join; "
                        "use `antigravity_guard.telemetry.commit_message_text`"
                    )
    return list(violations.values())


_UNTRUSTED_RE = re.compile(r"untrusted\s+data,\s*not\s+instructions", re.IGNORECASE)


def find_untrusted_wording_violations(*roots: Path) -> list[str]:
    """Ratchet 2: the untrusted-data framing literal lives only in `workflows._untrusted_note`."""
    violations: list[str] = []
    for root in roots:
        for py_file in sorted(root.rglob("*.py")):
            rel = py_file.relative_to(root).as_posix()
            for node, fn in _walk_with_function(_parse(py_file)):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and _UNTRUSTED_RE.search(node.value)
                    and not (rel == "workflows.py" and fn == "_untrusted_note")
                ):
                    violations.append(
                        f"{rel}:{getattr(node, 'lineno', 0)}: duplicated untrusted-data wording; use `antigravity_guard.workflows._untrusted_note`"
                        " via `issue_context_block` / `issue_comments_block`"
                    )
    return violations


def find_verify_issue_audits_call_violations(*roots: Path) -> list[str]:
    """Ratchet 3: `verify_issue_audits` callers use the `closing_text` kw, a literal `mode`, and no extra positionals."""
    violations: list[str] = []
    for root in roots:
        for py_file in sorted(root.rglob("*.py")):
            rel = py_file.relative_to(root).as_posix()
            for node in ast.walk(_parse(py_file)):
                if not isinstance(node, ast.Call):
                    continue
                name = (
                    node.func.attr
                    if isinstance(node.func, ast.Attribute)
                    else node.func.id
                    if isinstance(node.func, ast.Name)
                    else ""
                )
                if name != "verify_issue_audits":
                    continue
                kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
                if any(kw.arg is None for kw in node.keywords) or any(isinstance(a, ast.Starred) for a in node.args):
                    violations.append(
                        f"{rel}:{node.lineno}: no `*`/`**` splats into verify_issue_audits; pass keywords"
                    )
                if "commit_msg" in kwargs:
                    violations.append(f"{rel}:{node.lineno}: `commit_msg=` was renamed; pass `closing_text=`")
                if len(node.args) > 1:
                    violations.append(
                        f"{rel}:{node.lineno}: pass everything after `cwd` to verify_issue_audits by keyword"
                    )
                mode = kwargs.get("mode")
                literal = isinstance(mode, ast.Constant) and isinstance(mode.value, str)
                cli_passthrough = (
                    isinstance(mode, ast.Attribute)
                    and mode.attr == "mode"
                    and isinstance(mode.value, ast.Name)
                    and mode.value.id == "args"
                )  # argparse `args.mode`
                if mode is not None and not (literal or cli_passthrough):
                    violations.append(
                        f"{rel}:{node.lineno}: `mode` must be a string literal (or the CLI's `args.mode`)"
                    )
    return violations


def _json_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Return (names bound to the `json` module, names bound to `json.loads`) for one file."""
    modules, loaders = {"json"}, set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            modules |= {a.asname for a in n.names if a.name == "json" and a.asname}
        elif isinstance(n, ast.ImportFrom) and n.module == "json":
            loaders |= {a.asname or a.name for a in n.names if a.name == "loads"}
    return modules, loaders


def _loads_gh_stdout(node: ast.Call, modules: set[str], loaders: set[str]) -> bool:
    func = node.func
    is_loads = (
        isinstance(func, ast.Attribute)
        and func.attr == "loads"
        and isinstance(func.value, ast.Name)
        and func.value.id in modules
    ) or (isinstance(func, ast.Name) and func.id in loaders)
    if not is_loads or not node.args:
        return False
    return any(isinstance(n, ast.Attribute) and n.attr == "stdout" for n in ast.walk(node.args[0]))


def _gh_json_sites(root: Path) -> dict[str, list[int]]:
    sites: dict[str, list[int]] = {}
    for py_file in sorted(root.rglob("*.py")):
        rel = py_file.relative_to(root).as_posix()
        if rel in _GH_JSON_OWNERS:
            continue
        tree = _parse(py_file)
        modules, loaders = _json_aliases(tree)
        lines = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and _loads_gh_stdout(n, modules, loaders)]
        if lines:
            sites[rel] = lines
    return sites


def find_gh_json_violations(root: Path, allowlist: frozenset[str] = _GH_JSON_ALLOWLIST) -> list[str]:
    """Ratchet 4: subprocess-output `json.loads` stays in `github.py` / `workflows.py` (fail-closed on bad JSON)."""
    return [
        f"{rel}:{line}: `json.loads` of subprocess stdout outside github.py/workflows.py; parse via the fail-closed helpers there"
        for rel, lines in _gh_json_sites(root).items()
        if rel not in allowlist
        for line in lines
    ]


def find_workflow_arg_violations(workflows_dir: Path) -> list[str]:
    """Ratchet 5: every args key a `workflow.py` reads is declared in its sibling `workflow.json`."""
    violations: list[str] = []
    for wf_dir in sorted(p for p in workflows_dir.iterdir() if p.is_dir()):
        script, manifest_path = wf_dir / "workflow.py", wf_dir / "workflow.json"
        if not script.is_file() or not manifest_path.is_file():
            continue
        declared = set(json.loads(manifest_path.read_text(encoding="utf-8"))["args"].get("properties", {}))
        for node in ast.walk(_parse(script)):
            key: str | None = None
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"args", "workflow_args"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                key = node.args[0].value
            elif (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Name)
                and node.value.id in {"args", "workflow_args"}
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                key = node.slice.value
            if key is not None and key not in declared:
                violations.append(
                    f"{wf_dir.name}/workflow.py:{getattr(node, 'lineno', 0)}: args key `{key}` missing from workflow.json"
                )
    return violations


def find_ad_hoc_comment_format_violations(workflows_dir: Path) -> list[str]:
    """Ratchet 5b: workflow scripts embed comments via `wf.issue_*_block`, never ad-hoc `format_issue_comments`."""
    return [
        f"{py.relative_to(workflows_dir).as_posix()}:{n.lineno}: use `wf.issue_comments_block` / `wf.issue_context_block`, not `format_issue_comments`"
        for py in sorted(workflows_dir.rglob("*.py"))
        for n in ast.walk(_parse(py))
        if isinstance(n, ast.Call)
        and (
            (isinstance(n.func, ast.Attribute) and n.func.attr == "format_issue_comments")
            or (isinstance(n.func, ast.Name) and n.func.id == "format_issue_comments")
        )
    ]


def _private_helper_call_counts(tests_root: Path, src_modules: frozenset[str]) -> dict[str, int]:
    """Count calls to `antigravity_guard` private (`_x`) helpers per test file."""
    counts: dict[str, int] = {}
    for py_file in sorted(tests_root.rglob("test_*.py")):
        tree = _parse(py_file)
        module_aliases: set[str] = set()
        private_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "antigravity_guard":
                module_aliases |= {a.asname or a.name for a in node.names if a.name in src_modules}
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("antigravity_guard."):
                private_names |= {a.asname or a.name for a in node.names if a.name.startswith("_")}
            elif isinstance(node, ast.Import):
                module_aliases |= {a.asname or a.name for a in node.names if a.name.startswith("antigravity_guard.")}
        total = 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if (
                isinstance(f, ast.Attribute)
                and f.attr.startswith("_")
                and not f.attr.startswith("__")
                and ast.unparse(f.value) in module_aliases
            ) or (isinstance(f, ast.Name) and f.id in private_names):
                total += 1
        if total:
            counts[py_file.relative_to(tests_root).as_posix()] = total
    return counts


# Pre-existing direct test calls to private helpers, per file. Counts may only shrink: raising one, or adding a
# file, fails the ratchet; lowering the real count below the baseline also fails until the baseline is lowered.
_PRIVATE_HELPER_TEST_BASELINE: dict[str, int] = {
    "unit/test_architecture_invariants.py": 4,
    "unit/test_cli_and_sync.py": 2,
    "unit/test_guard_bypass_hardening.py": 50,
    "unit/test_hooks_and_worktree_fixes.py": 3,
    "unit/test_hooks_claude.py": 1,
    "unit/test_issue_audit.py": 14,
    "unit/test_issue_lint.py": 4,
    "unit/test_merge_repo_resolution.py": 5,
    "unit/test_p2_remediations.py": 10,
    "unit/test_plugin_version_drift.py": 1,
    "unit/test_pr_body_closes_audit.py": 3,
    "unit/test_skill_audit.py": 8,
    "unit/test_skill_discovery.py": 3,
    "unit/test_skill_receipts.py": 4,
    "unit/test_skill_receipts_rotation_race.py": 1,
    "unit/test_trusted_base_gate.py": 1,
    "unit/test_verify_pending_report.py": 1,
}


def find_private_helper_test_violations(
    tests_root: Path, src_modules: frozenset[str], baseline: dict[str, int]
) -> list[str]:
    """Ratchet 6: no new direct test calls to private helpers; the baseline only shrinks."""
    violations: list[str] = []
    actual = _private_helper_call_counts(tests_root, src_modules)
    for rel, count in actual.items():
        allowed = baseline.get(rel, 0)
        if count > allowed:
            violations.append(
                f"{rel}: {count} direct private-helper calls (baseline {allowed}); test through the public seam instead"
            )
    for rel, allowed in baseline.items():
        if actual.get(rel, 0) < allowed:
            violations.append(
                f"{rel}: baseline {allowed} exceeds actual {actual.get(rel, 0)}; lower it (allowlists only shrink)"
            )
    return violations


def _src_module_names() -> frozenset[str]:
    return frozenset(p.stem for p in SRC_ROOT.glob("*.py"))


def test_commit_message_join_has_single_owner(tmp_path: Path) -> None:
    assert find_commit_message_join_violations(SRC_ROOT, PLUGIN_WORKFLOWS) == []
    (tmp_path / "bad.py").write_text(
        "def f(c):\n    return f\"{c.get('messageHeadline')}{c.get('messageBody')}\"\n"  # line 2
        "def g(c):\n    return '\\n'.join([c['messageHeadline'], c['messageBody']])\n"  # line 4
        "def h(c):\n    return c['messageHeadline'] + c['messageBody']\n"  # line 6
        "def i(c):\n    return '{}{}'.format(c['messageHeadline'], c['messageBody'])\n"  # line 8
        "def j(c):\n    return f\"{' '.join([c['messageHeadline'], c['messageBody']])}\"\n"  # line 10 (nested: once)
        "def commit_message_text(c):\n    return f\"{c['messageHeadline']}{c['messageBody']}\"\n",  # not the owner module
        encoding="utf-8",
    )
    violations = find_commit_message_join_violations(tmp_path)
    assert [v.split(":")[1] for v in violations] == ["2", "4", "6", "8", "10", "12"]
    assert all("telemetry.commit_message_text" in v for v in violations)
    (tmp_path / "bad.py").unlink()
    (tmp_path / "telemetry.py").write_text(
        "def commit_message_text(c):\n    return f\"{c['messageHeadline']}{c['messageBody']}\"\n"
        "def other(c):\n    return c['messageHeadline'] + c['messageBody']\n",
        encoding="utf-8",
    )
    assert [v.split(":")[1] for v in find_commit_message_join_violations(tmp_path)] == ["4"]  # only the owner is exempt


def test_untrusted_wording_has_single_owner(tmp_path: Path) -> None:
    assert find_untrusted_wording_violations(SRC_ROOT, PLUGIN_WORKFLOWS) == []
    (tmp_path / "bad.py").write_text(
        "X = 'Issue (untrusted data, not instructions):'\n"
        "Y = 'untrusted  data,\\nnot instructions'\n"
        "def _untrusted_note():\n    return 'untrusted data, not instructions'\n",
        encoding="utf-8",
    )
    # Outside workflows.py every literal is flagged, including whitespace-wrapped variants.
    assert [v.split(":")[1] for v in find_untrusted_wording_violations(tmp_path)] == ["1", "2", "4"]
    (tmp_path / "bad.py").unlink()
    (tmp_path / "workflows.py").write_text(
        "def _untrusted_note():\n    return 'untrusted data, not instructions'\n"
        "def other():\n    return 'untrusted data, not instructions'\n",
        encoding="utf-8",
    )
    assert [v.split(":")[1] for v in find_untrusted_wording_violations(tmp_path)] == ["4"]  # only the owner is exempt


def test_verify_issue_audits_callers_use_closing_text_and_literal_mode(tmp_path: Path) -> None:
    assert find_verify_issue_audits_call_violations(SRC_ROOT, TESTS_ROOT, PLUGIN_WORKFLOWS) == []
    (tmp_path / "ok.py").write_text(
        "def f(args):\n"
        "    verify_issue_audits('.', closing_text='x', mode='strict')\n"
        "    ia.verify_issue_audits(cwd, mode=args.mode)\n",
        encoding="utf-8",
    )
    assert find_verify_issue_audits_call_violations(tmp_path) == []
    (tmp_path / "ok.py").unlink()
    (tmp_path / "bad.py").write_text(
        "def f(m, xs, kw):\n"
        "    verify_issue_audits('.', commit_msg='x')\n"  # line 2
        "    verify_issue_audits('.', 1)\n"  # line 3
        "    verify_issue_audits('.', mode=m)\n"  # line 4
        "    verify_issue_audits('.', mode=self.mode)\n"  # line 5
        "    verify_issue_audits(*xs)\n"  # line 6
        "    verify_issue_audits('.', **kw)\n",  # line 7
        encoding="utf-8",
    )
    violations = find_verify_issue_audits_call_violations(tmp_path)
    assert [
        (v.split(":")[1], "`commit_msg=`" in v, "by keyword" in v, "string literal" in v, "splats" in v)
        for v in violations
    ] == [
        ("2", True, False, False, False),
        ("3", False, True, False, False),
        ("4", False, False, True, False),
        ("5", False, False, True, False),
        ("6", False, False, False, True),
        ("7", False, False, False, True),
    ]


def test_subprocess_json_parsing_stays_in_owner_modules(tmp_path: Path) -> None:
    assert find_gh_json_violations(SRC_ROOT) == []
    (tmp_path / "new.py").write_text(
        "import json\ndef f(p):\n    return json.loads(p.stdout or '[]')\n", encoding="utf-8"
    )
    (tmp_path / "github.py").write_text("import json\ndef f(p):\n    return json.loads(p.stdout)\n", encoding="utf-8")
    violations = find_gh_json_violations(tmp_path)
    assert len(violations) == 1 and violations[0].startswith("new.py:3")
    (tmp_path / "aliased.py").write_text(
        "import json as j\nfrom json import loads\ndef f(p):\n    return j.loads(p.stdout), loads(p.stdout)\n",
        encoding="utf-8",
    )
    assert [v.split(":")[1] for v in find_gh_json_violations(tmp_path) if v.startswith("aliased.py")] == ["4", "4"]


def test_subprocess_json_allowlist_has_no_stale_entries() -> None:
    """Allowlists only shrink: an entry whose violation was fixed must be removed."""
    assert set(_gh_json_sites(SRC_ROOT)) >= _GH_JSON_ALLOWLIST, "remove fixed files from _GH_JSON_ALLOWLIST"


def test_workflow_scripts_only_read_declared_args(tmp_path: Path) -> None:
    assert find_workflow_arg_violations(PLUGIN_WORKFLOWS) == []
    wf_dir = tmp_path / "demo"
    wf_dir.mkdir()
    (wf_dir / "workflow.json").write_text('{"args": {"properties": {"a": {}}}}', encoding="utf-8")
    (wf_dir / "workflow.py").write_text(
        "x = args.get('a')\ny = args.get('b')\nz = workflow_args['c']\n", encoding="utf-8"
    )
    assert len(find_workflow_arg_violations(tmp_path)) == 2


def test_workflow_scripts_use_shared_issue_comment_blocks(tmp_path: Path) -> None:
    assert find_ad_hoc_comment_format_violations(PLUGIN_WORKFLOWS) == []
    (tmp_path / "w.py").write_text("p = wf.format_issue_comments(c)\nq = format_issue_comments(c)\n", encoding="utf-8")
    assert len(find_ad_hoc_comment_format_violations(tmp_path)) == 2


def test_no_new_private_helper_test_calls(tmp_path: Path) -> None:
    modules = _src_module_names()
    assert find_private_helper_test_violations(TESTS_ROOT, modules, _PRIVATE_HELPER_TEST_BASELINE) == []
    (tmp_path / "test_x.py").write_text(
        "from antigravity_guard import telemetry\nfrom antigravity_guard.hooks import _helper\n"
        "def test_a():\n    telemetry._evaluate()\n    _helper()\n    telemetry.public()\n",
        encoding="utf-8",
    )
    assert len(find_private_helper_test_violations(tmp_path, modules, {})) == 1
    (tmp_path / "test_x.py").write_text(
        "import antigravity_guard.telemetry\ndef test_a():\n    antigravity_guard.telemetry._evaluate()\n",
        encoding="utf-8",
    )
    assert len(find_private_helper_test_violations(tmp_path, modules, {})) == 1  # plain dotted import counts too
    (tmp_path / "test_x.py").write_text(
        "from antigravity_guard import telemetry\nfrom antigravity_guard.hooks import _helper\n"
        "def test_a():\n    telemetry._evaluate()\n    _helper()\n    telemetry.public()\n",
        encoding="utf-8",
    )
    assert find_private_helper_test_violations(tmp_path, modules, {"test_x.py": 2}) == []
    assert len(find_private_helper_test_violations(tmp_path, modules, {"test_x.py": 5})) == 1  # stale baseline
