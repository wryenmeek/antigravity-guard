"""Builds a synthetic repository, home directory and session records for the `eval-models` tests (#102)."""

from __future__ import annotations

import hashlib
import json
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard.cli import main
from tests.conftest import create_telemetry_db

T0 = 1_796_000_000.0
SKILL = "ce-code-review"
BIG, SMALL = "gemini-4-carbon", "gemini-4-hydrogen"


def session_uuid(name: str) -> str:
    """A stable UUIDv4 for a readable session name."""
    return str(uuid.UUID(bytes=hashlib.sha256(name.encode()).digest()[:16], version=4))


def _append(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


@dataclass
class EvalWorld:
    """A temporary repository and home that `eval-models` reads."""

    repo: Path
    home: Path
    routes: Path = field(init=False)
    _issue: int = 0

    def __post_init__(self) -> None:
        self.repo.mkdir(exist_ok=True)
        self.routes = self.home / "request-routes.jsonl"

    def receipt(self, session: str, skill: str, *, epoch: float | None = T0, tool: str = "view_file") -> dict[str, Any]:
        row = {"skill": skill, "tool": tool, "epoch": epoch, "sessionId": session_uuid(session)}
        _append(self.repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl", row)
        return row

    def telemetry(
        self, session: str, model: str, *, uncached: int = 1000, cached: int = 0, output: int = 0, turns: int = 1
    ) -> None:
        db = self.home / ".gemini" / "antigravity" / "conversations" / f"{session_uuid(session)}.db"
        for _ in range(turns):
            create_telemetry_db(db, uncached=uncached, cached=cached, thoughts=0, candidates=output, model=model)

    def ledger(self, auditor: str, *, clean: bool = True, phase: str = "VERIFIED_COMPLETE", **extra: Any) -> Path:
        self._issue += 1
        finding = {"id": "F-1", "adjudication": "REJECTED" if clean else "VERIFIED", "status": "REMEDIATED"}
        path = self.repo / ".infigraph" / "reviews" / f"issue_{self._issue}_audit.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "audit_phase": phase,
            "subagent_conversation_id": session_uuid(auditor),
            "acceptance_criteria": [{"id": "AC1", "status": "IMPLEMENTED"}],
            "findings": [finding],
            **extra,
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def launched(self, parent: str, *children: str, epochs: dict[str, float] | None = None) -> None:
        """Records in the parent's transcript that it launched the child sessions."""
        log = self.home / ".gemini" / "antigravity" / "brain" / session_uuid(parent) / ".system_generated" / "logs"
        for child in children:
            content = f'Created the following subagent:\n{{"conversationId": "{session_uuid(child)}"}}'
            row: dict[str, Any] = {"type": "GENERIC", "status": "DONE", "content": content}
            if epochs and child in epochs:
                row["epoch"] = epochs[child]
            _append(log / "transcript.jsonl", row)

    def route(self, session: str, **fields: Any) -> None:
        _append(self.routes, {"session_id": session_uuid(session), **fields})

    def run(
        self, session: str, skill: str, model: str, *, clean: bool | None = True, receipts: int = 1, **usage: Any
    ) -> None:
        """One measured, audited use of a skill."""
        for i in range(receipts):
            self.receipt(session, skill, epoch=T0 + i)
        self.telemetry(session, model, **usage)
        if clean is not None:
            self.ledger(session, clean=clean)


@dataclass
class EvalCli:
    """Runs `antigravity-guard eval-models` in-process through the real entrypoint."""

    world: EvalWorld
    monkeypatch: pytest.MonkeyPatch
    capsys: pytest.CaptureFixture[str]

    def __call__(self, *argv: str) -> tuple[int, str, str]:
        self.monkeypatch.setattr(
            sys, "argv", ["antigravity-guard", "eval-models", "--cwd", str(self.world.repo), *argv]
        )
        with pytest.raises(SystemExit) as exc:
            main()
        assert isinstance(exc.value.code, int)
        captured = self.capsys.readouterr()
        return exc.value.code, captured.out, captured.err

    def json(self, *argv: str) -> dict[str, Any]:
        code, out, _err = self(*argv, "--json")
        assert code == 0
        return json.loads(out)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> EvalWorld:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in ("PLUGIN_DATA", "CLAUDE_PLUGIN_DATA", "ANTIGRAVITY_BRAIN_DIR", "CODEX_GATEWAY_REQUEST_LOG_PATH"):
        monkeypatch.delenv(name, raising=False)
    return EvalWorld(tmp_path / "repo", home)


@pytest.fixture
def cli(world: EvalWorld, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> EvalCli:
    return EvalCli(world, monkeypatch, capsys)
