"""Skill execution receipt capture (PostToolUse) and freshness verification."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import time
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any, Literal, get_args

from antigravity_guard import _git
from antigravity_guard._git import (
    resolve_common_repo_root as _resolve_common_repo_root,
)
from antigravity_guard.git_worktree import (
    resolve_trusted_cwd,
    resolve_worktree_root,
)

_fcntl: Any = None
try:
    import fcntl as _fcntl_mod

    _fcntl = _fcntl_mod
except ImportError:  # pragma: no cover - Windows
    pass

_SKILL_PATH_RE = re.compile(r"(?:^|/)(?:(?:\.github|\.agent|\.agents)/skills|skills)/([^/]+)/SKILL\.md$")
_ROOT_SKILL_RE = re.compile(r"(?:^|/)SKILL\.md$")
_INVOKE_SCRIPT_NAME = "invoke-skill.sh"
_SKILL_ARG_RE = re.compile(r"[a-zA-Z0-9_-]+")
_SHELL_PUNCT = ";&|()"
_FRONTMATTER_NAME_RE = re.compile(r"^name:\s*['\"]?([a-zA-Z0-9_.-]+)['\"]?\s*$", re.MULTILINE)
_VALIDATED_BY_RE = re.compile(
    r"^validated-by:\s+(?P<skill>\S+)\s+at\s+(?P<ts>\S+)\s+\(sessionId\s+(?P<sid>\S+),\s+resultType\s+(?P<rtype>\S+)\)$",
    re.IGNORECASE,
)
CLAUDE_SHELL_TOOLS = frozenset({"Bash"})
SessionTrailerLabel = Literal["Antigravity", "Claude", "External"]
SESSION_TRAILER_LABELS: tuple[str, ...] = get_args(SessionTrailerLabel)
SESSION_TRAILER_ALTERNATION = "|".join(SESSION_TRAILER_LABELS)
SESSION_ID_SAFE_RE = re.compile(r"[A-Za-z0-9._-]{4,128}")
_UUID4_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b", re.IGNORECASE)
_WORKFLOW_AGENT_DONE_RE = re.compile(
    r"-\s+\[agent:[^\]]+\][^\n]*?\bdone(?:,\s*turn\s+\d+)?\s+\(([0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})\)",
    re.IGNORECASE,
)
_CHILD_DELEGATION_TOOLS = frozenset({"invoke_subagent", "run_workflow"})
_REQUIRED_SKILLS_REL = ".github/required-skills.json"
REFINEMENT_SKILLS_KEY = "issue_refinement_skills"


def _resolve_repo_root(cwd: str | Path | None) -> Path:
    """Resolves canonical active worktree/checkout root from an optional path."""
    if cwd is None:
        return Path.cwd().resolve()
    trusted = resolve_trusted_cwd(str(cwd))
    base = Path(trusted) if trusted else Path(str(cwd)).resolve()
    wt_root = resolve_worktree_root(str(base))
    return Path(wt_root).resolve() if wt_root else base.resolve()


def _resolve_git_path(repo_root: Path, flag: str) -> Path | None:
    """Resolves a git directory path via `git rev-parse <flag>`, returning None on failure."""
    out = _git.run_git_stdout(repo_root, "rev-parse", flag, timeout=5)
    if out and out.strip():
        raw = Path(out.strip())
        return raw.resolve() if raw.is_absolute() else (repo_root / raw).resolve()
    return None


def _resolve_git_dir(repo_root: Path) -> Path:
    """Returns canonical .git directory (or linked worktree gitdir) for storing SKILL_FOOTERS."""
    return _resolve_git_path(repo_root, "--git-dir") or (repo_root / ".git").resolve()


def _resolve_common_git_dir(repo_root: Path, *, fallback: Path | None = None) -> Path:
    """Returns canonical common .git directory shared across linked worktrees."""
    resolved = _resolve_git_path(repo_root, "--git-common-dir")
    if resolved is not None:
        return resolved
    return fallback if fallback is not None else _resolve_git_dir(repo_root)


def _receipt_repo_roots(repo_root: Path) -> tuple[Path, ...]:
    """Returns deduplicated canonical `(active_worktree_root, common_repo_root)` roots."""
    active = repo_root.resolve()
    common = Path(_resolve_common_repo_root(str(active))).resolve()
    return (active,) if common == active else (active, common)


def _parse_frontmatter_skill_name(skill_file: Path, fallback: str) -> str:
    """Extracts YAML frontmatter `name:` from a SKILL.md if present."""
    if not skill_file.is_file():
        return fallback
    with contextlib.suppress(OSError):
        head = "\n".join(skill_file.read_text(encoding="utf-8", errors="ignore").splitlines()[:25])
        match = _FRONTMATTER_NAME_RE.search(head)
        if match:
            return match.group(1)
    return fallback


def _is_allowed_skill_file(target: Path, repo_root: Path) -> bool:
    """Verifies a SKILL.md path resides inside the repo or local Antigravity skills roots."""
    resolved_repo = repo_root.resolve()
    allowed_roots = [
        resolved_repo,
        Path(os.path.expanduser("~/.gemini")).resolve(),
        Path(os.path.expanduser("~/.claude")).resolve(),
        Path(os.path.expanduser("~/.agents")).resolve(),
        Path(os.path.expanduser("~/.agent")).resolve(),
    ]
    return any(target.is_relative_to(root) for root in allowed_roots)


def extract_skill_from_read(args: dict[str, Any], repo_root: Path) -> tuple[str | None, Path | None]:
    """Extracts `(skill_name, skill_path)` from `read_file` or `view_file` args."""
    raw = str(args.get("AbsolutePath") or args.get("Path") or args.get("path") or args.get("file_path") or "").strip()
    if not raw:
        return None, None
    path_match = _SKILL_PATH_RE.search(raw)
    root_match = _ROOT_SKILL_RE.search(raw) if path_match is None else None
    if path_match is None and root_match is None:
        return None, None

    candidate = Path(raw)
    resolved = candidate.resolve() if candidate.is_absolute() else (repo_root / candidate).resolve()
    if not _is_allowed_skill_file(resolved, repo_root):
        return None, None

    if path_match is not None:
        return path_match.group(1), resolved
    if resolved == (repo_root / "SKILL.md").resolve():
        return _parse_frontmatter_skill_name(resolved, repo_root.name), resolved
    return None, None


def _invoke_skill_call(cmd: str) -> tuple[str, str] | None:
    """Finds a real `[bash|sh] <path>/invoke-skill.sh <skill>` command segment, ignoring quoted mentions.

    The command is tokenised like a shell, so the script name inside `echo "..."`, a heredoc-free string
    argument, or a comment cannot mint a receipt; only a token in command position can.
    """
    try:
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars=_SHELL_PUNCT)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    segment: list[str] = []
    cd_dir: str | None = None
    for tok in [*tokens, ";"]:
        if set(tok) <= set(_SHELL_PUNCT):
            if len(segment) >= 2 and segment[0] == "cd":
                cd_dir = segment[1]
            if segment and Path(segment[0]).name in {"bash", "sh"}:
                segment = segment[1:]
            if (
                len(segment) >= 2
                and Path(segment[0]).name == _INVOKE_SCRIPT_NAME
                and _SKILL_ARG_RE.fullmatch(segment[1])
            ):
                script = segment[0]
                if cd_dir is not None and not Path(script).is_absolute():
                    script = str(Path(cd_dir) / script)
                return script, segment[1]
            segment = []
        else:
            segment.append(tok)
    return None


def extract_skill_from_command(args: dict[str, Any], repo_root: Path) -> tuple[str | None, Path | None]:
    """Extracts `(skill_name, script_path)` from canonical `scripts/invoke-skill.sh` calls."""
    cmd = str(args.get("CommandLine") or args.get("command") or "")
    call = _invoke_skill_call(cmd)
    if call is None:
        return None, None
    script_rel, skill_name = call
    raw_cwd = args.get("Cwd") or args.get("cwd")
    base_dir = Path(str(raw_cwd)).resolve() if raw_cwd else repo_root.resolve()
    script_path = Path(script_rel)
    resolved_script = script_path.resolve() if script_path.is_absolute() else (base_dir / script_path).resolve()
    canonical = (repo_root.resolve() / "scripts" / "invoke-skill.sh").resolve()
    if resolved_script != canonical:
        return None, None
    return skill_name, resolved_script


OWN_PLUGIN_NAMESPACE = "antigravity-guard"


def _skill_tool_name(raw: str) -> str:
    """Normalises a `Skill` tool name; keeps a foreign `plugin:` namespace so it cannot satisfy a bare skill."""
    name = raw.strip()
    namespace, sep, bare = name.rpartition(":")
    if sep and namespace.strip().lower() == OWN_PLUGIN_NAMESPACE:
        return bare.strip()
    return name


def _extract_receipt_event(tool_name: str, args: dict[str, Any], repo_root: Path) -> dict[str, Any] | None:
    """Identifies skill or subagent activation metadata from one PostToolUse tool call."""
    if tool_name in {"read_file", "view_file", "Read"}:
        skill, skill_path = extract_skill_from_read(args, repo_root)
        return {"skill": skill, "path": skill_path} if skill else None
    if tool_name == "run_command" or tool_name in CLAUDE_SHELL_TOOLS:
        skill, script_path = extract_skill_from_command(args, repo_root)
        return {"skill": skill, "path": script_path} if skill else None
    if tool_name == "Skill":
        skill = _skill_tool_name(str(args.get("skill") or ""))
        return {"skill": skill, "path": None} if skill else None
    if tool_name in {"invoke_subagent", "Agent", "Task"}:
        type_name = str(args.get("TypeName") or args.get("subagent_type") or "subagent").strip()
        role = str(args.get("Role") or args.get("description") or "").strip()
        skill_label = f"subagent:{type_name}"
        return {"skill": skill_label, "path": None, "typeName": type_name, "role": role}
    if tool_name == "run_workflow":
        script_path = str(args.get("ScriptPath") or "").strip()
        desc = str(args.get("Description") or "").strip()
        wf_name = Path(script_path).parent.name if script_path else "inline"
        return {"skill": f"workflow:{wf_name or 'inline'}", "path": None, "description": desc}
    return None


RECEIPT_ROTATE_BYTES = 1_048_576
RECEIPT_KEEP_LINES = 2000


def _rotate_jsonl(target: Path, *, keep_lines: int | None = None) -> None:
    """Trims `target` to its newest `keep_lines` complete lines via an atomic replace."""
    keep_lines = RECEIPT_KEEP_LINES if keep_lines is None else keep_lines
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    if len(lines) <= keep_lines:
        return
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text("\n".join(lines[-keep_lines:]) + "\n", encoding="utf-8")
    os.replace(tmp, target)


@contextlib.contextmanager
def _receipt_lock(target: Path) -> Generator[None]:
    """Exclusive advisory lock on `<target>.lock`; a no-op where `fcntl` is unavailable."""
    if _fcntl is None:
        yield
        return
    with target.with_name(target.name + ".lock").open("a") as lock_fh:
        _fcntl.flock(lock_fh, _fcntl.LOCK_EX)
        try:
            yield
        finally:
            _fcntl.flock(lock_fh, _fcntl.LOCK_UN)


def _append_jsonl_line(target: Path, record: dict[str, Any]) -> None:
    """Appends one JSON line to a receipt file, rotating it to the newest lines once it exceeds ~1 MiB."""
    target.parent.mkdir(parents=True, exist_ok=True)
    # Serialise append+rotate across concurrent hook processes so a rotation cannot drop a just-appended line.
    with _receipt_lock(target):
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
        if target.stat().st_size > RECEIPT_ROTATE_BYTES:
            _rotate_jsonl(target)


def _append_footer_line(git_dir: Path, footer_line: str) -> None:
    """Appends a validated-by footer to `<git-dir>/SKILL_FOOTERS` without duplicates."""
    footer_file = git_dir / "SKILL_FOOTERS"
    footer_file.parent.mkdir(parents=True, exist_ok=True)
    with _receipt_lock(footer_file):
        existing = (
            footer_file.read_text(encoding="utf-8", errors="replace").splitlines() if footer_file.is_file() else []
        )
        if footer_line in existing:
            return
        existing.append(footer_line)
        tmp = footer_file.with_name(f"{footer_file.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(existing[-RECEIPT_KEEP_LINES:]) + "\n", encoding="utf-8")
        os.replace(tmp, footer_file)


def _file_sha256(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _plugin_data_dir() -> str:
    """Persistent plugin data dir: Antigravity `PLUGIN_DATA`, else Claude Code `CLAUDE_PLUGIN_DATA`."""
    return (os.getenv("PLUGIN_DATA") or os.getenv("CLAUDE_PLUGIN_DATA") or "").strip()


def record_skill_receipt(
    *,
    skill: str,
    tool_name: str,
    repo_root: Path,
    session_id: str,
    artifact_path: Path | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persists a skill receipt to repo state JSONL, `<git-dir>/SKILL_FOOTERS`, and `$PLUGIN_DATA`."""
    iso_ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    record: dict[str, Any] = {
        "skill": skill,
        "tool": tool_name,
        "timestamp": iso_ts,
        "epoch": time.time(),
        "sessionId": session_id,
        "repoRoot": str(repo_root.resolve()),
        "artifactSha256": _file_sha256(artifact_path),
    }
    if extra:
        record.update(extra)

    repo_jsonl = repo_root / ".github" / "hooks" / "state" / "skill-receipts.jsonl"
    _append_jsonl_line(repo_jsonl, record)

    plugin_data = _plugin_data_dir()
    if plugin_data:
        _append_jsonl_line(Path(plugin_data).resolve() / "skill-receipts.jsonl", record)

    if not skill.startswith(("subagent:", "workflow:")):
        footer = f"validated-by: {skill} at {iso_ts} (sessionId {session_id or 'unknown'}, resultType {tool_name})"
        _append_footer_line(_resolve_git_dir(repo_root), footer)
    return record


def _is_claude_payload(payload: dict[str, Any]) -> bool:
    """Claude Code payloads carry `hook_event_name` / `session_id` / `tool_name`; Antigravity's use `toolCall`."""
    return "toolCall" not in payload and ("hook_event_name" in payload or "tool_name" in payload)


def payload_is_claude(payload: dict[str, Any], harness: str | None = None) -> bool:
    """An explicit `--harness` wins; payload-shape sniffing is only the fallback for callers that pass none."""
    return harness == "claude" if harness is not None else _is_claude_payload(payload)


def capture_post_tool_skill_receipt(
    payload: dict[str, Any], repo_root: Path, harness: str | None = None
) -> dict[str, Any] | None:
    """Evaluates a PostToolUse hook payload and writes a matching skill/subagent receipt."""
    is_claude = payload_is_claude(payload, harness)
    if is_claude:
        tool_name = str(payload.get("tool_name") or "")
        raw_args = payload.get("tool_input")
        session_id = str(payload.get("session_id") or "")
    else:
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "")
        raw_args = tool_call.get("args")
        session_id = str(payload.get("conversationId") or "")
    args = raw_args if isinstance(raw_args, dict) else {}
    event = _extract_receipt_event(tool_name, args, repo_root)
    if event is None:
        return None
    response = payload.get("tool_response") if is_claude else None
    if isinstance(response, dict) and response.get("success") is False:
        return None  # a failed activation is not evidence the skill ran

    extra: dict[str, Any] = {}
    if event.get("typeName"):
        extra["typeName"] = event["typeName"]
    if event.get("role"):
        extra["role"] = event["role"]
    if event.get("description"):
        extra["description"] = event["description"]
    return record_skill_receipt(
        skill=str(event["skill"]),
        tool_name=tool_name,
        repo_root=repo_root,
        session_id=session_id,
        artifact_path=event.get("path"),
        extra=extra,
    )


def _read_receipt_jsonl(path: Path) -> list[dict[str, Any]]:
    """Parses valid JSON objects from a skill-receipts.jsonl file."""
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        with contextlib.suppress(json.JSONDecodeError):
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def _parse_iso_epoch(ts: str) -> float | None:
    """Parses an ISO-8601 timestamp into UTC epoch seconds, returning None on invalid input."""
    cleaned = ts.strip()
    if not cleaned:
        return None
    with contextlib.suppress(ValueError):
        return datetime.fromisoformat(cleaned.replace("Z", "+00:00")).timestamp()
    return None


def _parse_row_epoch(row: dict[str, Any]) -> float | None:
    """Safely extracts a numeric `epoch` from a JSONL receipt row, returning None if malformed."""
    raw = row.get("epoch")
    if raw is None or isinstance(raw, bool):
        return None
    with contextlib.suppress(TypeError, ValueError):
        return float(raw)
    return None


def _entry_child_subagent_ids(entry: dict[str, Any]) -> set[str]:
    """Extracts lowercase UUIDv4 subagent and workflow child IDs from a non-error parent transcript entry."""
    found: set[str] = set()
    for tc in entry.get("tool_calls", []):
        if isinstance(tc, dict) and tc.get("name") == "invoke_subagent":
            found.update(m.lower() for m in _UUID4_RE.findall(json.dumps(tc)))
    tool_name = entry.get("tool") or entry.get("name")
    if tool_name == "invoke_subagent" and "[ANTIGRAVITY ISSUE" not in str(entry.get("content", "")):
        found.update(m.lower() for m in _UUID4_RE.findall(json.dumps(entry)))
    content = str(entry.get("content", ""))
    entry_type = str(entry.get("type", ""))
    if entry_type == "GENERIC" and "created the following subagent:" in content.lower():
        found.update(m.lower() for m in _UUID4_RE.findall(content))
    if entry_type in {"GENERIC", "SYSTEM_MESSAGE"} and "[agent:" in content:
        found.update(m.lower() for m in _WORKFLOW_AGENT_DONE_RE.findall(content))
    return found


def _scan_transcript_for_child_ids(path: Path) -> tuple[set[str], bool]:
    """Streams one transcript JSONL file for child IDs and reports whether content truncation occurred."""
    child_ids: set[str] = set()
    saw_truncated = False
    with contextlib.suppress(OSError), path.open(encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if not any(
                tok in line
                for tok in (
                    "Created the following subagent:",
                    "invoke_subagent",
                    "[agent:",
                    "truncated_fields",
                )
            ):
                continue
            with contextlib.suppress(json.JSONDecodeError):
                entry = json.loads(line)
                if not isinstance(entry, dict) or str(entry.get("status", "")).upper() == "ERROR":
                    continue
                child_ids.update(_entry_child_subagent_ids(entry))
                truncated = entry.get("truncated_fields")
                if (
                    isinstance(truncated, list)
                    and "content" in truncated
                    and entry.get("type") in {"GENERIC", "SYSTEM_MESSAGE"}
                ):
                    saw_truncated = True
    return child_ids, saw_truncated


def _extract_child_subagent_ids(transcript_path: str | Path | None) -> set[str]:
    """Extracts child subagent and `run_workflow` UUIDv4 IDs spawned from a parent transcript file."""
    if not transcript_path:
        return set()
    path = Path(transcript_path)
    if not path.is_file():
        return set()
    child_ids, saw_truncated = _scan_transcript_for_child_ids(path)
    if saw_truncated and path.name == "transcript.jsonl":
        full_path = path.with_name("transcript_full.jsonl")
        if full_path.is_file():
            full_ids, _ = _scan_transcript_for_child_ids(full_path)
            child_ids.update(full_ids)
    return child_ids


def _allowed_session_ids(
    session_id: str | None,
    transcript_path: str | Path | None,
) -> tuple[set[str] | None, bool]:
    """Returns `(lowercased_allowed_session_ids, has_explicit_children)` for a session."""
    if not session_id:
        return None, False
    children = _extract_child_subagent_ids(transcript_path)
    return {session_id.strip().lower()} | children, bool(children)


def _read_local_repo_rows(roots: tuple[Path, ...]) -> list[dict[str, Any]]:
    """Reads local `.github/hooks/state/skill-receipts.jsonl` rows across worktree and common roots."""
    rows: list[dict[str, Any]] = []
    for root in roots:
        rows.extend(_read_receipt_jsonl(root / ".github" / "hooks" / "state" / "skill-receipts.jsonl"))
    return rows


def _read_plugin_data_rows(repo_root: Path, *, roots: tuple[Path, ...] | None = None) -> list[dict[str, Any]]:
    """Reads plugin-data receipt entries matching `repo_root` or its common git root."""
    plugin_data = _plugin_data_dir()
    if not plugin_data:
        return []
    allowed_roots = set(roots if roots is not None else _receipt_repo_roots(repo_root))
    rows: list[dict[str, Any]] = []
    for row in _read_receipt_jsonl(Path(plugin_data).resolve() / "skill-receipts.jsonl"):
        row_repo = str(row.get("repoRoot") or "")
        if row_repo and Path(row_repo).resolve() not in allowed_roots:
            continue
        rows.append(row)
    return rows


def _earliest_subagent_epoch_from_rows(rows: list[dict[str, Any]], session_id: str) -> float | None:
    """Finds earliest `invoke_subagent` or `run_workflow` receipt epoch recorded by `session_id`."""
    target_sid = session_id.strip().lower()
    epochs: list[float] = []
    for row in rows:
        if row.get("tool") in _CHILD_DELEGATION_TOOLS and str(row.get("sessionId") or "").strip().lower() == target_sid:
            ep = _parse_row_epoch(row)
            if ep is not None:
                epochs.append(ep)
    return min(epochs) if epochs else None


def _earliest_subagent_epoch(repo_root: Path, session_id: str | None) -> float | None:
    """Finds earliest `invoke_subagent` receipt epoch recorded by `session_id` in `repo_root` or common root."""
    if not session_id:
        return None
    roots = _receipt_repo_roots(repo_root)
    repo_rows = _read_local_repo_rows(roots)
    return _earliest_subagent_epoch_from_rows([*repo_rows, *_read_plugin_data_rows(repo_root, roots=roots)], session_id)


def load_skill_receipts(
    repo_root: Path,
    session_id: str | None = None,
    *,
    allowed_sessions: set[str] | None = None,
    use_time_fallback: bool = True,
) -> list[dict[str, Any]]:
    """Loads repo skill receipts first, falling back to `$PLUGIN_DATA` filtered by repo and session/subagents."""
    roots = _receipt_repo_roots(repo_root)
    repo_rows = _read_local_repo_rows(roots)
    raw_plugin_rows = _read_plugin_data_rows(repo_root, roots=roots)
    raw_sids = allowed_sessions if allowed_sessions is not None else ({session_id} if session_id else None)
    sids = {s.strip().lower() for s in raw_sids if s.strip()} if raw_sids else None
    subagent_since = (
        _earliest_subagent_epoch_from_rows([*repo_rows, *raw_plugin_rows], session_id)
        if session_id and use_time_fallback
        else None
    )

    def _in_scope(row: dict[str, Any]) -> bool:
        if not sids:
            return True
        row_sid = str(row.get("sessionId") or "").strip().lower()
        if row_sid in sids:
            return True
        row_epoch = _parse_row_epoch(row)
        return subagent_since is not None and row_epoch is not None and row_epoch >= subagent_since - 5.0

    return [row for row in [*repo_rows, *raw_plugin_rows] if _in_scope(row)]


def _footer_matches_session(
    match: re.Match[str],
    allowed_sids: set[str] | None,
    subagent_since: float | None,
) -> bool:
    """Returns True if a `validated-by:` footer belongs to the session or its spawned subagents."""
    if allowed_sids is None or match.group("sid").strip().lower() in allowed_sids:
        return True
    if subagent_since is None:
        return False
    ts_epoch = _parse_iso_epoch(match.group("ts"))
    return ts_epoch is not None and ts_epoch >= subagent_since - 5.0


def _read_footer_lines(repo_root: Path) -> list[str]:
    """Reads `SKILL_FOOTERS` lines from active worktree gitdir and shared common gitdir."""
    wt_git_dir = _resolve_git_dir(repo_root)
    common_git_dir = _resolve_common_git_dir(repo_root, fallback=wt_git_dir)
    git_dirs = (wt_git_dir,) if common_git_dir == wt_git_dir else (wt_git_dir, common_git_dir)
    lines: list[str] = []
    for git_dir in git_dirs:
        footer_file = git_dir / "SKILL_FOOTERS"
        if footer_file.is_file():
            lines.extend(footer_file.read_text(encoding="utf-8", errors="ignore").splitlines())
    return lines


def collect_pending_footers(
    repo_root: Path,
    session_id: str | None = None,
    *,
    transcript_path: str | Path | None = None,
) -> list[str]:
    """Reads validated-by footers from worktree and common `<git-dir>/SKILL_FOOTERS` for commit injection."""
    footer_lines = _read_footer_lines(repo_root)
    if not footer_lines:
        return []
    allowed_sids, has_explicit_children = _allowed_session_ids(session_id, transcript_path)
    subagent_since = (
        _earliest_subagent_epoch(repo_root, session_id) if session_id and not has_explicit_children else None
    )
    newest_by_skill: dict[str, tuple[float, str]] = {}
    for raw_line in footer_lines:
        line = raw_line.strip()
        match = _VALIDATED_BY_RE.match(line)
        if not match or not _footer_matches_session(match, allowed_sids, subagent_since):
            continue
        norm_skill = _normalize_skill_name(match.group("skill"))
        ts_epoch = _parse_iso_epoch(match.group("ts")) or 0.0
        prev = newest_by_skill.get(norm_skill)
        if prev is None or ts_epoch >= prev[0]:
            newest_by_skill[norm_skill] = (ts_epoch, line)
    return [entry[1] for entry in newest_by_skill.values()]


def _git_files(repo_root: Path, staged_only: bool) -> list[str] | None:
    """Returns staged paths (excluding deletions) or all tracked files inside `repo_root`; None if git failed."""
    args = ["diff", "--cached", "--name-only", "--diff-filter=ACMR"] if staged_only else ["ls-files"]
    out = _git.run_git_stdout(repo_root, *args, timeout=10)
    if out is None:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def _normalize_skill_name(name: str) -> str:
    """Normalizes skill identifiers so kebab-case and snake_case match equivalently."""
    return name.strip().replace("-", "_").lower()


def _expand_braces(pattern: str) -> list[str]:
    """Expands bash-style `{a,b}` brace alternatives in a glob pattern."""
    match = re.search(r"\{([^{}]+)\}", pattern)
    if not match:
        return [pattern]
    prefix = pattern[: match.start()]
    suffix = pattern[match.end() :]
    expanded: list[str] = []
    for alt in match.group(1).split(","):
        expanded.extend(_expand_braces(f"{prefix}{alt.strip()}{suffix}"))
    return expanded


def _match_single_pattern(rel_path: str, pattern: str) -> bool:
    """Matches a single expanded glob pattern against a repository-relative POSIX path."""
    if PurePosixPath(rel_path).match(pattern) or fnmatch(rel_path, pattern):
        return True
    if "**/" in pattern and _match_single_pattern(rel_path, pattern.replace("**/", "", 1)):
        return True
    if "/" not in pattern:
        return fnmatch(PurePosixPath(rel_path).name, pattern)
    return False


def _pattern_matches(rel_path: str, pattern: str) -> bool:
    """Matches repository relative paths against glob rules (`*.py`, `src/**/*.{js,ts}`, etc.)."""
    return any(_match_single_pattern(rel_path, expanded) for expanded in _expand_braces(pattern))


def _required_skill_mtimes(
    repo_root: Path,
    files: list[str],
    rules: list[dict[str, Any]],
    required: dict[str, float] | None = None,
) -> dict[str, float]:
    """Maps each Enforcement Gate skill name to the newest filesystem mtime of matching staged files.

    Pass `required` to merge into an existing mapping (newest mtime wins).
    """
    required = {} if required is None else required
    for rule in rules:
        if str(rule.get("enforcement", "gate")).lower() == "advisory":
            continue
        pattern = str(rule.get("pattern") or "")
        matched_mtimes = [
            (repo_root / f).stat().st_mtime
            for f in files
            if pattern and _pattern_matches(f, pattern) and (repo_root / f).is_file()
        ]
        if not matched_mtimes:
            continue
        newest = max(matched_mtimes)
        for skill in rule.get("required_skills", []):
            name = str(skill).strip()
            if name:
                required[name] = max(required.get(name, 0.0), newest)
    return required


def _has_balanced_braces(pattern: str) -> bool:
    """Checks that `{...}` brace groups in a glob pattern are balanced and non-empty."""
    depth = 0
    for ch in pattern:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and "{}" not in pattern


def _validate_single_rule(idx: int, rule: Any) -> list[str]:
    """Validates one `.github/required-skills.json` rule entry."""
    if not isinstance(rule, dict):
        return [f"Rule #{idx} must be a JSON object."]
    errors: list[str] = []
    pattern = str(rule.get("pattern") or "").strip()
    if not pattern:
        errors.append(f"Rule #{idx} is missing a non-empty `pattern`.")
    elif not _has_balanced_braces(pattern):
        errors.append(f"Rule #{idx} has malformed or empty brace expansion in pattern {pattern!r}.")
    skills = rule.get("required_skills")
    if not isinstance(skills, list) or not [s for s in skills if str(s).strip()]:
        errors.append(f"Rule #{idx} ({pattern or 'unknown'}) must define a non-empty `required_skills` list.")
    enforcement = str(rule.get("enforcement", "gate")).lower()
    if enforcement not in {"gate", "advisory"}:
        errors.append(
            f"Rule #{idx} ({pattern or 'unknown'}) has invalid enforcement {enforcement!r} (expected 'gate' or 'advisory')."
        )
    return errors


def validate_refinement_skills(names: Any) -> list[str]:
    """Validates an `issue_refinement_skills` value: a list of unique, non-empty skill names."""
    if not isinstance(names, list):
        return [f"`{REFINEMENT_SKILLS_KEY}` must be a list of skill names."]
    errors: list[str] = []
    seen: set[str] = set()
    for idx, name in enumerate(names, start=1):
        if not isinstance(name, str) or not name.strip():
            errors.append(f"`{REFINEMENT_SKILLS_KEY}` entry #{idx} must be a non-empty string.")
            continue
        key = _normalize_skill_name(name)
        if key in seen:
            errors.append(f"`{REFINEMENT_SKILLS_KEY}` entry #{idx} duplicates skill {name.strip()!r}.")
        seen.add(key)
    return errors


def _parse_required_skills_config(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Parses `.github/required-skills.json` text into `(rules, validation_errors)`."""
    try:
        cfg = json.loads(text)
    except json.JSONDecodeError as exc:
        return [], [f"Malformed {_REQUIRED_SKILLS_REL}: {exc}"]
    if not isinstance(cfg, dict) or not isinstance(cfg.get("rules"), list):
        return [], [f"{_REQUIRED_SKILLS_REL} must be a JSON object with a `rules` array."]
    errors: list[str] = []
    for idx, rule in enumerate(cfg["rules"], start=1):
        errors.extend(_validate_single_rule(idx, rule))
    errors.extend(validate_refinement_skills(cfg.get(REFINEMENT_SKILLS_KEY, [])))
    return [r for r in cfg["rules"] if isinstance(r, dict)], errors


def _read_required_skills_config(repo_root: Path) -> tuple[list[dict[str, Any]], list[str]] | None:
    """Reads and parses the checked-out config; None when the repository is not opted in."""
    config_file = repo_root / _REQUIRED_SKILLS_REL
    if not config_file.is_file():
        return None
    try:
        text = config_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], [f"Malformed {_REQUIRED_SKILLS_REL}: {exc}"]
    return _parse_required_skills_config(text)


def validate_required_skills_config(repo_root: Path) -> list[str]:
    """Validates `.github/required-skills.json` schema and pathspec syntax."""
    parsed = _read_required_skills_config(repo_root)
    return [] if parsed is None else parsed[1]


def get_issue_refinement_skills(repo_root: Path) -> list[str]:
    """Returns the configured `issue_refinement_skills` names, trimmed and without duplicates.

    This is the single reader of that key. It never raises: a missing or unreadable config, or a value that
    is not a list, gives `[]`, and unusable entries are skipped (`validate_required_skills_config` reports them).
    Names keep their declared spelling, so compare them through `_normalize_skill_name` like `required_skills`.
    """
    try:
        cfg = json.loads((repo_root / _REQUIRED_SKILLS_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = cfg.get(REFINEMENT_SKILLS_KEY) if isinstance(cfg, dict) else None
    names: dict[str, str] = {}
    for name in raw if isinstance(raw, list) else []:
        if isinstance(name, str) and name.strip():
            names.setdefault(_normalize_skill_name(name), name.strip())
    return list(names.values())


@dataclass(frozen=True)
class _CommitContext:
    """Commit timestamp, trailer-attested skills, and prior-commit bound for committed files."""

    newest_ts: float
    commit_skills: frozenset[str]
    prev_ts: float | None


def _extract_commit_validated_skills(commit_body: str) -> frozenset[str]:
    """Extracts normalized skill names from `validated-by:` trailers in a commit message."""
    skills: set[str] = set()
    for line in commit_body.splitlines():
        match = _VALIDATED_BY_RE.match(line.strip())
        if match:
            skills.add(_normalize_skill_name(match.group("skill")))
    return frozenset(skills)


def _parent_commit_timestamp(repo_root: Path, sha: str) -> float | None:
    """Returns newest parent committer timestamp of `sha`, or None on root commits / shallow clones."""
    out = _git.run_git_stdout(repo_root, "log", "-1", "--format=%ct", f"{sha}^@", timeout=5)
    if out and out.strip().isdigit():
        return float(out.strip())
    return None


def _latest_commit_meta(repo_root: Path, rel_path: str) -> _CommitContext | None:
    """Returns `_CommitContext` for the newest commit touching `rel_path`."""
    out = _git.run_git_stdout(repo_root, "log", "-2", "--format=%H%x1f%ct%x1f%B%x1e", "--", rel_path, timeout=5)
    if not out or not out.strip():
        return None
    records = [rec.strip() for rec in out.split("\x1e") if rec.strip()]
    first_parts = records[0].split("\x1f", 2)
    if len(first_parts) < 2 or not first_parts[1].strip().isdigit():
        return None
    sha, commit_ts = first_parts[0].strip(), float(first_parts[1].strip())
    body = first_parts[2] if len(first_parts) > 2 else ""
    prev_ts: float | None = None
    if len(records) > 1:
        second_parts = records[1].split("\x1f", 2)
        if len(second_parts) >= 2 and second_parts[1].strip().isdigit():
            prev_ts = float(second_parts[1].strip())
    elif sha:
        prev_ts = _parent_commit_timestamp(repo_root, sha)
    return _CommitContext(commit_ts, _extract_commit_validated_skills(body), prev_ts)


def _merge_tied_contexts(tied: list[_CommitContext], newest_ts: float) -> _CommitContext:
    """Combines `_CommitContext` entries at identical `newest_ts` via fail-closed intersection."""
    commit_skills = frozenset.intersection(*(m.commit_skills for m in tied))
    prev_bounds = [m.prev_ts for m in tied]
    prev_ts = None if any(p is None for p in prev_bounds) else max(p for p in prev_bounds if p is not None)
    return _CommitContext(newest_ts, commit_skills, prev_ts)


def _commit_context_for_files(
    repo_root: Path,
    matched_files: list[str],
    cache: dict[str, _CommitContext | None],
) -> _CommitContext:
    """Aggregates `_CommitContext` for files matched by an Enforcement Gate rule."""
    metas: list[_CommitContext] = []
    for rel_path in matched_files:
        if rel_path not in cache:
            cache[rel_path] = _latest_commit_meta(repo_root, rel_path)
        meta = cache[rel_path]
        if meta is not None:
            metas.append(meta)
    if not metas:
        newest_mtime = max((repo_root / f).stat().st_mtime for f in matched_files)
        return _CommitContext(newest_mtime, frozenset(), None)
    newest_ts = max(m.newest_ts for m in metas)
    return _merge_tied_contexts([m for m in metas if m.newest_ts == newest_ts], newest_ts)


def _required_skill_commit_context(
    repo_root: Path,
    files: list[str],
    rules: list[dict[str, Any]],
    required: dict[str, _CommitContext] | None = None,
) -> dict[str, _CommitContext]:
    """Maps each Enforcement Gate skill name to its `_CommitContext` across matching committed files.

    Pass `required` to merge into an existing mapping (newest commit wins; ties intersect trailers).
    """
    required = {} if required is None else required
    cache: dict[str, _CommitContext | None] = {}
    for rule in rules:
        if str(rule.get("enforcement", "gate")).lower() == "advisory":
            continue
        pattern = str(rule.get("pattern") or "")
        matched = [f for f in files if pattern and _pattern_matches(f, pattern) and (repo_root / f).is_file()]
        if not matched:
            continue
        ctx = _commit_context_for_files(repo_root, matched, cache)
        for skill in rule.get("required_skills", []):
            name = str(skill).strip()
            if not name:
                continue
            prev_entry = required.get(name)
            if prev_entry is None or ctx.newest_ts > prev_entry.newest_ts:
                required[name] = ctx
            elif ctx.newest_ts == prev_entry.newest_ts:
                required[name] = _merge_tied_contexts([prev_entry, ctx], ctx.newest_ts)
    return required


def _collect_missing_or_stale_committed_skills(
    required_ctx: dict[str, _CommitContext],
    receipts: list[dict[str, Any]],
) -> list[str]:
    """Checks committed files against commit `validated-by:` trailers and pre/post-commit receipts."""
    missing_or_stale: list[str] = []
    for skill_name, ctx in sorted(required_ctx.items()):
        norm_required = _normalize_skill_name(skill_name)
        if norm_required in ctx.commit_skills:
            continue
        matching = [
            ep
            for r in receipts
            if _normalize_skill_name(str(r.get("skill") or "")) == norm_required
            and (ep := _parse_row_epoch(r)) is not None
        ]
        covered = any(
            ep >= ctx.newest_ts or (ctx.prev_ts is not None and ctx.prev_ts < ep <= ctx.newest_ts) for ep in matching
        )
        if not covered:
            state = "stale receipt" if matching else "missing receipt"
            missing_or_stale.append(f"{skill_name} ({state})")
    return missing_or_stale


def _collect_missing_or_stale_skills(
    required: dict[str, float],
    receipts: list[dict[str, Any]],
) -> list[str]:
    """Compares required skill timestamps against recorded receipts."""
    missing_or_stale: list[str] = []
    for skill_name, newest_mtime in sorted(required.items()):
        norm_required = _normalize_skill_name(skill_name)
        matching = [
            ep
            for r in receipts
            if _normalize_skill_name(str(r.get("skill") or "")) == norm_required
            and (ep := _parse_row_epoch(r)) is not None
        ]
        if not matching or max(matching) < newest_mtime:
            state = "stale receipt" if matching else "missing receipt"
            missing_or_stale.append(f"{skill_name} ({state})")
    return missing_or_stale


@dataclass(frozen=True)
class _TrustedBase:
    """Base-branch Enforcement Gate obligations that the checked-out config downgrades, narrows, or removes."""

    ref: str
    weakened_rules: list[dict[str, Any]]
    changed_files: list[str]


def _gate_obligations(rules: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    """Maps each `(pattern, normalized skill)` Enforcement Gate obligation to its declared skill name."""
    obligations: dict[tuple[str, str], str] = {}
    for rule in rules:
        if str(rule.get("enforcement", "gate")).lower() != "gate":
            continue
        pattern = str(rule.get("pattern") or "").strip()
        for skill in rule.get("required_skills") or []:
            name = str(skill).strip()
            if pattern and name:
                obligations.setdefault((pattern, _normalize_skill_name(name)), name)
    return obligations


def weakened_gate_rules(base_rules: list[dict[str, Any]], head_rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Returns base Enforcement Gate obligations that `head_rules` no longer enforce, grouped by pattern.

    An obligation is a `(pattern, skill)` pair from a `"gate"` rule. It counts as weakened when no head
    `"gate"` rule has the same pattern and skill: downgraded to `"advisory"`, removed, or re-scoped.
    """
    head = _gate_obligations(head_rules)
    grouped: dict[str, list[str]] = {}
    for key, name in _gate_obligations(base_rules).items():
        if key not in head:
            grouped.setdefault(key[0], []).append(name)
    return [
        {"pattern": pattern, "required_skills": sorted(skills), "enforcement": "gate"}
        for pattern, skills in sorted(grouped.items())
    ]


def _is_unsafe_ref(ref: str) -> bool:
    """Rejects empty, option-like, or control-character refs before passing them to git."""
    return not ref or ref != ref.strip() or ref.startswith("-") or any(c in ref for c in "\n\r\x00")


def _read_trusted_base_rules(repo_root: Path, base_sha: str, ref: str) -> tuple[list[dict[str, Any]], str | None]:
    """Reads base rules at `base_sha`; an absent base config yields no rules."""
    listing = _git.run_git_stdout(repo_root, "ls-tree", "--name-only", base_sha, "--", _REQUIRED_SKILLS_REL)
    if listing is None:
        return [], f"Trusted base {ref!r}: could not list {_REQUIRED_SKILLS_REL} (git failed)."
    if not listing.strip():
        return [], None
    text = _git.run_git_stdout(repo_root, "show", f"{base_sha}:{_REQUIRED_SKILLS_REL}")
    if text is None:
        return [], f"Trusted base {ref!r}: could not read {_REQUIRED_SKILLS_REL} (git failed)."
    rules, errors = _parse_required_skills_config(text)
    if errors:
        return [], f"Trusted base {ref!r} has an invalid {_REQUIRED_SKILLS_REL}:\n" + "\n".join(
            f"  - {e}" for e in errors
        )
    return rules, None


def _changed_files_since(repo_root: Path, base_sha: str) -> list[str] | None:
    """Lists files added, copied, modified, or renamed on HEAD since its merge base with `base_sha`."""
    out = _git.run_git_stdout(repo_root, "diff", "--name-only", "--diff-filter=ACMR", f"{base_sha}...HEAD", timeout=10)
    if out is None:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def _resolve_trusted_base(
    repo_root: Path,
    ref: str,
    head_rules: list[dict[str, Any]],
    staged_files: list[str] | None,
) -> tuple[_TrustedBase | None, str | None]:
    """Resolves base Enforcement Gates weakened by the checkout, failing closed when the base is unreadable."""
    if _is_unsafe_ref(ref):
        return None, f"Invalid trusted base ref {ref!r}."
    base_sha = (_git.run_git_stdout(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}") or "").strip()
    if not base_sha:
        return None, (
            f"Trusted base ref {ref!r} could not be resolved to a commit; fetch it first "
            "(for example `actions/checkout` with `fetch-depth: 0`)."
        )
    base_rules, error = _read_trusted_base_rules(repo_root, base_sha, ref)
    if error:
        return None, error
    changed = staged_files if staged_files is not None else _changed_files_since(repo_root, base_sha)
    if changed is None:
        return None, (
            f"Could not diff HEAD against trusted base {ref!r} (no merge base; shallow clone?); "
            "refusing to treat unknown changes as passing."
        )
    return _TrustedBase(ref, weakened_gate_rules(base_rules, head_rules), changed), None


def _load_gate_policy(
    repo_root: Path,
    trusted_base_ref: str | None,
    staged_files: list[str] | None,
) -> tuple[list[dict[str, Any]] | None, _TrustedBase | None, str | None]:
    """Returns `(rules, trusted_base, error)`; `rules` is None when neither config opts the repository in."""
    parsed = _read_required_skills_config(repo_root)
    if parsed is not None and parsed[1]:
        return None, None, f"Invalid {_REQUIRED_SKILLS_REL}:\n" + "\n".join(f"  - {e}" for e in parsed[1])
    rules = parsed[0] if parsed is not None else []
    base: _TrustedBase | None = None
    if trusted_base_ref is not None:
        base, error = _resolve_trusted_base(repo_root, trusted_base_ref, rules, staged_files)
        if error:
            return None, None, error
    opted_in = parsed is not None or bool(base and base.weakened_rules)
    return (rules if opted_in else None), base, None


def _trusted_base_note(base: _TrustedBase | None) -> str:
    """Describes base Enforcement Gates that still apply despite being weakened in the checkout."""
    if base is None or not base.weakened_rules:
        return ""
    items = "; ".join(f"{r['pattern']} -> {', '.join(r['required_skills'])}" for r in base.weakened_rules)
    return f" Trusted base {base.ref} Enforcement Gates weakened or removed in this change still apply to changed files: {items}."


def _staged_gaps(
    repo_root: Path,
    files: list[str],
    rules: list[dict[str, Any]],
    base: _TrustedBase | None,
    receipts: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Returns `(missing_or_stale, checked_skill_names)` for staged files using filesystem mtimes."""
    required = _required_skill_mtimes(repo_root, files, rules)
    if base is not None:
        _required_skill_mtimes(repo_root, base.changed_files, base.weakened_rules, required)
    return _collect_missing_or_stale_skills(required, receipts), sorted(required)


def _committed_gaps(
    repo_root: Path,
    files: list[str],
    rules: list[dict[str, Any]],
    base: _TrustedBase | None,
    receipts: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Returns `(missing_or_stale, checked_skill_names)` for committed files using commit timestamps."""
    required = _required_skill_commit_context(repo_root, files, rules)
    if base is not None:
        _required_skill_commit_context(repo_root, base.changed_files, base.weakened_rules, required)
    return _collect_missing_or_stale_committed_skills(required, receipts), sorted(required)


def verify_skills(
    cwd: str | Path | None = None,
    *,
    staged_only: bool = True,
    session_id: str | None = None,
    transcript_path: str | Path | None = None,
    trusted_base_ref: str | None = None,
) -> tuple[bool, str]:
    """Verifies `.github/required-skills.json` receipts or commit trailers cover changed files.

    With `trusted_base_ref`, base-branch Enforcement Gates that the checkout downgrades, narrows, or
    removes (including deleting the whole config) still apply to files changed since that base.
    """
    repo_root = _resolve_repo_root(cwd)
    files = _git_files(repo_root, staged_only=staged_only)
    rules, base, error = _load_gate_policy(repo_root, trusted_base_ref, files if staged_only else None)
    if error:
        return False, error
    if rules is None:
        return True, f"Repository {repo_root.name} is not opted in (no {_REQUIRED_SKILLS_REL})."
    if files is None:
        return False, "Could not list changed files (git failed); refusing to treat unknown state as passing."
    allowed_sessions, has_explicit_children = _allowed_session_ids(session_id, transcript_path)
    receipts = load_skill_receipts(
        repo_root,
        session_id=session_id,
        allowed_sessions=allowed_sessions,
        use_time_fallback=not has_explicit_children,
    )
    gaps = _staged_gaps if staged_only else _committed_gaps
    missing_or_stale, checked_names = gaps(repo_root, files, rules, base, receipts)
    note = _trusted_base_note(base)
    if not checked_names:
        return True, f"No {'staged' if staged_only else 'committed'} files require skill execution receipts.{note}"
    if missing_or_stale:
        return (
            False,
            f"Missing or stale skill receipts for: {', '.join(missing_or_stale)}. "
            f"Read each required SKILL.md before committing.{note}",
        )
    return True, f"Verified fresh skill receipts for: {', '.join(checked_names)}.{note}"
