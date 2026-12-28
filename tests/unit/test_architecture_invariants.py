"""AST architecture ratchets (ADR-0009) and `_git` fault-injection tests.

The finders live in `architecture_ratchets.py`. Each ratchet has a `..._clean_on_repo` test over the real tree and a
`..._flags_synthetic` test that proves the finder rejects violations (asserting line numbers and messages) and accepts
the allowed shapes, using a `tmp_path` tree and explicit budgets (never the real ones).
"""

from __future__ import annotations

import ast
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
    assert ar.find_architecture_violations(ar.SRC_ROOT) == []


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
    _write(tmp_path, "c.py", "def _cli_mod():\n    return None\n")
    _write(tmp_path, "g.py", "import subprocess\nsubprocess.run(['gh', 'x'])\n")
    assert ar.find_architecture_violations(tmp_path, cli_mod_budget={"c.py": 1}, gh_budget={"g.py": 1}) == []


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
    tree = ast.parse(wf_path.read_text(encoding="utf-8"), filename=str(wf_path))
    raw_gh = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and ar.is_gh_subprocess_call(n)]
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
            f"{rel}:{n.lineno}: modified file contains raw `subprocess.run(['gh', ...])`; migrate to `github.run_gh`"
            for n in ast.walk(ar.parse(full_path))
            if isinstance(n, ast.Call) and ar.is_gh_subprocess_call(n)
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


# --- verify-issue-audits-calls -------------------------------------------------------------------------------------


def test_verify_issue_audits_calls_clean_on_repo() -> None:
    assert (
        ar.find_verify_issue_audits_call_violations(ar.SRC_ROOT, ar.PLUGIN_WORKFLOWS, require_closing_text=True) == []
    )
    assert ar.find_verify_issue_audits_call_violations(ar.TESTS_ROOT) == []


def test_verify_issue_audits_calls_accepts_allowed_shapes(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "ok.py",
        "def f(args, cwd, text):\n"
        "    verify_issue_audits('.', closing_text='x', mode='strict')\n"  # literal mode
        "    ia.verify_issue_audits(cwd, mode=args.mode)\n"  # CLI passthrough
        "    verify_issue_audits(cwd, closing_text=text)\n"  # default (commit) mode with closing_text
        "    verify_issue_audits(cwd, 1, closing_text=text, mode='commit')\n",  # positional extras are not this rule
    )
    assert ar.find_verify_issue_audits_call_violations(tmp_path, require_closing_text=True) == []


def test_verify_issue_audits_calls_flags_synthetic(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "bad.py",
        "def f(m, xs, kw):\n"
        "    verify_issue_audits('.', commit_msg='x')\n"  # 2
        "    verify_issue_audits('.', mode=m)\n"  # 3
        "    verify_issue_audits('.', mode=self.mode)\n"  # 4: only `args.mode` is allowed
        "    verify_issue_audits(*xs)\n"  # 5
        "    verify_issue_audits('.', **kw)\n"  # 6
        "    verify_issue_audits('.', mode='commit')\n"  # 7
        "    verify_issue_audits('.')\n",  # 8
    )
    plain = ar.find_verify_issue_audits_call_violations(tmp_path)
    assert [
        (n, "renamed" in v, "string literal" in v, "splats" in v) for n, v in zip(_lines(plain), plain, strict=True)
    ] == [
        (2, True, False, False),
        (3, False, True, False),
        (4, False, True, False),
        (5, False, False, True),
        (6, False, False, True),
    ]
    strict = ar.find_verify_issue_audits_call_violations(tmp_path, require_closing_text=True)
    assert _lines([v for v in strict if "commit-mode call" in v]) == [2, 5, 6, 7, 8]


def test_verify_issue_audits_calls_follow_aliased_import(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "alias.py",
        "from antigravity_guard.issue_audit import verify_issue_audits as via\n"
        "def f():\n    via('.', commit_msg='x')\n",  # 3
    )
    assert _lines(ar.find_verify_issue_audits_call_violations(tmp_path)) == [3]


# --- subprocess-json -----------------------------------------------------------------------------------------------


def test_subprocess_json_clean_on_repo() -> None:
    assert ar.find_subprocess_json_violations(ar.SRC_ROOT, ar.PLUGIN_WORKFLOWS) == []


def test_subprocess_json_flags_synthetic(tmp_path: Path) -> None:
    src, plugin = tmp_path / "src", tmp_path / "plugin"
    _write(src, "new.py", "import json\ndef f(p):\n    return json.loads(p.stdout or '[]')\n")  # 3
    _write(src, "github.py", "import json\ndef f(p):\n    return json.loads(p.stdout)\n")  # owner: exempt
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
    assert all("github._run_gh_json" in v for v in violations)


def test_subprocess_json_budget_only_shrinks(tmp_path: Path) -> None:
    _write(tmp_path, "new.py", "import json\ndef f(p):\n    return json.loads(p.stdout)\n")
    assert ar.find_subprocess_json_violations(tmp_path, budget={"new.py": 1}) == []
    stale = ar.find_subprocess_json_violations(tmp_path, budget={"new.py": 2})
    assert len(stale) == 1 and "budget 2 exceeds actual 1" in stale[0]


# --- workflow-args and issue-comment-blocks ------------------------------------------------------------------------


def test_workflow_args_clean_on_repo() -> None:
    assert ar.find_workflow_arg_violations(ar.PLUGIN_WORKFLOWS, ar.SRC_ROOT / "workflow_engine.py") == []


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


def test_workflow_args_pr_triage_must_match_engine(tmp_path: Path) -> None:
    wf_dir = tmp_path / "wf" / "pr-triage"
    _write(wf_dir, "workflow.json", '{"args": {"properties": {"a": {}, "b": {}}}}')
    _write(wf_dir, "workflow.py", "")
    engine = _write(tmp_path, "engine.py", "_PR_TRIAGE_ARGUMENTS = frozenset({'a'})\n")
    mismatch = ar.find_workflow_arg_violations(tmp_path / "wf", engine)
    assert len(mismatch) == 1 and "disagree" in mismatch[0] and "'b'" in mismatch[0]
    engine.write_text("_PR_TRIAGE_ARGUMENTS = frozenset({'a', 'b'})\n", encoding="utf-8")
    assert ar.find_workflow_arg_violations(tmp_path / "wf", engine) == []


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
