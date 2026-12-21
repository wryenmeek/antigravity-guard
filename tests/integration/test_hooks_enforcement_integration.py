"""End-to-end integration tests for PreToolUse (--no-verify, skill/issue gates), PostToolUse, and Stop hook."""

from __future__ import annotations

import io
import json
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import antigravity_guard.cli as cli
from tests.conftest import GitWorktreeFixture, _clean_git_env


def test_pre_tool_blocks_no_verify_and_injects_validated_by_footers(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PreToolUse denies `--no-verify` / `-n`, blocks un-receipted commits, then injects validated-by footers once fresh."""
    repo = git_worktree_env.repo_dir
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "pdata"))
    cid = "12345678-1234-4234-8234-1234567890ab"

    # 1. --no-verify and -n blocked immediately
    for bad_cmd in ("git commit --no-verify -m 'fix: x'", "git commit -n -m 'fix: x'"):
        out = io.StringIO()
        payload = {
            "conversationId": cid,
            "cwd": str(repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}},
        }
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", out):
            cli.handle_pre_tool_hook()
        res = json.loads(out.getvalue())
        assert res["decision"] == "deny"
        assert "no-verify" in res["reason"].lower()

    # 2. Opt repo in to required-skills.json for *.py changes
    req = repo / ".github" / "required-skills.json"
    req.parent.mkdir(parents=True)
    req.write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    skill_md = repo / ".github" / "skills" / "ce-code-review" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\nname: ce-code-review\n---\n", encoding="utf-8")
    py_file = repo / "module.py"
    py_file.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "module.py"], check=True, capture_output=True, env=_clean_git_env())

    # Denied before reading SKILL.md
    blocked_out = io.StringIO()
    commit_payload = {
        "conversationId": cid,
        "cwd": str(repo),
        "toolCall": {"name": "run_command", "args": {"CommandLine": 'git commit -m "feat: add module"'}},
    }
    with patch("sys.stdin", io.StringIO(json.dumps(commit_payload))), patch("sys.stdout", blocked_out):
        cli.handle_pre_tool_hook()
    assert json.loads(blocked_out.getvalue())["decision"] == "deny"

    # Simulate PostToolUse read_file on SKILL.md
    post_out = io.StringIO()
    read_payload = {
        "conversationId": cid,
        "cwd": str(repo),
        "toolCall": {"name": "read_file", "args": {"Path": str(skill_md)}},
    }
    with patch("sys.stdin", io.StringIO(json.dumps(read_payload))), patch("sys.stdout", post_out):
        cli.handle_post_tool_hook()

    # Now commit is allowed and gets BOTH Antigravity-Session-ID AND validated-by footer injected!
    allow_out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(commit_payload))), patch("sys.stdout", allow_out):
        cli.handle_pre_tool_hook()
    allowed = json.loads(allow_out.getvalue())
    assert allowed["decision"] == "allow", allowed
    overwritten = allowed["overwrite"]["CommandLine"]
    assert f"Antigravity-Session-ID: {cid}" in overwritten
    assert "validated-by: ce-code-review at " in overwritten


def test_stop_hook_enforces_complete_issue_audits_once(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
) -> None:
    """Stop hook returns decision=continue once when session commits have incomplete audits, then allows continuationActive."""
    repo = git_worktree_env.repo_dir
    cid = "99999999-8888-4777-8666-555555555555"

    # Make a production commit tagged with this session ID while issue audit ledger is still SEEDED_OPEN
    ledger = repo / ".infigraph" / "reviews" / "issue_7_audit.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(
        json.dumps({"issue_number": 7, "audit_phase": "SEEDED_OPEN", "findings": [], "acceptance_criteria": []}),
        encoding="utf-8",
    )
    (repo / "src_mod.py").write_text("val = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "src_mod.py", ".infigraph/reviews/issue_7_audit.json"],
        check=True,
        capture_output=True,
        env=_clean_git_env(),
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "feat: partial work", "-m", f"Antigravity-Session-ID: {cid}"],
        check=True,
        capture_output=True,
        env=_clean_git_env(),
    )

    env = dict(_clean_git_env(), HOME=str(tmp_path), PLUGIN_DATA=str(tmp_path / "pdata"))
    proc1 = subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", "hook-stop"],
        input=json.dumps({"conversationId": cid, "cwd": str(repo), "continuationActive": False}),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=env,
    )
    assert proc1.returncode == 0
    res1 = json.loads(proc1.stdout)
    assert res1.get("decision") == "continue"

    # Second call with continuationActive=True must exit cleanly with {}
    proc2 = subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", "hook-stop"],
        input=json.dumps({"conversationId": cid, "cwd": str(repo), "continuationActive": True}),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=env,
    )
    assert proc2.returncode == 0
    assert json.loads(proc2.stdout) == {}


def test_stop_hook_cli_scopes_session_commits_to_current_branch(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
) -> None:
    """CLI hook-stop ignores prior main commits on a new feature branch until the branch adds its own."""
    repo = git_worktree_env.repo_dir
    cid = "99999999-8888-4777-8666-555555555555"
    git_env = _clean_git_env()

    ledger = repo / ".infigraph" / "reviews" / "issue_8_audit.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(
        json.dumps({"issue_number": 8, "audit_phase": "SEEDED_OPEN", "findings": [], "acceptance_criteria": []}),
        encoding="utf-8",
    )
    (repo / "main_mod.py").write_text("val = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "main_mod.py", ".infigraph/reviews/issue_8_audit.json"],
        check=True,
        capture_output=True,
        timeout=15,
        env=git_env,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "feat: prior main work", "-m", f"Antigravity-Session-ID: {cid}"],
        check=True,
        capture_output=True,
        timeout=15,
        env=git_env,
    )
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-b", "feat/cli-stop-scope"],
        check=True,
        capture_output=True,
        timeout=15,
        env=git_env,
    )

    cli_env = dict(git_env, HOME=str(tmp_path), PLUGIN_DATA=str(tmp_path / "pdata"))
    proc_clean = subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", "hook-stop"],
        input=json.dumps({"conversationId": cid, "cwd": str(repo), "continuationActive": False}),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=cli_env,
    )
    assert proc_clean.returncode == 0
    assert json.loads(proc_clean.stdout) == {}

    (repo / "branch_mod.py").write_text("val = 2\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "branch_mod.py"],
        check=True,
        capture_output=True,
        timeout=15,
        env=git_env,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "feat: branch work", "-m", f"Antigravity-Session-ID: {cid}"],
        check=True,
        capture_output=True,
        timeout=15,
        env=git_env,
    )

    proc_triggered = subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", "hook-stop"],
        input=json.dumps({"conversationId": cid, "cwd": str(repo), "continuationActive": False}),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=cli_env,
    )
    assert proc_triggered.returncode == 0
    assert json.loads(proc_triggered.stdout).get("decision") == "continue"


def test_subagent_skill_receipts_flow_from_post_tool_through_commit_and_post_commit_verify(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#37: invoke_subagent SKILL.md reads inject validated-by trailers on commit and pass post-commit verify."""
    repo = git_worktree_env.repo_dir
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "pdata"))
    parent_cid = "12345678-1234-4234-8234-1234567890aa"
    child_cid = "87654321-4321-4321-8321-aaaaaaaaaaaa"

    req = repo / ".github" / "required-skills.json"
    req.parent.mkdir(parents=True)
    req.write_text(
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
    for skill in ("ce-code-review", "ce-simplify-code"):
        md = repo / ".github" / "skills" / skill / "SKILL.md"
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text(f"---\nname: {skill}\n---\n", encoding="utf-8")

    (repo / "service.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "service.py", ".github/required-skills.json"],
        check=True,
        capture_output=True,
        timeout=15,
        env=_clean_git_env(),
    )

    # Parent invokes subagent; subagent reads both SKILL.md files
    spawn_ev = {
        "conversationId": parent_cid,
        "cwd": str(repo),
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Code Reviewer"}},
    }
    with patch("sys.stdin", io.StringIO(json.dumps(spawn_ev))), patch("sys.stdout", io.StringIO()):
        cli.handle_post_tool_hook()

    for skill in ("ce-code-review", "ce-simplify-code"):
        md = repo / ".github" / "skills" / skill / "SKILL.md"
        read_ev = {
            "conversationId": child_cid,
            "cwd": str(repo),
            "toolCall": {"name": "read_file", "args": {"Path": str(md)}},
        }
        with patch("sys.stdin", io.StringIO(json.dumps(read_ev))), patch("sys.stdout", io.StringIO()):
            cli.handle_post_tool_hook()

    transcript = tmp_path / "parent.jsonl"
    transcript.write_text(
        json.dumps({"tool": "invoke_subagent", "result": f"Created the following subagent: {child_cid}"}) + "\n",
        encoding="utf-8",
    )

    commit_payload = {
        "conversationId": parent_cid,
        "cwd": str(repo),
        "transcriptPath": str(transcript),
        "toolCall": {"name": "run_command", "args": {"CommandLine": 'git commit -m "feat: add service"'}},
    }
    pre_out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(commit_payload))), patch("sys.stdout", pre_out):
        cli.handle_pre_tool_hook()

    pre_res = json.loads(pre_out.getvalue())
    assert pre_res["decision"] == "allow", pre_res
    rewritten_cmd = pre_res["overwrite"]["CommandLine"]
    assert "validated-by: ce-code-review at " in rewritten_cmd
    assert "validated-by: ce-simplify-code at " in rewritten_cmd

    # Execute the rewritten git commit command, then run local non-staged verify-skills (verify --verify-skill-receipts seam)
    subprocess.run(
        shlex.split(rewritten_cmd),
        cwd=str(repo),
        check=True,
        capture_output=True,
        timeout=15,
        env=_clean_git_env(),
    )
    post_verify = subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", "verify-skills", "--cwd", str(repo)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=dict(_clean_git_env(), HOME=str(tmp_path), PLUGIN_DATA=str(tmp_path / "pdata")),
    )
    assert post_verify.returncode == 0, post_verify.stdout + post_verify.stderr

    # Also verify through `verify --pr <N> --verify-skill-receipts` CLI seam without post-commit re-reads
    monkeypatch.chdir(repo)
    with (
        patch("sys.argv", ["antigravity-guard", "verify", "--pr", "12", "--verify-skill-receipts"]),
        patch("antigravity_guard.cli.verify_pr_telemetry", return_value=(True, "Telemetry OK", {}, "abc1234")),
        pytest.raises(SystemExit) as exc_info,
    ):
        cli.main()
    assert exc_info.value.code == 0


def test_pre_tool_injects_primary_workspace_subagent_footers_in_linked_worktree(
    git_worktree_env: GitWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PreToolUse in a linked worktree honors primary-checkout subagent receipts and injects validated-by trailers."""
    repo = git_worktree_env.repo_dir
    wt = git_worktree_env.worktree_dir
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "pdata"))

    parent_cid = "66666666-6666-4666-8666-666666666666"
    child_cid = "77777777-7777-4777-8777-777777777777"

    (wt / ".github").mkdir(parents=True, exist_ok=True)
    (wt / ".github" / "required-skills.json").write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    (wt / "wt_service.py").write_text("def wt_run() -> int:\n    return 2\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(wt), "add", "wt_service.py", ".github/required-skills.json"],
        check=True,
        capture_output=True,
        timeout=15,
        env=_clean_git_env(),
    )

    commit_payload = {
        "conversationId": parent_cid,
        "cwd": str(wt),
        "toolCall": {"name": "run_command", "args": {"CommandLine": 'git commit -m "feat: worktree service"'}},
    }
    denied_out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(commit_payload))), patch("sys.stdout", denied_out):
        cli.handle_pre_tool_hook()
    assert json.loads(denied_out.getvalue())["decision"] == "deny"

    # Primary-workspace subagent invocation + SKILL.md read
    skill_md = repo / ".github" / "skills" / "ce-code-review" / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text("---\nname: ce-code-review\n---\n", encoding="utf-8")

    spawn_ev = {
        "conversationId": parent_cid,
        "cwd": str(repo),
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Worktree Reviewer"}},
    }
    read_ev = {
        "conversationId": child_cid,
        "cwd": str(repo),
        "toolCall": {"name": "read_file", "args": {"Path": str(skill_md)}},
    }
    for ev in (spawn_ev, read_ev):
        with patch("sys.stdin", io.StringIO(json.dumps(ev))), patch("sys.stdout", io.StringIO()):
            cli.handle_post_tool_hook()

    allow_out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(commit_payload))), patch("sys.stdout", allow_out):
        cli.handle_pre_tool_hook()
    allowed = json.loads(allow_out.getvalue())
    assert allowed["decision"] == "allow", allowed
    rewritten = allowed["overwrite"]["CommandLine"]
    assert f"Antigravity-Session-ID: {parent_cid}" in rewritten
    assert "validated-by: ce-code-review at " in rewritten
    assert child_cid in rewritten


@pytest.mark.parametrize(
    "command",
    ["{ cd sub; git commit -m 'feat: x'; }", "if cd sub; then git commit -m 'feat: x'; fi"],
)
def test_pre_tool_cli_gates_the_repo_a_grouped_cd_commit_really_runs_in(
    git_worktree_env: GitWorktreeFixture, tmp_path: Path, command: str
) -> None:
    """A `cd sub` inside a brace group or `if` must gate `sub`'s rules, not the parent checkout's."""
    parent = git_worktree_env.repo_dir  # no required-skills rules here
    sub = parent / "sub"
    sub.mkdir()
    env = _clean_git_env()
    subprocess.run(["git", "-C", str(sub), "init", "-q", "--initial-branch=main"], check=True, env=env)
    (sub / ".github").mkdir()
    (sub / ".github" / "required-skills.json").write_text(
        json.dumps({"rules": [{"pattern": "*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]}),
        encoding="utf-8",
    )
    (sub / "module.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sub), "add", "module.py"], check=True, env=env)

    payload = {
        "conversationId": "12345678-1234-4234-8234-1234567890ab",
        "cwd": str(parent),
        "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
    }
    res = subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", "hook-pre-tool"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
        env={**env, "HOME": str(tmp_path), "PLUGIN_DATA": str(tmp_path / "pdata")},
        check=False,
    )
    assert json.loads(res.stdout)["decision"] == "deny", res.stdout + res.stderr
