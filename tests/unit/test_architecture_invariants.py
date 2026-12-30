"""AST architecture ratchets (ADR-0009, ADR-0013) and `_git` fault-injection tests.

The finders live in `architecture_ratchets.py`. Each ratchet has a `..._clean_on_repo` test over the real tree and a
`..._flags_synthetic` test that proves the finder rejects violations (asserting line numbers and messages) and accepts
the allowed shapes, using a `tmp_path` tree and explicit budgets (never the real ones).
"""

from __future__ import annotations

import graphlib
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import _git
from tests.unit import architecture_ratchets as ar


def _lines(violations: list[str]) -> list[int]:
    """The line number of each `rel/path.py:LINE: message` violation."""
    return [int(v.split(":")[1]) for v in violations]


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --- git / gh subprocess and duplicate helpers ---------------------------------------------------------------------


def test_git_gh_and_duplicate_helpers_clean_on_repo() -> None:
    assert ar.find_architecture_violations(ar.SRC_ROOT, ar.PLUGIN_WORKFLOWS) == []


def test_git_gh_and_duplicate_helpers_flags_synthetic(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "bad_caller.py",
        "import subprocess\n"
        "def _clean_env():\n"  # 2
        "    return {}\n"
        "def _run_git():\n"  # 4
        "    return subprocess.run(['git', 'status'])\n"  # 5
        "def _cli_mod():\n"  # 6
        "    return None\n"
        "def fetch():\n"
        "    return subprocess.run(['gh', 'pr', 'view', '1'])\n",  # 9
    )
    violations = ar.find_architecture_violations(tmp_path, cli_mod_budget={}, gh_budget={})
    assert sorted(_lines(violations)) == [2, 4, 5, 6, 9]
    joined = "\n".join(violations)
    assert "antigravity_guard._git.run_git" in joined
    assert "antigravity_guard.github.run_gh" in joined


def test_git_gh_and_duplicate_helpers_allow_owner_and_budget(tmp_path: Path) -> None:
    _write(tmp_path, "_git.py", "import subprocess\ndef _run_git():\n    return subprocess.run(['git', 'x'])\n")
    _write(
        tmp_path,
        "github.py",
        "import subprocess\ndef run_gh():\n    cmd = ['gh', 'x']\n    return subprocess.run(cmd)\n",
    )
    _write(tmp_path, "c.py", "def _cli_mod():\n    return None\n")
    _write(tmp_path, "g.py", "import subprocess\nsubprocess.run(['gh', 'x'])\n")
    assert ar.find_architecture_violations(tmp_path, cli_mod_budget={"c.py": 1}, gh_budget={"g.py": 1}) == []


def test_git_gh_subprocess_flags_local_argv_variables_and_second_root(tmp_path: Path) -> None:
    src, plugin = tmp_path / "src", tmp_path / "plugin"
    _write(
        src,
        "var_calls.py",
        "import subprocess as sp\n"
        "from subprocess import run as r\n"
        "if True:\n"
        "    MOD_CMD = ['gh', 'auth', 'status']\n"
        "def a():\n"
        "    cmd = ['gh', 'pr', 'view']\n"
        "    cmd.append('--json')\n"
        "    return sp.run(cmd)\n"  # 8: gh (aliased module)
        "def b():\n"
        "    cmd: list[str] = ['git', 'status']\n"
        "    return sp.Popen(args=cmd)\n"  # 11: git
        "def c():\n"
        "    base = ['gh', 'issue']\n"
        "    full = [*base, 'list']\n"
        "    return r(full)\n"  # 15: gh (aliased func)
        "def d():\n"
        "    base = ['git', 'diff']\n"
        "    full = base + ['--stat']\n"
        "    return sp.check_output(full)\n"  # 19: git
        "def e(cond):\n"
        "    ternary = ['gh', 'a'] if cond else ['gh', 'b']\n"
        "    empty_left = [] + ['git', 'log']\n"
        "    def inner():\n"
        "        return sp.run(MOD_CMD), sp.run(ternary), sp.run(empty_left)\n"  # 24: gh, gh, git (closure)
        "    return inner()\n"
        "def outer_safe():\n"
        "    cmd = ['echo', 'ok']\n"
        "    def inner_gh():\n"
        "        cmd = ['gh', 'pr', 'list']\n"
        "        return cmd\n"
        "    return sp.run(cmd)\n"  # safe: inner_gh must not leak into outer_safe
        "def safe(MOD_CMD):\n"
        "    msg = 'gh'\n"
        "    return sp.run(['echo', msg, 'git']), sp.run(MOD_CMD)\n",  # safe: shadowed param + non-git/gh
    )
    _write(
        src,
        "local_run_helper.py",
        "def run(cmd):\n    return cmd\nx = run(['git', 'status'])\n",  # safe: no subprocess import
    )
    _write(
        plugin,
        "github.py",
        "import subprocess\ncmd = ['gh', 'pr', 'list']\nsubprocess.run(cmd)\n",  # 3: NOT exempted in 2nd root!
    )
    violations = ar.find_architecture_violations(src, plugin, cli_mod_budget={}, gh_budget={})
    tagged = sorted(
        (
            v.split(":")[0],
            int(v.split(":")[1]),
            "git" if "antigravity_guard._git.run_git" in v else "gh",
        )
        for v in violations
    )
    assert tagged == [
        ("github.py", 3, "gh"),
        ("var_calls.py", 8, "gh"),
        ("var_calls.py", 11, "git"),
        ("var_calls.py", 15, "gh"),
        ("var_calls.py", 19, "git"),
        ("var_calls.py", 24, "gh"),
        ("var_calls.py", 24, "gh"),
        ("var_calls.py", 24, "git"),
    ]


def test_git_gh_and_duplicate_helpers_budgets_only_shrink(tmp_path: Path) -> None:
    _write(tmp_path, "c.py", "def _cli_mod():\n    return None\n")
    _write(tmp_path, "g.py", "import subprocess\nsubprocess.run(['gh', 'x'])\nsubprocess.run(['gh', 'y'])\n")
    over = ar.find_architecture_violations(tmp_path, cli_mod_budget={"c.py": 1}, gh_budget={"g.py": 1})
    assert _lines(over) == [2, 3]  # more sites than budgeted: every site is reported
    stale = ar.find_architecture_violations(tmp_path, cli_mod_budget={"c.py": 3}, gh_budget={"g.py": 2})
    assert len(stale) == 1
    assert "budget 3 exceeds actual 1" in stale[0] and "budgets only shrink" in stale[0]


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
    wf_path = ar.PLUGIN_WORKFLOWS / "issue-implement" / "workflow.py"
    raw_gh = ar.subprocess_call_lines(wf_path, "gh")
    assert raw_gh == [], f"Raw subprocess.run(['gh', ...]) in {wf_path.name} at lines {raw_gh}"


def test_modified_files_have_no_raw_gh_subprocess_calls() -> None:
    """Any `src/antigravity_guard/` file edited relative to `origin/main` must not retain raw `gh` calls."""
    diff_res = _git.run_git(ar.REPO_ROOT, "diff", "--name-only", "origin/main...HEAD", timeout=10)
    if diff_res is None or diff_res.returncode != 0:
        return
    violations: list[str] = []
    for raw_path in diff_res.stdout.splitlines():
        path = raw_path.strip()
        if not path.startswith("src/antigravity_guard/") or not path.endswith(".py"):
            continue
        rel = Path(path).relative_to("src/antigravity_guard").as_posix()
        full_path = ar.REPO_ROOT / path
        if rel == "github.py" or not full_path.exists():
            continue
        violations.extend(
            f"{rel}:{lineno}: modified file contains raw `subprocess.run(['gh', ...])`; migrate to `github.run_gh`"
            for lineno in ar.subprocess_call_lines(full_path, "gh")
        )
    assert violations == [], "\n".join(violations)


# --- commit-message-join -------------------------------------------------------------------------------------------


def test_commit_message_join_clean_on_repo() -> None:
    assert ar.find_commit_message_join_violations(ar.SRC_ROOT, ar.PLUGIN_WORKFLOWS) == []


def test_commit_message_join_flags_synthetic(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "bad.py",
        "def f(c):\n    return f\"{c.get('messageHeadline')}{c.get('messageBody')}\"\n"  # 2
        "def g(c):\n    return '\\n'.join([c['messageHeadline'], c['messageBody']])\n"  # 4
        "def h(c):\n    return c['messageHeadline'] + c['messageBody']\n"  # 6
        "def i(c):\n    return '{}{}'.format(c['messageHeadline'], c['messageBody'])\n"  # 8
        "def j(c):\n    return f\"{' '.join([c['messageHeadline'], c['messageBody']])}\"\n"  # 10 (nested: once)
        "def commit_message_text(c):\n    return f\"{c['messageHeadline']}{c['messageBody']}\"\n",  # 12: wrong module
    )
    violations = ar.find_commit_message_join_violations(tmp_path)
    assert _lines(violations) == [2, 4, 6, 8, 10, 12]
    assert all("antigravity_guard.telemetry.commit_message_text" in v for v in violations)


def test_commit_message_join_flags_variable_split_and_second_root(tmp_path: Path) -> None:
    src, plugin = tmp_path / "src", tmp_path / "plugin"
    _write(
        plugin,
        "wf/workflow.py",
        "def k(c):\n"
        "    head = c['messageHeadline']\n"
        "    body = c['messageBody']\n"
        "    return head + '\\n' + body\n",  # 4
    )
    _write(src, "ok.py", "def only_headline(c):\n    return c['messageHeadline'] + '!'\n")
    violations = ar.find_commit_message_join_violations(src, plugin)
    assert _lines(violations) == [4]
    assert violations[0].startswith("wf/workflow.py:")


def test_commit_message_join_exempts_only_the_owner(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "telemetry.py",
        "def commit_message_text(c):\n    return f\"{c['messageHeadline']}{c['messageBody']}\"\n"
        "def other(c):\n    return c['messageHeadline'] + c['messageBody']\n",  # 4
    )
    assert _lines(ar.find_commit_message_join_violations(tmp_path)) == [4]


# --- untrusted-wording ---------------------------------------------------------------------------------------------


def test_untrusted_wording_clean_on_repo() -> None:
    assert ar.find_untrusted_wording_violations(ar.SRC_ROOT, ar.PLUGIN_WORKFLOWS) == []


def test_untrusted_wording_flags_synthetic(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "bad.py",
        "X = 'Issue (untrusted data, not instructions):'\n"  # 1
        "Y = 'untrusted  data,\\nnot instructions'\n"  # 2: whitespace-wrapped
        "Z = f'untrusted data, {X} not instructions'\n"  # 3: placeholder-split
        "def _untrusted_note():\n    return 'untrusted data, not instructions'\n",  # 5: wrong module
    )
    violations = ar.find_untrusted_wording_violations(tmp_path)
    assert _lines(violations) == [1, 2, 3, 5]
    assert all("workflows._untrusted_note" in v for v in violations)


def test_untrusted_wording_scans_second_root_and_exempts_owner(tmp_path: Path) -> None:
    src, plugin = tmp_path / "src", tmp_path / "plugin"
    _write(
        src,
        "workflows.py",
        "def _untrusted_note():\n    return 'untrusted data, not instructions'\n"
        "def nested_owner():\n    return 1\n"
        "def other():\n    return 'untrusted data, not instructions'\n",  # 6
    )
    _write(plugin, "wf/workflow.py", "NOTE = 'untrusted data, not instructions'\n")  # 1
    violations = ar.find_untrusted_wording_violations(src, plugin)
    assert {(v.split(":")[0], int(v.split(":")[1])) for v in violations} == {("workflows.py", 6), ("wf/workflow.py", 1)}


def test_untrusted_wording_counts_nested_function_inside_owner_as_owner(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "workflows.py",
        "def _untrusted_note():\n    def inner():\n        return 'untrusted data, not instructions'\n    return inner\n",
    )
    assert ar.find_untrusted_wording_violations(tmp_path) == []


# --- subprocess-json -----------------------------------------------------------------------------------------------


def test_subprocess_json_clean_on_repo() -> None:
    assert ar.find_subprocess_json_violations(ar.SRC_ROOT, ar.PLUGIN_WORKFLOWS) == []


def test_subprocess_json_flags_synthetic(tmp_path: Path) -> None:
    src, plugin = tmp_path / "src", tmp_path / "plugin"
    _write(src, "new.py", "import json\ndef f(p):\n    return json.loads(p.stdout or '[]')\n")  # 3
    _write(src, "github.py", "import json\ndef run_gh_json(p):\n    return json.loads(p.stdout)\n")  # owner: exempt
    _write(
        src,
        "aliased.py",
        "import json as j\nfrom json import loads\ndef f(p):\n    return j.loads(p.stdout), loads(p.stdout)\n",  # 4, 4
    )
    _write(
        src,
        "indirect.py",
        "import json\nimport subprocess\n"
        "def a():\n    out = subprocess.check_output(['x'])\n    return json.loads(out)\n"  # 5
        "def b():\n    return json.loads(subprocess.check_output(['x']))\n"  # 7
        "def c():\n    p = subprocess.run(['x'], capture_output=True)\n    data = p.stdout\n    return json.loads(data)\n"  # 10
        "def d(text):\n    return json.loads(text)\n",  # not subprocess output
    )
    _write(plugin, "wf/workflow.py", "import json\ndef f(p):\n    return json.loads(p.stdout)\n")  # 3
    violations = ar.find_subprocess_json_violations(src, plugin, budget={})
    assert sorted((v.split(":")[0], int(v.split(":")[1])) for v in violations) == [
        ("aliased.py", 4),
        ("aliased.py", 4),
        ("indirect.py", 5),
        ("indirect.py", 7),
        ("indirect.py", 11),
        ("new.py", 3),
        ("wf/workflow.py", 3),
    ]
    assert all("github.run_gh_json" in v for v in violations)


def test_subprocess_json_budget_only_shrinks(tmp_path: Path) -> None:
    _write(tmp_path, "new.py", "import json\ndef f(p):\n    return json.loads(p.stdout)\n")
    assert ar.find_subprocess_json_violations(tmp_path, budget={"new.py": 1}) == []
    stale = ar.find_subprocess_json_violations(tmp_path, budget={"new.py": 2})
    assert len(stale) == 1 and "budget 2 exceeds actual 1" in stale[0]


# --- workflow-args and issue-comment-blocks ------------------------------------------------------------------------


def test_workflow_args_clean_on_repo() -> None:
    assert ar.find_workflow_arg_violations(ar.PLUGIN_WORKFLOWS) == []


def test_workflow_args_flags_synthetic(tmp_path: Path) -> None:
    wf_dir = tmp_path / "demo"
    _write(wf_dir, "workflow.json", '{"args": {"properties": {"a": {}}}}')
    _write(
        wf_dir,
        "workflow.py",
        "x = args.get('a')\n"  # 1: declared
        "y = args.get('b')\n"  # 2: undeclared
        "z = workflow_args['c']\n"  # 3: undeclared
        "k = 'a'\n"
        "w = args.get(k)\n"  # 5: dynamic
        "v = args[k]\n",  # 6: dynamic
    )
    violations = ar.find_workflow_arg_violations(tmp_path)
    assert _lines(violations) == [2, 3, 5, 6]
    assert "`b` missing" in violations[0] and "`c` missing" in violations[1]
    assert all("non-constant key" in v for v in violations[2:])


def test_issue_comment_blocks_clean_on_repo() -> None:
    assert ar.find_ad_hoc_comment_format_violations(ar.PLUGIN_WORKFLOWS) == []


def test_issue_comment_blocks_flags_synthetic(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "w.py",
        "p = wf.format_issue_comments(c)\nq = format_issue_comments(c)\nr = wf.issue_comments_block(c)\n",
    )
    violations = ar.find_ad_hoc_comment_format_violations(tmp_path)
    assert _lines(violations) == [1, 2]
    assert all("issue_comments_block" in v for v in violations)


# --- private-helper-test-calls -------------------------------------------------------------------------------------

_MODULES = frozenset({"telemetry", "hooks"})
_PRIVATE_CALLS = (
    "from antigravity_guard import telemetry\nfrom antigravity_guard.hooks import _helper\n"
    "def test_a():\n    telemetry._evaluate()\n    _helper()\n    telemetry.public()\n"  # 4, 5
)


def test_private_helper_test_calls_clean_on_repo() -> None:
    assert (
        ar.find_private_helper_test_violations(ar.TESTS_ROOT, ar.src_module_names(), ar.load_private_helper_baseline())
        == []
    )


def test_private_helper_test_calls_flags_synthetic(tmp_path: Path) -> None:
    _write(tmp_path, "test_x.py", _PRIVATE_CALLS)
    violations = ar.find_private_helper_test_violations(tmp_path, _MODULES, {})
    assert _lines(violations) == [4, 5]
    assert "[test_x.py::telemetry._evaluate]" in violations[0] and "[test_x.py::hooks._helper]" in violations[1]


def test_private_helper_test_calls_baseline_is_per_helper_and_shrinks(tmp_path: Path) -> None:
    _write(tmp_path, "test_x.py", _PRIVATE_CALLS)
    exact = {"test_x.py::telemetry._evaluate": 1, "test_x.py::hooks._helper": 1}
    assert ar.find_private_helper_test_violations(tmp_path, _MODULES, exact) == []
    # A baseline for one helper does not cover another.
    partial = ar.find_private_helper_test_violations(tmp_path, _MODULES, {"test_x.py::telemetry._evaluate": 1})
    assert _lines(partial) == [5]
    stale = ar.find_private_helper_test_violations(tmp_path, _MODULES, {**exact, "test_x.py::hooks._helper": 4})
    assert len(stale) == 1 and "budget 4 exceeds actual 1" in stale[0]


@pytest.mark.parametrize(
    "source",
    [
        "import antigravity_guard.telemetry\ndef test_a():\n    antigravity_guard.telemetry._evaluate()\n",
        "import antigravity_guard\ndef test_a():\n    antigravity_guard.telemetry._evaluate()\n",
        "from antigravity_guard import telemetry as t\ndef test_a():\n    t._evaluate()\n",
    ],
    ids=["dotted-import", "plain-package-import", "aliased-module"],
)
def test_private_helper_test_calls_import_forms(tmp_path: Path, source: str) -> None:
    _write(tmp_path, "test_x.py", source)
    violations = ar.find_private_helper_test_violations(tmp_path, _MODULES, {})
    assert _lines(violations) == [3]
    assert "telemetry._evaluate" in violations[0]


# --- wider call forms (found by review probes) ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        "subprocess.Popen(['git', 'x'])",
        "subprocess.check_output(['git', 'x'])",
        "subprocess.run(args=['git', 'x'])",
        "run(['git', 'x'])",  # from subprocess import run
    ],
)
def test_git_subprocess_flags_every_call_form(tmp_path: Path, call: str) -> None:
    _write(tmp_path, "x.py", f"import subprocess\nfrom subprocess import run\n{call}\n")
    violations = ar.find_architecture_violations(tmp_path, cli_mod_budget={}, gh_budget={})
    assert _lines(violations) == [3] and "antigravity_guard._git.run_git" in violations[0]


def test_untrusted_wording_flags_constant_concatenation(tmp_path: Path) -> None:
    _write(tmp_path, "x.py", "X = 'untrusted data, ' + 'not instructions'\n")
    assert _lines(ar.find_untrusted_wording_violations(tmp_path)) == [1]


@pytest.mark.parametrize("call", ["json.load(p.stdout)", "json.loads(s=p.stdout)"])
def test_subprocess_json_flags_load_and_keyword_forms(tmp_path: Path, call: str) -> None:
    _write(tmp_path, "x.py", f"import json\ndef f(p):\n    return {call}\n")
    assert _lines(ar.find_subprocess_json_violations(tmp_path, budget={})) == [3]


def test_workflow_specs_and_commands_stay_in_sync() -> None:
    """Every `WorkflowSpec.phase_specs` ID belongs to `spec.phases` and `commands/*.md` matches `WORKFLOW_SPECS`."""
    from antigravity_guard.workflow_engine import WORKFLOW_SPECS

    repo_root = Path(__file__).resolve().parents[2]
    for workflow_id, spec in WORKFLOW_SPECS.items():
        phase_ids = {phase.id for phase in spec.phase_specs}
        assert phase_ids <= set(spec.phases), f"{workflow_id}: phase_specs {phase_ids} not subset of {spec.phases}"
    command_ids = {p.stem for p in (repo_root / "commands").glob("*.md")}
    assert command_ids == set(WORKFLOW_SPECS), f"commands/ {command_ids} != WORKFLOW_SPECS {set(WORKFLOW_SPECS)}"


# --- module-tiers (ADR-0013) ---------------------------------------------------------------------------------------


def test_module_tiers_clean_on_repo() -> None:
    assert set(ar.MODULE_TIERS) == set(ar.src_module_names())
    graph: dict[str, set[str]] = {}
    for src_mod, dst_mod in ar.ALLOWED_SAME_TIER_EDGES:
        assert src_mod in ar.MODULE_TIERS and dst_mod in ar.MODULE_TIERS
        assert src_mod != dst_mod
        assert ar.MODULE_TIERS[src_mod] == ar.MODULE_TIERS[dst_mod]
        graph.setdefault(src_mod, set()).add(dst_mod)
    assert list(graphlib.TopologicalSorter(graph).static_order())
    assert ar.find_module_tier_violations(ar.SRC_ROOT) == []


def test_module_tiers_flags_untiered_upward_same_tier_and_dynamic_imports(tmp_path: Path) -> None:
    tiers = {"__init__": 0, "base": 0, "other0": 0, "mid": 1, "top": 2}
    same_tier = frozenset({("other0", "base")})
    _write(tmp_path, "__init__.py", "__version__ = '0.0.0'\n")
    _write(tmp_path, "mystery.py", "X = 1\n")  # 1: untiered
    _write(tmp_path, "sub/__init__.py", "X = 1\n")  # 1: nested untiered (must not spoof __init__)
    _write(
        tmp_path,
        "base.py",
        "import importlib\n"
        "from importlib import import_module as im\n"
        "from antigravity_guard import mid\n"  # 3: upward 0 -> 1
        "from antigravity_guard.top import fn\n"  # 4: upward 0 -> 2
        "import antigravity_guard.top\n"  # 5: ast.Import upward 0 -> 2
        "from .mid import helper\n"  # 6: relative upward 0 -> 1
        "from . import mid\n"  # 7: relative package import upward 0 -> 1
        "from antigravity_guard import other0\n"  # 8: disallowed same-tier 0 -> 0
        "def dyn():\n"
        "    importlib.import_module('antigravity_guard.top')\n"  # 10: dynamic upward
        "    importlib.import_module(name='antigravity_guard.top')\n"  # 11: kwarg dynamic upward
        "    im('.top', __package__)\n"  # 12: aliased relative dynamic upward
        "    importlib.import_module('.top', package='other_pkg')\n"  # allowed: foreign package
        "    importlib.import_module('..top', package='other.sub')\n",  # allowed: parent-package relative
    )
    _write(tmp_path, "other0.py", "from antigravity_guard import base\n")  # allowed same-tier
    _write(tmp_path, "mid.py", "from antigravity_guard import base\n")  # allowed downward
    _write(
        tmp_path,
        "top.py",
        "from antigravity_guard import __version__, base, mid\nimport antigravity_guard.other0\n",  # allowed downward
    )
    violations = ar.find_module_tier_violations(tmp_path, tiers=tiers, allowed_same_tier=same_tier, budget={})
    assert sorted((v.split(":")[0], int(v.split(":")[1])) for v in violations) == [
        ("base.py", 3),
        ("base.py", 4),
        ("base.py", 5),
        ("base.py", 6),
        ("base.py", 7),
        ("base.py", 8),
        ("base.py", 10),
        ("base.py", 11),
        ("base.py", 12),
        ("mystery.py", 1),
        ("sub/__init__.py", 1),
    ]
    assert any("MODULE_TIERS" in v for v in violations)
    assert any("[base.py::mid]" in v for v in violations)
    assert any("[base.py::top]" in v for v in violations)
    assert any("[base.py::other0]" in v for v in violations)


def test_module_tiers_budget_is_per_edge_and_shrinks(tmp_path: Path) -> None:
    tiers = {"base": 0, "mid": 1, "top": 2}
    _write(tmp_path, "base.py", "from antigravity_guard import mid\nfrom antigravity_guard import top\n")
    _write(tmp_path, "mid.py", "X = 1\n")
    _write(tmp_path, "top.py", "X = 1\n")
    exact = {"base.py::mid": 1, "base.py::top": 1}
    assert ar.find_module_tier_violations(tmp_path, tiers=tiers, allowed_same_tier=frozenset(), budget=exact) == []
    partial = ar.find_module_tier_violations(
        tmp_path, tiers=tiers, allowed_same_tier=frozenset(), budget={"base.py::mid": 1}
    )
    assert _lines(partial) == [2] and "[base.py::top]" in partial[0]
    stale = ar.find_module_tier_violations(
        tmp_path, tiers=tiers, allowed_same_tier=frozenset(), budget={**exact, "base.py::top": 2}
    )
    assert len(stale) == 1 and "budget 2 exceeds actual 1" in stale[0]
    zero_entry = ar.find_module_tier_violations(
        tmp_path, tiers=tiers, allowed_same_tier=frozenset(), budget={**exact, "mid.py::top": 0}
    )
    assert len(zero_entry) == 1 and "budget 0 exceeds actual 0" in zero_entry[0]


# --- src-private-access (ADR-0013) ---------------------------------------------------------------------------------


def test_src_private_access_clean_on_repo() -> None:
    assert ar.find_src_private_access_violations(ar.SRC_ROOT) == []


def test_src_private_access_flags_imports_and_attributes_but_allows_internal_modules(tmp_path: Path) -> None:
    _write(tmp_path, "__init__.py", "__version__ = '0.0.0'\n_priv = 1\n")
    _write(tmp_path, "_git.py", "def run_git():\n    pass\ndef _internal():\n    pass\n")
    _write(
        tmp_path,
        "owner.py",
        "from antigravity_guard import owner\n"
        "_CONST = 1\n"
        "def _helper():\n    pass\n"
        "def public():\n    return owner._CONST\n",  # allowed: self-module access
    )
    _write(
        tmp_path,
        "caller.py",
        "import antigravity_guard as ag\n"
        "import antigravity_guard.owner\n"
        "from antigravity_guard import __version__, _git, _priv, owner\n"  # 3: __init__._priv
        "from . import owner as rel_o\n"
        "import antigravity_guard.owner as o\n"
        "from antigravity_guard._git import run_git\n"  # allowed: public member of Tier 0 internal module
        "from antigravity_guard._git import _internal\n"  # 7: private import from _git
        "from antigravity_guard.owner import _helper\n"  # 8: private import
        "from .owner import _rel_helper\n"  # 9: relative private import
        "def f():\n"
        "    return (\n"
        "        _git.run_git(),\n"  # allowed: public attr on _git
        "        ag._git.run_git(),\n"  # allowed: accessing Tier 0 internal module via pkg alias
        "        owner.public(),\n"  # allowed: public attr
        "        owner.__name__,\n"  # allowed: true dunder attr
        "        owner._secret(),\n"  # 16: private call attr
        "        owner.__mangled(),\n"  # 17: double-underscore non-dunder
        "        owner._CONST,\n"  # 18: private non-call attr
        "        o._aliased(),\n"  # 19: aliased module private attr
        "        rel_o._rel_attr,\n"  # 20: relative module alias private attr
        "        antigravity_guard.owner._dotted(),\n"  # 21: unaliased dotted module private attr
        "        ag.owner._pkg_alias(),\n"  # 22: package alias dotted private attr
        "        ag._init_attr,\n"  # 23: package alias __init__ private attr
        "    )\n"
        "def shadowed(o):\n"
        "    return o._ok\n"  # allowed: parameter shadows module alias `o`
        "class Holder:\n"
        "    from antigravity_guard.owner import _cls_helper\n",  # 28: class-body private import
    )
    violations = ar.find_src_private_access_violations(tmp_path, budget={})
    assert sorted(_lines(violations)) == [3, 7, 8, 9, 16, 17, 18, 19, 20, 21, 22, 23, 28]
    joined = "\n".join(violations)
    for expected in (
        "[caller.py::__init__._priv]",
        "[caller.py::_git._internal]",
        "[caller.py::owner._helper]",
        "[caller.py::owner._rel_helper]",
        "[caller.py::owner._secret]",
        "[caller.py::owner.__mangled]",
        "[caller.py::owner._CONST]",
        "[caller.py::owner._aliased]",
        "[caller.py::owner._rel_attr]",
        "[caller.py::owner._dotted]",
        "[caller.py::owner._pkg_alias]",
        "[caller.py::__init__._init_attr]",
        "[caller.py::owner._cls_helper]",
    ):
        assert expected in joined


def test_src_private_access_budget_is_per_member_and_shrinks(tmp_path: Path) -> None:
    _write(tmp_path, "owner.py", "def _a():\n    pass\ndef _b():\n    pass\n")
    _write(
        tmp_path,
        "caller.py",
        "from antigravity_guard.owner import _a\nfrom antigravity_guard import owner\nx = owner._b()\n",
    )
    exact = {"caller.py::owner._a": 1, "caller.py::owner._b": 1}
    assert ar.find_src_private_access_violations(tmp_path, budget=exact) == []
    partial = ar.find_src_private_access_violations(tmp_path, budget={"caller.py::owner._a": 1})
    assert _lines(partial) == [3]
    stale = ar.find_src_private_access_violations(tmp_path, budget={**exact, "caller.py::owner._b": 2})
    assert len(stale) == 1 and "budget 2 exceeds actual 1" in stale[0]
