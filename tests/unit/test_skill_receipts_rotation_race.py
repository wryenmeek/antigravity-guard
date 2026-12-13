"""Receipt appends stay lossless under concurrent writers while rotating."""

from __future__ import annotations

import json
import multiprocessing
from pathlib import Path

from antigravity_guard import skill_receipts


def _writer(target: str, start: int, count: int) -> None:
    vars(skill_receipts).update(RECEIPT_ROTATE_BYTES=2_000, RECEIPT_KEEP_LINES=150)
    for i in range(start, start + count):
        skill_receipts._append_jsonl_line(Path(target), {"n": i})


def test_concurrent_appends_with_rotation_leave_no_gaps(tmp_path: Path) -> None:
    target = tmp_path / "r.jsonl"
    procs = [multiprocessing.Process(target=_writer, args=(str(target), k * 100, 100)) for k in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    seen = {json.loads(line)["n"] for line in target.read_text().splitlines()}
    # Rotation trims the oldest lines by design, which removes a prefix of each writer's sequence.
    # A lost append would instead leave a hole inside it.
    for k in range(4):
        mine = sorted(n for n in seen if k * 100 <= n < (k + 1) * 100)
        if not mine:  # fully trimmed by later writers
            continue
        assert mine == list(range(mine[0], mine[-1] + 1)), f"writer {k} has gaps: {mine}"
    assert not list(tmp_path.glob("*.tmp"))
