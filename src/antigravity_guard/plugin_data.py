"""Owner-only local storage under `$PLUGIN_DATA`: symlink refusal, locking, and atomic JSONL rewrites (ADR-0008).

Skill Receipts keep their own `$PLUGIN_DATA` handling in `skill_receipts.py`; this module does not change it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import stat
import sys
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

from antigravity_guard import _git

try:
    import fcntl as _fcntl
except ImportError:  # non-POSIX: atomic replace still prevents torn files, but writers are not serialized
    _fcntl = None

DIR_MODE = 0o700
FILE_MODE = 0o600
SALT_FILENAME = "install-salt"
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_SALT_HEX_CHARS = 32

Record = dict[str, Any]


class PluginDataError(OSError):
    """Local plugin data cannot be used safely, for example because its path is a symlink."""


def _refuse_symlink(path: Path) -> None:
    if path.is_symlink():
        raise PluginDataError(f"Refusing to use {path.name}: it is a symlink.")


def resolve_plugin_data_dir(*, create: bool = False) -> Path:
    """Returns `$PLUGIN_DATA`, or `~/.gemini/antigravity/antigravity-guard` when it is unset or empty.

    The directory itself must not be a symlink; this is checked before `resolve()`, which would follow it. With
    `create`, the directory is made if needed and restricted to its owner. Without it, nothing on disk changes.
    """
    configured = os.environ.get("PLUGIN_DATA", "").strip()
    try:
        path = Path(configured) if configured else Path.home() / ".gemini" / "antigravity" / "antigravity-guard"
    except RuntimeError as exc:
        raise PluginDataError("Set PLUGIN_DATA: the home directory cannot be determined.") from exc
    _refuse_symlink(path)
    if create:
        path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        _restrict_dir(path)
    return path.resolve()


def _restrict_dir(path: Path) -> None:
    """Sets `0o700` through a descriptor that cannot follow a symlink swapped in after the first check."""
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != DIR_MODE:
            os.fchmod(fd, DIR_MODE)
    finally:
        os.close(fd)


def _open_private(path: Path, flags: int) -> int:
    """Opens a regular file as `0o600` without following symlinks, tightening an existing file's mode."""
    _refuse_symlink(path)
    fd = os.open(path, flags | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), FILE_MODE)
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise PluginDataError(f"Refusing to use {path.name}: it is not a regular file.")
        if os.name == "posix" and stat.S_IMODE(mode) != FILE_MODE:
            os.fchmod(fd, FILE_MODE)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def data_lock(target: Path) -> Generator[None]:
    """Holds an exclusive lock on `<target>.lock`, which is never replaced, so a rewrite cannot orphan the lock."""
    fd = _open_private(target.with_name(f"{target.name}.lock"), os.O_RDWR | os.O_CREAT)
    try:
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # also releases the lock


def read_private_text(path: Path) -> str | None:
    """Returns the file's text, or None when it does not exist."""
    try:
        fd = _open_private(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def write_private_text(path: Path, text: str) -> None:
    """Replaces `path` atomically from a uniquely named `0o600` temporary file in the same directory."""
    _refuse_symlink(path)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        fd = _open_private(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _parse_line(line: str, is_valid: Callable[[Record], bool]) -> Record | None:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) and is_valid(record) else None


def _dump_line(record: Record) -> str:
    return json.dumps(record, separators=(",", ":")) + "\n"


def _parsed_lines(path: Path, is_valid: Callable[[Record], bool]) -> list[tuple[str, Record | None]]:
    """Pairs each non-blank line with its record, or None when corrupt, and warns once about corrupt lines."""
    text = read_private_text(path) or ""
    parsed = [(line, _parse_line(line, is_valid)) for line in text.split("\n") if line.strip()]
    corrupt = sum(1 for _, record in parsed if record is None)
    if corrupt:
        sys.stderr.write(f"Warning: skipped {corrupt} corrupt line(s) in {path.name}.\n")
    return parsed


def read_jsonl(path: Path, is_valid: Callable[[Record], bool] = lambda _record: True) -> list[Record]:
    """Returns the file's valid records in order. Corrupt lines are skipped with a stderr warning."""
    return [record for _, record in _parsed_lines(path, is_valid) if record is not None]


def append_jsonl(path: Path, record: Record) -> None:
    """Appends one record under the lock, on its own line even after a write that was cut short."""
    with data_lock(path):
        fd = _open_private(path, os.O_RDWR | os.O_CREAT | os.O_APPEND)
        with os.fdopen(fd, "r+b") as fh:
            size = fh.seek(0, os.SEEK_END)
            if size:
                fh.seek(size - 1)
                prefix = b"" if fh.read(1) == b"\n" else b"\n"
            else:
                prefix = b""
            fh.write(prefix + _dump_line(record).encode("utf-8"))


def rewrite_jsonl(
    path: Path, update: Callable[[Record], Record | None], is_valid: Callable[[Record], bool] = lambda _record: True
) -> int:
    """Rewrites the file atomically under the lock and returns how many records changed or were dropped.

    `update` returns the record to keep, or None to drop it. Corrupt lines stay as they are, because this function
    cannot tell what they held. A missing file, or an update that changes nothing, writes nothing.
    """
    if not path.is_symlink() and not path.exists():
        return 0
    with data_lock(path):
        kept: list[str] = []
        changed = 0
        for line, record in _parsed_lines(path, is_valid):
            new_line = f"{line}\n" if record is None else _updated_line(line, record, update)
            changed += new_line != f"{line}\n"
            kept.append(new_line)
        if changed:
            write_private_text(path, "".join(kept))
        return changed


def _updated_line(line: str, record: Record, update: Callable[[Record], Record | None]) -> str:
    original = _dump_line(record)
    new = update(record)
    if new is None:
        return ""
    dumped = _dump_line(new)
    return f"{line}\n" if dumped == original else dumped


def delete_private_file(path: Path) -> bool:
    """Deletes `path` under its lock; returns False when it does not exist."""
    _refuse_symlink(path)
    if not path.exists():
        return False
    with data_lock(path):
        path.unlink(missing_ok=True)
    return True


def install_salt(data_dir: Path) -> str:
    """Returns this install's random salt, creating it on first use, so local hashes cannot be matched elsewhere."""
    path = data_dir / SALT_FILENAME
    with data_lock(path):
        salt = (read_private_text(path) or "").strip()
        if len(salt) != _SALT_HEX_CHARS:
            salt = secrets.token_hex(_SALT_HEX_CHARS // 2)
            write_private_text(path, salt + "\n")
    return salt


def salted_hash(salt: str, *parts: str) -> str:
    return hashlib.sha256("\0".join((salt, *parts)).encode("utf-8", errors="surrogateescape")).hexdigest()[:16]


def workspace_hash(salt: str, cwd: str | Path) -> str:
    """Identifies a repository (all of its worktrees alike) without storing its path."""
    return salted_hash(salt, "workspace", _git.resolve_common_repo_root(cwd))
