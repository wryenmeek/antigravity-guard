"""Unit tests for CLI dispatch, plugin bundle validation/sync, GitHub fallbacks, and error paths."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import antigravity_guard.cli as cli
from antigravity_guard import __version__, git_worktree, github, plugin_sync, telemetry


def test_cli_main_dispatch_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise all CLI subcommands through main() with deterministic exit codes."""
    monkeypatch.setattr("sys.argv", ["antigravity-guard", "version"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0

    with patch.object(
        cli, "prune_merged_branches_and_worktrees", return_value={"pruned_branches": [], "pruned_worktrees": []}
    ) as m_prune:
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "prune", "--cwd", "/repo", "--quiet"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        m_prune.assert_called_once_with("/repo", quiet=True)

    with patch.object(cli, "generate_and_post_telemetry", return_value=True):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "post", "--pr", "12"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0

    with (
        patch.object(
            cli,
            "verify_pr_telemetry",
            return_value=(True, "OK", {"total_billed_tokens": 5000, "cache_hit_pct": 92.5}, "abcdef123456"),
        ),
        patch.object(cli, "post_commit_status", return_value=(False, "status warning")) as m_status,
        patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "99"}),
    ):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "verify", "--pr", "12", "--post-status"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        m_status.assert_called_once()

    with patch.object(cli, "verify_pr_telemetry", return_value=(False, "FAIL", None, "abcdef12")):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "verify", "--pr", "12", "--ignore-unresolved-comments"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1

    with patch.object(cli, "handle_pre_tool_hook") as m_pre:
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "hook-pre-tool"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        m_pre.assert_called_once()

    with patch.object(cli, "handle_post_tool_hook") as m_post:
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "hook-post-tool"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        m_post.assert_called_once()

    with patch.object(cli, "validate_plugin_bundle", return_value=(False, ["bad plugin"])):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "validate-plugin", "--strict"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1

    with patch.object(cli, "sync_plugin_local", return_value={"installed_dir": str(tmp_path), "version": "2.0.0"}):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "sync-plugin"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0

    with (
        patch.object(
            cli,
            "verify_pr_telemetry",
            return_value=(True, "Telemetry OK", None, "abcdef12"),
        ),
        patch.object(cli, "get_pr_body", return_value=""),
        patch.object(cli, "get_all_pr_commits_and_head", return_value=([], "abcdef12")),
        patch.object(cli, "verify_skills", return_value=(True, "Skills OK")) as m_sk,
        patch.object(cli, "verify_issue_audits", return_value=(False, "Issue audit incomplete")) as m_is,
    ):
        monkeypatch.setattr(
            "sys.argv",
            ["antigravity-guard", "verify", "--pr", "15", "--verify-issue-audits", "--verify-skill-receipts"],
        )
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1
        m_sk.assert_called_once()
        m_is.assert_called_once()

    with patch.object(cli, "verify_skills", return_value=(True, "OK")):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "verify-skills", "--cwd", str(tmp_path)])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0

    with patch.object(cli, "verify_issue_audits", return_value=(False, "FAIL")):
        monkeypatch.setattr(
            "sys.argv", ["antigravity-guard", "verify-issue", "--cwd", str(tmp_path), "--mode", "strict"]
        )
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1

    with patch("sys.stdin", io.StringIO("{bad")), patch("sys.stdout", io.StringIO()):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "hook-stop"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0


def _make_valid_bundle(tmp_path: Path) -> Path:
    """Create a fully valid plugin bundle and return the repo root."""
    repo_root = tmp_path / "repo"
    plugin_dir = repo_root / "plugin"
    (plugin_dir / "assets").mkdir(parents=True)
    (plugin_dir / "skills" / "antigravity-guard").mkdir(parents=True)
    (plugin_dir / "rules").mkdir(parents=True)
    (repo_root / "pyproject.toml").write_text(f'[project]\nversion = "{__version__}"\n', encoding="utf-8")
    (plugin_dir / "assets" / "logo.svg").write_text("<svg></svg>", encoding="utf-8")
    (plugin_dir / "hooks.json").write_text("{}", encoding="utf-8")
    (plugin_dir / "skills" / "antigravity-guard" / "SKILL.md").write_text(
        "---\nname: antigravity-guard\ndescription: Guard skill\n---\n# skill\n",
        encoding="utf-8",
    )
    (plugin_dir / "rules" / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    (plugin_dir / "plugin.json").write_text(
        json.dumps(
            {
                "name": "antigravity-guard",
                "displayName": "Antigravity Guard",
                "version": __version__,
                "logo": "assets/logo.svg",
                "suggestedPrompts": ["verify"],
            }
        ),
        encoding="utf-8",
    )
    return repo_root


def test_plugin_validate_and_sync_local_removes_legacy_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """sync_plugin_local installs plugin bundle, writes installed_version.json, and deletes legacy plugin."""
    repo_root = _make_valid_bundle(tmp_path)
    plugin_dir = repo_root / "plugin"

    monkeypatch.setattr(plugin_sync.shutil, "which", lambda _name: None)
    monkeypatch.delenv("AGY_BIN", raising=False)

    ok_closed, errs_closed = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True)
    assert not ok_closed and len(errs_closed) == 1 and "--skip-agy" in errs_closed[0]

    ok, errors = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True, require_agy=False)
    assert ok and not errors

    plugins_root = tmp_path / "home" / ".gemini" / "config" / "plugins"
    legacy_dir = plugins_root / "antigravity-telemetry-guard"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "old.txt").write_text("legacy", encoding="utf-8")
    dest_dir = plugins_root / "antigravity-guard"
    dest_dir.mkdir(parents=True)

    res = plugin_sync.sync_plugin_local(repo_root=repo_root, target_config_dir=dest_dir, clean_legacy=True)
    assert res["removed_legacy"] is True
    assert not legacy_dir.exists()
    assert json.loads((dest_dir / "installed_version.json").read_text(encoding="utf-8")) == {"version": __version__}

    # Negative validation branches
    (plugin_dir / "hooks.json").write_text("{bad json", encoding="utf-8")
    (plugin_dir / "assets" / "logo.svg").unlink()
    (plugin_dir / "rules" / "AGENTS.md").unlink()
    (plugin_dir / "plugin.json").write_text(json.dumps({"name": "wrong", "version": "1.0.0"}), encoding="utf-8")
    ok_bad, errs_bad = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True)
    assert not ok_bad
    assert len(errs_bad) >= 5

    ok_missing, errs_missing = plugin_sync.validate_plugin_bundle(repo_root=tmp_path / "missing", strict=True)
    assert not ok_missing and "Missing plugin manifest" in errs_missing[0]

    with pytest.raises(RuntimeError):
        plugin_sync.sync_plugin_local(repo_root=repo_root, target_config_dir=dest_dir)


def test_validate_plugin_bundle_checks_bundled_workflows(tmp_path: Path) -> None:
    """Each Bundled Workflow needs a readable workflow.json with its own name and an existing entry file."""
    repo_root = _make_valid_bundle(tmp_path)
    folder = repo_root / "plugin" / "workflows" / "demo"
    folder.mkdir(parents=True)
    manifest = folder / "workflow.json"

    def errors() -> list[str]:
        return plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True, require_agy=False)[1]

    assert "Missing or invalid plugin/workflows/demo/workflow.json" in errors()[0]
    for text, message in (
        ("{bad", "Missing or invalid"),
        ("[]", "Expected `name` 'demo'"),
        ('{"name": "other", "entry": "workflow.py"}', "Expected `name` 'demo'"),
        ('{"name": "demo"}', "Missing `entry` file None"),
        ('{"name": "demo", "entry": "workflow.py"}', "Missing `entry` file 'workflow.py'"),
    ):
        manifest.write_text(text, encoding="utf-8")
        found = errors()
        assert len(found) == 1 and message in found[0]
    (folder / "workflow.py").write_text("", encoding="utf-8")
    (folder.parent / "__pycache__").mkdir()
    assert errors() == []


def test_validate_plugin_bundle_checks_all_skill_frontmatter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """validate_plugin_bundle checks every skill dir for SKILL.md with valid name and description without agy."""
    repo_root = tmp_path / "repo"
    plugin_dir = repo_root / "plugin"
    (plugin_dir / "assets").mkdir(parents=True)
    (plugin_dir / "rules").mkdir(parents=True)
    (repo_root / "pyproject.toml").write_text(f'[project]\nversion = "{__version__}"\n', encoding="utf-8")
    (plugin_dir / "assets" / "logo.svg").write_text("<svg></svg>", encoding="utf-8")
    (plugin_dir / "hooks.json").write_text("{}", encoding="utf-8")
    (plugin_dir / "rules" / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    (plugin_dir / "plugin.json").write_text(
        json.dumps(
            {
                "name": "antigravity-guard",
                "displayName": "Antigravity Guard",
                "version": __version__,
                "logo": "assets/logo.svg",
                "suggestedPrompts": ["verify"],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(plugin_sync.shutil, "which", lambda _name: None)
    orig_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: False if str(self) == "/Users/wryen/.local/bin/agy" else orig_is_file(self),
    )

    # Missing skills directory fails
    ok_no_skills, errs_no_skills = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True)
    assert not ok_no_skills and "Missing plugin/skills/*/SKILL.md" in errs_no_skills

    # Empty skills directory fails
    (plugin_dir / "skills").mkdir(parents=True)
    ok_empty_skills, errs_empty_skills = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True)
    assert not ok_empty_skills and "Missing plugin/skills/*/SKILL.md" in errs_empty_skills

    # Valid multi-skill bundle (including folded >- description) passes
    (plugin_dir / "skills" / "skill-a").mkdir(parents=True)
    (plugin_dir / "skills" / "skill-a" / "SKILL.md").write_text(
        "---\nname: skill-a\ndescription: >-\n  First line\n  second line.\n---\n# A\n",
        encoding="utf-8",
    )
    (plugin_dir / "skills" / "skill-b").mkdir(parents=True)
    (plugin_dir / "skills" / "skill-b" / "SKILL.md").write_text(
        "---\nname: skill-b\ndescription: Second skill\n---\n# B\n",
        encoding="utf-8",
    )
    ok_valid, errs_valid = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True, require_agy=False)
    assert ok_valid and not errs_valid

    # Broken second skill (missing description, missing name, missing SKILL.md) is caught
    (plugin_dir / "skills" / "skill-b" / "SKILL.md").write_text(
        "---\nname: skill-b\ndescription: >-\n---\n# B\n",
        encoding="utf-8",
    )
    (plugin_dir / "skills" / "skill-c").mkdir(parents=True)
    (plugin_dir / "skills" / "skill-c" / "SKILL.md").write_text("# no frontmatter\n", encoding="utf-8")
    (plugin_dir / "skills" / "skill-d").mkdir(parents=True)

    ok_broken, errs_broken = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True)
    assert not ok_broken
    joined = "\n".join(errs_broken)
    assert "skill-b/SKILL.md" in joined and "description" in joined
    assert "skill-c/SKILL.md" in joined and "name" in joined
    assert "Missing SKILL.md in plugin/skills/skill-d" in joined


def test_github_fallbacks_and_error_branches() -> None:
    """Exercise GraphQL first-page fallback to gh pr view, timeouts, and status error reporting."""
    with patch.dict(os.environ, {"GITHUB_REPOSITORY": ""}), patch("subprocess.run") as m_run:
        m_run.side_effect = [
            MagicMock(returncode=1, stdout="", stderr="no git remote"),
            MagicMock(returncode=0, stdout=json.dumps({"owner": {"login": "acme"}, "name": "app"})),
        ]
        owner, name = github.get_repo_owner_and_name(repo=None, cwd=str(Path.cwd()))
        assert (owner, name) == ("acme", "app")

    with (
        patch.object(github, "get_repo_owner_and_name", return_value=("acme", "app")),
        patch("subprocess.run") as m_run,
    ):
        m_run.side_effect = [
            MagicMock(returncode=1, stdout="", stderr="graphql disabled"),
            MagicMock(
                returncode=0,
                stdout=json.dumps(
                    {"commits": [{"oid": "123", "messageHeadline": "hi", "messageBody": ""}], "headRefOid": "123"}
                ),
            ),
        ]
        commits, head = github.get_all_pr_commits_and_head(5)
        assert len(commits) == 1 and head == "123"

    with (
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["gh"], 10)),
        pytest.raises(RuntimeError, match="timed out"),
    ):
        github.get_pr_comments(5, timeout=10)

    with patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="", stderr="denied")):
        with pytest.raises(RuntimeError, match="Failed to fetch PR #5 comments"):
            github.get_pr_comments(5)
        ok, msg = github.post_commit_status("abcdef1234", "success", "desc")
        assert not ok and "Failed to post commit status" in msg


def test_telemetry_varints_and_error_branches(tmp_path: Path) -> None:
    """Exercise repeated protobuf fields, fixed-width wire types, and PR verification error paths."""
    # Repeated field 2 (len=1 'a', len=1 'b'), wire type 1 (8 bytes), wire type 5 (4 bytes), unknown wire type 6
    blob = b"\x12\x01a\x12\x01b" + b"\x09" + (b"\x00" * 8) + b"\x15" + (b"\x00" * 4) + b"\x1e"
    parsed = telemetry.parse_varints(blob)
    assert parsed[2] == [b"a", b"b"]

    with patch.object(cli, "get_all_pr_commits_and_head", side_effect=RuntimeError("boom")):
        ok, msg, _, _ = cli.verify_pr_telemetry(1)
        assert not ok and "Could not inspect PR commits" in msg

    with (
        patch.object(cli, "get_all_pr_commits_and_head", return_value=([], "sha1")),
        patch.object(cli, "get_unresolved_review_threads", side_effect=RuntimeError("threads err")),
    ):
        ok, msg, _, _ = cli.verify_pr_telemetry(1)
        assert not ok and "Could not inspect PR review threads" in msg

    with (
        patch.object(cli, "get_all_pr_commits_and_head", return_value=([], "sha1")),
        patch.object(cli, "get_pr_comments", side_effect=RuntimeError("comments err")),
    ):
        ok, msg, _, _ = cli.verify_pr_telemetry(1, check_comments=False)
        assert not ok and "Could not inspect PR comments" in msg

    with (
        patch.object(cli, "get_pr_commits", return_value=[{"oid": "1", "messageHeadline": "x", "messageBody": ""}]),
        patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="", stderr="fail")),
    ):
        assert cli.generate_and_post_telemetry(1) is False

    # Missing session DB fails cleanly
    with (
        patch.object(
            cli,
            "get_pr_commits",
            return_value=[
                {
                    "oid": "1",
                    "messageHeadline": "x",
                    "messageBody": "Antigravity-Session-ID: 12345678-1234-4234-8234-1234567890ab",
                }
            ],
        ),
        patch.object(cli, "get_session_telemetry", return_value=None),
    ):
        assert cli.generate_and_post_telemetry(1) is False


def test_hooks_and_worktree_edge_cases(tmp_path: Path) -> None:
    """Exercise invalid JSON hooks (fail closed), non-run_command passthrough, and sanitizer error."""
    out = io.StringIO()
    with patch("sys.stdin", io.StringIO("not json")), patch("sys.stdout", out):
        cli.handle_pre_tool_hook()
    assert json.loads(out.getvalue())["decision"] == "deny"

    out2 = io.StringIO()
    with (
        patch("sys.stdin", io.StringIO(json.dumps({"toolCall": {"name": "read_file", "args": {}}}))),
        patch("sys.stdout", out2),
    ):
        cli.handle_pre_tool_hook()
    assert json.loads(out2.getvalue()) == {"decision": "allow"}

    out3 = io.StringIO()
    with patch("sys.stdin", io.StringIO("not json")), patch("sys.stdout", out3):
        cli.handle_post_tool_hook()
    assert json.loads(out3.getvalue()) == {}

    with pytest.raises(ValueError, match="Invalid working directory"):
        git_worktree.prune_merged_branches_and_worktrees("-flag")

    # _ensure_symlink helper
    target = tmp_path / "bin" / "exe"
    target.parent.mkdir()
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    link = tmp_path / "agy_bin" / "exe"
    plugin_sync._ensure_symlink(target, link)
    assert link.is_symlink()
    plugin_sync._ensure_symlink(target, link)
    assert link.resolve() == target.resolve()


def _agy_stub(tmp_path: Path, exit_code: int) -> Path:
    stub = tmp_path / "agy-stub"
    stub.write_text(f"#!/bin/sh\necho stub-output\nexit {exit_code}\n", encoding="utf-8")
    stub.chmod(0o755)
    return stub


def test_agy_strict_cli_uses_agy_bin_env_and_reports_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = _make_valid_bundle(tmp_path)
    monkeypatch.setattr(plugin_sync.shutil, "which", lambda _name: None)
    monkeypatch.setenv("AGY_BIN", str(_agy_stub(tmp_path, 0)))
    assert plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True) == (True, [])
    monkeypatch.setenv("AGY_BIN", str(_agy_stub(tmp_path, 3)))
    ok, errors = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True)
    assert not ok and len(errors) == 1 and "stub-output" in errors[0]


def test_agy_strict_cli_timeout_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = _make_valid_bundle(tmp_path)
    monkeypatch.setenv("AGY_BIN", str(_agy_stub(tmp_path, 0)))

    def boom(*_a: object, **_k: object) -> None:
        raise plugin_sync.subprocess.TimeoutExpired(cmd="agy", timeout=15)

    monkeypatch.setattr(plugin_sync.subprocess, "run", boom)
    ok, errors = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=True)
    assert not ok and len(errors) == 1 and "could not run" in errors[0]


def test_claude_manifest_checks(tmp_path: Path) -> None:
    repo_root = _make_valid_bundle(tmp_path)
    assert plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=False) == (True, [])
    d = repo_root / ".claude-plugin"
    d.mkdir()
    (d / "plugin.json").write_text("{bad", encoding="utf-8")
    ok, errs = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=False)
    assert not ok and any("Invalid .claude-plugin/plugin.json" in e for e in errs)
    (d / "plugin.json").write_text(json.dumps({"name": "x", "version": "0"}), encoding="utf-8")
    ok, errs = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=False)
    assert not ok and len(errs) == 5
    assert any("author" in e for e in errs) and any("marketplace.json" in e for e in errs)
    (repo_root / "hooks").mkdir()
    (repo_root / "hooks" / "hooks.json").write_text("{}", encoding="utf-8")
    (d / "plugin.json").write_text(
        json.dumps({"name": "antigravity-guard", "version": plugin_sync.__version__, "author": {"name": "a"}}),
        encoding="utf-8",
    )
    ok, errs = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=False)
    assert not ok and errs == ["Missing .claude-plugin/marketplace.json for the Claude Code plugin"]
    market = {"plugins": [{"name": "antigravity-guard", "version": "0"}]}
    (d / "marketplace.json").write_text(json.dumps(market), encoding="utf-8")
    ok, errs = plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=False)
    assert not ok and any("marketplace.json version" in e for e in errs)
    market["plugins"][0]["version"] = plugin_sync.__version__
    (d / "marketplace.json").write_text(json.dumps(market), encoding="utf-8")
    assert plugin_sync.validate_plugin_bundle(repo_root=repo_root, strict=False) == (True, [])


def test_verify_pr_issue_audits_enforces_pr_body_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".infigraph" / "reviews").mkdir(parents=True)
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(True, "Telemetry OK", None, "abcdef12")),
        patch.object(cli, "get_pr_body", return_value="Manual recovery.\n\nCloses #169\n"),
        patch.object(
            cli, "get_all_pr_commits_and_head", return_value=([{"messageHeadline": "fix: stuff"}], "abcdef12")
        ),
    ):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "verify", "--pr", "169", "--verify-issue-audits"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "issue_169_audit.json" in captured.err


def test_verify_pr_issue_audits_fails_closed_when_pr_body_fetch_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(True, "Telemetry OK", None, "abcdef12")),
        patch.object(cli, "get_pr_body", side_effect=RuntimeError("gh failed")),
    ):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "verify", "--pr", "169", "--verify-issue-audits"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Could not inspect PR #169" in captured.err
    assert "gh failed" in captured.err


def test_github_get_pr_body() -> None:
    import subprocess

    from antigravity_guard import github

    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, '{"body": "Closes #169"}', "")):
        assert github.get_pr_body(169, "o/r") == "Closes #169"
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, '{"body": null}', "")):
        assert github.get_pr_body(169, "o/r") == ""
    with (
        patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "not found")),
        pytest.raises(RuntimeError, match="Failed to fetch PR #169 body"),
    ):
        github.get_pr_body(169, "o/r")
    with (
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="gh", timeout=5)),
        pytest.raises(RuntimeError, match="timed out after 5s"),
    ):
        github.get_pr_body(169, "o/r", timeout=5)
