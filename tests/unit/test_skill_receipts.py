"""Gate 3 unit tests for PostToolUse skill receipt capture and verify-skills enforcement."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import antigravity_guard.cli as cli
from tests.conftest import GitWorktreeFixture, _clean_git_env


def _run_cli(
    args: list[str], cwd: Path | None = None, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = _clean_git_env()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=env,
    )


def test_post_tool_captures_skill_reads_invoke_script_and_subagent(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PostToolUse records SKILL.md reads, canonical invoke-skill.sh runs, and invoke_subagent calls."""
    repo = git_worktree_env.repo_dir
    skill_md = repo / ".github" / "skills" / "ce-code-review" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\nname: ce-code-review\n---\n# Review\n", encoding="utf-8")
    root_skill = repo / "SKILL.md"
    root_skill.write_text("---\nname: mcdm-graph\n---\n# Graph\n", encoding="utf-8")
    invoke_sh = repo / "scripts" / "invoke-skill.sh"
    invoke_sh.parent.mkdir(parents=True)
    invoke_sh.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")

    plugin_data = tmp_path / "plugin_data"
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data))
    cid = "12345678-1234-4234-8234-1234567890ab"

    events = [
        {"conversationId": cid, "cwd": str(repo), "toolCall": {"name": "read_file", "args": {"Path": str(skill_md)}}},
        {
            "conversationId": cid,
            "cwd": str(repo),
            "toolCall": {"name": "view_file", "args": {"AbsolutePath": str(root_skill)}},
        },
        {
            "conversationId": cid,
            "cwd": str(repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "bash scripts/invoke-skill.sh quality-gate"}},
        },
        {
            "conversationId": cid,
            "cwd": str(repo),
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "research", "Role": "Issue Auditor"}},
        },
        # Must ignore non-canonical script and non-boundary command
        {
            "conversationId": cid,
            "cwd": str(repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "bash /tmp/fake/invoke-skill.sh forged-skill"}},
        },
    ]
    for ev in events:
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(ev))), patch("sys.stdout", out):
            cli.handle_post_tool_hook()

    repo_jsonl = repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl"
    plugin_jsonl = plugin_data / "skill-receipts.jsonl"
    footers_file = repo / ".git" / "SKILL_FOOTERS"

    assert repo_jsonl.is_file()
    assert plugin_jsonl.is_file()
    assert footers_file.is_file()

    records = [json.loads(line) for line in repo_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    recorded_skills = [r["skill"] for r in records]
    assert "ce-code-review" in recorded_skills
    assert "mcdm-graph" in recorded_skills
    assert "quality-gate" in recorded_skills
    assert any(r["tool"] == "invoke_subagent" for r in records)
    assert "forged-skill" not in recorded_skills

    footers_text = footers_file.read_text(encoding="utf-8")
    assert "validated-by: ce-code-review at " in footers_text
    assert f"(sessionId {cid}, " in footers_text


def test_verify_skills_opt_in_freshness_and_plugin_data_fallback(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
) -> None:
    """verify-skills skips unopted repos, enforces freshness against staged files, and supports $PLUGIN_DATA fallback."""
    repo = git_worktree_env.repo_dir

    # Rule 1: Repo without .github/required-skills.json passes as not opted in
    unopted = _run_cli(["verify-skills", "--cwd", str(repo)])
    assert unopted.returncode == 0
    assert "not opted in" in unopted.stdout.lower()

    # Configure required-skills.json for *.py changes
    req_file = repo / ".github" / "required-skills.json"
    req_file.parent.mkdir(parents=True)
    req_file.write_text(
        json.dumps(
            {
                "rules": [
                    {"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"},
                ]
            }
        ),
        encoding="utf-8",
    )

    py_file = repo / "app.py"
    py_file.write_text("print('hi')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, capture_output=True, env=_clean_git_env())

    # Fails without receipt
    missing_res = _run_cli(["verify-skills", "--cwd", str(repo), "--staged-only"])
    assert missing_res.returncode == 1
    assert "ce-code-review" in (missing_res.stdout + missing_res.stderr)

    # Record stale receipt dated before py_file mtime -> fails
    plugin_data = tmp_path / "pdata"
    plugin_data.mkdir()
    stale_epoch = os.stat(py_file).st_mtime - 60.0
    cid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    stale_rec = {
        "skill": "ce-code-review",
        "tool": "read_file",
        "epoch": stale_epoch,
        "timestamp": "2026-01-01T00:00:00Z",
        "sessionId": cid,
        "repoRoot": str(repo.resolve()),
        "artifactSha256": hashlib.sha256(b"old").hexdigest(),
    }
    (plugin_data / "skill-receipts.jsonl").write_text(json.dumps(stale_rec) + "\n", encoding="utf-8")
    stale_res = _run_cli(
        ["verify-skills", "--cwd", str(repo), "--staged-only", "--session-id", cid],
        env_extra={"PLUGIN_DATA": str(plugin_data)},
    )
    assert stale_res.returncode == 1

    # Append fresh receipt in $PLUGIN_DATA (with repo state empty) -> fallback succeeds!
    time.sleep(0.02)
    fresh_rec = dict(stale_rec, epoch=time.time() + 1.0, timestamp="2026-11-17T06:00:00Z")
    (plugin_data / "skill-receipts.jsonl").write_text(json.dumps(fresh_rec) + "\n", encoding="utf-8")
    ok_res = _run_cli(
        ["verify-skills", "--cwd", str(repo), "--staged-only", "--session-id", cid],
        env_extra={"PLUGIN_DATA": str(plugin_data)},
    )
    assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr


def test_skill_name_normalization_and_brace_expansion(
    git_worktree_env: GitWorktreeFixture,
) -> None:
    """#9 & #12.3: snake_case receipts satisfy kebab-case rules, and `{a,b}` globs match."""
    repo = git_worktree_env.repo_dir
    req_file = repo / ".github" / "required-skills.json"
    req_file.parent.mkdir(parents=True)
    req_file.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "pattern": "src/**/*.{js,ts}",
                        "required_skills": ["firebase-ai-logic-basics"],
                        "enforcement": "gate",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    ts_file = repo / "src" / "client.ts"
    ts_file.parent.mkdir(parents=True)
    ts_file.write_text("export const x = 1;\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "src/client.ts"], check=True, capture_output=True, env=_clean_git_env()
    )

    skill_md = repo / "plugins" / "firebase" / "skills" / "firebase_ai_logic_basics" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\nname: firebase-ai-logic-basics\n---\n", encoding="utf-8")

    cid = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
    ev = {"conversationId": cid, "cwd": str(repo), "toolCall": {"name": "read_file", "args": {"Path": str(skill_md)}}}
    with patch("sys.stdin", io.StringIO(json.dumps(ev))), patch("sys.stdout", io.StringIO()):
        cli.handle_post_tool_hook()

    res = _run_cli(["verify-skills", "--cwd", str(repo), "--staged-only", "--session-id", cid])
    assert res.returncode == 0, res.stdout + res.stderr


def test_verify_skills_non_staged_uses_git_commit_timestamp_not_checkout_mtime(
    git_worktree_env: GitWorktreeFixture,
) -> None:
    """#12.1: Non-staged CI verification uses git commit timestamp rather than runner checkout st_mtime."""
    repo = git_worktree_env.repo_dir
    req_file = repo / ".github" / "required-skills.json"
    req_file.parent.mkdir(parents=True)
    req_file.write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    py_file = repo / "worker.py"
    py_file.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "worker.py", ".github/required-skills.json"],
        check=True,
        capture_output=True,
        env=_clean_git_env(),
    )
    env = dict(_clean_git_env(), GIT_COMMITTER_DATE="2026-01-01T00:00:00Z", GIT_AUTHOR_DATE="2026-01-01T00:00:00Z")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "feat: historical commit"],
        check=True,
        capture_output=True,
        env=env,
    )

    # Simulate actions/checkout setting filesystem mtime to far in the future (now + 1000s)
    future = time.time() + 1000.0
    os.utime(py_file, (future, future))

    # Receipt recorded after the historical commit timestamp (2026-01-01) must still pass in non-staged mode
    state_file = repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"skill": "ce-code-review", "epoch": 1767229200.0, "sessionId": "s1"}) + "\n",
        encoding="utf-8",
    )
    res = _run_cli(["verify-skills", "--cwd", str(repo)])
    assert res.returncode == 0, res.stdout + res.stderr


def test_subagent_skill_receipts_propagate_into_commit_footers(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#37: Child subagent skill reads propagate into collect_pending_footers and load_skill_receipts."""
    from antigravity_guard import skill_receipts

    repo = git_worktree_env.repo_dir
    plugin_data = tmp_path / "pdata"
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data))

    parent_cid = "aaaaaaaa-bbbb-4ccc-8ddd-111111111111"
    child_cid = "cccccccc-dddd-4eee-8fff-222222222222"
    unrelated_cid = "99999999-8888-4777-8666-333333333333"

    # Unrelated historical footer older than parent subagent spawn
    git_dir = repo / ".git"
    (git_dir / "SKILL_FOOTERS").write_text(
        f"validated-by: stale-skill at 2020-01-01T00:00:00Z (sessionId {unrelated_cid}, resultType read_file)\n",
        encoding="utf-8",
    )

    for skill_name in ("ce-code-review", "ce-simplify-code"):
        md = repo / ".github" / "skills" / skill_name / "SKILL.md"
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text(f"---\nname: {skill_name}\n---\n", encoding="utf-8")

    # Parent spawns subagent
    spawn_ev = {
        "conversationId": parent_cid,
        "cwd": str(repo),
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Reviewer"}},
    }
    with patch("sys.stdin", io.StringIO(json.dumps(spawn_ev))), patch("sys.stdout", io.StringIO()):
        cli.handle_post_tool_hook()

    # Child subagent reads both SKILL.md files
    for skill_name in ("ce-code-review", "ce-simplify-code"):
        md = repo / ".github" / "skills" / skill_name / "SKILL.md"
        read_ev = {
            "conversationId": child_cid,
            "cwd": str(repo),
            "toolCall": {"name": "read_file", "args": {"Path": str(md)}},
        }
        with patch("sys.stdin", io.StringIO(json.dumps(read_ev))), patch("sys.stdout", io.StringIO()):
            cli.handle_post_tool_hook()

    transcript = tmp_path / "parent_transcript.jsonl"
    transcript.write_text(
        json.dumps({"tool": "invoke_subagent", "result": f"Created the following subagent: {child_cid}"}) + "\n",
        encoding="utf-8",
    )

    footers = skill_receipts.collect_pending_footers(repo, session_id=parent_cid, transcript_path=transcript)
    joined = "\n".join(footers)
    assert "validated-by: ce-code-review at " in joined
    assert "validated-by: ce-simplify-code at " in joined
    assert f"(sessionId {child_cid}, " in joined
    assert "stale-skill" not in joined

    # Also test $PLUGIN_DATA-only fallback via public verify_skills (including uppercase parent session_id)
    (repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl").unlink()
    req_file = repo / ".github" / "required-skills.json"
    req_file.parent.mkdir(parents=True, exist_ok=True)
    req_file.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "pattern": "*.py",
                        "required_skills": ["ce-code-review", "ce-simplify-code"],
                        "enforcement": "gate",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    py_file = repo / "staged_mod.py"
    py_file.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "staged_mod.py"],
        check=True,
        capture_output=True,
        timeout=15,
        env=_clean_git_env(),
    )
    # Refresh SKILL.md reads AFTER staging staged_mod.py so receipt epoch > staged mtime
    time.sleep(0.02)
    for skill_name in ("ce-code-review", "ce-simplify-code"):
        md = repo / ".github" / "skills" / skill_name / "SKILL.md"
        read_ev = {
            "conversationId": child_cid,
            "cwd": str(repo),
            "toolCall": {"name": "read_file", "args": {"Path": str(md)}},
        }
        with patch("sys.stdin", io.StringIO(json.dumps(read_ev))), patch("sys.stdout", io.StringIO()):
            cli.handle_post_tool_hook()
    (repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl").unlink()

    ok_plugin, msg_plugin = skill_receipts.verify_skills(
        repo,
        staged_only=True,
        session_id=parent_cid.upper(),
        transcript_path=transcript,
    )
    assert ok_plugin, msg_plugin


def test_verify_skills_post_commit_honors_validated_by_trailers_and_pre_commit_receipts(
    git_worktree_env: GitWorktreeFixture,
) -> None:
    """#37: Non-staged verify_skills honors commit `validated-by:` trailers and pre-commit receipts without re-reads."""
    from antigravity_guard import skill_receipts

    repo = git_worktree_env.repo_dir
    req_file = repo / ".github" / "required-skills.json"
    req_file.parent.mkdir(parents=True)
    req_file.write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    py_file = repo / "app.py"
    py_file.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "app.py", ".github/required-skills.json"],
        check=True,
        capture_output=True,
        timeout=15,
        env=_clean_git_env(),
    )
    env_t1 = dict(_clean_git_env(), GIT_COMMITTER_DATE="2026-06-01T10:00:00Z", GIT_AUTHOR_DATE="2026-06-01T10:00:00Z")
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "commit",
            "-m",
            "feat: initial commit",
            "-m",
            "validated-by: ce-code-review at 2026-06-01T09:59:00Z (sessionId s1, resultType read_file)",
        ],
        check=True,
        capture_output=True,
        timeout=15,
        env=env_t1,
    )

    # Case A: Commit trailer alone passes with zero JSONL receipts
    ok_trailer, msg_trailer = skill_receipts.verify_skills(repo, staged_only=False)
    assert ok_trailer, msg_trailer

    # Case B: Second commit without trailer, but pre-commit JSONL receipt between commit 1 (10:00) and commit 2 (12:00)
    py_file.write_text("x = 2\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "app.py"], check=True, capture_output=True, timeout=15, env=_clean_git_env()
    )
    env_t2 = dict(_clean_git_env(), GIT_COMMITTER_DATE="2026-06-01T12:00:00Z", GIT_AUTHOR_DATE="2026-06-01T12:00:00Z")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "feat: second commit without trailer"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env_t2,
    )

    # Receipt older than commit 1 (09:00) must fail
    state_file = repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    stale_epoch = skill_receipts._parse_iso_epoch("2026-06-01T09:00:00Z")
    state_file.write_text(
        json.dumps({"skill": "ce-code-review", "epoch": stale_epoch, "sessionId": "s1"}) + "\n", encoding="utf-8"
    )
    ok_stale, _ = skill_receipts.verify_skills(repo, staged_only=False)
    assert not ok_stale

    # Pre-commit receipt at 11:30 (between prev commit 10:00 and commit 2 12:00) must pass!
    pre_epoch = skill_receipts._parse_iso_epoch("2026-06-01T11:30:00Z")
    state_file.write_text(
        json.dumps({"skill": "ce-code-review", "epoch": pre_epoch, "sessionId": "s2"}) + "\n", encoding="utf-8"
    )
    ok_pre, msg_pre = skill_receipts.verify_skills(repo, staged_only=False)
    assert ok_pre, msg_pre


def test_subagent_transcript_rejects_error_entries_and_scopes_fallback(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#37: Error/prose transcript lines are ignored, malformed epochs don't crash, and explicit children disable time fallback."""
    from antigravity_guard import skill_receipts

    repo = git_worktree_env.repo_dir
    plugin_data = tmp_path / "pdata"
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data))

    parent_cid = "aaaaaaaa-bbbb-4ccc-8ddd-111111111111"
    valid_child = "cccccccc-dddd-4eee-8fff-222222222222"
    denied_child = "dddddddd-eeee-4fff-8000-333333333333"
    unrelated_cid = "99999999-8888-4777-8666-444444444444"

    (repo / ".github" / "required-skills.json").parent.mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "required-skills.json").write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "mod.py"], check=True, capture_output=True, timeout=15, env=_clean_git_env()
    )

    # Parent spawns subagent; denied child, unrelated session, and malformed rows also appear
    with (
        patch(
            "sys.stdin",
            io.StringIO(
                json.dumps(
                    {
                        "conversationId": parent_cid,
                        "cwd": str(repo),
                        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "R"}},
                    }
                )
            ),
        ),
        patch("sys.stdout", io.StringIO()),
    ):
        cli.handle_post_tool_hook()

    time.sleep(0.02)
    md = repo / ".github" / "skills" / "ce-code-review" / "SKILL.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text("---\nname: ce-code-review\n---\n", encoding="utf-8")

    # Without transcript_path, time fallback propagates child's footer
    with (
        patch(
            "sys.stdin",
            io.StringIO(
                json.dumps(
                    {
                        "conversationId": valid_child,
                        "cwd": str(repo),
                        "toolCall": {"name": "read_file", "args": {"Path": str(md)}},
                    }
                )
            ),
        ),
        patch("sys.stdout", io.StringIO()),
    ):
        cli.handle_post_tool_hook()
    assert len(skill_receipts.collect_pending_footers(repo, session_id=parent_cid)) == 1

    # Write malformed epoch rows and denied/unrelated receipts in $PLUGIN_DATA
    (repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl").unlink()
    future_ep = time.time() + 10.0
    (plugin_data / "skill-receipts.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {"skill": "ce-code-review", "epoch": None, "sessionId": parent_cid, "repoRoot": str(repo.resolve())}
                ),
                json.dumps(
                    {
                        "skill": "ce-code-review",
                        "epoch": "bad",
                        "sessionId": parent_cid,
                        "repoRoot": str(repo.resolve()),
                    }
                ),
                json.dumps(
                    {
                        "skill": "ce-code-review",
                        "epoch": future_ep,
                        "sessionId": denied_child,
                        "repoRoot": str(repo.resolve()),
                    }
                ),
                json.dumps(
                    {
                        "skill": "ce-code-review",
                        "epoch": future_ep,
                        "sessionId": unrelated_cid,
                        "repoRoot": str(repo.resolve()),
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Transcript has one valid child (other_child) and one ERROR invoke_subagent (denied_child) + prose mentioning unrelated_cid
    other_child = "eeeeeeee-ffff-4000-8111-555555555555"
    transcript = tmp_path / "parent.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "status": "ERROR",
                        "tool": "invoke_subagent",
                        "result": f"Created the following subagent: {denied_child}",
                    }
                ),
                json.dumps({"type": "USER_INPUT", "content": f"Note about invoke_subagent {unrelated_cid}"}),
                json.dumps({"tool": "invoke_subagent", "result": f"Created the following subagent: {other_child}"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    ok, msg = skill_receipts.verify_skills(repo, staged_only=True, session_id=parent_cid, transcript_path=transcript)
    assert not ok, msg


def test_verify_skills_fails_closed_on_root_commit_and_same_second_tied_commits(tmp_path: Path) -> None:
    """#37: Root commits without trailers reject ancient receipts, and same-second tied commits intersect trailers."""
    from antigravity_guard import skill_receipts

    repo = tmp_path / "root_repo"
    repo.mkdir()
    env = _clean_git_env()
    for args in (
        ["init", "--initial-branch=main"],
        ["config", "user.name", "Test Agent"],
        ["config", "user.email", "test@example.com"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=15, env=env)

    (repo / ".github").mkdir()
    (repo / ".github" / "required-skills.json").write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "a.py", ".github/required-skills.json"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )
    env_root = dict(env, GIT_COMMITTER_DATE="2026-06-01T10:00:00Z", GIT_AUTHOR_DATE="2026-06-01T10:00:00Z")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "feat: root commit without trailer"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env_root,
    )

    # Ancient pre-commit receipt on a root commit (prev_ts is None) must fail closed
    state_file = repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    ancient = skill_receipts._parse_iso_epoch("2020-01-01T00:00:00Z")
    state_file.write_text(
        json.dumps({"skill": "ce-code-review", "epoch": ancient, "sessionId": "s1"}) + "\n", encoding="utf-8"
    )
    ok_root, _ = skill_receipts.verify_skills(repo, staged_only=False)
    assert not ok_root

    # Same-second tied commits: commit 2 validates a.py at 12:00:00, commit 3 touches b.py at 12:00:00 WITHOUT trailer
    env_tied = dict(env, GIT_COMMITTER_DATE="2026-06-01T12:00:00Z", GIT_AUTHOR_DATE="2026-06-01T12:00:00Z")
    (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True, capture_output=True, timeout=15, env=env)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "commit",
            "-m",
            "feat: validated a.py",
            "-m",
            "validated-by: ce-code-review at 2026-06-01T11:59:00Z (sessionId s1, resultType read_file)",
        ],
        check=True,
        capture_output=True,
        timeout=15,
        env=env_tied,
    )
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "b.py"], check=True, capture_output=True, timeout=15, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "feat: unvalidated b.py at same second"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env_tied,
    )
    ok_tied, _ = skill_receipts.verify_skills(repo, staged_only=False)
    assert not ok_tied


def test_verify_skills_corroborates_run_workflow_children_and_full_transcript_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """verify_skills corroborates run_workflow child receipts in PLUGIN_DATA (sync, stateful turn, and full fallback)."""
    from antigravity_guard import skill_receipts

    repo = tmp_path / "wf_verify_repo"
    repo.mkdir()
    plugin_data = tmp_path / "plugin_data"
    plugin_data.mkdir()
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data))

    env = _clean_git_env()
    for args in (
        ["init", "--initial-branch=main"],
        ["config", "user.name", "Test Agent"],
        ["config", "user.email", "test@example.com"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=15, env=env)

    (repo / ".github").mkdir()
    (repo / ".github" / "required-skills.json").write_text(
        json.dumps(
            {
                "rules": [
                    {"pattern": "*.py", "required_skills": ["tdd", "ce-code-review"], "enforcement": "gate"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, capture_output=True, timeout=15, env=env)

    parent_id = "11111111-1111-4111-8111-111111111111"
    child_sync = "22222222-2222-4222-8222-222222222222"
    child_async = "33333333-3333-4333-8333-333333333333"
    child_err = "44444444-4444-4444-8444-444444444444"

    compact = tmp_path / "transcript.jsonl"
    full = tmp_path / "transcript_full.jsonl"

    sync_entry = {
        "type": "GENERIC",
        "status": "DONE",
        "content": (
            'Workflow "Pre-Commit Review" completed.\nLogs:\n'
            f"- [agent:research] Review (tdd): done, turn 1 ({child_sync}): passed\n"
        ),
    }
    truncated_async_entry = {
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "truncated_fields": ["content"],
        "content": 'Task id "t1" finished with result:\nWorkflow "Pre-Commit Review" completed.\nLogs:\n...',
    }
    err_entry = {
        "type": "GENERIC",
        "status": "ERROR",
        "content": f"- [agent:research] Failed: done ({child_err}): boom\n",
    }
    full_async_entry = {
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "content": (
            'Task id "t1" finished with result:\nWorkflow "Pre-Commit Review" completed.\nLogs:\n'
            f"- [agent:research] Review (ce-code-review): done ({child_async}): passed\n"
        ),
    }

    compact.write_text(
        "\n".join(json.dumps(e) for e in (sync_entry, truncated_async_entry, err_entry)) + "\n",
        encoding="utf-8",
    )
    full.write_text(
        "\n".join(json.dumps(e) for e in (sync_entry, full_async_entry, err_entry)) + "\n",
        encoding="utf-8",
    )

    now = time.time() + 2.0
    pd_jsonl = plugin_data / "skill-receipts.jsonl"
    # Error-status child in PLUGIN_DATA cannot satisfy ce-code-review
    pd_jsonl.write_text(
        "\n".join(
            json.dumps(
                {"skill": s, "tool": "read_file", "epoch": now, "sessionId": sid, "repoRoot": str(repo.resolve())}
            )
            for s, sid in (("tdd", child_sync), ("ce-code-review", child_err))
        )
        + "\n",
        encoding="utf-8",
    )
    ok_before, _ = skill_receipts.verify_skills(repo, staged_only=True, session_id=parent_id, transcript_path=compact)
    assert not ok_before

    # Corroborated child recovered from transcript_full.jsonl satisfies verify_skills
    pd_jsonl.write_text(
        pd_jsonl.read_text(encoding="utf-8")
        + json.dumps(
            {
                "skill": "ce-code-review",
                "tool": "read_file",
                "epoch": now,
                "sessionId": child_async,
                "repoRoot": str(repo.resolve()),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    ok_after, _ = skill_receipts.verify_skills(repo, staged_only=True, session_id=parent_id, transcript_path=compact)
    assert ok_after


def test_verify_skills_honors_post_tool_run_workflow_epoch_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PostToolUse run_workflow enables time-window child fallback in PLUGIN_DATA without writing SKILL_FOOTERS."""
    from antigravity_guard import skill_receipts

    repo = tmp_path / "wf_repo"
    repo.mkdir()
    plugin_data = tmp_path / "plugin_data"
    plugin_data.mkdir()
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data))

    env = _clean_git_env()
    for args in (
        ["init", "--initial-branch=main"],
        ["config", "user.name", "Test Agent"],
        ["config", "user.email", "test@example.com"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=15, env=env)

    (repo / ".github").mkdir()
    (repo / ".github" / "required-skills.json").write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["tdd"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    (repo / "mod.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "mod.py"], check=True, capture_output=True, timeout=15, env=env)

    parent_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    child_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    payload = {
        "conversationId": parent_id,
        "toolCall": {
            "name": "run_workflow",
            "args": {
                "ScriptPath": "/tmp/plugin/workflows/pre-commit-review/workflow.py",
                "Description": "Run pre-commit skill review",
            },
        },
    }
    rec = skill_receipts.capture_post_tool_skill_receipt(payload, repo)
    assert rec is not None
    assert rec["tool"] == "run_workflow"
    assert rec["skill"] == "workflow:pre-commit-review"
    assert not (repo / ".git" / "SKILL_FOOTERS").exists()

    pd_jsonl = plugin_data / "skill-receipts.jsonl"
    pd_jsonl.write_text(
        pd_jsonl.read_text(encoding="utf-8")
        + json.dumps(
            {
                "skill": "tdd",
                "tool": "read_file",
                "epoch": rec["epoch"] + 1.0,
                "sessionId": child_id,
                "repoRoot": str(repo.resolve()),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    ok, _ = skill_receipts.verify_skills(repo, staged_only=True, session_id=parent_id)
    assert ok


def test_linked_worktree_reads_primary_checkout_receipts_and_symlink_plugin_data(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linked worktrees honor primary-checkout JSONL, common SKILL_FOOTERS, and symlinked $PLUGIN_DATA rows."""
    from antigravity_guard import skill_receipts

    repo = git_worktree_env.repo_dir
    wt = git_worktree_env.worktree_dir
    plugin_data = tmp_path / "plugin_data"
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data))

    # Invariant: _resolve_repo_root stays strictly worktree-scoped
    assert skill_receipts._resolve_repo_root(wt) == wt.resolve()

    (wt / ".github").mkdir(parents=True, exist_ok=True)
    (wt / ".github" / "required-skills.json").write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    staged_py = wt / "wt_feature.py"
    staged_py.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(wt), "add", "wt_feature.py", ".github/required-skills.json"],
        check=True,
        capture_output=True,
        timeout=15,
        env=_clean_git_env(),
    )

    # 1. Stale receipt in primary checkout still fails closed in linked worktree
    stale_epoch = staged_py.stat().st_mtime - 60.0
    primary_jsonl = repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl"
    primary_jsonl.parent.mkdir(parents=True, exist_ok=True)
    primary_jsonl.write_text(
        json.dumps(
            {
                "skill": "ce-code-review",
                "tool": "read_file",
                "epoch": stale_epoch,
                "sessionId": "11111111-1111-4111-8111-111111111111",
                "repoRoot": str(repo.resolve()),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    ok_stale, msg_stale = skill_receipts.verify_skills(wt, staged_only=True)
    assert not ok_stale
    assert "stale receipt" in msg_stale

    # 2. Fresh receipt + SKILL_FOOTERS recorded in primary checkout satisfy linked worktree
    skill_md = repo / ".github" / "skills" / "ce-code-review" / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text("---\nname: ce-code-review\n---\n", encoding="utf-8")
    cid = "22222222-2222-4222-8222-222222222222"
    os.utime(staged_py, (time.time() - 5.0, time.time() - 5.0))
    skill_receipts.capture_post_tool_skill_receipt(
        {"conversationId": cid, "toolCall": {"name": "read_file", "args": {"Path": str(skill_md)}}},
        repo,
    )

    ok_fresh, _ = skill_receipts.verify_skills(wt, staged_only=True, session_id=cid)
    assert ok_fresh
    footers = skill_receipts.collect_pending_footers(wt, session_id=cid)
    assert any(f.startswith("validated-by: ce-code-review at ") and cid in f for f in footers)

    # 3. $PLUGIN_DATA-only fallback across symlinked primary checkout path (macOS /var vs /private/var parity)
    primary_jsonl.unlink()
    (plugin_data / "skill-receipts.jsonl").unlink()
    symlink_repo = tmp_path / "symlink_primary"
    symlink_repo.symlink_to(repo)
    parent_id = "33333333-3333-4333-8333-333333333333"
    child_id = "44444444-4444-4444-8444-444444444444"
    now = time.time()
    (plugin_data / "skill-receipts.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "skill": "subagent:self",
                        "tool": "invoke_subagent",
                        "epoch": now,
                        "sessionId": parent_id,
                        "repoRoot": str(symlink_repo),
                    }
                ),
                json.dumps(
                    {
                        "skill": "ce-code-review",
                        "tool": "read_file",
                        "epoch": now + 1.0,
                        "sessionId": child_id,
                        "repoRoot": str(symlink_repo),
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ok_symlink, _ = skill_receipts.verify_skills(wt, staged_only=True, session_id=parent_id)
    assert ok_symlink


def test_linked_worktree_rejects_unrelated_repo_receipts(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Receipts and SKILL_FOOTERS from an unrelated repository never satisfy a linked worktree."""
    from antigravity_guard import skill_receipts

    wt = git_worktree_env.worktree_dir
    plugin_data = tmp_path / "plugin_data"
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data))

    (wt / ".github").mkdir(parents=True, exist_ok=True)
    (wt / ".github" / "required-skills.json").write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    (wt / "wt_only.py").write_text("z = 3\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(wt), "add", "wt_only.py", ".github/required-skills.json"],
        check=True,
        capture_output=True,
        timeout=15,
        env=_clean_git_env(),
    )

    unrelated = tmp_path / "unrelated_repo"
    unrelated.mkdir()
    subprocess.run(
        ["git", "-C", str(unrelated), "init", "--initial-branch=main"],
        check=True,
        capture_output=True,
        timeout=15,
        env=_clean_git_env(),
    )
    other_skill = unrelated / ".github" / "skills" / "ce-code-review" / "SKILL.md"
    other_skill.parent.mkdir(parents=True, exist_ok=True)
    other_skill.write_text("---\nname: ce-code-review\n---\n", encoding="utf-8")
    cid = "55555555-5555-4555-8555-555555555555"
    skill_receipts.capture_post_tool_skill_receipt(
        {"conversationId": cid, "toolCall": {"name": "read_file", "args": {"Path": str(other_skill)}}},
        unrelated,
    )

    ok, msg = skill_receipts.verify_skills(wt, staged_only=True, session_id=cid)
    assert not ok
    assert "missing receipt" in msg
    assert skill_receipts.collect_pending_footers(wt, session_id=cid) == []
