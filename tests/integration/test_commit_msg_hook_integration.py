"""Exercise repository Commit Receipts through real Git commits in disposable repositories."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from antigravity_guard.telemetry import extract_external_sessions_from_text
from tests.conftest import _clean_git_env

HOOK = Path(__file__).resolve().parents[2] / ".githooks" / "commit-msg"
SESSION_ID = "12345678-1234-4234-8234-1234567890ab"


@pytest.fixture
def commit_repo(tmp_path: Path) -> Path:
    """Install only the real commit-message hook in a disposable repository."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = _clean_git_env()
    for args in (
        ["init", "--initial-branch=main"],
        ["config", "user.name", "Test Agent"],
        ["config", "user.email", "test@example.com"],
    ):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, timeout=15)
    hooks = repo / "hooks"
    hooks.mkdir()
    shutil.copy2(HOOK, hooks / "commit-msg")
    subprocess.run(
        ["git", "config", "core.hooksPath", str(hooks)],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        timeout=15,
    )
    (repo / "example.txt").write_text("example\n", encoding="utf-8")
    subprocess.run(["git", "add", "example.txt"], cwd=repo, env=env, check=True, capture_output=True, timeout=15)
    return repo


def _commit(repo: Path, message: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
    env = _clean_git_env()
    env.pop("ANTIGRAVITY_SESSION_ID", None)
    env.update(extra_env)
    return subprocess.run(
        ["git", "commit", "-m", message],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def test_native_session_receipt_remains_accepted(commit_repo: Path) -> None:
    result = _commit(commit_repo, f"docs: example\n\nAntigravity-Session-ID: {SESSION_ID}")
    assert result.returncode == 0, result.stderr


def test_claude_session_attestation_is_accepted(commit_repo: Path) -> None:
    result = _commit(commit_repo, f"docs: example\n\nClaude-Session-ID: {SESSION_ID}")
    assert result.returncode == 0, result.stderr


def _committed_message(repo: Path) -> str:
    return subprocess.run(
        ["git", "log", "-1", "--format=%B"],
        cwd=repo,
        env=_clean_git_env(),
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()


@pytest.mark.parametrize(
    ("trailer", "session_id", "tool"),
    [
        ("External-Session-ID: abcd", "abcd", "External"),
        ("External-Session-ID: session.v1_A-123 (Other Tool)", "session.v1_a-123", "Other Tool"),
        ("cLaUdE-sEsSiOn-Id: TEST-1234", "test-1234", "Claude Code"),
        (f"External-Session-ID: {'a' * 128}", "a" * 128, "External"),
        (f"Claude-Session-ID: {SESSION_ID} (Claude Code)", SESSION_ID, "Claude Code"),
    ],
)
def test_external_attestation_preserves_identity_and_telemetry_compatibility(
    commit_repo: Path, trailer: str, session_id: str, tool: str
) -> None:
    message = f"docs: example\n\n{trailer}\nCo-Authored-By: Test Agent <test@example.com>"
    result = _commit(commit_repo, message, ANTIGRAVITY_SESSION_ID=SESSION_ID)
    assert result.returncode == 0, result.stderr
    saved = _committed_message(commit_repo)
    assert saved == message
    assert extract_external_sessions_from_text(saved) == [(session_id, tool)]
    assert "Antigravity-Session-ID:" not in saved


@pytest.mark.parametrize(
    "trailer",
    [
        "Claude-Session-ID:",
        "Claude-Session-ID: abc",
        f"External-Session-ID: {'a' * 129}",
        "External-Session-ID: invalid/session",
        "External-Session-ID: café-session",
        "External-Session-ID: two words",
        "External-Session-ID: valid-id ()",
        "External-Session-ID: valid-id (Unclosed",
        "External-Session-ID: valid-id (Tool) extra",
        "Co-Authored-By: Test Agent <test@example.com>",
    ],
)
def test_missing_or_malformed_attestation_blocks_commit(commit_repo: Path, trailer: str) -> None:
    result = _commit(commit_repo, f"docs: example\n\n{trailer}")
    assert result.returncode != 0
    assert "Missing session provenance" in result.stderr


def test_session_id_mentioned_only_in_body_is_not_an_attestation(commit_repo: Path) -> None:
    message = f"docs: example\n\nClaude-Session-ID: {SESSION_ID}\n\nThis is discussion, not a trailer."
    result = _commit(commit_repo, message)
    assert result.returncode != 0
    assert "Missing session provenance" in result.stderr


def test_external_session_does_not_bypass_conventional_commits(commit_repo: Path) -> None:
    result = _commit(commit_repo, f"invalid subject\n\nClaude-Session-ID: {SESSION_ID}")
    assert result.returncode != 0
    assert "Conventional Commits" in result.stderr


def test_native_session_environment_injection_remains_supported(commit_repo: Path) -> None:
    result = _commit(commit_repo, "docs: example", ANTIGRAVITY_SESSION_ID=SESSION_ID)
    assert result.returncode == 0, result.stderr
    assert _committed_message(commit_repo) == f"docs: example\n\nAntigravity-Session-ID: {SESSION_ID}"


def test_external_session_is_not_invented_from_environment(commit_repo: Path) -> None:
    result = _commit(commit_repo, "docs: example", CLAUDE_SESSION_ID=SESSION_ID)
    assert result.returncode != 0
    assert "Missing session provenance" in result.stderr
