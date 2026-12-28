"""AST architecture ratchets (ADR-0009): finders only; the assertions live in `test_architecture_invariants.py`.

Every finder takes root directories and returns violation strings (`rel/path.py:LINE: message`), so the same code
runs against the real tree and a synthetic `tmp_path` tree. Messages name the canonical module and function to use.

Ratchets, by name:

- `git-subprocess`, `gh-subprocess`, `duplicate-helpers`: raw `subprocess.run(["git"|"gh", ...])` and copied
  `_run_git` / `_clean_env` / `_cli_mod` helpers (`find_architecture_violations`).
- `commit-message-join`: only `telemetry.commit_message_text` joins `messageHeadline` and `messageBody`.
- `untrusted-wording`: the untrusted-data framing lives only in `workflows._untrusted_note`.
- `verify-issue-audits-calls`: call shape of `issue_audit.verify_issue_audits`.
- `subprocess-json`: `json.loads` of subprocess output stays in `github.py` / `workflows.py`.
- `workflow-args`: Bundled Workflow `args` keys are declared in `workflow.json`.
- `issue-comment-blocks`: workflow scripts embed issue comments through the shared `wf.*_block` helpers.
- `private-helper-test-calls`: direct test calls to `antigravity_guard` private helpers.

Budgets (allowlists and baselines) are `{key: count}` maps checked by `check_budget`: exceeding a budget fails, and a
budget above the real count also fails until it is lowered, so budgets only shrink.

Known limits (accepted, not detected): wording or joins assembled across several statements (`parts.append(...)`,
`s += ...`) or through non-constant values, `getattr`/`exec`/`os.system` indirection, a command list or subprocess
output passed through a variable or helper return, and a private helper reached through a variable holding a module.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "antigravity_guard"
PLUGIN_WORKFLOWS = REPO_ROOT / "plugin" / "workflows"
TESTS_ROOT = REPO_ROOT / "tests"
PRIVATE_HELPER_BASELINE_PATH = Path(__file__).with_name("private_helper_baseline.json")

# An owner is (relative file, function name); a function of None owns the whole file.
Owner = tuple[str, str | None]
Scope = tuple[ast.AST, ...]  # enclosing function definitions, outermost first

COMMIT_MESSAGE_OWNER: Owner = ("telemetry.py", "commit_message_text")
UNTRUSTED_NOTE_OWNER: Owner = ("workflows.py", "_untrusted_note")
GIT_OWNER: Owner = ("_git.py", None)
SUBPROCESS_JSON_OWNERS = frozenset({"github.py", "workflows.py"})

# Pre-existing violations, counted per file. These only shrink (see `check_budget`).
CLI_MOD_BUDGET: dict[str, int] = {"github.py": 1, "hooks.py": 1, "telemetry.py": 1}
GH_SUBPROCESS_BUDGET: dict[str, int] = {"github.py": 2, "issue_lint.py": 1}
SUBPROCESS_JSON_BUDGET: dict[str, int] = {"issue_lint.py": 2}

# Workflows whose script reads a normalized copy of `args`; the engine's key set must equal the manifest's.
NORMALIZED_ARGUMENTS = {"pr-triage": "_PR_TRIAGE_ARGUMENTS"}
_ARGS_NAMES = frozenset({"args", "workflow_args"})
_COMMIT_KEYS = frozenset({"messageHeadline", "messageBody"})
_UNTRUSTED_RE = re.compile(r"untrusted\s+data,\s*(?:\x00\s*)?not\s+instructions", re.IGNORECASE)


# --- shared primitives -------------------------------------------------------------------------------------------


def iter_python(*roots: Path, pattern: str = "*.py") -> Iterator[tuple[Path, str]]:
    """Yield `(path, path relative to its root)` for every matching file under each root."""
    for root in roots:
        for path in sorted(root.rglob(pattern)):
            yield path, path.relative_to(root).as_posix()


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def walk(tree: ast.AST) -> Iterator[tuple[ast.AST, Scope]]:
    """Yield every node with the function definitions that enclose it (a function's own def is not in its scope)."""
    stack: list[tuple[ast.AST, Scope]] = [(tree, ())]
    while stack:
        node, scope = stack.pop()
        yield node, scope
        inner = scope + (node,) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else scope
        stack.extend((child, inner) for child in reversed(list(ast.iter_child_nodes(node))))


def violation(rel: str, node: ast.AST, message: str) -> str:
    return f"{rel}:{getattr(node, 'lineno', 0)}: {message}"


def unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def call_name(call: ast.Call) -> str:
    """The called function's bare name (`a.b.c()` and `c()` both give `c`), or "" for dynamic callees."""
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def string_constants(node: ast.AST) -> set[str]:
    return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def in_owner(rel: str, scope: Scope, owner: Owner) -> bool:
    path, function = owner
    return rel == path and (function is None or any(getattr(fn, "name", None) == function for fn in scope))


def find_owner_only(
    roots: tuple[Path, ...], owner: Owner, is_violation: Callable[[ast.AST, Scope], bool], message: str
) -> list[str]:
    """Flag every node matching `is_violation` outside the single `owner`."""
    found: list[str] = []
    for path, rel in iter_python(*roots):
        for node, scope in walk(parse(path)):
            if is_violation(node, scope) and not in_owner(rel, scope, owner):
                found.append(violation(rel, node, message))
    return unique(found)


def check_budget(sites: Mapping[str, list[int]], budget: Mapping[str, int], message: str) -> list[str]:
    """Shrink-only budgets: more sites than budgeted fail, and so does a budget above the real count."""
    found: list[str] = []
    for key, lines in sites.items():
        if len(lines) > budget.get(key, 0):
            path = key.split("::")[0]
            suffix = f" [{key}]" if "::" in key else ""
            found.extend(f"{path}:{line}: {message}{suffix}" for line in lines)
    for key, allowed in budget.items():
        actual = len(sites.get(key, []))
        if actual < allowed:
            found.append(f"{key}: budget {allowed} exceeds actual {actual}; lower it (budgets only shrink)")
    return found


# --- git / gh subprocess and duplicate helpers --------------------------------------------------------------------


_SUBPROCESS_FUNCS = frozenset({"run", "Popen", "check_output", "check_call", "call"})


def _is_subprocess_run(node: ast.Call, binary: str) -> bool:
    """`subprocess.run/Popen/check_output/...([binary, ...])` (or the bare from-imported name), positionally or as `args=`."""
    func = node.func
    is_call = (
        isinstance(func, ast.Attribute)
        and func.attr in _SUBPROCESS_FUNCS
        and isinstance(func.value, ast.Name)
        and func.value.id == "subprocess"
    ) or (isinstance(func, ast.Name) and func.id in _SUBPROCESS_FUNCS)
    if not is_call:
        return False
    first = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "args"), None)
    if isinstance(first, (ast.List, ast.Tuple)) and first.elts:
        head = first.elts[0]
        return isinstance(head, ast.Constant) and head.value == binary
    return False


def is_git_subprocess_call(node: ast.Call) -> bool:
    return _is_subprocess_run(node, "git")


def is_gh_subprocess_call(node: ast.Call) -> bool:
    return _is_subprocess_run(node, "gh")


def _sites(roots: tuple[Path, ...], is_site: Callable[[ast.AST], bool]) -> dict[str, list[int]]:
    """Map each file (relative path) to the line numbers of nodes matching `is_site`."""
    sites: dict[str, list[int]] = {}
    for path, rel in iter_python(*roots):
        lines = [getattr(n, "lineno", 0) for n in ast.walk(parse(path)) if is_site(n)]
        if lines:
            sites[rel] = lines
    return sites


def find_architecture_violations(
    src_dir: Path,
    *,
    cli_mod_budget: Mapping[str, int] = CLI_MOD_BUDGET,
    gh_budget: Mapping[str, int] = GH_SUBPROCESS_BUDGET,
) -> list[str]:
    """`git-subprocess`, `gh-subprocess` and `duplicate-helpers` over `src_dir` (budgets default to the real ones)."""
    roots = (src_dir,)
    found = find_owner_only(
        roots,
        GIT_OWNER,
        lambda n, _s: isinstance(n, ast.Call) and is_git_subprocess_call(n),
        "raw `subprocess.run(['git', ...])` call; use `antigravity_guard._git.run_git`",
    )
    found += find_owner_only(
        roots,
        GIT_OWNER,
        lambda n, _s: isinstance(n, ast.FunctionDef) and n.name in {"_run_git", "_clean_env"},
        "duplicate `_run_git`/`_clean_env` definition; use `antigravity_guard._git.run_git` / `clean_env`",
    )
    found += check_budget(
        _sites(roots, lambda n: isinstance(n, ast.FunctionDef) and n.name == "_cli_mod"),
        cli_mod_budget,
        "duplicate `_cli_mod` definition outside budget; reuse the module's existing `_cli_mod` (issue #55)",
    )
    found += check_budget(
        _sites(roots, lambda n: isinstance(n, ast.Call) and is_gh_subprocess_call(n)),
        gh_budget,
        "raw `subprocess.run(['gh', ...])` call outside budget; use `antigravity_guard.github.run_gh`",
    )
    return found


# --- commit-message-join -----------------------------------------------------------------------------------------


def _is_join_node(node: ast.AST) -> bool:
    """True for f-strings, `+` / `%` concatenation, and `.join(...)` / `.format(...)` calls."""
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, (ast.Add, ast.Mod))
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"join", "format"}


def local_taint(fn: ast.AST | None, direct: Callable[[ast.AST], set[str]]) -> dict[str, set[str]]:
    """Map local names to the markers `direct` finds in their assigned value, directly or through other names."""
    held: dict[str, set[str]] = {}
    if fn is None:
        return held
    assigns = [n for n in ast.walk(fn) if isinstance(n, ast.Assign)]
    for _ in range(3):  # short chains (`h = c[k]; s = h + ...`) settle in a pass or two
        for assign in assigns:
            markers = direct(assign.value)
            for name in (n.id for n in ast.walk(assign.value) if isinstance(n, ast.Name)):
                markers |= held.get(name, set())
            for target in assign.targets:
                if isinstance(target, ast.Name) and markers:
                    held.setdefault(target.id, set()).update(markers)
    return held


def markers_in(node: ast.AST, held: Mapping[str, set[str]], direct: Callable[[ast.AST], set[str]]) -> set[str]:
    """Markers `node` mentions directly or through names in `held`."""
    found = direct(node)
    for name in (n.id for n in ast.walk(node) if isinstance(n, ast.Name)):
        found |= held.get(name, set())
    return found


def _commit_keys_in(node: ast.AST) -> set[str]:
    return string_constants(node) & _COMMIT_KEYS


def find_commit_message_join_violations(*roots: Path) -> list[str]:
    """`commit-message-join`: a join mentioning both message fields, directly or via local variables, outside the owner."""
    cache: dict[int, dict[str, set[str]]] = {}

    def is_join(node: ast.AST, scope: Scope) -> bool:
        if not _is_join_node(node):
            return False
        fn = scope[-1] if scope else None
        if id(fn) not in cache:
            cache[id(fn)] = local_taint(fn, _commit_keys_in)
        return markers_in(node, cache[id(fn)], _commit_keys_in) == _COMMIT_KEYS

    return find_owner_only(
        roots,
        COMMIT_MESSAGE_OWNER,
        is_join,
        "ad-hoc messageHeadline/messageBody join; use `antigravity_guard.telemetry.commit_message_text`",
    )


# --- untrusted-wording -------------------------------------------------------------------------------------------


def _flatten_text(node: ast.AST) -> str | None:
    """A string literal's text, with f-string placeholders replaced by NUL; None for non-strings."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _flatten_text(node.left), _flatten_text(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "\x00"
            for part in node.values
        )
    return None


def find_untrusted_wording_violations(*roots: Path) -> list[str]:
    """`untrusted-wording`: the framing literal outside `workflows._untrusted_note` (any enclosing function counts)."""

    def has_wording(node: ast.AST, _scope: Scope) -> bool:
        text = _flatten_text(node)
        return text is not None and _UNTRUSTED_RE.search(text) is not None

    return find_owner_only(
        roots,
        UNTRUSTED_NOTE_OWNER,
        has_wording,
        "duplicated untrusted-data wording; use `antigravity_guard.workflows._untrusted_note` "
        "via `antigravity_guard.workflows.issue_context_block` / `issue_comments_block`",
    )


# --- verify-issue-audits-calls -----------------------------------------------------------------------------------


def _verify_issue_audits_names(tree: ast.AST) -> set[str]:
    names = {"verify_issue_audits"}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            names |= {a.asname for a in n.names if a.name == "verify_issue_audits" and a.asname}
    return names


def find_verify_issue_audits_call_violations(*roots: Path, require_closing_text: bool = False) -> list[str]:
    """`verify-issue-audits-calls`: no `commit_msg=`, no splats, `mode` literal or `args.mode`.

    With `require_closing_text`, a commit-mode call (literal `mode="commit"` or no `mode`, the default) must also
    pass `closing_text=`, because commit mode derives the issues to audit from it.
    """
    found: list[str] = []
    for path, rel in iter_python(*roots):
        tree = parse(path)
        names = _verify_issue_audits_names(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or call_name(node) not in names:
                continue
            kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
            if "commit_msg" in kwargs:
                found.append(
                    violation(
                        rel,
                        node,
                        "`commit_msg=` was renamed; call `antigravity_guard.issue_audit.verify_issue_audits` with `closing_text=`",
                    )
                )
            if any(kw.arg is None for kw in node.keywords) or any(isinstance(a, ast.Starred) for a in node.args):
                found.append(
                    violation(
                        rel,
                        node,
                        "no `*`/`**` splats into `antigravity_guard.issue_audit.verify_issue_audits`; pass keywords",
                    )
                )
            mode = kwargs.get("mode")
            literal = mode.value if isinstance(mode, ast.Constant) and isinstance(mode.value, str) else None
            is_cli_mode = (
                isinstance(mode, ast.Attribute)
                and mode.attr == "mode"
                and isinstance(mode.value, ast.Name)
                and mode.value.id == "args"
            )
            if mode is not None and literal is None and not is_cli_mode:
                found.append(
                    violation(
                        rel,
                        node,
                        "`antigravity_guard.issue_audit.verify_issue_audits` `mode` must be a string literal (or the CLI's `args.mode`)",
                    )
                )
            if require_closing_text and (mode is None or literal == "commit") and "closing_text" not in kwargs:
                found.append(
                    violation(
                        rel,
                        node,
                        "commit-mode call to `antigravity_guard.issue_audit.verify_issue_audits` must pass `closing_text=`",
                    )
                )
    return unique(found)


# --- subprocess-json ---------------------------------------------------------------------------------------------


def _json_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Names bound to the `json` module and names bound to `json.loads` in one file."""
    modules, loaders = {"json"}, set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            modules |= {a.asname for a in n.names if a.name == "json" and a.asname}
        elif isinstance(n, ast.ImportFrom) and n.module == "json":
            loaders |= {a.asname or a.name for a in n.names if a.name == "loads"}
    return modules, loaders


def _direct_subprocess_output(expr: ast.AST) -> set[str]:
    """`{"out"}` when `expr` reads `.stdout` or calls `check_output`."""
    for n in ast.walk(expr):
        if (isinstance(n, ast.Attribute) and n.attr == "stdout") or (
            isinstance(n, ast.Call) and call_name(n) == "check_output"
        ):
            return {"out"}
    return set()


def _subprocess_json_sites(roots: tuple[Path, ...]) -> dict[str, list[int]]:
    sites: dict[str, list[int]] = {}
    for path, rel in iter_python(*roots):
        if rel in SUBPROCESS_JSON_OWNERS:
            continue
        tree = parse(path)
        modules, loaders = _json_aliases(tree)
        taint_by_scope: dict[int, dict[str, set[str]]] = {}
        lines: list[int] = []
        for node, scope in walk(tree):
            if not isinstance(node, ast.Call) or not (node.args or node.keywords):
                continue
            func = node.func
            is_loads = (
                isinstance(func, ast.Attribute)
                and func.attr in {"loads", "load"}
                and isinstance(func.value, ast.Name)
                and func.value.id in modules
            ) or (isinstance(func, ast.Name) and func.id in loaders)
            if not is_loads:
                continue
            arg = node.args[0] if node.args else node.keywords[0].value  # `s=` / `fp=` form
            fn = scope[-1] if scope else tree
            if id(fn) not in taint_by_scope:
                taint_by_scope[id(fn)] = local_taint(fn, _direct_subprocess_output)
            if markers_in(arg, taint_by_scope[id(fn)], _direct_subprocess_output):
                lines.append(node.lineno)
        if lines:
            sites[rel] = lines
    return sites


def find_subprocess_json_violations(*roots: Path, budget: Mapping[str, int] | None = None) -> list[str]:
    """`subprocess-json`: `json.loads` of subprocess output (direct, `check_output`, or via a local) outside owners."""
    return check_budget(
        _subprocess_json_sites(roots),
        SUBPROCESS_JSON_BUDGET if budget is None else budget,
        "`json.loads` of subprocess output outside github.py/workflows.py; "
        "run the command through `antigravity_guard.github._run_gh_json`, which fails closed on malformed JSON",
    )


# --- workflow-args and issue-comment-blocks ----------------------------------------------------------------------


def _string_set_assigned_to(tree: ast.AST, name: str) -> set[str]:
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets):
            return string_constants(n.value)
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == name and n.value:
            return string_constants(n.value)
    return set()


def find_workflow_arg_violations(workflows_dir: Path, engine_file: Path | None = None) -> list[str]:
    """`workflow-args`: keys a `workflow.py` reads are declared in `workflow.json`, and read by constant key.

    With `engine_file`, a workflow listed in `NORMALIZED_ARGUMENTS` must also match the engine's normalized key set.
    """
    found: list[str] = []
    for wf_dir in sorted(p for p in workflows_dir.iterdir() if p.is_dir()):
        script, manifest_path = wf_dir / "workflow.py", wf_dir / "workflow.json"
        if not script.is_file() or not manifest_path.is_file():
            continue
        declared = set(json.loads(manifest_path.read_text(encoding="utf-8"))["args"].get("properties", {}))
        rel = f"{wf_dir.name}/workflow.py"
        for node in ast.walk(parse(script)):
            key: ast.expr | None = None
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in _ARGS_NAMES
                and node.args
            ):
                key = node.args[0]
            elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id in _ARGS_NAMES:
                key = node.slice
            if key is None:
                continue
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                found.append(
                    violation(rel, node, "args read by a non-constant key; use a literal key declared in workflow.json")
                )
            elif key.value not in declared:
                found.append(violation(rel, node, f"args key `{key.value}` missing from workflow.json"))
        normalized_name = NORMALIZED_ARGUMENTS.get(wf_dir.name)
        if engine_file is not None and normalized_name is not None:
            normalized = _string_set_assigned_to(parse(engine_file), normalized_name)
            if normalized != declared:
                diff = sorted(normalized ^ declared)
                found.append(f"{rel}: workflow.json and `{normalized_name}` disagree on args {diff}")
    return found


def find_ad_hoc_comment_format_violations(workflows_dir: Path) -> list[str]:
    """`issue-comment-blocks`: workflow scripts must not call `format_issue_comments` themselves."""
    found: list[str] = []
    for path, rel in iter_python(workflows_dir):
        found.extend(
            violation(
                rel,
                n,
                "use `antigravity_guard.workflows.issue_comments_block` / `issue_context_block`, "
                "not `format_issue_comments`",
            )
            for n in ast.walk(parse(path))
            if isinstance(n, ast.Call) and call_name(n) == "format_issue_comments"
        )
    return found


# --- private-helper-test-calls -----------------------------------------------------------------------------------

_PACKAGE = "antigravity_guard"


def src_module_names() -> frozenset[str]:
    return frozenset(p.stem for p in SRC_ROOT.glob("*.py"))


def private_helper_calls(tests_root: Path, src_modules: frozenset[str]) -> dict[str, list[int]]:
    """Map `test_file::module._helper` to the lines where a test calls that private helper directly."""
    sites: dict[str, list[int]] = {}
    for path, rel in iter_python(tests_root, pattern="test_*.py"):
        tree = parse(path)
        modules: dict[str, str] = {}  # name used in the test -> antigravity_guard module
        privates: dict[str, str] = {}  # imported private name -> "module._name"
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module == _PACKAGE:
                modules |= {a.asname or a.name: a.name for a in n.names if a.name in src_modules}
            elif isinstance(n, ast.ImportFrom) and n.module and n.module.startswith(f"{_PACKAGE}."):
                module = n.module[len(_PACKAGE) + 1 :]
                privates |= {a.asname or a.name: f"{module}.{a.name}" for a in n.names if a.name.startswith("_")}
            elif isinstance(n, ast.Import):
                for a in n.names:
                    if a.name.startswith(f"{_PACKAGE}."):
                        modules[a.asname or a.name] = a.name[len(_PACKAGE) + 1 :]
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            key: str | None = None
            if isinstance(f, ast.Attribute) and f.attr.startswith("_") and not f.attr.startswith("__"):
                base = ast.unparse(f.value)
                module = modules.get(base)
                if module is None and base.startswith(f"{_PACKAGE}."):
                    candidate = base[len(_PACKAGE) + 1 :]
                    module = candidate if candidate in src_modules else None
                if module is not None:
                    key = f"{rel}::{module}.{f.attr}"
            elif isinstance(f, ast.Name) and f.id in privates:
                key = f"{rel}::{privates[f.id]}"
            if key is not None:
                sites.setdefault(key, []).append(n.lineno)
    return sites


def load_private_helper_baseline() -> dict[str, int]:
    return json.loads(PRIVATE_HELPER_BASELINE_PATH.read_text(encoding="utf-8"))


def find_private_helper_test_violations(
    tests_root: Path, src_modules: frozenset[str], baseline: Mapping[str, int]
) -> list[str]:
    """`private-helper-test-calls`: per-helper counts above the baseline, or a baseline above the real count."""
    return check_budget(
        private_helper_calls(tests_root, src_modules),
        baseline,
        "direct call to a private helper; test it through the public function that uses it",
    )
