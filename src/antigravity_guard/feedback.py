"""Local Feedback Entry ledger (`$PLUGIN_DATA/feedback.jsonl`). Nothing here uses the network (ADR-0008)."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from antigravity_guard.env_fingerprint import env_fingerprint
from antigravity_guard.plugin_data import (
    append_jsonl,
    delete_private_file,
    install_salt,
    read_jsonl,
    resolve_plugin_data_dir,
    rewrite_jsonl,
    workspace_hash,
)
from antigravity_guard.scrubber import MAX_CHARS, local_scrub_context, normalize_text, scrub_text, truncate_text

LEDGER_FILENAME = "feedback.jsonl"
STATUS_UNREVIEWED = "unreviewed"
STATUS_FILED = "filed"
STATUSES = frozenset({STATUS_UNREVIEWED, STATUS_FILED})
COMPONENTS = ("cli", "feedback", "hooks", "issue-audit", "issue-lint", "plugin", "skills", "telemetry", "worktree")
MAX_COMMAND_CHARS = 200
UNREVIEWED_CUE_THRESHOLD = 5


class FeedbackError(ValueError):
    """The feedback cannot be recorded as given; the message says why without repeating the text."""


@dataclass(frozen=True)
class FeedbackDraft:
    """Scrubbed feedback that is ready to store. Building one writes nothing."""

    text: str
    component: str | None = None
    command: str | None = None


def is_feedback_entry(record: dict[str, Any]) -> bool:
    """True when a ledger record has the fields every reader relies on."""
    return (
        isinstance(record.get("id"), str) and isinstance(record.get("text"), str) and record.get("status") in STATUSES
    )


def prepare_feedback(
    text: str,
    cwd: str | Path,
    *,
    component: str | None = None,
    command: str | None = None,
    truncate: bool = False,
    source: str = "text",
) -> FeedbackDraft:
    """Checks and scrubs feedback. Raises `FeedbackError`, or `SecretFoundError` when any part holds a secret.

    The secret check covers the whole input, so truncation cannot hide a secret or cut one into an unknown shape.
    """
    text = normalize_text(text)
    if not text.strip():
        raise FeedbackError("Feedback is empty; nothing was recorded.")
    context = local_scrub_context(cwd)
    clean = scrub_text(text, context, source=source).strip("\n")
    if truncate:
        try:
            clean = truncate_text(clean)
        except ValueError as exc:
            raise FeedbackError(str(exc)) from None
    elif max(len(text), len(clean)) > MAX_CHARS:
        raise FeedbackError(
            f"Feedback is longer than {MAX_CHARS} characters; shorten it, or pass it with --stdin --truncate."
        )
    if command is not None:
        command = " ".join(scrub_text(command, context, source="--command").split())
        if len(command) > MAX_COMMAND_CHARS:
            raise FeedbackError(f"--command is longer than {MAX_COMMAND_CHARS} characters.")
    return FeedbackDraft(clean, component, command or None)


def record_feedback(draft: FeedbackDraft, cwd: str | Path) -> dict[str, Any]:
    """Appends a Feedback Entry with status `unreviewed` and returns it."""
    data_dir = resolve_plugin_data_dir(create=True)
    entry: dict[str, Any] = {
        "id": f"fb-{secrets.token_hex(6)}",
        "status": STATUS_UNREVIEWED,
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "text": draft.text,
        "component": draft.component,
        "command": draft.command,
        "workspace_hash": workspace_hash(install_salt(data_dir), cwd),
        "env_fingerprint": env_fingerprint(cwd),
    }
    append_jsonl(data_dir / LEDGER_FILENAME, entry)
    return entry


def list_feedback() -> list[dict[str, Any]]:
    """Returns every valid Feedback Entry, newest first."""
    return read_jsonl(resolve_plugin_data_dir() / LEDGER_FILENAME, is_feedback_entry)[::-1]


def delete_feedback(entry_id: str) -> bool:
    """Deletes one Feedback Entry; returns False when no entry has that ID."""
    path = resolve_plugin_data_dir() / LEDGER_FILENAME
    return rewrite_jsonl(path, lambda entry: None if entry["id"] == entry_id else entry, is_feedback_entry) > 0


def clear_feedback() -> bool:
    """Deletes the whole ledger, corrupt lines included; returns False when there was none."""
    return delete_private_file(resolve_plugin_data_dir() / LEDGER_FILENAME)


def unreviewed_feedback_summary(entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Counts entries by status for interactive commands, with a `cue` line once enough are unreviewed.

    Reads the ledger unless given its entries. Unavailable storage counts as empty: this is a hint, and must not
    break the command that shows it.
    """
    if entries is None:
        try:
            entries = list_feedback()
        except OSError:
            entries = []
    unreviewed = sum(1 for entry in entries if entry["status"] == STATUS_UNREVIEWED)
    cue = f"{unreviewed} Feedback Entries are unreviewed." if unreviewed >= UNREVIEWED_CUE_THRESHOLD else None
    return {"unreviewed": unreviewed, "filed": len(entries) - unreviewed, "cue": cue}
