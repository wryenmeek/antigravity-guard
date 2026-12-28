"""#80: owner-only `$PLUGIN_DATA` storage in `antigravity_guard.plugin_data`."""

from __future__ import annotations

import json
import multiprocessing
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard import plugin_data
from antigravity_guard.plugin_data import (
    PluginDataError,
    append_jsonl,
    data_lock,
    delete_private_file,
    install_salt,
    read_jsonl,
    read_private_text,
    resolve_plugin_data_dir,
    rewrite_jsonl,
    workspace_hash,
    write_private_text,
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "data"))
    return resolve_plugin_data_dir(create=True)


def test_plugin_data_env_wins_over_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "data"))
    assert resolve_plugin_data_dir() == tmp_path / "data"


@pytest.mark.parametrize("value", [None, "", "  "])
def test_unset_or_empty_plugin_data_falls_back_to_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    if value is None:
        monkeypatch.delenv("PLUGIN_DATA", raising=False)
    else:
        monkeypatch.setenv("PLUGIN_DATA", value)
    expected = tmp_path / ".gemini" / "antigravity" / "antigravity-guard"
    assert resolve_plugin_data_dir() == expected
    assert not (tmp_path / ".gemini").exists(), "resolving without create must not touch the disk"
    assert resolve_plugin_data_dir(create=True) == expected
    assert _mode(expected) == 0o700


def test_unknown_home_is_reported_as_unavailable_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_home() -> Path:
        raise RuntimeError("no home")

    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    monkeypatch.setattr(plugin_data.Path, "home", no_home)
    with pytest.raises(PluginDataError, match="Set PLUGIN_DATA"):
        resolve_plugin_data_dir()


def test_create_tightens_an_existing_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loose = tmp_path / "data"
    loose.mkdir(mode=0o755)
    loose.chmod(0o755)
    monkeypatch.setenv("PLUGIN_DATA", str(loose))
    resolve_plugin_data_dir()
    assert _mode(loose) == 0o755
    resolve_plugin_data_dir(create=True)
    assert _mode(loose) == 0o700


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("dangling", [False, True])
def test_symlinked_data_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, create: bool, dangling: bool
) -> None:
    target = tmp_path / "elsewhere"
    if not dangling:
        target.mkdir(mode=0o755)
    (tmp_path / "data").symlink_to(target)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "data"))
    with pytest.raises(PluginDataError, match="symlink"):
        resolve_plugin_data_dir(create=create)
    assert target.exists() is not dangling


def test_files_are_private_even_with_an_open_umask(data_dir: Path) -> None:
    old = os.umask(0)
    try:
        append_jsonl(data_dir / "log.jsonl", {"n": 1})
        write_private_text(data_dir / "note", "x")
    finally:
        os.umask(old)
    assert {p.name: _mode(p) for p in data_dir.iterdir()} == {
        "log.jsonl": 0o600,
        "log.jsonl.lock": 0o600,
        "note": 0o600,
    }


def test_existing_loose_file_is_tightened(data_dir: Path) -> None:
    path = data_dir / "log.jsonl"
    path.write_text('{"n":0}\n', encoding="utf-8")
    path.chmod(0o644)
    append_jsonl(path, {"n": 1})
    assert _mode(path) == 0o600
    assert read_jsonl(path) == [{"n": 0}, {"n": 1}]


@pytest.mark.parametrize("linked", ["log.jsonl", "log.jsonl.lock"])
def test_symlinked_files_are_refused_and_their_target_is_untouched(data_dir: Path, tmp_path: Path, linked: str) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep\n", encoding="utf-8")
    victim.chmod(0o644)
    (data_dir / linked).symlink_to(victim)
    path = data_dir / "log.jsonl"
    with pytest.raises(OSError, match="symlink"):
        append_jsonl(path, {"n": 1})
    if linked == path.name:
        for operation in (read_private_text, delete_private_file, lambda p: write_private_text(p, "x")):
            with pytest.raises(OSError, match="symlink"):
                operation(path)
        with pytest.raises(OSError, match="symlink"):
            rewrite_jsonl(path, lambda record: record)
    assert victim.read_text(encoding="utf-8") == "keep\n"
    assert _mode(victim) == 0o644


def test_non_regular_file_is_refused_without_blocking(data_dir: Path) -> None:
    os.mkfifo(data_dir / "log.jsonl")
    with pytest.raises(PluginDataError, match="not a regular file"):
        read_private_text(data_dir / "log.jsonl")


def test_failed_replace_keeps_the_old_file_and_leaves_no_temporary(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = data_dir / "note"
    write_private_text(path, "old")
    seen: list[tuple[str, int]] = []

    def fail(src: Path, _dst: Path) -> None:
        seen.append((Path(src).name, _mode(Path(src))))
        raise OSError("disk full")

    monkeypatch.setattr(plugin_data.os, "replace", fail)
    for _ in range(2):
        with pytest.raises(OSError, match="disk full"):
            write_private_text(path, "new")
    assert path.read_text(encoding="utf-8") == "old"
    assert [p.name for p in data_dir.iterdir()] == ["note"]
    assert {mode for _, mode in seen} == {0o600}
    assert len({name for name, _ in seen}) == 2, "temporary names must be unique"


def test_corrupt_lines_are_skipped_with_a_warning_that_hides_them(
    data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = data_dir / "log.jsonl"
    path.write_text('{"n":1}\n{"n": SENSITIVE\n[1]\n\n{"n":2}\n', encoding="utf-8")
    assert read_jsonl(path) == [{"n": 1}, {"n": 2}]
    err = capsys.readouterr().err
    assert "skipped 2 corrupt line(s) in log.jsonl" in err
    assert "SENSITIVE" not in err


def test_append_after_a_cut_short_line_starts_a_new_line(data_dir: Path) -> None:
    path = data_dir / "log.jsonl"
    path.write_text('{"n":1}\n{"n":', encoding="utf-8")
    append_jsonl(path, {"n": 2})
    assert read_jsonl(path) == [{"n": 1}, {"n": 2}]


def test_rewrite_updates_drops_and_keeps_corrupt_lines(data_dir: Path) -> None:
    path = data_dir / "log.jsonl"
    path.write_text('{"n":1}\nbroken\n{"n":2}\n{"n": 3}\n', encoding="utf-8")

    def update(record: dict[str, Any]) -> dict[str, Any] | None:
        return {1: {"n": 10}, 2: None}.get(record["n"], record)

    assert rewrite_jsonl(path, update) == 2
    assert path.read_text(encoding="utf-8") == '{"n":10}\nbroken\n{"n": 3}\n'
    assert _mode(path) == 0o600


def test_rewrite_without_a_change_or_file_writes_nothing(data_dir: Path) -> None:
    path = data_dir / "log.jsonl"
    assert rewrite_jsonl(path, lambda _record: None) == 0
    assert list(data_dir.iterdir()) == []
    append_jsonl(path, {"n": 1})
    inode = path.stat().st_ino
    assert rewrite_jsonl(path, lambda record: record) == 0
    assert path.stat().st_ino == inode


def _append_many(directory: str, worker: int) -> None:
    for i in range(25):
        append_jsonl(Path(directory) / "log.jsonl", {"id": f"{worker}-{i}"})
        rewrite_jsonl(Path(directory) / "log.jsonl", lambda record: {**record, "seen": True})


def test_concurrent_appends_and_rewrites_lose_nothing(data_dir: Path) -> None:
    """The lock file is separate and never replaced, so a rewrite cannot drop another process's append."""
    context = multiprocessing.get_context("spawn")
    workers = [context.Process(target=_append_many, args=(str(data_dir), n)) for n in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)
    assert [worker.exitcode for worker in workers] == [0, 0, 0, 0]
    records = read_jsonl(data_dir / "log.jsonl")
    assert len(records) == len({record["id"] for record in records}) == 100


def test_storage_works_without_fcntl(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugin_data, "_fcntl", None)
    append_jsonl(data_dir / "log.jsonl", {"n": 1})
    assert rewrite_jsonl(data_dir / "log.jsonl", lambda _record: {"n": 2}) == 1
    assert read_jsonl(data_dir / "log.jsonl") == [{"n": 2}]


def test_delete_private_file_reports_whether_it_existed(data_dir: Path) -> None:
    path = data_dir / "log.jsonl"
    assert delete_private_file(path) is False
    append_jsonl(path, {"n": 1})
    assert delete_private_file(path) is True
    assert not path.exists()


def test_lock_file_survives_rewrites(data_dir: Path) -> None:
    path = data_dir / "log.jsonl"
    append_jsonl(path, {"n": 1})
    inode = (data_dir / "log.jsonl.lock").stat().st_ino
    rewrite_jsonl(path, lambda _record: {"n": 2})
    with data_lock(path):
        assert (data_dir / "log.jsonl.lock").stat().st_ino == inode


def test_install_salt_is_random_private_and_stable(data_dir: Path, tmp_path: Path) -> None:
    salt = install_salt(data_dir)
    assert len(salt) == 32
    assert install_salt(data_dir) == salt
    assert _mode(data_dir / "install-salt") == 0o600
    other = tmp_path / "other"
    other.mkdir()
    assert install_salt(other) != salt
    (data_dir / "install-salt").write_text("short", encoding="utf-8")
    assert len(install_salt(data_dir)) == 32


def test_workspace_hash_hides_the_path_and_depends_on_the_salt(tmp_path: Path) -> None:
    one, two = workspace_hash("s1", tmp_path), workspace_hash("s2", tmp_path)
    assert one == workspace_hash("s1", tmp_path)
    assert one != two
    assert len(one) == 16 and tmp_path.name not in json.dumps([one, two])
