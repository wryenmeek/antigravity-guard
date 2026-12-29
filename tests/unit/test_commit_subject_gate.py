"""#213: an invalid Conventional Commits subject is denied in PreToolUse, before the slow `pre-commit` checks run."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import antigravity_guard.cli as cli
from antigravity_guard.hooks import CONVENTIONAL_SUBJECT_PATTERN
from tests.conftest import GitWorktreeFixture, _clean_git_env, _git

HOOK = Path(__file__).resolve().parents[2] / ".githooks" / "commit-msg"
SUBJECT_REASON = "does not follow Conventional Commits"
VALID = [
    "feat: x",
    "fix(scope): x",
    "refactor(workflows): x",
    "chore!: x",
    "docs(a,b/c.d-e_f)!: x",
    "Merge branch 'x'",
    'Revert "feat: x"',
]
INVALID = [
    "docs,test(workflows): x",
    "WIP",
    "Feat: x",
    "feat:x",
    "feat:",
    "feat(a b): x",
    "feature: x",
    "fixup! feat: x",
    "Merge",
    " feat: x",
]
Commit = Callable[..., dict[str, Any]]


@pytest.fixture
def repo(git_worktree_env: GitWorktreeFixture) -> Path:
    """A checkout whose active `commit-msg` hook is the one of this repository."""
    repo = git_worktree_env.repo_dir
    (repo / ".githooks").mkdir()
    shutil.copy2(HOOK, repo / ".githooks" / "commit-msg")
    _git(repo, "config", "core.hooksPath", ".githooks")
    return repo


@pytest.fixture
def decide(repo: Path) -> Commit:
    def _decide(cmd: str, cwd: Path = repo) -> dict[str, Any]:
        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}, "cwd": str(cwd)}
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", out):
            cli.handle_pre_tool_hook()
        return json.loads(out.getvalue())

    return _decide


def _denied(decision: dict[str, Any]) -> bool:
    return decision["decision"] == "deny" and SUBJECT_REASON in decision["reason"]


def test_pattern_is_the_one_in_the_commit_msg_hook() -> None:
    assert f"CONVENTIONAL_RE='{CONVENTIONAL_SUBJECT_PATTERN}'" in HOOK.read_text(encoding="utf-8")


@pytest.mark.parametrize(("subject", "valid"), [*((s, True) for s in VALID), *((s, False) for s in INVALID)])
def test_early_check_agrees_with_the_real_hook(decide: Commit, tmp_path: Path, subject: str, valid: bool) -> None:
    message = tmp_path / "message"
    message.write_text(f"{subject}\n\nClaude-Session-ID: abcd-1234\n", encoding="utf-8")
    hook = subprocess.run([str(HOOK), str(message)], capture_output=True, env=_clean_git_env(), timeout=15, check=False)
    assert (hook.returncode == 0) is valid
    quoted = subject.replace("'", "'\\''")
    assert _denied(decide(f"git commit -m '{quoted}'")) is not valid


@pytest.mark.parametrize(
    "cmd",
    [
        'git commit -m "bad subject"',
        'git commit --message="bad subject"',
        'git commit --message "bad subject"',
        'git commit -am "bad subject"',
        'git commit -m"bad subject" -- file.txt',
        "git commit -Skey --author 'A <a@b.c>' -uno -m 'bad subject'",
        "git commit --amend -m 'bad subject'",
        "git commit -m 'bad subject' -m 'feat: not the subject'",
        "git commit -m '' -m 'bad subject'",
        "git commit -m '\n\nbad subject\nfeat: body'",
        "git add -A && git commit -m 'bad subject' && git push origin feat/x",
        "bash -c 'git commit -m \"bad subject\"'",
        'git commit -m "$(cat <<\'EOF\'\nbad subject\n\nIt\'s a body with "quotes".\nEOF\n)"',
        "git commit -m \"$(cat <<-'EOF'\n\tbad subject\n\tEOF\n)\"",
    ],
)
def test_invalid_subject_is_denied_in_every_spelling(decide: Commit, cmd: str) -> None:
    decision = decide(cmd)
    assert _denied(decision), decision
    assert "Received: bad subject\n" in decision["reason"]


@pytest.mark.parametrize(
    "cmd",
    [
        "git commit -m 'feat: x' -m 'bad subject'",
        "git commit -m 'feat: x\n\nbody'",
        "git commit -m \"$(cat <<'EOF'\nfeat: x\n\nbody\nEOF\n)\"",
        "git commit -m \"$(cat <<-'EOF'\n\tfeat: x\n\n\tbody\n\tEOF\n)\"",
        "git commit -m \"feat: it's\" # don't",
        # The subject is not known before the shell or git runs, so the git hook decides.
        'git commit -m "$SUBJECT"',
        'git commit -m "$(cat message.txt)"',
        'git commit -m "`cat message.txt`"',
        "git commit -m $'bad\\nsubject'",
        'git commit -m "$(cat <<\'EOF\'\nfix: "(" is an operator\nEOF\n)"',
        "git commit",
        "git commit --amend --no-edit",
        "git commit --fixup HEAD",
        "git commit --squash HEAD -m 'more text'",
        "git commit -C HEAD~1",
        "git commit -e -m 'draft'",
        "git commit --dry-run -m 'draft'",
        "git commit -F -",
        "git commit -F missing.txt",
        # Not a message of this commit.
        "git commit -m 'feat: x' --trailer 'bad subject'",
        "git commit -Sm -m 'feat: x'",
        "git tag -m 'bad subject' v1",
    ],
)
def test_valid_or_unknown_subject_is_not_denied(decide: Commit, cmd: str) -> None:
    assert decide(cmd)["decision"] == "allow"


def test_message_file_is_read(decide: Commit, repo: Path) -> None:
    (repo / "bad.txt").write_text("\nbad subject\n", encoding="utf-8")
    (repo / "good.txt").write_text("feat: costs $5\n\nbody\n", encoding="utf-8")
    assert _denied(decide("git commit -F bad.txt"))
    assert _denied(decide("git add README.md && git commit --file=bad.txt"))
    assert decide("git commit -F good.txt")["decision"] == "allow"


def test_message_file_that_the_same_command_writes_is_left_to_the_git_hook(decide: Commit, repo: Path) -> None:
    (repo / "msg.txt").write_text("old bad subject\n", encoding="utf-8")
    assert decide("echo 'feat: x' > msg.txt && git commit -F msg.txt")["decision"] == "allow"


def test_unreadable_message_file_is_left_to_the_git_hook(decide: Commit, repo: Path) -> None:
    msg_file = repo / "msg.txt"
    msg_file.write_text("bad subject\n", encoding="utf-8")
    real_read_text = Path.read_text

    def _read_text(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if self.resolve() == msg_file.resolve():
            raise PermissionError("no")
        return real_read_text(self, encoding=encoding, errors=errors)

    with patch.object(Path, "read_text", _read_text):
        assert decide("git commit -F msg.txt")["decision"] == "allow"


@pytest.mark.parametrize("hook", [None, "#!/bin/sh\nexit 0\n", "not executable"])
def test_repository_without_the_convention_is_not_checked(decide: Commit, repo: Path, hook: str | None) -> None:
    path = repo / ".githooks" / "commit-msg"
    if hook == "not executable":
        path.chmod(0o644)  # git ignores such a hook
    elif hook is None:
        path.unlink()
    else:
        path.write_text(hook, encoding="utf-8")
    assert decide("git commit -m 'bad subject'")["decision"] == "allow"


def test_inactive_githooks_directory_does_not_turn_the_check_on(decide: Commit, repo: Path) -> None:
    _git(repo, "config", "--unset", "core.hooksPath")
    assert decide("git commit -m 'bad subject'")["decision"] == "allow"


def test_check_follows_the_repository_of_the_commit(
    decide: Commit, repo: Path, tmp_path: Path, git_worktree_env: GitWorktreeFixture
) -> None:
    other = tmp_path / "other"
    subprocess.run(["git", "init", "-q", str(other)], check=True, env=_clean_git_env(), timeout=15)
    assert decide(f"cd {other} && git commit -m 'bad subject'")["decision"] == "allow"
    assert _denied(decide(f"git -C {repo} commit -m 'bad subject'", other))
    (repo / "sub").mkdir()
    assert _denied(decide("git commit -m 'bad subject'", repo / "sub"))
    default_hook = repo / ".git" / "hooks" / "commit-msg"
    default_hook.parent.mkdir(exist_ok=True)
    shutil.copy2(HOOK, default_hook)
    _git(repo, "config", "--unset", "core.hooksPath")
    assert _denied(decide("git commit -m 'bad subject'", git_worktree_env.worktree_dir))
