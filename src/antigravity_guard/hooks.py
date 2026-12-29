"""Antigravity PreToolUse, PostToolUse, and Stop lifecycle harness hook handlers."""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import re
import shlex
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from antigravity_guard._git import run_git_stdout
from antigravity_guard.git_worktree import resolve_git_context, resolve_trusted_cwd
from antigravity_guard.issue_audit import handle_stop_hook, verify_issue_audits
from antigravity_guard.skill_receipts import (
    CLAUDE_SHELL_TOOLS,
    SESSION_ID_SAFE_RE,
    SESSION_TRAILER_ALTERNATION,
    SessionTrailerLabel,
    _resolve_repo_root,
    capture_post_tool_skill_receipt,
    collect_pending_footers,
    payload_is_claude,
    verify_skills,
)

_NO_VERIFY_RE = re.compile(r"(?:^|\s)(?:--no-verify|-n)(?:\s|$)")
# `git commit` short options whose value is the rest of the token, or the next token when nothing is attached.
_COMMIT_SHORT_VALUE_FLAGS = frozenset("mFcCtU")
# `git commit` short options whose optional value can only be attached.
_COMMIT_SHORT_ATTACHED_FLAGS = frozenset("Su")
# The shortest forms of `--no-verify` that git accepts start here; anything shorter is ambiguous with `--no-verbose`.
_NO_VERIFY_MIN_PREFIX = "--no-veri"
_GIT_CONFIG_FLAGS = frozenset({"-c", "--config-env"})
_HOOKS_PATH_KEY = "core.hookspath"
_HOOKS_PATH_ENV_RE = re.compile(r"(?i)\bGIT_CONFIG_(?:KEY_\d+|PARAMETERS)=\S*core\.hookspath")
# `git config` options whose value is the next token.
_CONFIG_VALUE_FLAGS = frozenset(
    {"-f", "--file", "--blob", "-t", "--type", "--default", "--comment", "--value", "--url"}
)
_CONFIG_VERBS = frozenset({"get", "list", "edit", "set", "unset", "remove-section", "rename-section"})
# The option forms of those verbs, by the shortest prefix that git accepts for each.
_CONFIG_VERB_OPTIONS = {
    "-l": "list",
    "-e": "edit",
    "--ge": "get",
    "--li": "list",
    "--ed": "edit",
    "--un": "unset",
    "--rem": "remove-section",
    "--ren": "rename-section",
}
_DASH_F_RE = re.compile(r"(?:^|\s)-F\s+(?:\"([^\"]+)\"|'([^']+)'|([^\s]+))")
_ENV_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Shell reserved words that can prefix a command in the same segment (`{ cd x; ...; }`, `if cd x`, `then cd x`, `! cmd`).
_RESERVED_PREFIXES = frozenset({"{", "!", "if", "elif", "while", "until", "then", "do", "else", "time"})
_SHELL_NAMES = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
# Command wrappers that run their trailing command; value = flags that consume the next token.
_WRAPPER_ARG_FLAGS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "--chdir"}),
    "env": frozenset({"-u", "-C", "-S", "--chdir"}),
    "nice": frozenset({"-n"}),
    "command": frozenset(),
    "builtin": frozenset(),
    "nohup": frozenset(),
    "time": frozenset(),
    "exec": frozenset({"-a"}),
}
# Wrapper options that change the directory of the wrapped command.
_WRAPPER_CHDIR_FLAGS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-D", "--chdir"}),
    "env": frozenset({"-C", "--chdir"}),
}
# First token of the segment that `_split_shell_segments` adds before a command with such an option.
_CHDIR_MARK = "<chdir>"
_MAX_UNWRAP_DEPTH = 4
_GH_ARG_FLAGS = frozenset({"-R", "--repo", "--hostname"})
_GH_GLOBAL_BOOL_FLAGS = frozenset({"-h", "--help", "--version"})
_PROTECTED_BRANCHES = frozenset({"main", "master"})
# Per-call `gh` budget for the merge gate, sized so the usual calls of one merge (PR view + 3 telemetry calls + repo slug)
# fit in `_MERGE_DEADLINE_SEC`. Extra pages or fallbacks can still reach the deadline, which denies.
_GATE_GH_TIMEOUT_SEC = 8
# Total budget for a command that merges, however many merges, pages or git calls it needs. A PreToolUse hook that
# outlives the manifest `timeout` (60s) is non-blocking (fail-open) in Claude Code, so the guard must deny before that.
_MERGE_DEADLINE_SEC = 45
_GIT_ARG_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"})
# Upper bound on the directories to look up for one merge after `cd` segments; more than this denies.
_MAX_MERGE_DIRS = 6
_MERGE_ABORT_FLAGS = frozenset({"--abort", "--continue", "--quit"})
_ADD_WILDCARD_ARGS = frozenset({"-A", "--all", "-u", "--update", ".", ".."})


def _cli_mod() -> Any:
    return importlib.import_module("antigravity_guard.cli")


def _lex_segments(cmd_line: str) -> list[list[str]]:
    """Splits a shell command string into raw command-segment token lists."""
    try:
        lexer = shlex.shlex(cmd_line, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace_split = True
        lexer.whitespace = " \t\r"  # newline is a command separator, not whitespace
        lexer.commenters = ""  # a mid-word '#' (`echo a#b`) must not hide the rest of the line
        tokens = list(lexer)
    except ValueError:
        # No `\s*` around the operators: it is quadratic on long runs of spaces, and `split()` strips them anyway.
        return [seg.split() for seg in re.split(r"&&|\|\||[;&|()\n]", cmd_line) if seg.strip()]

    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok and set(tok) <= set(";&|()\n"):  # an empty quoted argument is not an operator
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _split_command_prefix(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Splits a segment into `(directories, command)`.

    Leading reserved words (`{`, `then`), `VAR=value` assignments and wrapper commands (`sudo`, `env`, ...) are dropped.
    `directories` holds the values of wrapper options that change the directory, such as `env -C <dir>`.
    """
    dirs: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx].strip("`")
        if tok in _RESERVED_PREFIXES or _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        wrapper = Path(tok).name
        arg_flags = _WRAPPER_ARG_FLAGS.get(wrapper)
        if arg_flags is None:
            break
        idx += 1
        while idx < len(tokens) and tokens[idx].startswith("-"):
            name, attached, value = _split_flag(tokens[idx], arg_flags)
            idx += 1
            if name in arg_flags and not attached:
                value = tokens[idx] if idx < len(tokens) else ""
                idx += 1
            if name in _WRAPPER_CHDIR_FLAGS.get(wrapper, ()):
                dirs.append(value)
    return dirs, [t.strip("`") for t in tokens[idx:]]


def _strip_command_prefix(tokens: list[str]) -> list[str]:
    """Drops leading reserved words, `VAR=value` assignments and wrapper commands from a segment."""
    return _split_command_prefix(tokens)[1]


def _nested_script(tokens: list[str]) -> str | None:
    """Returns the script that `eval <words>` or a `bash -c '<script>'` style invocation runs, if `tokens` is one."""
    if tokens and tokens[0] == "eval":
        return " ".join(tokens[2:] if tokens[1:2] == ["--"] else tokens[1:])
    if not tokens or Path(tokens[0]).name not in _SHELL_NAMES:
        return None
    for idx in range(1, len(tokens) - 1):
        tok = tokens[idx]
        if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
            return tokens[idx + 1]
    return None


def _split_shell_segments(cmd_line: str, _depth: int = 0) -> list[list[str]]:
    """Splits a command string into effective command segments.

    Env-assignment prefixes and wrappers are stripped, `eval` and `sh -c '...'` scripts are expanded in place, and the
    command names of a `gh` call are moved before its flags, so the git/gh gates see the command that would actually
    run. A `[_CHDIR_MARK, <dir>]` segment comes before a command whose wrapper changes the directory.

    Raises ValueError when scripts are nested too deeply to read, so the PreToolUse hook denies the command.
    """
    out: list[list[str]] = []
    for raw in _lex_segments(cmd_line):
        dirs, seg = _split_command_prefix(raw)
        out.extend([_CHDIR_MARK, target] for target in dirs)
        script = _nested_script(seg)
        if script is not None:
            if _depth >= _MAX_UNWRAP_DEPTH:
                raise ValueError(f"shell scripts are nested more than {_MAX_UNWRAP_DEPTH} levels deep")
            out.extend(_split_shell_segments(script, _depth + 1))
        elif seg:
            gh = _gh_subcommand(seg)
            out.append([seg[0], gh[0], gh[1], *gh[2]] if gh else seg)
    return out


def _git_subcommand(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Returns `(subcommand, remaining_args)` if `tokens` is a `git` invocation."""
    if not tokens or Path(tokens[0]).name != "git":
        return None
    idx = 1
    while idx < len(tokens) and tokens[idx].startswith("-"):
        idx += 2 if tokens[idx] in _GIT_ARG_FLAGS else 1
    if idx >= len(tokens):
        return None
    return tokens[idx], tokens[idx + 1 :]


def _refspec_targets_protected(token: str) -> bool:
    """True if a push refspec (`main`, `+main`, `HEAD:main`, `refs/heads/main`) updates main/master."""
    dst = token.lstrip("+").rsplit(":", 1)[-1]
    return dst.removeprefix("refs/heads/") in _PROTECTED_BRANCHES


def _is_push_segment_to_main(tokens: list[str], current_branch: str) -> bool:
    """Checks a single command segment to see if it pushes directly to main/master."""
    sub = _git_subcommand(tokens)
    if not sub or sub[0] != "push":
        return False
    args = sub[1]
    if any(t == "--tags" or t.startswith("refs/tags/") for t in args):
        return False
    pos_args = [t for t in args if not t.startswith("-")]
    if any(_refspec_targets_protected(t) for t in pos_args):
        return True
    if "--delete" in args or "-d" in args:
        return False
    refspecs = pos_args[1:]
    implicit = not refspecs or refspecs == ["HEAD"]
    return implicit and current_branch in _PROTECTED_BRANCHES


def is_direct_push_to_main(cmd_line: str, current_branch: str = "") -> bool:
    """Detects whether any `git push` segment targets protected `main` or `master` directly."""
    return any(_is_push_segment_to_main(seg, current_branch) for seg in _split_shell_segments(cmd_line))


def _extract_payload_cwd(payload: dict[str, Any], args: dict[str, Any]) -> str | None:
    """Resolves CWD from Antigravity's top-level payload fields or toolCall args."""
    cwd = payload.get("cwd")
    if not cwd and isinstance(payload.get("workspacePaths"), list) and payload["workspacePaths"]:
        cwd = payload["workspacePaths"][0]
    if not cwd and isinstance(args, dict):
        cwd = args.get("Cwd")
    return str(cwd) if isinstance(cwd, str) else None


def _find_commit_segment(segments: list[list[str]]) -> list[str] | None:
    """Returns args of the first `git commit` command segment, if present."""
    for seg in segments:
        sub = _git_subcommand(seg)
        if sub and sub[0] == "commit":
            return sub[1]
    return None


def _commit_args_skip_hooks(args: list[str]) -> bool:
    """True when `git commit` args hold `--no-verify`, a short form that git accepts, or `-n` in a cluster (`-nm`)."""
    idx = 0
    while idx < len(args) and args[idx] != "--":
        tok = args[idx]
        idx += 1
        if tok.startswith("--"):
            if tok.startswith(_NO_VERIFY_MIN_PREFIX) and "--no-verify".startswith(tok):
                return True
        elif tok.startswith("-"):
            for pos, flag in enumerate(tok[1:], start=2):
                if flag == "n":
                    return True
                if flag in _COMMIT_SHORT_VALUE_FLAGS and pos == len(tok):
                    idx += 1  # the next token is the value, for example the message of `-m`
                if flag in _COMMIT_SHORT_VALUE_FLAGS | _COMMIT_SHORT_ATTACHED_FLAGS:
                    break
    return False


def _git_options_set_hooks_path(seg: list[str]) -> bool:
    """True when the options before the git subcommand set `core.hooksPath` (`-c <key>=...`, `--config-env`)."""
    idx = 1
    while idx < len(seg) and seg[idx].startswith("-"):
        name, attached, value = _split_flag(seg[idx], _GIT_CONFIG_FLAGS)
        if name in _GIT_CONFIG_FLAGS and not attached:
            value = seg[idx + 1] if idx + 1 < len(seg) else ""
        if name in _GIT_CONFIG_FLAGS and value.partition("=")[0].lower() == _HOOKS_PATH_KEY:
            return True
        idx += 2 if seg[idx] in _GIT_ARG_FLAGS else 1
    return False


def _commit_hook_bypass(cmd_line: str, segments: list[list[str]]) -> str | None:
    """Names the way in which a command that commits skips the git hooks, or None."""
    if _NO_VERIFY_RE.search(cmd_line):
        return "`--no-verify` / `-n`"
    if any(_HOOKS_PATH_ENV_RE.search(tok) for seg in _lex_segments(cmd_line) for tok in seg):
        return "a `core.hooksPath` override"
    for seg in segments:
        sub = _git_subcommand(seg)
        if not sub or sub[0] != "commit":
            continue
        if _commit_args_skip_hooks(sub[1]):
            return "`--no-verify` / `-n`"
        if _git_options_set_hooks_path(seg):
            return "a `core.hooksPath` override"
    return None


def _config_verb_and_args(args: list[str]) -> tuple[str, list[str]]:
    """Splits `git config` args into `(verb, positional args)`; the verb is empty for `git config <key> [<value>]`."""
    verb, positional, idx = "", [], 0
    while idx < len(args):
        tok = args[idx]
        idx += 1
        if tok == "--":
            positional.extend(args[idx:])
            break
        if not tok.startswith("-"):
            positional.append(tok)
        elif tok in _CONFIG_VALUE_FLAGS:
            idx += 1
        else:
            verb = next((v for prefix, v in _CONFIG_VERB_OPTIONS.items() if tok.startswith(prefix)), verb)
    if not verb and positional and positional[0] in _CONFIG_VERBS:
        verb = positional.pop(0)
    return verb, positional


def _new_hooks_path(args: list[str]) -> str | None:
    """Returns the value that a `git config` call gives to `core.hooksPath` ("" when it removes it), else None."""
    verb, positional = _config_verb_and_args(args)
    if not positional or verb in {"get", "list", "edit"}:
        return None
    name = positional[0].lower()
    if verb in {"remove-section", "rename-section"}:
        return "" if name == "core" else None
    if name != _HOOKS_PATH_KEY:
        return None
    if verb == "unset":
        return ""
    return positional[1] if len(positional) > 1 else None


def _is_tracked_hooks_dir(value: str, repo_dir: str) -> bool:
    """True when `value` is a directory of this repository with a tracked `pre-commit` or `commit-msg` hook.

    Husky keeps its generated wrappers in `.husky/_` and the tracked hooks one level up.
    """
    root = _resolve_repo_root(repo_dir).resolve()
    target = (root / value).resolve()
    if not value or not target.is_dir() or not target.is_relative_to(root):
        return False
    tracked_dir = target.parent if target.relative_to(root).as_posix() == ".husky/_" else target
    names = [(tracked_dir / hook).relative_to(root).as_posix() for hook in ("pre-commit", "commit-msg")]
    return bool(run_git_stdout(root, "--literal-pathspecs", "ls-files", "--", *names))


def _hooks_path_config_denial(segments: list[list[str]], raw_cwd: str | None) -> dict[str, Any] | None:
    """Denies a `git config` call that points `core.hooksPath` away from the tracked hooks of the repository."""
    for seg in segments:
        sub = _git_subcommand(seg)
        value = _new_hooks_path(sub[1]) if sub and sub[0] == "config" else None
        if value is None:
            continue
        dirs = _start_dirs(segments, seg, raw_cwd)
        target = _git_dash_c_dir(seg, dirs[-1]) if dirs else None
        trusted = resolve_trusted_cwd(target) if target else None
        if trusted is None or not _is_tracked_hooks_dir(value, trusted):
            return {
                "decision": "deny",
                "reason": (
                    "[ANTIGRAVITY COMMIT GUARD BLOCKED]\nThis `git config` call changes `core.hooksPath`, which would "
                    "switch off the git hooks for later commits. Only a literal path to a directory of this "
                    "repository with a tracked `pre-commit` or `commit-msg` hook, such as `.githooks`, is permitted. "
                    "Run it on its own, from an existing checkout. Ask the user to make any other change."
                ),
            }
    return None


def _has_push_segment(segments: list[list[str]]) -> bool:
    """Returns True if any command segment is a `git push` invocation."""
    return any((_git_subcommand(seg) or ("", []))[0] == "push" for seg in segments)


def _gh_command_index(tokens: list[str], idx: int) -> int | None:
    """Returns the index of the next `gh` command name at or after `idx`, skipping flags the way `gh` (cobra) does.

    `gh` accepts the flags of a command before its name. When it looks for the name, it takes the token after any
    `--flag` or `-f` without `=` as the value of that flag, unless the flag is a known boolean.
    """
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            return None
        if tok and not tok.startswith("-"):
            return idx
        # `gh` never takes a value for a cluster such as `-sR` here, so the next token is the command name.
        takes_value = (tok.startswith("--") or len(tok) == 2) and "=" not in tok and tok not in _GH_GLOBAL_BOOL_FLAGS
        idx += 2 if takes_value else 1
    return None


def _gh_subcommand(tokens: list[str]) -> tuple[str, str, list[str]] | None:
    """Returns `(group, action, args)` for a `gh <group> <action>` call, skipping flags before each name.

    `args` is what the command itself parses: every other token, including the flags before the names.
    """
    if not tokens or Path(tokens[0]).name != "gh":
        return None
    group = _gh_command_index(tokens, 1)
    action = None if group is None else _gh_command_index(tokens, group + 1)
    if group is None or action is None:
        return None
    args = tokens[1:group] + tokens[group + 1 : action] + tokens[action + 1 :]
    return tokens[group], tokens[action], args


def _find_merge_segments(segments: list[list[str]]) -> list[list[str]]:
    """Returns every `gh pr merge` or non-abort `git merge` segment, in command order."""
    found: list[list[str]] = []
    for seg in segments:
        gh = _gh_subcommand(seg)
        if gh and gh[:2] == ("pr", "merge"):
            found.append(seg)
            continue
        sub = _git_subcommand(seg)
        if sub and sub[0] == "merge" and not any(f in _MERGE_ABORT_FLAGS for f in sub[1]):
            found.append(seg)
    return found


def _find_merge_segment(segments: list[list[str]]) -> list[str] | None:
    """Returns the first merge segment, or None."""
    found = _find_merge_segments(segments)
    return found[0] if found else None


def _extract_dash_f_path(cmd_line: str, commit_args: list[str] | None = None) -> str | None:
    """Extracts `-F <path>` or `--file <path>` from `git commit` args or raw command line."""
    args = commit_args or []
    for idx, tok in enumerate(args):
        if tok in {"-F", "--file"} and idx + 1 < len(args):
            return args[idx + 1]
        if tok.startswith("--file="):
            return tok.split("=", 1)[1]
    match = _DASH_F_RE.search(cmd_line)
    return next(g for g in match.groups() if g is not None) if match else None


def _extract_chained_git_add_paths(segments: list[list[str]], repo_root: Path) -> list[str]:
    """Extracts explicit `git add <paths>` targets preceding `git commit` in a chained command."""
    collected: list[str] = []
    for seg in segments:
        sub = _git_subcommand(seg)
        if not sub:
            continue
        if sub[0] == "commit":
            break
        if sub[0] != "add":
            continue
        if any(arg in _ADD_WILDCARD_ARGS for arg in sub[1]):
            return []
        for arg in sub[1]:
            if arg.startswith("-"):
                continue
            p = Path(arg)
            rel = p if not p.is_absolute() else p.resolve().relative_to(repo_root.resolve())
            collected.append(rel.as_posix().lstrip("./"))
    return collected


def _resolve_commit_msg_file(raw_path: str, base_dir: Path) -> Path | None:
    """Resolves `-F <file>` strictly inside `base_dir`, blocking path traversal escapes."""
    candidate = Path(raw_path.strip())
    resolved_base = base_dir.resolve()
    target = (resolved_base / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    if not target.is_relative_to(resolved_base):
        return None
    return target


def _append_trailers_to_file(msg_file: Path, trailers: list[str]) -> tuple[bool, str]:
    """Appends session and validated-by trailers to an in-repo commit message file."""
    try:
        existing = msg_file.read_text(encoding="utf-8") if msg_file.exists() else ""
        msg_file.write_text(f"{existing}\n\n" + "\n".join(trailers) + "\n", encoding="utf-8")
        return True, ""
    except OSError as exc:
        return False, f"Failed updating commit message file {msg_file}: {exc}"


def _resolve_commit_msg_text(
    cmd_line: str,
    commit_args: list[str] | None,
    trusted_cwd: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Reads `-F <msg-file>` commit message text safely inside `trusted_cwd` if `-F` is present."""
    raw_path = _extract_dash_f_path(cmd_line, commit_args)
    if not raw_path:
        return cmd_line, None
    base_dir = Path(trusted_cwd) if trusted_cwd else Path.cwd()
    msg_file = _resolve_commit_msg_file(raw_path, base_dir)
    if msg_file is None:
        return None, {
            "decision": "deny",
            "reason": (
                f"[ANTIGRAVITY SECURITY GUARD BLOCKED]\n"
                f"Blocked `-F {raw_path}` commit message path traversal outside repository root `{base_dir}`."
            ),
        }
    if msg_file.is_file():
        with contextlib.suppress(OSError):
            return msg_file.read_text(encoding="utf-8", errors="ignore"), None
    return cmd_line, None


def _check_commit_gates(
    cmd_line: str,
    conv_id: str,
    trusted_cwd: str | None,
    payload: dict[str, Any],
    segments: list[list[str]] | None = None,
    commit_args: list[str] | None = None,
    transcript_path: str | None = None,
) -> dict[str, Any] | None:
    """Blocks commits that skip git hooks and validates opt-in skill receipts & issue audit gates on commit."""
    bypass = _commit_hook_bypass(cmd_line, segments or [])
    if bypass is not None:
        return {
            "decision": "deny",
            "reason": f"[ANTIGRAVITY COMMIT GUARD BLOCKED]\nBypassing git hooks via {bypass} is prohibited.",
        }
    commit_msg_text, path_denial = _resolve_commit_msg_text(cmd_line, commit_args, trusted_cwd)
    if path_denial is not None:
        return path_denial
    if not trusted_cwd:
        return None

    ok_skills, skill_msg = verify_skills(
        trusted_cwd,
        staged_only=True,
        session_id=conv_id or None,
        transcript_path=transcript_path,
    )
    if not ok_skills:
        return {"decision": "deny", "reason": f"[ANTIGRAVITY SKILL GATE BLOCKED]\n{skill_msg}"}

    repo_root = _resolve_repo_root(trusted_cwd)
    extra_staged = _extract_chained_git_add_paths(segments or [], repo_root)
    ok_issue, issue_msg = verify_issue_audits(
        trusted_cwd,
        mode="commit",
        closing_text=commit_msg_text or cmd_line,
        transcript_path=transcript_path,
        verify_transcripts=True,
        extra_staged_paths=extra_staged,
    )
    if not ok_issue:
        return {"decision": "deny", "reason": f"[ANTIGRAVITY ISSUE GATE BLOCKED]\n{issue_msg}"}
    return None


def _has_session_trailer(cmd_line: str, trailer_label: str) -> bool:
    """True only for a real `<Label>-Session-ID: <value>` trailer, not a bare mention of the key."""
    return re.search(rf"{re.escape(trailer_label)}-Session-ID:[ \t]*[^\s\"']", cmd_line) is not None


def _collect_commit_trailers(
    cmd_line: str,
    conv_id: str,
    trusted_cwd: str | None,
    transcript_path: str | Path | None = None,
    trailer_label: SessionTrailerLabel = "Antigravity",
) -> list[str]:
    """Assembles session ID and fresh validated-by footers not already present in cmd_line."""
    trailers: list[str] = []
    if conv_id and SESSION_ID_SAFE_RE.fullmatch(conv_id) and not _has_session_trailer(cmd_line, trailer_label):
        trailers.append(f"{trailer_label}-Session-ID: {conv_id}")
    if trusted_cwd:
        repo_root = _resolve_repo_root(trusted_cwd)
        for footer in collect_pending_footers(
            repo_root,
            session_id=conv_id or None,
            transcript_path=transcript_path,
        ):
            if footer not in cmd_line:
                trailers.append(footer)
    return trailers


def _rewrite_dash_f_commit(
    cmd_line: str,
    raw_path: str,
    trusted_cwd: str | None,
    trailers: list[str],
) -> dict[str, Any]:
    """Handles `-F <msg-file>` commit rewriting inside `repo_root` with traversal checks."""
    base_dir = Path(trusted_cwd) if trusted_cwd else Path.cwd()
    msg_file = _resolve_commit_msg_file(raw_path, base_dir)
    if msg_file is None:
        return {
            "decision": "deny",
            "reason": (
                f"[ANTIGRAVITY SECURITY GUARD BLOCKED]\n"
                f"Blocked `-F {raw_path}` commit message path traversal outside repository root `{base_dir}`."
            ),
        }
    ok, err = _append_trailers_to_file(msg_file, trailers)
    if not ok:
        return {"decision": "deny", "reason": f"[ANTIGRAVITY COMMIT GUARD BLOCKED]\n{err}"}
    return {"decision": "allow", "overwrite": {"CommandLine": cmd_line}}


def _top_level_piece_spans(cmd_line: str) -> list[tuple[int, int]]:
    """Returns `(start, end)` spans of `cmd_line` split at unquoted `; & | ( )` and newlines."""
    spans: list[tuple[int, int]] = []
    start, quote, idx = 0, "", 0
    while idx < len(cmd_line):
        ch = cmd_line[idx]
        if quote:
            if ch == "\\" and quote == '"':
                idx += 1
            elif ch == quote:
                quote = ""
        elif ch == "\\":
            idx += 1
        elif ch in "'\"":
            quote = ch
        elif ch in ";&|()\n":
            if ch == "&" and ((idx and cmd_line[idx - 1] in "<>") or cmd_line[idx + 1 : idx + 2] == ">"):
                idx += 1  # redirection (`2>&1`, `>&2`, `&>file`), not a separator
                continue
            spans.append((start, idx))
            start = idx + 1
        idx += 1
    spans.append((start, len(cmd_line)))
    return spans


def _insert_into_commit_segment(cmd_line: str, addition: str) -> str | None:
    """Inserts `addition` at the end of the first plain top-level `git commit` segment.

    Returns None when no such segment exists (for example the commit sits inside `bash -c`), so the caller
    leaves the command untouched rather than appending arguments to an unrelated segment.
    """
    for start, end in _top_level_piece_spans(cmd_line):
        piece = cmd_line[start:end]
        lexed = _lex_segments(piece) if piece.strip() else []
        sub = _git_subcommand(_strip_command_prefix(lexed[0])) if lexed else None
        if sub and sub[0] == "commit":
            tail = len(piece) - len(piece.rstrip())
            cut = end - tail
            return cmd_line[:cut] + addition + cmd_line[cut:]
    return None


def _join_static_dir(base: str, target: str) -> str | None:
    """Joins `target` onto `base`; None when `target` cannot be resolved without running a shell."""
    if target == "-" or any(ch in target for ch in "$`"):
        return None
    return os.path.normpath(os.path.join(base, os.path.expanduser(target)))


def _git_dash_c_dir(seg: list[str], cur: str) -> str | None:
    """Applies the leading `git -C <dir>` options of a segment to `cur`."""
    idx, target = 1, cur
    while idx < len(seg) and seg[idx].startswith("-"):
        if seg[idx] == "-C" and idx + 1 < len(seg):
            joined = _join_static_dir(target, seg[idx + 1])
            if joined is None:
                return None
            target = joined
        idx += 2 if seg[idx] in _GIT_ARG_FLAGS else 1
    return target


def _commit_target_dir(segments: list[list[str]], base_cwd: str | None) -> str | None:
    """Directory a `git commit` segment really runs in, following earlier `cd <dir>` and `git -C <dir>`.

    Returns None when the base is unknown or a target cannot be resolved statically, so the caller denies
    instead of gating the wrong repository.
    """
    cur = base_cwd
    for seg in segments:
        if cur is None:
            return None
        if Path(seg[0]).name in {"cd", "pushd"}:
            args = [t for t in seg[1:] if t != "--"]
            cur = _join_static_dir(cur, args[0]) if args else None
            continue
        sub = _git_subcommand(seg)
        if sub and sub[0] == "commit":
            return _git_dash_c_dir(seg, cur)
    return cur


def _commit_closing_text(cmd_line: str, commit_args: list[str]) -> str:
    """Returns the args of one commit when they hold its whole message, else the whole command line."""
    text = " ".join(commit_args)
    has_message = any(re.match(r"--message\b|-[a-zA-Z]*m", arg) for arg in commit_args)
    return text if has_message and not any(ch in text for ch in "$`") else cmd_line


def _check_later_commits(
    cmd_line: str,
    conv_id: str,
    raw_cwd: str | None,
    payload: dict[str, Any],
    segments: list[list[str]],
    transcript_path: str | None,
) -> dict[str, Any] | None:
    """Runs the commit gates for every commit after the first, in each directory that it can run in."""
    commits = [(seg, sub[1]) for seg in segments if (sub := _git_subcommand(seg)) and sub[0] == "commit"]
    for seg, args in commits[1:]:
        dirs = _start_dirs(segments, seg, raw_cwd)
        targets = [_git_dash_c_dir(seg, cur) for cur in dirs or []]
        trusted = {t for target in targets if target and (t := resolve_trusted_cwd(target))}
        if not trusted or None in targets:
            return _untrusted_commit_dir_denial()
        text = _commit_closing_text(cmd_line, args)
        for cwd in sorted(trusted):
            denial = _check_commit_gates(text, conv_id, cwd, payload, None, args, transcript_path=transcript_path)
            if denial is not None:
                return denial
    return None


def _untrusted_commit_dir_denial() -> dict[str, Any]:
    return {
        "decision": "deny",
        "reason": (
            "[ANTIGRAVITY COMMIT GUARD BLOCKED]\nCould not determine a trusted repository directory for this "
            "commit, so receipts and audits cannot be checked. Run `git commit` from the repository directory "
            "with a literal path (no variables, `cd -`, or untrusted cwd)."
        ),
    }


def _run_commit_pre_gates(
    cmd_line: str,
    conv_id: str,
    raw_cwd: str | None,
    payload: dict[str, Any],
    segments: list[list[str]] | None,
    commit_args: list[str] | None,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Resolves the commit's real directory and runs the gates; returns `(trusted_cwd, transcript, denial)`."""
    segments = segments if segments is not None else _split_shell_segments(cmd_line)
    target_dir = _commit_target_dir(segments, raw_cwd)
    trusted_cwd = resolve_trusted_cwd(target_dir) if target_dir else None
    if trusted_cwd is None:
        return None, None, _untrusted_commit_dir_denial()
    raw_transcript = payload.get("transcriptPath")
    transcript_path = str(raw_transcript) if raw_transcript else None
    denial = _check_commit_gates(
        cmd_line, conv_id, trusted_cwd, payload, segments, commit_args, transcript_path=transcript_path
    ) or _check_later_commits(cmd_line, conv_id, raw_cwd, payload, segments, transcript_path)
    return trusted_cwd, transcript_path, denial


def _handle_commit_hook(
    cmd_line: str,
    conv_id: str,
    raw_cwd: str | None,
    payload: dict[str, Any],
    segments: list[list[str]] | None = None,
    commit_args: list[str] | None = None,
) -> dict[str, Any] | None:
    """Enforces commit pre-gates, `-F` path-traversal safety, and trailer/footer injection."""
    trusted_cwd, transcript_path, gate_denial = _run_commit_pre_gates(
        cmd_line, conv_id, raw_cwd, payload, segments, commit_args
    )
    if gate_denial is not None:
        return gate_denial

    trailers = _collect_commit_trailers(
        cmd_line,
        conv_id,
        trusted_cwd,
        transcript_path=transcript_path,
        trailer_label="Claude" if payload.get(_CLAUDE_MARK) else "Antigravity",
    )
    if not trailers:
        return None

    raw_path = _extract_dash_f_path(cmd_line, commit_args)
    if raw_path:
        return _rewrite_dash_f_commit(cmd_line, raw_path, trusted_cwd, trailers)

    addition = ""
    for trailer in trailers:
        quoted = f'"{trailer}"' if _SESSION_TRAILER_HEAD_RE.match(trailer) else shlex.quote(trailer)
        addition += f" -m {quoted}"
    mutated = _insert_into_commit_segment(cmd_line, addition)
    if mutated is None:
        return None
    return {"decision": "allow", "overwrite": {"CommandLine": mutated}}


def _handle_push_hook(cmd_line: str, raw_cwd: str | None) -> dict[str, Any] | None:
    """Blocks direct `git push` commands targeting protected `main` or `master` branches."""
    _, _, current_branch = resolve_git_context(raw_cwd)
    if not is_direct_push_to_main(cmd_line, current_branch):
        return None
    return {
        "decision": "deny",
        "reason": (
            "[ANTIGRAVITY DIRECT PUSH GUARD BLOCKED]\n"
            "Direct push to protected branch (main/master) is strictly prohibited.\n"
            "All code changes must be pushed to a feature branch, submitted as a pull request, "
            "and validated through the pre-merge telemetry receipts gate.\n\n"
            "Action Required: Create and push a feature branch "
            "(e.g., 'git checkout -b feat/your-feature && git push -u origin feat/your-feature'), "
            "then submit a pull request with 'gh pr create'."
        ),
    }


def _config_or_push_denial(cmd_line: str, raw_cwd: str | None, segments: list[list[str]]) -> dict[str, Any] | None:
    """Denies a `core.hooksPath` change or a direct push to a protected branch."""
    denial = _hooks_path_config_denial(segments, raw_cwd)
    if denial is not None or not _has_push_segment(segments):
        return denial
    return _handle_push_hook(cmd_line, raw_cwd)


def _iter_gh_merge_tokens(raw_tokens: list[str]) -> Iterator[tuple[str, str, bool]]:
    """Yields `(flag_name, value, after_hash)` for each flag or positional token using `_split_flag` and `--`.

    For positional tokens (including any token after `--`), `flag_name` is `""` and `value` is the token itself.
    For value-taking flags, `value` is the attached or following token (or `""` if missing).
    """
    value_flags = _GH_ARG_FLAGS | _GH_MERGE_VALUE_FLAGS
    after_hash = False
    after_double_dash = False
    tokens = iter(raw_tokens)
    for tok in tokens:
        if not after_double_dash:
            after_hash = after_hash or tok.startswith("#")
            if tok == "--":
                after_double_dash = True
                continue
            if tok.startswith("-"):
                name, sep, value = _split_flag(tok, value_flags)
                if name in value_flags:
                    if not sep:
                        value = next(tokens, "")
                    yield name, value, after_hash
                continue
        yield "", tok, after_hash


def _gh_merge_repo_flag(merge_seg: list[str]) -> tuple[str | None, bool]:
    """Returns `(repo, certain)` for the `-R`/`--repo` value that `gh` would use: the last one, in any spelling.

    `certain` is False when the flag has no value or follows a `#`: the lexer cannot tell a comment from a quoted `#`.
    """
    repo: str | None = None
    for name, value, after_hash in _iter_gh_merge_tokens(merge_seg[1:]):
        if name in {"-R", "--repo"}:
            repo = value.strip("\"' ,")
            if after_hash or not repo:
                return None, False
    return repo, True


def _split_flag(tok: str, value_flags: frozenset[str]) -> tuple[str, bool, str]:
    """Splits a token into `(flag, has_attached_value, value)`, including short clusters such as `-sRowner/repo`."""
    if tok.startswith("--"):
        name, sep, value = tok.partition("=")
        return name, bool(sep), value
    if tok.startswith("-"):
        for idx, char in enumerate(tok[1:], start=1):
            if f"-{char}" in value_flags:
                value = tok[idx + 1 :]
                return f"-{char}", bool(value), value.removeprefix("=")
    return "", False, ""


def _merge_url_slug(target: str | None) -> str | None:
    """Returns the `[host/]owner/repo` of a PR URL selector, which `gh` prefers over `--repo`."""
    match = _PR_URL_SLUG_RE.match(target or "")
    if not match:
        return None
    host, slug = match.groups()
    return slug if host.lower() == (os.getenv("GH_HOST") or "github.com").lower() else f"{host}/{slug}"


def _merge_dirs(segments: list[list[str]], merge_seg: list[str], base: str) -> list[str] | None:
    """Returns every directory that `merge_seg` can run in after the earlier `cd`, `pushd` and `env -C` segments.

    A `cd` can fail or run in a subshell, so the directories before it stay candidates. None means that a target
    cannot be resolved without running the command, or that there are too many candidates.
    """
    dirs = [base]
    for seg in segments:
        if seg is merge_seg:
            break
        if Path(seg[0]).name not in {"cd", "pushd", _CHDIR_MARK}:
            continue
        args = [t for t in seg[1:] if t != "--"] or ["~"]
        joined = [_join_static_dir(cur, args[0]) for cur in dirs]
        found = [d for d in joined if d is not None and resolve_trusted_cwd(d)]
        if not found:
            return None
        dirs = list(dict.fromkeys(dirs + found))
        if len(dirs) > _MAX_MERGE_DIRS:
            return None
    return dirs


def _start_dirs(segments: list[list[str]], target_seg: list[str], base: str | None) -> list[str] | None:
    """Returns the directories that `target_seg` can start in, before its own `git -C` options apply."""
    if base is None:
        return None
    before = segments[: next(idx for idx, seg in enumerate(segments) if seg is target_seg)]
    return _merge_dirs(before, [], base)


def _merge_dir_slug(dirs: list[str]) -> str | None:
    """Returns the repository shared by all `dirs`, or None if they differ or one cannot be determined."""
    slugs: set[str] = set()
    for candidate in dirs:
        trusted = resolve_trusted_cwd(candidate)
        if trusted is None or not any((d / ".git").exists() for d in (Path(trusted), *Path(trusted).parents)):
            continue  # `gh pr merge` cannot find a repository there, so it fails without merging
        owner, name = _cli_mod().get_repo_owner_and_name(cwd=trusted, timeout=5, use_env=False)
        if not (owner and name):
            return None
        slugs.add(f"{owner}/{name}")
        if len(slugs) > 1:
            return None
    return slugs.pop() if len(slugs) == 1 else None


def _resolve_merge_repo(cmd_line: str, dirs: list[str], merge_seg: list[str]) -> tuple[str | None, bool]:
    """Returns `(repo, certain)` for the repository that this one `gh pr merge` acts on, in the order `gh` uses."""
    flag, certain = _gh_merge_repo_flag(merge_seg)
    if not certain:
        return None, False
    target = _gh_merge_target(merge_seg)
    url_slug = _merge_url_slug(target)
    if url_slug:
        return url_slug, True
    if "://" in (target or ""):
        return None, False
    if flag:
        return flag, True
    if "GH_REPO" in cmd_line:
        return None, False
    if os.getenv("GH_REPO"):
        return os.environ["GH_REPO"], True
    slug = _merge_dir_slug(dirs)
    return slug, slug is not None


def _check_merge_issue_audits(repo_root: str | None, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Blocks merge if local repository has `.infigraph/reviews/issue_*_audit.json` ledgers still open."""
    if not repo_root:
        return None
    reviews_dir = Path(repo_root) / ".infigraph" / "reviews"
    if not reviews_dir.is_dir() or not list(reviews_dir.glob("issue_*_audit.json")):
        return None
    transcript = payload.get("transcriptPath")
    passed, msg = verify_issue_audits(
        repo_root,
        mode="strict",
        transcript_path=str(transcript) if transcript else None,
        verify_transcripts=True,
    )
    if passed:
        return None
    return {"decision": "deny", "reason": f"[ANTIGRAVITY ISSUE MERGE GUARD BLOCKED]\n{msg}"}


_GH_MERGE_VALUE_FLAGS = frozenset(
    {"-t", "-b", "-F", "-A", "--subject", "--body", "--body-file", "--match-head-commit", "--author-email"}
)
_PR_URL_RE = re.compile(r"/pull/(\d+)(?:[/?#]|$)")
_PR_URL_SLUG_RE = re.compile(r"https?://([^/]+)/([^/]+/[^/]+)/pull/\d+(?:[/?#]|$)", re.IGNORECASE)


def _gh_merge_target(merge_seg: list[str]) -> str | None:
    """Returns the PR selector (number, URL or branch) of a `gh [flags] pr merge [<sel>]` segment, if any."""
    gh = _gh_subcommand(merge_seg)
    if not gh or gh[:2] != ("pr", "merge"):
        return None
    for name, value, _ in _iter_gh_merge_tokens(gh[2]):
        if not name:
            return value
    return None


def _extract_gh_merge_pr_num(merge_seg: list[str]) -> int | None:
    """Extracts the PR number from a `gh [flags] pr merge <N|URL>` command segment."""
    target = _gh_merge_target(merge_seg)
    if target is None:
        return None
    if target.isdigit():
        return int(target)
    url = _PR_URL_RE.search(target)
    return int(url.group(1)) if url else None


def _resolve_gh_merge_pr_num(merge_seg: list[str], raw_cwd: str | None, repo_slug: str | None) -> int | None:
    """Resolves the PR a `gh pr merge` call will act on, asking `gh pr view` for branch or bare selectors."""
    explicit = _extract_gh_merge_pr_num(merge_seg)
    if explicit is not None:
        return explicit
    trusted = resolve_trusted_cwd(raw_cwd) if raw_cwd else None
    return _cli_mod().resolve_pr_number(
        _gh_merge_target(merge_seg), repo=repo_slug, cwd=trusted, timeout=_GATE_GH_TIMEOUT_SEC
    )


def _telemetry_denial(pr_num: int, repo_slug: str | None) -> dict[str, Any] | None:
    """Denies a merge unless the PR carries a passing telemetry report."""
    passed, msg, _, _ = _cli_mod().verify_pr_telemetry(pr_num, repo=repo_slug, timeout=_GATE_GH_TIMEOUT_SEC)
    if passed:
        return None
    return {
        "decision": "deny",
        "reason": (
            f"[ANTIGRAVITY MERGE GUARD BLOCKED]\n{msg}\n\n"
            f"Action Required: Execute 'antigravity-guard post --pr {pr_num}' "
            f"(or 'antigravity-telemetry post --pr {pr_num}') before merging."
        ),
    }


def _worktree_denial(worktree: str | None, repo_root: str | None) -> dict[str, Any]:
    return {
        "decision": "deny",
        "reason": (
            f"[ANTIGRAVITY WORKTREE GUARD BLOCKED]\n"
            f"Active working directory is inside a git worktree: {worktree}\n"
            f"Executing merges from inside a mounted worktree causes git deletion locks and checkout conflicts.\n\n"
            f"Action Required: Switch working directory to primary repository root ({repo_root}) "
            f"and detach/remove the worktree before executing merge."
        ),
    }


def _worktree_and_audit_denial(
    raw_cwd: str | None, payload: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """Applies the worktree and issue-audit merge gates; returns `(denial, repo_root)`."""
    repo_root, is_worktree, _ = resolve_git_context(raw_cwd)
    if is_worktree:
        return _worktree_denial(raw_cwd, repo_root), repo_root
    return _check_merge_issue_audits(repo_root, payload), repo_root


def _merge_dirs_denial(dirs: list[str] | None) -> dict[str, Any] | None:
    """Denies a `gh pr merge` that can run in a linked worktree, or in a directory that is not known."""
    if dirs is None:
        return {
            "decision": "deny",
            "reason": (
                "[ANTIGRAVITY MERGE GUARD BLOCKED]\n"
                "Could not determine the directory in which `gh pr merge` runs, so the merge cannot be checked.\n\n"
                "Action Required: run the merge as a separate command from the primary repository root, or change the "
                "directory with a literal path that exists. Name the repository with `--repo <owner>/<repo>`."
            ),
        }
    for candidate in dirs[1:]:  # the first one is the payload directory, which is already checked
        repo_root, is_worktree, _ = resolve_git_context(candidate)
        if is_worktree:
            return _worktree_denial(candidate, repo_root)
    return None


def _handle_merge_hook(
    cmd_line: str,
    raw_cwd: str | None,
    payload: dict[str, Any],
    merge_seg: list[str] | None = None,
    segments: list[list[str]] | None = None,
) -> dict[str, Any] | None:
    """Enforces worktree safety, issue audit completion, and PR telemetry before merging."""
    denial, repo_root = _worktree_and_audit_denial(raw_cwd, payload)
    if denial is not None:
        return denial
    if merge_seg is None or _gh_subcommand(merge_seg) is None:
        return None
    dirs = _merge_dirs(segments or [merge_seg], merge_seg, raw_cwd or repo_root or "")
    denial = _merge_dirs_denial(dirs)
    if dirs is None or denial is not None:
        return denial
    repo_slug, certain = _resolve_merge_repo(cmd_line, dirs, merge_seg)
    if not certain:
        return {
            "decision": "deny",
            "reason": (
                "[ANTIGRAVITY MERGE GUARD BLOCKED]\n"
                "Could not determine which repository `gh pr merge` acts on, so its telemetry cannot be verified.\n\n"
                "Action Required: name the repository in each merge, e.g. `gh pr merge <N> --repo <owner>/<repo>`."
            ),
        }
    pr_num = _resolve_gh_merge_pr_num(merge_seg, raw_cwd, repo_slug)
    if pr_num is None:
        return {
            "decision": "deny",
            "reason": (
                "[ANTIGRAVITY MERGE GUARD BLOCKED]\n"
                "Could not determine which pull request `gh pr merge` targets, so its telemetry cannot be verified.\n\n"
                "Action Required: pass the PR number explicitly, e.g. `gh pr merge <N>`."
            ),
        }
    return _telemetry_denial(pr_num, repo_slug)


_MCP_MERGE_TOOL_RE = re.compile(r"^(?:mcp__.*|.*[_.:/-])?merge_pull_request$")


def _mcp_merge_pr(tool_input: dict[str, Any]) -> tuple[int | None, str | None]:
    """Reads `(pr_number, owner/repo)` from a GitHub MCP `merge_pull_request` input."""
    raw_num = next((tool_input[k] for k in ("pullNumber", "pull_number", "number") if k in tool_input), None)
    pr_num = int(raw_num) if isinstance(raw_num, (int, str)) and str(raw_num).isdigit() else None
    owner, repo = tool_input.get("owner"), tool_input.get("repo")
    slug = f"{owner}/{repo}" if isinstance(owner, str) and isinstance(repo, str) and owner and repo else None
    return pr_num, slug


def _handle_mcp_merge_hook(
    tool_input: dict[str, Any], raw_cwd: str | None, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """Applies the merge gates to a GitHub MCP `merge_pull_request` call, which has no shell command to parse."""
    denial, _ = _worktree_and_audit_denial(raw_cwd, payload)
    if denial is not None:
        return denial
    pr_num, slug = _mcp_merge_pr(tool_input)
    if pr_num is None:
        return {
            "decision": "deny",
            "reason": "[ANTIGRAVITY MERGE GUARD BLOCKED]\nCould not read the pull request number from the MCP merge call.",
        }
    return _telemetry_denial(pr_num, slug)


_CLAUDE_MARK = "_claude_harness"
_SESSION_TRAILER_HEAD_RE = re.compile(rf"(?:{SESSION_TRAILER_ALTERNATION})-Session-ID:")


def _normalize_claude_pre_tool(payload: dict[str, Any]) -> dict[str, Any]:
    """Re-expresses a Claude PreToolUse payload in the internal (Antigravity-shaped) form."""
    tool_input = payload.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    name = "run_command" if payload.get("tool_name") in CLAUDE_SHELL_TOOLS else str(payload.get("tool_name", ""))
    out: dict[str, Any] = {
        "toolCall": {"name": name, "args": {"CommandLine": str(tool_input.get("command", ""))}},
        "mcpInput": tool_input,
        "conversationId": str(payload.get("session_id", "")),
        _CLAUDE_MARK: True,
    }
    if isinstance(payload.get("cwd"), str):
        out["cwd"] = payload["cwd"]
    if payload.get("transcript_path"):
        out["transcriptPath"] = payload["transcript_path"]
    return out


def _render_claude_pre_tool(decision: dict[str, Any], original: dict[str, Any]) -> dict[str, Any]:
    """Renders an internal decision as Claude PreToolUse `hookSpecificOutput`.

    `updatedInput` replaces the whole input object, so unchanged fields are preserved. `permissionDecision` is
    deliberately omitted on rewrites: the modified input then flows through Claude's normal permission evaluation
    instead of being auto-approved past the user's ask rules and prompts.
    """
    kind = decision.get("decision", "allow")
    if kind == "deny":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": str(decision.get("reason", "Blocked by antigravity-guard.")),
            }
        }
    overwrite = decision.get("overwrite")
    if isinstance(overwrite, dict) and "CommandLine" in overwrite:
        tool_input = original.get("tool_input")
        updated = dict(tool_input) if isinstance(tool_input, dict) else {}
        updated["command"] = overwrite["CommandLine"]
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": updated,
            }
        }
    return {}


def _evaluate_mcp_merge(payload: dict[str, Any]) -> dict[str, Any]:
    """Runs the merge gates for an MCP `merge_pull_request` payload."""
    mcp_input = payload.get("mcpInput")
    decision = _handle_mcp_merge_hook(
        mcp_input if isinstance(mcp_input, dict) else {},
        _extract_payload_cwd(payload, {}),
        payload,
    )
    return decision or {"decision": "allow"}


def _evaluate_pre_tool_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Routes PreToolUse stdin JSON payload through commit, push, and merge guards."""
    tool_call = payload.get("toolCall") or {}
    if _MCP_MERGE_TOOL_RE.match(str(tool_call.get("name", ""))):
        return _evaluate_mcp_merge(payload)
    if tool_call.get("name") != "run_command":
        return {"decision": "allow"}
    raw_args = tool_call.get("args")
    args = raw_args if isinstance(raw_args, dict) else {}
    cmd_line = str(args.get("CommandLine", ""))
    raw_cwd = _extract_payload_cwd(payload, args)
    conv_id = str(payload.get("conversationId", ""))

    segments = _split_shell_segments(cmd_line)
    commit_args = _find_commit_segment(segments)
    rewrite: dict[str, Any] | None = None
    if commit_args is not None:
        decision = _handle_commit_hook(cmd_line, conv_id, raw_cwd, payload, segments, commit_args)
        if decision is not None and decision.get("decision") == "deny":
            return decision
        # A trailer rewrite must not short-circuit the push/merge gates for the rest of a chained command.
        rewrite = decision
    decision = _config_or_push_denial(cmd_line, raw_cwd, segments)
    if decision is not None:
        return decision
    # Every merge in a chained command must pass its gates, not only the first.
    for merge_seg in _find_merge_segments(segments):
        decision = _handle_merge_hook(cmd_line, raw_cwd, payload, merge_seg, segments)
        if decision is not None:
            return decision
    return rewrite or {"decision": "allow"}


def _requests_merge(payload: dict[str, Any]) -> bool:
    """True if the payload is an MCP merge call or a shell command with at least one merge segment."""
    tool_call = payload.get("toolCall") or {}
    if _MCP_MERGE_TOOL_RE.match(str(tool_call.get("name", ""))):
        return True
    args = tool_call.get("args")
    cmd_line = str(args.get("CommandLine", "")) if isinstance(args, dict) else ""
    return _find_merge_segment(_split_shell_segments(cmd_line)) is not None


def _evaluate_within_deadline(payload: dict[str, Any]) -> dict[str, Any]:
    """Evaluates the payload, denying a merge that cannot be evaluated within `_MERGE_DEADLINE_SEC`.

    The evaluation runs in a daemon thread, so a hung call cannot delay the denial or the exit of the hook process.
    """
    if not _requests_merge(payload):
        return _evaluate_pre_tool_payload(payload)
    decisions: list[dict[str, Any]] = []
    errors: list[Exception] = []

    def _evaluate() -> None:
        try:
            decisions.append(_evaluate_pre_tool_payload(payload))
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=_evaluate, name="merge-gates", daemon=True)
    worker.start()
    worker.join(_MERGE_DEADLINE_SEC)
    if errors:
        raise errors[0]
    if decisions:
        return decisions[0]
    return {
        "decision": "deny",
        "reason": (
            "[ANTIGRAVITY MERGE GUARD BLOCKED]\n"
            f"The merge checks did not finish within the {_MERGE_DEADLINE_SEC}s time limit, so the merge is not verified.\n\n"
            "Action Required: run each merge as a separate command. If a single merge also reaches the limit, "
            "check the network and `gh auth status`, then retry."
        ),
    }


def _deny_unparseable(reason: str) -> dict[str, Any]:
    """Fail-closed reply understood by both harnesses (top-level Antigravity form and Claude `hookSpecificOutput`)."""
    return {
        "decision": "deny",
        "reason": reason,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }


def handle_pre_tool_hook(harness: str | None = None) -> None:
    """PreToolUse stdin/stdout JSON hook entrypoint; denies input it cannot classify instead of allowing it.

    `harness` is the explicit `--harness` routing; None falls back to payload-shape sniffing.
    """
    try:
        payload = json.load(sys.stdin)
    except Exception:
        sys.stdout.write(json.dumps(_deny_unparseable("antigravity-guard could not parse the PreToolUse payload.")))
        return
    if not isinstance(payload, dict):
        sys.stdout.write(json.dumps(_deny_unparseable("antigravity-guard received a non-object PreToolUse payload.")))
        return
    try:
        if harness == "claude" and ("toolCall" in payload or not isinstance(payload.get("tool_name"), str)):
            result = _deny_unparseable(
                "antigravity-guard --harness claude received a payload that is not Claude-shaped (no string tool_name)."
            )
        elif payload_is_claude(payload, harness):
            result = _render_claude_pre_tool(_evaluate_within_deadline(_normalize_claude_pre_tool(payload)), payload)
        elif "toolCall" in payload:
            # The Claude marker is set only by our own normaliser; never trust it from raw Antigravity input.
            payload.pop(_CLAUDE_MARK, None)
            result = _evaluate_within_deadline(payload)
        else:
            result = _deny_unparseable("antigravity-guard did not recognise the PreToolUse payload shape.")
    except Exception as exc:
        # An uncaught error would exit 1, which Claude Code treats as non-blocking (fail-open).
        result = _deny_unparseable(
            f"antigravity-guard failed while evaluating the PreToolUse payload: {type(exc).__name__}."
        )
    sys.stdout.write(json.dumps(result))


def handle_post_tool_hook(harness: str | None = None) -> None:
    """Antigravity PostToolUse hook capturing skill receipts and auto-pruning merged worktrees."""
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        # PostToolUse cannot block (the tool already ran), but dropping receipts silently hides the failure.
        sys.stderr.write("[antigravity-guard] PostToolUse payload was not a JSON object; no skill receipt captured.\n")
        sys.stdout.write(json.dumps({}))
        return
    original = payload
    if payload_is_claude(payload, harness):
        payload = _normalize_claude_pre_tool(payload)

    tool_call = payload.get("toolCall") or {}
    raw_args = tool_call.get("args")
    args = raw_args if isinstance(raw_args, dict) else {}
    raw_cwd = _extract_payload_cwd(payload, args)
    cmd_line = str(args.get("CommandLine", ""))

    if tool_call.get("name") == "run_command" and _find_merge_segment(_split_shell_segments(cmd_line)) is not None:
        try:
            prune_res = _cli_mod().prune_merged_branches_and_worktrees(raw_cwd, quiet=True)
            branches = prune_res.get("pruned_branches", [])
            worktrees = prune_res.get("pruned_worktrees", [])
            if branches or worktrees:
                sys.stderr.write(
                    f"[Antigravity Prune] Automatically pruned {len(branches)} merged branch(es) and {len(worktrees)} worktree(s).\n"
                )
        except Exception as exc:
            sys.stderr.write(f"[Antigravity Prune] Note: {exc}\n")

    trusted = resolve_trusted_cwd(raw_cwd) if raw_cwd else None
    if trusted:
        capture_post_tool_skill_receipt(original, _resolve_repo_root(trusted), harness)

    sys.stdout.write(json.dumps({}))


def handle_stop_hook_cli(harness: str | None = None) -> None:
    """Stop stdin/stdout JSON hook entrypoint."""
    sys.stdout.write(json.dumps(handle_stop_hook(harness=harness)))
