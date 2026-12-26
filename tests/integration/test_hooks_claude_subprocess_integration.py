"""#64: Claude-shaped hook payloads through the public CLI as a subprocess, against real temporary Git repos."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import GitWorktreeFixture, _clean_git_env, _git

REPO_ROOT = Path(__file__).resolve().parents[2]
SESSION = "claude-sess-0001"


@pytest.fixture
def hook_env(tmp_path: Path) -> dict[str, str]:
    env = _clean_git_env()
    for var in ("CLAUDE_PLUGIN_DATA", "ANTIGRAVITY_SESSION_ID"):
        env.pop(var, None)
    env.update(HOME=str(tmp_path / "home"), USERPROFILE=str(tmp_path / "home"), PLUGIN_DATA=str(tmp_path / "pdata"))
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")]))
    return env


def _run(name: str, stdin: str, env: dict[str, str], harness: str | None) -> subprocess.CompletedProcess[str]:
    args = [sys.executable, "-m", "antigravity_guard.cli", name]
    if harness:
        args += ["--harness", harness]
    return subprocess.run(args, input=stdin, env=env, capture_output=True, text=True, check=False, timeout=60)


def _hook(name: str, payload: dict[str, Any], env: dict[str, str], harness: str | None) -> dict[str, Any]:
    res = _run(name, json.dumps(payload), env, harness)
    assert res.returncode == 0, res.stdout + res.stderr
    return json.loads(res.stdout) if res.stdout.strip() else {}


def _claude_bash(command: str, repo: Path) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "session_id": SESSION,
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(repo),
    }


def _agy_bash(command: str, repo: Path) -> dict[str, Any]:
    return {
        "conversationId": "12345678-1234-4234-8234-1234567890ab",
        "cwd": str(repo),
        "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
    }


def _is_denied(parsed: dict[str, Any]) -> bool:
    spec = parsed.get("hookSpecificOutput", {})
    return parsed.get("decision") == "deny" or spec.get("permissionDecision") == "deny"


@pytest.mark.parametrize("cmd", ["git commit --no-verify -m 'fix: x'", "git commit -n -m 'fix: x'"])
def test_no_verify_denied_for_both_harnesses(
    git_worktree_env: GitWorktreeFixture, hook_env: dict[str, str], cmd: str
) -> None:
    repo = git_worktree_env.repo_dir
    claude = _hook("hook-pre-tool", _claude_bash(cmd, repo), hook_env, "claude")
    agy = _hook("hook-pre-tool", _agy_bash(cmd, repo), hook_env, None)
    assert _is_denied(claude) and _is_denied(agy)
    assert claude["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert "no-verify" in claude["hookSpecificOutput"]["permissionDecisionReason"].lower()


def test_claude_commit_gets_claude_trailer_not_antigravity(
    git_worktree_env: GitWorktreeFixture, hook_env: dict[str, str]
) -> None:
    out = _hook("hook-pre-tool", _claude_bash('git commit -m "feat: x"', git_worktree_env.repo_dir), hook_env, "claude")
    command = out["hookSpecificOutput"]["updatedInput"]["command"]
    assert f"Claude-Session-ID: {SESSION}" in command
    assert "Antigravity-Session-ID" not in command


def test_safe_command_is_allowed_with_empty_output(
    git_worktree_env: GitWorktreeFixture, hook_env: dict[str, str]
) -> None:
    out = _hook("hook-pre-tool", _claude_bash("git status", git_worktree_env.repo_dir), hook_env, "claude")
    assert out == {}


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        '{"cwd": "/tmp"}',
        '{"tool_name": 7}',
        '{"tool_name": null}',
        "[]",
        '"str"',
        '{"toolCall": {"name": "run_command"}}',
        '{"tool_name": "Bash", "toolCall": {"name": "run_command"}}',
    ],
)
def test_malformed_or_unclassifiable_payload_is_denied_not_crashed(hook_env: dict[str, str], raw: str) -> None:
    res = _run("hook-pre-tool", raw, hook_env, "claude")
    assert res.returncode == 0
    assert _is_denied(json.loads(res.stdout))


def test_skill_gate_blocks_then_claude_read_receipt_allows(
    git_worktree_env: GitWorktreeFixture, hook_env: dict[str, str]
) -> None:
    """A gated commit is denied until a Claude `Read` of the skill is captured by the PostToolUse subprocess."""
    repo = git_worktree_env.repo_dir
    req = repo / ".github" / "required-skills.json"
    req.parent.mkdir(parents=True)
    req.write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    skill_md = repo / ".claude" / "skills" / "ce-code-review" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\nname: ce-code-review\n---\n", encoding="utf-8")
    (repo / "module.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "module.py")

    commit = _claude_bash('git commit -m "feat: add module"', repo)
    assert _is_denied(_hook("hook-pre-tool", commit, hook_env, "claude"))

    read = {
        "hook_event_name": "PostToolUse",
        "session_id": SESSION,
        "tool_name": "Read",
        "tool_input": {"file_path": str(skill_md)},
        "cwd": str(repo),
    }
    _hook("hook-post-tool", read, hook_env, "claude")

    allowed = _hook("hook-pre-tool", commit, hook_env, "claude")
    assert not _is_denied(allowed)
    updated = allowed["hookSpecificOutput"]["updatedInput"]["command"]
    assert "validated-by" in updated.lower()
    assert f"Claude-Session-ID: {SESSION}" in updated


@pytest.mark.skipif(os.name == "nt", reason="the gh stub is a POSIX shell script")
def test_chained_merge_past_the_deadline_is_denied_and_the_hook_process_exits(
    hook_env: dict[str, str], git_worktree_env: GitWorktreeFixture, tmp_path: Path
) -> None:
    """#172: a hung `gh` must not keep the hook alive until the host timeout, which would let the merge run."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\nexec sleep 20\n", encoding="utf-8")
    gh.chmod(0o755)
    env = {**hook_env, "PATH": f"{bin_dir}{os.pathsep}{hook_env['PATH']}"}
    script = (
        "from antigravity_guard import hooks\nhooks._MERGE_DEADLINE_SEC = 1\nhooks.handle_pre_tool_hook('claude')\n"
    )
    payload = _claude_bash("gh pr merge 1 -R o/r && gh pr merge 2 -R o/r", git_worktree_env.repo_dir)
    started = time.monotonic()
    res = subprocess.run(
        [sys.executable, "-c", script],
        input=json.dumps(payload),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    elapsed = time.monotonic() - started
    assert res.returncode == 0, res.stderr
    assert _is_denied(json.loads(res.stdout))
    assert "time limit" in res.stdout
    assert elapsed < 7, f"hook process took {elapsed:.1f}s; one gh call alone may take 8s"
