"""AST architecture ratchets (ADR-0009, ADR-0013): finders only; the assertions live in `test_architecture_invariants.py`.

Every finder takes root directories and returns violation strings (`rel/path.py:LINE: message`), so the same code
runs against the real tree and a synthetic `tmp_path` tree. Messages name the canonical module and function to use.

Ratchets, by name:

- `git-subprocess`, `gh-subprocess`, `duplicate-helpers`: raw `subprocess.*` calls for `git` (literal or locally
  assigned `argv`, outside `_git.py`) and `gh` (literal or locally assigned `argv`, outside `github.py` / budget)
  across `src/` and `plugin/workflows/`, plus copied `_run_git` / `_clean_env` / `_cli_mod` helpers
  (`find_architecture_violations`).
- `commit-message-join`: only `telemetry.commit_message_text` joins `messageHeadline` and `messageBody`.
- `untrusted-wording`: the untrusted-data framing lives only in `workflows._untrusted_note`.
- `subprocess-json`: `json.loads` of subprocess output routes through `github.run_gh_json` (remaining sites budgeted).
- `workflow-args`: Bundled Workflow `args` keys are declared in `workflow.json`.
- `issue-comment-blocks`: workflow scripts embed issue comments through the shared `wf.*_block` helpers.
- `private-helper-test-calls`: direct test calls to `antigravity_guard` private helpers.
- `module-tiers`: every `src/antigravity_guard/` module is assigned a tier (ADR-0013) and intra-package static or
  `import_module(...)` imports flow downward (or along explicit acyclic same-tier edges).
- `src-private-access`: cross-module `src/antigravity_guard/` `from <mod> import _*` imports and `<mod>._*` attribute
  accesses (Tier 0 internal module imports such as `_git` and dunders remain allowed).

Budgets (allowlists and baselines) are `{key: count}` maps checked by `check_budget`: exceeding a budget fails, and a
budget above the real count also fails until it is lowered, so budgets only shrink.

Known limits (accepted, not detected): wording or joins assembled across several statements (`parts.append(...)`,
`s += ...`) or through non-constant values, `getattr`/`exec`/`os.system` indirection, a command list or subprocess
output returned from another function or mutated at index 0, non-constant `import_module(...)` arguments, and a private
helper reached through a variable holding a module.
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
GH_OWNER: Owner = ("github.py", None)
SUBPROCESS_JSON_OWNER: Owner = ("github.py", "run_gh_json")

# Pre-existing violations, counted per file. These only shrink (see `check_budget`).
CLI_MOD_BUDGET: dict[str, int] = {"github.py": 1, "hooks.py": 1, "telemetry.py": 1}
GH_SUBPROCESS_BUDGET: dict[str, int] = {"issue_lint.py": 2, "telemetry.py": 1, "workflows.py": 2}
SUBPROCESS_JSON_BUDGET: dict[str, int] = {"github.py": 6, "workflows.py": 5, "issue_lint.py": 2}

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
        if allowed <= 0 or actual < allowed:
            found.append(f"{key}: budget {allowed} exceeds actual {actual}; lower it (budgets only shrink)")
    return found


# --- git / gh subprocess and duplicate helpers --------------------------------------------------------------------


_SUBPROCESS_FUNCS = frozenset({"run", "Popen", "check_output", "check_call", "call"})
_TRACKED_BINARIES = frozenset({"git", "gh"})
_NESTED_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _subprocess_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Names bound to the `subprocess` module and names directly imported from `subprocess` in `tree`."""
    modules, funcs = set(), set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name == "subprocess":
                    modules.add(a.asname or a.name)
        elif isinstance(n, ast.ImportFrom) and n.module == "subprocess":
            for a in n.names:
                if a.name in _SUBPROCESS_FUNCS:
                    funcs.add(a.asname or a.name)
    return modules, funcs


def _argv_head_binaries(expr: ast.AST, held: Mapping[str, set[str]]) -> set[str]:
    """Return tracked binary names (`git`/`gh`) at index 0 of `expr` (literal or locally assigned sequence)."""
    if isinstance(expr, ast.Name):
        return set(held.get(expr.id, ()))
    if isinstance(expr, ast.IfExp):
        return _argv_head_binaries(expr.body, held) | _argv_head_binaries(expr.orelse, held)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        if isinstance(expr.left, (ast.List, ast.Tuple)) and not expr.left.elts:
            return _argv_head_binaries(expr.right, held)
        return _argv_head_binaries(expr.left, held)
    if isinstance(expr, (ast.List, ast.Tuple)) and expr.elts:
        head = expr.elts[0]
        if isinstance(head, ast.Constant) and isinstance(head.value, str) and head.value in _TRACKED_BINARIES:
            return {head.value}
        if isinstance(head, ast.Starred):
            return _argv_head_binaries(head.value, held)
    return set()


def _iter_scope_nodes(scope_node: ast.AST) -> Iterator[ast.AST]:
    """Yield AST nodes belonging directly to `scope_node`, descending into control flow but not nested scopes."""
    stack = list(reversed(list(ast.iter_child_nodes(scope_node))))
    while stack:
        node = stack.pop()
        if isinstance(node, _NESTED_SCOPE_NODES):
            continue
        yield node
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _scope_param_names(scope_node: ast.AST) -> set[str]:
    """Return parameter names bound by a function definition (empty for non-functions)."""
    if not isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return set()
    args = scope_node.args
    params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg:
        params.append(args.vararg)
    if args.kwarg:
        params.append(args.kwarg)
    return {p.arg for p in params}


def local_argv_binaries(
    scope_node: ast.AST | None, *, inherited: Mapping[str, set[str]] | None = None
) -> dict[str, set[str]]:
    """Map variable names to tracked binaries (`git`/`gh`) within `scope_node` (fixed-point, no nested-scope leaks)."""
    held: dict[str, set[str]] = {k: set(v) for k, v in (inherited or {}).items()}
    if scope_node is None:
        return held
    pairs: list[tuple[ast.AST, ast.AST]] = []
    local_rebinds = _scope_param_names(scope_node)
    for n in _iter_scope_nodes(scope_node):
        if isinstance(n, ast.Assign):
            for t in n.targets:
                pairs.append((t, n.value))
                if isinstance(t, ast.Name):
                    local_rebinds.add(t.id)
        elif isinstance(n, ast.AnnAssign) and n.value is not None:
            pairs.append((n.target, n.value))
            if isinstance(n.target, ast.Name):
                local_rebinds.add(n.target.id)
    for name in local_rebinds:
        held.pop(name, None)
    changed = True
    while changed:
        changed = False
        for target, value in pairs:
            if isinstance(target, ast.Name):
                bins = _argv_head_binaries(value, held)
                prev = held.get(target.id, set())
                if bins - prev:
                    held.setdefault(target.id, set()).update(bins)
                    changed = True
    return held


def _is_subprocess_run(
    node: ast.Call,
    binary: str,
    held: Mapping[str, set[str]],
    subproc_modules: set[str],
    subproc_funcs: set[str],
) -> bool:
    """`subprocess.run/Popen/check_output/...([binary, ...] | cmd)` (literal or variable), positional or `args=`."""
    func = node.func
    is_call = (
        isinstance(func, ast.Attribute)
        and func.attr in _SUBPROCESS_FUNCS
        and isinstance(func.value, ast.Name)
        and func.value.id in subproc_modules
    ) or (isinstance(func, ast.Name) and func.id in subproc_funcs)
    if not is_call:
        return False
    first = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "args"), None)
    return first is not None and binary in _argv_head_binaries(first, held)


def subprocess_call_lines(path: Path, binary: str) -> list[int]:
    """Line numbers in `path` calling `subprocess.*` with `binary` (literal or locally assigned `argv`)."""
    tree = parse(path)
    subproc_modules, subproc_funcs = _subprocess_aliases(tree)
    if not subproc_modules and not subproc_funcs:
        return []
    taint_by_chain: dict[tuple[int, ...], dict[str, set[str]]] = {(id(tree),): local_argv_binaries(tree)}
    lines: list[int] = []
    for node, scope in walk(tree):
        if not isinstance(node, ast.Call):
            continue
        chain = (tree, *scope)
        key = tuple(id(s) for s in chain)
        if key not in taint_by_chain:
            parent_held = taint_by_chain[(id(tree),)]
            prefix_key = (id(tree),)
            for s in scope:
                prefix_key = (*prefix_key, id(s))
                if prefix_key not in taint_by_chain:
                    taint_by_chain[prefix_key] = local_argv_binaries(s, inherited=parent_held)
                parent_held = taint_by_chain[prefix_key]
        if _is_subprocess_run(node, binary, taint_by_chain[key], subproc_modules, subproc_funcs):
            lines.append(node.lineno)
    return lines


def _subprocess_sites(roots: tuple[Path, ...], binary: str, owner: Owner) -> dict[str, list[int]]:
    sites: dict[str, list[int]] = {}
    owner_path = (roots[0] / owner[0]).resolve() if roots else None
    for path, rel in iter_python(*roots):
        if owner_path is not None and path.resolve() == owner_path:
            continue
        lines = subprocess_call_lines(path, binary)
        if lines:
            sites.setdefault(rel, []).extend(lines)
    return sites


def _sites(roots: tuple[Path, ...], is_site: Callable[[ast.AST], bool]) -> dict[str, list[int]]:
    """Map each file (relative path) to the line numbers of nodes matching `is_site`."""
    sites: dict[str, list[int]] = {}
    for path, rel in iter_python(*roots):
        lines = [getattr(n, "lineno", 0) for n in ast.walk(parse(path)) if is_site(n)]
        if lines:
            sites[rel] = lines
    return sites


def find_architecture_violations(
    *roots: Path,
    cli_mod_budget: Mapping[str, int] = CLI_MOD_BUDGET,
    gh_budget: Mapping[str, int] = GH_SUBPROCESS_BUDGET,
) -> list[str]:
    """`git-subprocess`, `gh-subprocess` and `duplicate-helpers` over `roots` (budgets default to the real ones)."""
    found = check_budget(
        _subprocess_sites(roots, "git", GIT_OWNER),
        {},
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
        _subprocess_sites(roots, "gh", GH_OWNER),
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
        tree = parse(path)
        modules, loaders = _json_aliases(tree)
        taint_by_scope: dict[int, dict[str, set[str]]] = {}
        lines: list[int] = []
        for node, scope in walk(tree):
            if in_owner(rel, scope, SUBPROCESS_JSON_OWNER):
                continue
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
    """`subprocess-json`: `json.loads` of subprocess output (direct, `check_output`, or via a local) outside owner."""
    return check_budget(
        _subprocess_json_sites(roots),
        SUBPROCESS_JSON_BUDGET if budget is None else budget,
        "`json.loads` of subprocess output outside `github.run_gh_json`; "
        "run the command through `antigravity_guard.github.run_gh_json`, which fails closed on malformed JSON",
    )


# --- workflow-args and issue-comment-blocks ----------------------------------------------------------------------


def find_workflow_arg_violations(workflows_dir: Path) -> list[str]:
    """`workflow-args`: keys a `workflow.py` reads are declared in `workflow.json`, and read by constant key."""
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


def src_module_names(src_dir: Path = SRC_ROOT) -> frozenset[str]:
    return frozenset(p.stem for p in src_dir.glob("*.py"))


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


# --- module-tiers (ADR-0013) -------------------------------------------------------------------------------------

MODULE_TIERS: dict[str, int] = {
    # Tier 0: Substrate Primitives
    "__init__": 0,
    "_git": 0,
    "git_worktree": 0,
    "github": 0,
    # Tier 1: Provenance & Evidence Primitives
    "skill_receipts": 1,
    "skill_discovery": 1,
    "claude_usage": 1,
    "issue_audit": 1,
    # Tier 2: Governance & Orchestration Engines
    "telemetry": 2,
    "skill_audit": 2,
    "issue_lint": 2,
    "workflow_engine": 2,
    "workflows": 2,
    "plugin_sync": 2,
    # Tier 3: Outer Adapters & Entry Seams
    "hooks": 3,
    "workflow_adapter": 3,
    "workflow_cli": 3,
    "cli": 3,
}

ALLOWED_SAME_TIER_EDGES: frozenset[tuple[str, str]] = frozenset(
    {
        # Tier 0
        ("git_worktree", "_git"),
        ("github", "_git"),
        ("github", "git_worktree"),
        # Tier 1
        ("skill_discovery", "skill_receipts"),
        ("claude_usage", "skill_receipts"),
        ("issue_audit", "skill_receipts"),
        # Tier 2
        ("workflows", "issue_lint"),
        # Tier 3
        ("cli", "hooks"),
        ("cli", "workflow_cli"),
        ("workflow_cli", "workflow_adapter"),
    }
)

# Pre-existing upward/cyclic import edges in `src/antigravity_guard/`, keyed by `rel::target`. Shrink-only.
TIER_IMPORT_BUDGET: dict[str, int] = {
    "github.py::cli": 1,
    "github.py::telemetry": 1,
    "hooks.py::cli": 1,
    "telemetry.py::cli": 1,
}


def _importlib_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Names bound to `importlib` and names bound directly to `importlib.import_module` in `tree`."""
    modules, loaders = set(), set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name == "importlib":
                    modules.add(a.asname or a.name)
        elif isinstance(n, ast.ImportFrom) and n.module == "importlib":
            for a in n.names:
                if a.name == "import_module":
                    loaders.add(a.asname or a.name)
    return modules, loaders


def _is_import_module_call(node: ast.Call, importlib_modules: set[str], importlib_loaders: set[str]) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "import_module"
        and isinstance(func.value, ast.Name)
        and func.value.id in importlib_modules
    ) or (isinstance(func, ast.Name) and func.id in importlib_loaders)


def _iter_package_imports(tree: ast.AST, known_modules: frozenset[str]) -> Iterator[tuple[int, str]]:
    """Yield `(lineno, target_module)` for static and `import_module(...)` intra-package imports."""
    prefix = f"{_PACKAGE}."
    importlib_modules, importlib_loaders = _importlib_aliases(tree)
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name.startswith(prefix):
                    yield n.lineno, a.name[len(prefix) :].split(".", 1)[0]
        elif isinstance(n, ast.ImportFrom):
            if (n.level == 0 and n.module == _PACKAGE) or (n.level == 1 and n.module is None):
                for a in n.names:
                    yield n.lineno, a.name if a.name in known_modules else "__init__"
            elif n.level == 0 and n.module and n.module.startswith(prefix):
                yield n.lineno, n.module[len(prefix) :].split(".", 1)[0]
            elif n.level == 1 and n.module:
                yield n.lineno, n.module.split(".", 1)[0]
        elif isinstance(n, ast.Call) and _is_import_module_call(n, importlib_modules, importlib_loaders):
            arg = n.args[0] if n.args else next((kw.value for kw in n.keywords if kw.arg == "name"), None)
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                if arg.value.startswith(prefix):
                    yield n.lineno, arg.value[len(prefix) :].split(".", 1)[0]
                elif arg.value.startswith(".") and not arg.value.startswith("..") and len(arg.value) > 1:
                    pkg_arg = (
                        n.args[1]
                        if len(n.args) > 1
                        else next((kw.value for kw in n.keywords if kw.arg == "package"), None)
                    )
                    if (
                        isinstance(pkg_arg, ast.Constant)
                        and isinstance(pkg_arg.value, str)
                        and pkg_arg.value != _PACKAGE
                    ):
                        continue
                    yield n.lineno, arg.value[1:].split(".", 1)[0]


def find_module_tier_violations(
    src_dir: Path,
    *,
    tiers: Mapping[str, int] = MODULE_TIERS,
    allowed_same_tier: frozenset[tuple[str, str]] = ALLOWED_SAME_TIER_EDGES,
    budget: Mapping[str, int] = TIER_IMPORT_BUDGET,
) -> list[str]:
    """`module-tiers`: every module in `src_dir` is tiered and imports flow downward (or along allowed same-tier edges)."""
    found: list[str] = []
    sites: dict[str, list[int]] = {}
    known = src_module_names(src_dir) | frozenset(tiers)
    for path, rel in iter_python(src_dir):
        mod = rel[:-3]
        if mod not in tiers:
            found.append(f"{rel}:1: module `{mod}` is missing from MODULE_TIERS; assign a tier per ADR-0013")
            continue
        mod_tier = tiers[mod]
        for lineno, target in _iter_package_imports(parse(path), known):
            if target == mod or target not in tiers:
                continue
            target_tier = tiers[target]
            if target_tier > mod_tier or (target_tier == mod_tier and (mod, target) not in allowed_same_tier):
                sites.setdefault(f"{rel}::{target}", []).append(lineno)
    found.extend(
        check_budget(
            sites,
            budget,
            "disallowed upward or same-tier import across ADR-0013 seam layers; route through a lower-tier seam",
        )
    )
    return found


# --- src-private-access (ADR-0013) -------------------------------------------------------------------------------

# Pre-existing cross-module private-member imports and attribute accesses inside `src/antigravity_guard/`. Shrink-only.
SRC_PRIVATE_ACCESS_BUDGET: dict[str, int] = {
    "hooks.py::skill_receipts._resolve_repo_root": 1,
    "issue_audit.py::skill_receipts._extract_child_subagent_ids": 1,
    "issue_audit.py::skill_receipts._git_files": 1,
    "issue_audit.py::skill_receipts._resolve_repo_root": 1,
    "issue_lint.py::skill_receipts._pattern_matches": 1,
    "issue_lint.py::skill_receipts._resolve_repo_root": 1,
    "plugin_sync.py::skill_discovery._parse_frontmatter": 1,
    "skill_audit.py::skill_receipts._normalize_skill_name": 1,
    "skill_audit.py::skill_receipts._pattern_matches": 1,
    "skill_audit.py::skill_receipts._resolve_repo_root": 1,
    "skill_discovery.py::skill_receipts._normalize_skill_name": 1,
    "telemetry.py::skill_receipts._extract_child_subagent_ids": 1,
    "workflow_adapter.py::issue_audit._validate_review_evidence": 1,
    "workflow_adapter.py::issue_audit._verify_subagent_transcript": 1,
    "workflows.py::github._parse_remote_slug": 1,
    "workflows.py::issue_lint._extract_referenced_paths": 1,
    "workflows.py::issue_lint._extract_skill_review_criteria": 1,
    "workflows.py::skill_receipts._git_files": 1,
    "workflows.py::skill_receipts._pattern_matches": 1,
}


def _is_private_member(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _attr_base_parts(node: ast.AST) -> tuple[str, ...] | None:
    """Return `(name,)` or `(root, attr)` for simple module-access bases; `None` for arbitrary expressions."""
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return (node.value.id, node.attr)
    return None


def _scope_import_aliases(
    scope_node: ast.AST,
    src_modules: frozenset[str],
    rel: str,
    mod: str,
    sites: dict[str, list[int]],
    *,
    inherited_mods: Mapping[str, str],
    inherited_pkgs: set[str],
) -> tuple[dict[str, str], set[str]]:
    """Collect module/package aliases visible in `scope_node` (dropping local shadows) and record private imports."""
    prefix = f"{_PACKAGE}."
    mod_aliases = dict(inherited_mods)
    pkg_aliases = set(inherited_pkgs)
    nodes = list(_iter_scope_nodes(scope_node))
    local_rebinds = _scope_param_names(scope_node)
    for n in nodes:
        if isinstance(n, ast.Assign):
            local_rebinds.update(t.id for t in n.targets if isinstance(t, ast.Name))
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            local_rebinds.add(n.target.id)
    for name in local_rebinds:
        mod_aliases.pop(name, None)
        pkg_aliases.discard(name)
    for n in nodes:
        if isinstance(n, ast.ImportFrom):
            if (n.level == 0 and n.module == _PACKAGE) or (n.level == 1 and n.module is None):
                for a in n.names:
                    if a.name in src_modules:
                        mod_aliases[a.asname or a.name] = a.name
                    elif mod != "__init__" and _is_private_member(a.name):
                        sites.setdefault(f"{rel}::__init__.{a.name}", []).append(n.lineno)
            elif (n.level == 0 and n.module and n.module.startswith(prefix)) or (n.level == 1 and n.module):
                target = (
                    n.module[len(prefix) :].split(".", 1)[0]
                    if n.level == 0 and n.module
                    else (n.module or "").split(".", 1)[0]
                )
                if target != mod and target in src_modules:
                    for a in n.names:
                        if _is_private_member(a.name):
                            sites.setdefault(f"{rel}::{target}.{a.name}", []).append(n.lineno)
        elif isinstance(n, ast.Import):
            for a in n.names:
                if a.name == _PACKAGE:
                    pkg_aliases.add(a.asname or a.name)
                elif a.name.startswith(prefix):
                    target = a.name[len(prefix) :].split(".", 1)[0]
                    if target in src_modules:
                        if a.asname:
                            mod_aliases[a.asname] = target
                        else:
                            pkg_aliases.add(_PACKAGE)
    return mod_aliases, pkg_aliases


def _scan_file_private_accesses(path: Path, rel: str, src_modules: frozenset[str], sites: dict[str, list[int]]) -> None:
    """Record cross-module private imports and attribute accesses in one `src/` file."""
    mod = rel[:-3]
    tree = parse(path)
    root_aliases = _scope_import_aliases(tree, src_modules, rel, mod, sites, inherited_mods={}, inherited_pkgs=set())
    aliases_by_chain: dict[tuple[int, ...], tuple[dict[str, str], set[str]]] = {(id(tree),): root_aliases}

    def resolve_chain(scope_nodes: tuple[ast.AST, ...]) -> tuple[dict[str, str], set[str]]:
        cur_mods, cur_pkgs = root_aliases
        prefix_key = (id(tree),)
        for s in scope_nodes:
            prefix_key = (*prefix_key, id(s))
            if prefix_key not in aliases_by_chain:
                aliases_by_chain[prefix_key] = _scope_import_aliases(
                    s, src_modules, rel, mod, sites, inherited_mods=cur_mods, inherited_pkgs=cur_pkgs
                )
            cur_mods, cur_pkgs = aliases_by_chain[prefix_key]
        return cur_mods, cur_pkgs

    for n, scope in walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            resolve_chain((*scope, n))
        if not isinstance(n, ast.Attribute) or not _is_private_member(n.attr):
            continue
        parts = _attr_base_parts(n.value)
        if parts is None:
            continue
        mod_aliases, pkg_aliases = resolve_chain(scope)
        target: str | None = None
        if len(parts) == 1:
            if parts[0] in mod_aliases:
                target = mod_aliases[parts[0]]
            elif parts[0] in pkg_aliases and n.attr not in src_modules:
                target = "__init__"
        elif parts[0] in pkg_aliases and parts[1] in src_modules:
            target = parts[1]
        if target is not None and target != mod:
            sites.setdefault(f"{rel}::{target}.{n.attr}", []).append(n.lineno)


def _src_private_access_sites(src_dir: Path) -> dict[str, list[int]]:
    """Map `rel::target._member` to line numbers for cross-module private imports and attribute accesses."""
    src_modules = src_module_names(src_dir)
    sites: dict[str, list[int]] = {}
    for path, rel in iter_python(src_dir):
        _scan_file_private_accesses(path, rel, src_modules, sites)
    return sites


def find_src_private_access_violations(
    src_dir: Path, *, budget: Mapping[str, int] = SRC_PRIVATE_ACCESS_BUDGET
) -> list[str]:
    """`src-private-access`: cross-module `src/` private imports and attribute accesses outside shrink-only budget."""
    return check_budget(
        _src_private_access_sites(src_dir),
        budget,
        "cross-module private member access; promote to a public interface or extract a Tier 0/1 primitive (ADR-0013)",
    )
