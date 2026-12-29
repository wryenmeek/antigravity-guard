"""Internal session-transcript parsing shared by Issue Audit Ledgers, Skill Receipts, and telemetry.

This module is the only owner of the UUIDv4 patterns and of the rules that decide which transcript entries prove that
a parent session started a child agent. Errored entries and prose that only mentions an ID prove nothing.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

_UUID4 = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
_UUID4_FULL_RE = re.compile(_UUID4, re.IGNORECASE)  # use with `fullmatch`
_UUID4_WORD_RE = re.compile(rf"\b{_UUID4}\b", re.IGNORECASE)
_WORKFLOW_AGENT_DONE_RE = re.compile(
    rf"-\s+\[agent:[^\]]+\][^\n]*?\bdone(?:,\s*turn\s+\d+)?\s+\(({_UUID4})\)",
    re.IGNORECASE,
)
_CHILD_LINE_TOKENS = ("Created the following subagent:", "invoke_subagent", "[agent:", "truncated_fields")


def is_uuid4(text: str) -> bool:
    """True when the whole of `text` is one UUIDv4, in any letter case. Callers strip surrounding whitespace."""
    return _UUID4_FULL_RE.fullmatch(text) is not None


def _find_uuid4s(text: str) -> set[str]:
    """Lowercase UUIDv4 IDs that stand as whole words in `text`."""
    return {match.lower() for match in _UUID4_WORD_RE.findall(text)}


def _iter_entries(path: Path, wanted: Callable[[str], bool]) -> Iterator[dict[str, Any]]:
    """Streams the JSON object entries of a transcript, without `status == "ERROR"` entries.

    `wanted` is a cheap filter on the raw line that runs before the JSON is parsed. An unreadable file has no entries.
    """
    with contextlib.suppress(OSError), path.open(encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if not wanted(line):
                continue
            with contextlib.suppress(json.JSONDecodeError):
                entry = json.loads(line)
                if isinstance(entry, dict) and str(entry.get("status", "")).upper() != "ERROR":
                    yield entry


def _entry_child_ids(entry: dict[str, Any]) -> set[str]:
    """Extracts lowercase UUIDv4 subagent and workflow child IDs from a non-error parent transcript entry."""
    found: set[str] = set()
    tool_calls = entry.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if isinstance(tc, dict) and tc.get("name") == "invoke_subagent":
                found |= _find_uuid4s(json.dumps(tc))
    content = str(entry.get("content", ""))
    tool_name = entry.get("tool") or entry.get("name")
    if tool_name == "invoke_subagent" and "[ANTIGRAVITY ISSUE" not in content:
        found |= _find_uuid4s(json.dumps(entry))
    entry_type = str(entry.get("type", ""))
    if entry_type == "GENERIC" and "created the following subagent:" in content.lower():
        found |= _find_uuid4s(content)
    if entry_type in {"GENERIC", "SYSTEM_MESSAGE"} and "[agent:" in content:
        found.update(match.lower() for match in _WORKFLOW_AGENT_DONE_RE.findall(content))
    return found


def _scan_for_child_ids(path: Path) -> tuple[set[str], bool]:
    """Streams one transcript JSONL file for child IDs and reports whether content truncation occurred."""
    child_ids: set[str] = set()
    saw_truncated = False
    for entry in _iter_entries(path, lambda line: any(tok in line for tok in _CHILD_LINE_TOKENS)):
        child_ids |= _entry_child_ids(entry)
        truncated = entry.get("truncated_fields")
        if (
            isinstance(truncated, list)
            and "content" in truncated
            and entry.get("type") in {"GENERIC", "SYSTEM_MESSAGE"}
        ):
            saw_truncated = True
    return child_ids, saw_truncated


def child_subagent_ids(transcript_path: str | Path | None) -> set[str]:
    """Lowercase UUIDv4 IDs of the `invoke_subagent` and `run_workflow` children that a parent transcript started.

    When the transcript has truncated content, the `transcript_full.jsonl` beside it is read as well.
    """
    if not transcript_path:
        return set()
    path = Path(transcript_path)
    if not path.is_file():
        return set()
    child_ids, saw_truncated = _scan_for_child_ids(path)
    if saw_truncated and path.name == "transcript.jsonl":
        full_path = path.with_name("transcript_full.jsonl")
        if full_path.is_file():
            child_ids |= _scan_for_child_ids(full_path)[0]
    return child_ids


def parent_invoked_subagent(parent_log: Path, subagent_id: str) -> bool:
    """True when `parent_log` shows that the parent session started the Antigravity child `subagent_id`."""
    return subagent_id.strip().lower() in child_subagent_ids(parent_log)


def _is_claude_tool_error(entry: dict[str, Any]) -> bool:
    """True when a Claude transcript line is an errored tool result (`is_error` on any content block)."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = content if isinstance(content, list) else []
    return any(isinstance(b, dict) and b.get("is_error") is True for b in blocks) or entry.get("is_error") is True


def claude_parent_reported_agent(parent_log: Path, agent_id: str) -> bool:
    """True when a non-error tool-result line in the parent Claude transcript carries `toolUseResult.agentId`."""
    agent_id = agent_id.strip().lower()
    if not agent_id:
        return False
    for entry in _iter_entries(parent_log, lambda line: agent_id in line.lower()):
        result = entry.get("toolUseResult")
        if (
            isinstance(result, dict)
            and str(result.get("agentId", "")).lower() == agent_id
            and not _is_claude_tool_error(entry)
        ):
            return True
    return False
