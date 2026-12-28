"""Shared pytest fixtures for unit and real integration tests."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest


def encode_varint(value: int) -> bytes:
    """Encodes a non-negative integer into protobuf base-128 varint bytes."""
    buf = bytearray()
    remaining = value
    while True:
        byte = remaining & 0x7F
        remaining >>= 7
        if remaining:
            buf.append(byte | 0x80)
        else:
            buf.append(byte)
            break
    return bytes(buf)


def encode_length_delimited(field_num: int, payload: bytes) -> bytes:
    """Encodes a length-delimited protobuf field."""
    tag = (field_num << 3) | 2
    return encode_varint(tag) + encode_varint(len(payload)) + payload


def encode_varint_field(field_num: int, value: int) -> bytes:
    """Encodes a varint protobuf field."""
    tag = field_num << 3
    return encode_varint(tag) + encode_varint(value)


@dataclass(frozen=True)
class FixtureTurn:
    """One synthetic `gen_metadata` turn; `started_at` is epoch seconds, or None for a turn without a timestamp."""

    uncached: int = 1000
    cached: int = 4000
    thoughts: int = 200
    candidates: int = 300
    model: str | None = "gemini-3.8-flash-tiered"
    started_at: float | None = None


def encode_timestamp(epoch: float) -> bytes:
    """Encodes a protobuf `Timestamp` message (`seconds` = 1, `nanos` = 2)."""
    seconds = int(epoch)
    nanos = round((epoch - seconds) * 1_000_000) * 1000
    return encode_varint_field(1, seconds) + (encode_varint_field(2, nanos) if nanos else b"")


def encode_packed_varints(values: Sequence[int]) -> bytes:
    """Encodes a sequence of integers into a packed protobuf varint payload."""
    return b"".join(encode_varint(v) for v in values)


def encode_turn(turn: FixtureTurn, step_index: int | None = None) -> bytes:
    """Encodes one `gen_metadata` protobuf row."""
    f4_bytes = (
        encode_varint_field(2, turn.uncached)
        + encode_varint_field(5, turn.cached)
        + encode_varint_field(9, turn.thoughts)
        + encode_varint_field(10, turn.candidates)
    )
    f1_bytes = encode_length_delimited(4, f4_bytes)
    if turn.model is not None:
        f1_bytes += encode_length_delimited(19, turn.model.encode("utf-8"))
    payload = encode_length_delimited(1, f1_bytes)
    if step_index is not None:
        payload += encode_length_delimited(2, encode_packed_varints([step_index]))
    return payload


def create_turns_db(db_path: Path, rows: Sequence[FixtureTurn | bytes]) -> Path:
    """Creates a real Antigravity SQLite conversation database with one row per turn (raw bytes stored as is)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    blobs: list[bytes] = []
    step_rows: list[tuple[int, bytes]] = []
    for idx, row in enumerate(rows):
        if isinstance(row, FixtureTurn):
            step_idx = idx if row.started_at is not None else None
            blobs.append(encode_turn(row, step_index=step_idx))
            if row.started_at is not None:
                step_rows.append((idx, encode_length_delimited(1, encode_timestamp(row.started_at))))
        else:
            blobs.append(row)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS gen_metadata (idx INTEGER, data BLOB)")
        conn.executemany("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", enumerate(blobs))
        if step_rows:
            conn.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER, metadata BLOB)")
            conn.executemany("INSERT INTO steps (idx, metadata) VALUES (?, ?)", step_rows)
        conn.commit()
    return db_path


def create_telemetry_db(
    db_path: Path,
    *,
    uncached: int = 1000,
    cached: int = 4000,
    thoughts: int = 200,
    candidates: int = 300,
    model: str = "gemini-3.8-flash-tiered",
) -> Path:
    """Creates a one-turn Antigravity SQLite conversation database."""
    return create_turns_db(db_path, [FixtureTurn(uncached, cached, thoughts, candidates, model)])


@dataclass(frozen=True)
class GitWorktreeFixture:
    """Real temporary git repository with bare origin remote and linked worktree."""

    origin_dir: Path
    repo_dir: Path
    worktree_dir: Path
    branch_name: str


def _clean_git_env() -> dict[str, str]:
    """Strips outer git hook env vars (e.g. GIT_DIR) so temp git repos stay isolated."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        env=_clean_git_env(),
    )
    return res.stdout.strip()


@pytest.fixture
def git_worktree_env(tmp_path: Path) -> GitWorktreeFixture:
    """Creates a real bare remote, local main checkout, merged feature branch, and linked worktree."""
    git_env = _clean_git_env()
    origin_dir = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(origin_dir)],
        check=True,
        capture_output=True,
        env=git_env,
    )

    repo_dir = tmp_path / "repo"
    subprocess.run(["git", "clone", str(origin_dir), str(repo_dir)], check=True, capture_output=True, env=git_env)
    _git(repo_dir, "config", "user.name", "Test Agent")
    _git(repo_dir, "config", "user.email", "test@example.com")
    # Ensure local symbolic-ref origin/HEAD is defined
    _git(repo_dir, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "chore: initial commit")
    _git(repo_dir, "push", "-u", "origin", "main")

    branch_name = "feat/worktree-test"
    wt_dir = repo_dir / ".worktrees" / "wt-feat"
    _git(repo_dir, "worktree", "add", "-b", branch_name, str(wt_dir), "main")
    (wt_dir / "feature.txt").write_text("hello worktree\n", encoding="utf-8")
    _git(wt_dir, "add", "feature.txt")
    _git(wt_dir, "commit", "-m", "feat: add feature in worktree")

    # Fast-forward main on local & origin so feat/worktree-test is merged and eligible for pruning
    _git(repo_dir, "merge", "--ff-only", branch_name)
    _git(repo_dir, "push", "origin", "main")
    _git(repo_dir, "remote", "set-head", "origin", "main")

    return GitWorktreeFixture(
        origin_dir=origin_dir,
        repo_dir=repo_dir,
        worktree_dir=wt_dir,
        branch_name=branch_name,
    )
