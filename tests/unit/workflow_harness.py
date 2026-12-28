"""Runs a real `plugin/workflows/<id>/workflow.py` script against a temporary git repository.

Only the runner primitives (`agent`, `parallel`, ...) and the `gh` binary are fake; git, the shared helpers and the
script itself are real.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

from antigravity_guard._git import clean_env
from antigravity_guard.workflow_engine import WorkflowRunStore, WorkflowState

PLUGIN_WORKFLOWS = Path(__file__).resolve().parents[2] / "plugin" / "workflows"
CONVERSATION_ID_FORMAT = "{:08d}-1111-4111-8111-111111111111"
PARENT_SESSION = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
_REAL_WHICH = shutil.which
_ALLOW_TOP_LEVEL_AWAIT = 0x2000  # ast.PyCF_ALLOW_TOP_LEVEL_AWAIT


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=clean_env()
    ).stdout


def make_repo(tmp_path: Path) -> Path:
    """A clone with one commit on `main` and a bare `origin`."""
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, env=clean_env())
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True, env=clean_env())
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    git(repo, "checkout", "-q", "-B", "main")
    (repo / "app.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "push", "-q", "-u", "origin", "main")
    return repo


def _which(name: str, **_kwargs: Any) -> str | None:
    """Hide the installed guard CLI, so a script never posts telemetry from a test."""
    return None if name == "antigravity-guard" else _REAL_WHICH(name)


class FakeAgent:
    """Stateful agent: each call runs `reply(role, prompt)`; awaiting it directly runs the standing prompt."""

    def __init__(self, reply: Callable[[str, str], Any], role: str, number: int, standing: str) -> None:
        self._reply = reply
        self._standing = standing
        self.role = role
        self.conversation_id = CONVERSATION_ID_FORMAT.format(number)

    async def __call__(self, prompt: str, _schema: dict[str, Any] | None = None) -> Any:
        return self._reply(self.role, prompt)

    def __await__(self) -> Any:
        return self(self._standing).__await__()


class WorkflowRun:
    """One script execution, with everything the script did through the fakes."""

    def __init__(self, workflow_id: str, repo: Path, reply: Callable[[str, str], Any]) -> None:
        self.workflow_id = workflow_id
        self.repo = repo
        self.reply = reply
        self.agents: list[FakeAgent] = []
        self.logs: list[str] = []
        self.phases: list[str] = []
        self.gh_calls: list[list[str]] = []
        self.states: list[WorkflowState] = []

    @property
    def run_files(self) -> list[Path]:
        """State files of runs that did not complete."""
        return sorted((self.repo / ".git" / "antigravity-guard" / "workflow-runs").glob("*.json"))

    def gh(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        """Answer one `gh` call; override for other replies."""
        stdout = "https://github.com/o/r/pull/7\n" if cmd[1:3] == ["pr", "create"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    @property
    def pr_body(self) -> str:
        cmd = next(c for c in self.gh_calls if c[1:3] == ["pr", "create"])
        return cmd[cmd.index("--body") + 1]

    def _agent(self, standing: str, *, role: str, **_kwargs: Any) -> FakeAgent:
        self.agents.append(FakeAgent(self.reply, role, len(self.agents) + 1, standing))
        return self.agents[-1]

    def execute(self, args: dict[str, Any]) -> None:
        path = PLUGIN_WORKFLOWS / self.workflow_id / "workflow.py"
        code = compile(path.read_text(encoding="utf-8"), str(path), "exec", flags=_ALLOW_TOP_LEVEL_AWAIT)
        real_run = subprocess.run

        def fake_run(cmd: Any, *run_args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and cmd[:1] == ["gh"]:
                self.gh_calls.append(cmd)
                return self.gh(cmd)
            return real_run(cmd, *run_args, **kwargs)

        real_save = WorkflowRunStore.save

        def save(store: WorkflowRunStore, state: WorkflowState) -> WorkflowState:
            self.states.append(real_save(store, state))
            return self.states[-1]

        async def parallel(items: list[Any], fn: Callable[[Any], Any]) -> list[Any]:
            return list(await asyncio.gather(*(fn(item) for item in items)))

        namespace: dict[str, Any] = {
            "WORKSPACES": [str(self.repo)],
            "CONVERSATION_ID": PARENT_SESSION,
            "args": args,
            "phase": self.phases.append,
            "log": self.logs.append,
            "agent": self._agent,
            "parallel": parallel,
        }
        with (
            patch("subprocess.run", side_effect=fake_run),
            patch("shutil.which", side_effect=_which),
            patch.object(WorkflowRunStore, "save", save),
        ):
            coro = eval(code, namespace)  # noqa: S307
            if coro is not None:
                asyncio.run(coro)
