"""#124: `cache-audit` attributes local prompt-cache busts to model switches and SYSTEM_MESSAGE wakeups."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard.cli import main
from antigravity_guard.telemetry import audit_cache, format_cache_audit
from tests.conftest import (
    FixtureTurn,
    create_turns_db,
    encode_length_delimited,
    encode_packed_varints,
    encode_timestamp,
    encode_varint_field,
)

CID = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
OTHER_CID = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
T0 = 1_796_000_000.0
FLASH, PRO = "gemini-3.8-flash", "gemini-4-pro"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _message(epoch: float, **extra: Any) -> dict[str, Any]:
    return {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": _iso(epoch), "content": "done", **extra}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("ANTIGRAVITY_BRAIN_DIR", raising=False)
    return tmp_path


def _write_db(home: Path, rows: list[FixtureTurn | bytes], cid: str = CID, harness: str = "antigravity") -> Path:
    return create_turns_db(home / ".gemini" / harness / "conversations" / f"{cid}.db", rows)


def _write_transcript(home: Path, entries: list[dict[str, Any] | str], cid: str = CID) -> Path:
    path = home / ".gemini" / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in entries), encoding="utf-8")
    return path


def _audit_one(home: Path, rows: list[FixtureTurn | bytes], entries: list[dict[str, Any] | str]) -> dict[str, Any]:
    _write_db(home, rows)
    _write_transcript(home, entries)
    report = audit_cache(session_id=CID)
    assert len(report["sessions"]) == 1
    return report["sessions"][0]


def _wakeup(home: Path, *, prev: tuple[int, int], cached: int, gap: float) -> tuple[int, int]:
    """Audits a two-turn session whose second turn is woken; returns (prefix busts, short-gap misses)."""
    rows: list[FixtureTurn | bytes] = [
        FixtureTurn(uncached=prev[0], cached=prev[1], started_at=T0),
        FixtureTurn(uncached=9_000, cached=cached, started_at=T0 + gap),
    ]
    session = _audit_one(home, rows, [_message(T0 + gap / 2)])
    assert session["system_messages_unmatched"] == 0
    return session["system_message_prefix_busts"], session["system_message_short_gap_misses"]


# --- model switches ----------------------------------------------------------------------------------------------


def test_model_switch_separates_full_and_partial_misses(home: Path) -> None:
    _write_db(
        home,
        [
            FixtureTurn(uncached=100, cached=0, model=FLASH),  # first turn: never a switch
            FixtureTurn(uncached=200, cached=0, model=FLASH),  # same model: never a switch
            FixtureTurn(uncached=150_000, cached=0, model=PRO),  # full miss
            FixtureTurn(uncached=30_000, cached=1, model=FLASH),  # partial miss
            FixtureTurn(uncached=7, cached=180_000, model=FLASH),
        ],
    )
    session = audit_cache(session_id=CID)["sessions"][0]
    assert session["turns"] == 5
    assert session["model_switch_uncached_tokens"] == 180_000
    assert session["model_switch_full_misses"] == 1
    assert session["model_switch_partial_misses"] == 1


def test_model_switch_ignores_turns_without_a_model_name(home: Path) -> None:
    """An unnamed turn proves neither a switch into it nor a switch out of it."""
    _write_db(home, [FixtureTurn(model=FLASH), FixtureTurn(model=None), FixtureTurn(model=PRO)])
    session = audit_cache(session_id=CID)["sessions"][0]
    assert (session["model_switch_full_misses"], session["model_switch_partial_misses"]) == (0, 0)


def test_rows_without_prompt_usage_and_corrupt_rows_are_left_out(home: Path) -> None:
    """A row with no recorded usage is not a full miss, and a malformed one does not stop the audit."""
    bad_usage = encode_length_delimited(4, encode_length_delimited(2, b"not-a-number"))
    _write_db(
        home,
        [
            FixtureTurn(model=FLASH),
            FixtureTurn(uncached=0, cached=0, model=PRO),
            b"\xff\xff\xff",
            encode_length_delimited(1, bad_usage),
            FixtureTurn(model=FLASH),
        ],
    )
    session = audit_cache(session_id=CID)["sessions"][0]
    assert session["turns"] == 2
    assert session["model_switch_full_misses"] == 0


# --- SYSTEM_MESSAGE wakeups --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prev", "cached", "expected"),
    [
        ((10_000, 40_000), 35_000, 1),  # both limits are inclusive
        ((10_000, 40_000), 35_001, 0),
        ((9_999, 40_000), 35_000, 0),
        ((10_000, 40_000), 0, 1),
    ],
)
def test_prefix_only_bust_thresholds(home: Path, prev: tuple[int, int], cached: int, expected: int) -> None:
    assert _wakeup(home, prev=prev, cached=cached, gap=600) == (expected, 0)


@pytest.mark.parametrize(
    ("cached", "gap", "expected"),
    [
        (49_999, 59.5, 1),
        (50_000, 59.5, 0),  # exactly half of the prior prompt is not a miss
        (49_999, 60.0, 0),  # exactly 60 seconds is not a short gap
    ],
)
def test_short_gap_miss_thresholds(home: Path, cached: int, gap: float, expected: int) -> None:
    assert _wakeup(home, prev=(20_000, 80_000), cached=cached, gap=gap) == (0, expected)


def test_short_gap_miss_needs_no_warm_prior_turn(home: Path) -> None:
    assert _wakeup(home, prev=(1_000, 9_000), cached=100, gap=10) == (0, 1)


def test_wakeup_matching_both_classes_counts_once_as_prefix_only(home: Path) -> None:
    assert _wakeup(home, prev=(20_000, 80_000), cached=25_000, gap=10) == (1, 0)


def test_several_messages_before_one_turn_are_one_wakeup(home: Path) -> None:
    rows: list[FixtureTurn | bytes] = [
        FixtureTurn(uncached=0, cached=100_000, started_at=T0),
        FixtureTurn(uncached=80_000, cached=25_000, started_at=T0 + 300),
        FixtureTurn(uncached=90_000, cached=25_000, started_at=T0 + 900),  # not woken by any message
    ]
    session = _audit_one(home, rows, [_message(T0 + 100), _message(T0 + 200), _message(T0 + 300)])
    assert session["system_messages"] == 3
    assert session["system_messages_unmatched"] == 0
    assert session["system_message_prefix_busts"] == 1
    assert session["system_message_short_gap_misses"] == 0


def test_busts_without_a_system_message_are_not_wakeups(home: Path) -> None:
    rows: list[FixtureTurn | bytes] = [
        FixtureTurn(uncached=0, cached=100_000, started_at=T0),
        FixtureTurn(uncached=100_000, cached=0, started_at=T0 + 10),
    ]
    session = _audit_one(home, rows, [{"type": "USER_INPUT", "created_at": _iso(T0 + 5), "content": "SYSTEM_MESSAGE"}])
    assert session["system_messages"] == 0
    assert session["system_message_prefix_busts"] == 0


def test_message_before_the_first_turn_has_no_prior_turn_to_compare(home: Path) -> None:
    rows: list[FixtureTurn | bytes] = [FixtureTurn(uncached=60_000, cached=0, started_at=T0)]
    session = _audit_one(home, rows, [_message(T0 - 5)])
    assert session["system_messages_unmatched"] == 0
    assert session["system_message_prefix_busts"] == 0


def test_messages_that_cannot_be_matched_are_reported_not_guessed(home: Path) -> None:
    """No later turn, no usable message time, or an undated turn that may be the woken one: all stay unmatched."""
    rows: list[FixtureTurn | bytes] = [
        FixtureTurn(uncached=0, cached=100_000, started_at=T0),
        FixtureTurn(uncached=100_000, cached=0, started_at=None),
        FixtureTurn(uncached=100_000, cached=0, started_at=T0 + 20),
    ]
    entries: list[dict[str, Any] | str] = [
        _message(T0 + 10),
        _message(T0 + 5_000),
        _message(T0, created_at="yesterday"),
        _message(T0, created_at="2026-12-01T10:00:00"),  # no time zone
        _message(T0, created_at=12345),
        {"type": "SYSTEM_MESSAGE"},
    ]
    session = _audit_one(home, rows, entries)
    assert session["turns_without_timestamp"] == 1
    assert session["system_messages"] == session["system_messages_unmatched"] == 6
    assert session["system_message_prefix_busts"] == session["system_message_short_gap_misses"] == 0


def test_session_id_is_matched_without_case(home: Path) -> None:
    """An uppercase UUID names the same lowercase database, as in the other telemetry commands."""
    _write_db(home, [FixtureTurn(uncached=0, cached=100_000, started_at=T0)])
    assert audit_cache(session_id=f" {CID.upper()} ")["totals"]["sessions"] == 1


def test_turn_timestamp_is_resolved_from_steps_metadata(home: Path) -> None:
    """Turn start time comes from the earliest `steps.metadata` field 1 referenced by `gen_metadata.data` field 2."""
    import contextlib
    import sqlite3

    def row(uncached: int, cached: int, step_indices: list[int]) -> bytes:
        usage = encode_varint_field(2, uncached) + encode_varint_field(5, cached)
        return encode_length_delimited(1, encode_length_delimited(4, usage)) + encode_length_delimited(
            2, encode_packed_varints(step_indices)
        )

    db_path = _write_db(
        home,
        [
            FixtureTurn(uncached=0, cached=100_000, started_at=T0),
            row(90_000, 20_000, [10, 11]),
        ],
    )
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.executemany(
            "INSERT INTO steps (idx, metadata) VALUES (?, ?)",
            [
                (10, encode_length_delimited(1, encode_timestamp(T0 + 600.5))),
                (11, encode_length_delimited(1, encode_timestamp(T0 + 640.25))),
            ],
        )
        conn.commit()
    _write_transcript(home, [_message(T0 + 600.25)])
    matched = audit_cache(session_id=CID)["sessions"][0]
    assert matched["system_message_prefix_busts"] == 1
    _write_transcript(home, [_message(T0 + 601)])
    assert audit_cache(session_id=CID)["totals"]["system_messages_unmatched"] == 1


def test_missing_and_corrupt_transcripts_do_not_stop_the_audit(home: Path) -> None:
    rows: list[FixtureTurn | bytes] = [
        FixtureTurn(uncached=0, cached=100_000, model=FLASH, started_at=T0),
        FixtureTurn(uncached=90_000, cached=20_000, model=PRO, started_at=T0 + 100),
    ]
    _write_db(home, rows)
    without = audit_cache(session_id=CID)
    assert without["sessions"][0]["transcript_found"] is False
    assert without["totals"]["model_switch_partial_misses"] == 1
    assert "1 session(s) have no local transcript" in format_cache_audit(without)

    _write_transcript(home, ['{"type": "SYSTEM_MESSAGE", "created_at": ', '["SYSTEM_MESSAGE"]', "", _message(T0 + 50)])
    corrupt = audit_cache(session_id=CID)["sessions"][0]
    assert corrupt["transcript_found"] is True
    assert corrupt["system_messages"] == 1
    assert corrupt["system_message_prefix_busts"] == 1


# --- CLI ---------------------------------------------------------------------------------------------------------


def _run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["antigravity-guard", "cache-audit", *argv])
    with pytest.raises(SystemExit) as exc:
        main()
    assert isinstance(exc.value.code, int)
    return exc.value.code, capsys.readouterr().out


@pytest.mark.parametrize("argv", [(), ("--session", CID), ("--session", ""), ("--session", "../../etc/passwd")])
def test_cli_exits_cleanly_when_no_session_matches(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    if argv:
        _write_db(home, [FixtureTurn()], cid=OTHER_CID)
    code, out = _run(monkeypatch, capsys, *argv)
    assert code == 0
    assert "no matching local sessions" in out


def test_cli_json_is_deterministic_and_sums_sessions(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows: list[FixtureTurn | bytes] = [
        FixtureTurn(uncached=0, cached=100_000, model=FLASH, started_at=T0),
        FixtureTurn(uncached=90_000, cached=0, model=PRO, started_at=T0 + 100),
    ]
    _write_db(home, rows, cid=OTHER_CID, harness="antigravity-cli")
    _write_db(home, rows)
    _write_db(home, [FixtureTurn()], harness="antigravity-ide")  # same session in a second root: audited once
    _write_transcript(home, [_message(T0 + 50)])
    code, out = _run(monkeypatch, capsys, "--json")
    assert code == 0
    assert _run(monkeypatch, capsys, "--json")[1] == out
    report = json.loads(out)
    assert (report["schema_version"], report["days"], report["session"]) == (1, 14, None)
    assert [s["session_id"] for s in report["sessions"]] == [CID, OTHER_CID]
    assert report["totals"] == {
        "sessions": 2,
        "turns": 4,
        "turns_without_timestamp": 0,
        "system_messages": 1,
        "system_messages_unmatched": 0,
        "model_switch_uncached_tokens": 180_000,
        "model_switch_full_misses": 2,
        "model_switch_partial_misses": 0,
        "system_message_prefix_busts": 1,
        "system_message_short_gap_misses": 0,
    }


def test_cli_days_selects_by_last_write_and_session_overrides_it(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _write_db(home, [FixtureTurn()])
    _write_db(home, [FixtureTurn()], cid=OTHER_CID)
    old_time = time.time() - 20 * 86_400
    os.utime(old, (old_time, old_time))

    def ids(*argv: str) -> list[str]:
        return [s["session_id"] for s in json.loads(_run(monkeypatch, capsys, *argv, "--json")[1])["sessions"]]

    assert ids() == [OTHER_CID]
    assert ids("--days", "21") == [CID, OTHER_CID]
    assert ids("--days", "1", "--session", CID) == [CID]
    old.with_name(old.name + "-wal").touch()  # an open session writes its log first
    assert ids() == [CID, OTHER_CID]


@pytest.mark.parametrize("days", ["0", "-1", "soon"])
def test_cli_rejects_an_invalid_day_count(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], days: str
) -> None:
    code, _out = _run(monkeypatch, capsys, "--days", days)
    assert code == 2


def test_cli_text_lists_only_sessions_with_a_bust(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_db(home, [FixtureTurn(model=FLASH), FixtureTurn(uncached=1_234, cached=0, model=PRO)])
    _write_db(home, [FixtureTurn()], cid=OTHER_CID)
    code, out = _run(monkeypatch, capsys)
    assert code == 0
    assert "1,234 uncached tokens (1 full misses, 0 partial misses)" in out
    assert CID in out
    assert OTHER_CID not in out
    assert "3 turn(s) have no timestamp" in out
