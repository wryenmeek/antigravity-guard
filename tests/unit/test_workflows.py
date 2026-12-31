"""Unit tests for `antigravity_guard.workflows` and bundled `plugin/workflows/` manifests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import _git as git_mod
from antigravity_guard import skill_receipts
from antigravity_guard import workflows as wf
from tests.unit.workflow_harness import make_repo

REPO_ROOT = Path(__file__).resolve().parents[2]


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=returncode, stdout=stdout, stderr=stderr)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        env=git_mod.clean_env(),
    )


def test_parse_and_detect_repo_slug(tmp_path: Path) -> None:
    assert wf.parse_github_slug("https://github.com/wryenmeek/antigravity-guard.git") == "wryenmeek/antigravity-guard"
    assert wf.parse_github_slug("git@github.com:CMSgov/oc-mct-api.git") == "CMSgov/oc-mct-api"
    assert wf.parse_github_slug(None) is None
    assert wf.parse_github_slug("not-a-url") is None

    with patch("antigravity_guard.github.get_repo_owner_and_name", return_value=("org", "repo")):
        assert wf.detect_repo_slug(tmp_path) == "org/repo"
    with patch("antigravity_guard.github.get_repo_owner_and_name", return_value=(None, None)):
        assert wf.detect_repo_slug(tmp_path) is None


def test_load_catalog_projects_filters(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "projects": [
                    {"id": "a", "area": "tooling", "remote": "https://github.com/o/a.git"},
                    {"id": "local", "area": "tooling", "remote": None},
                    {"id": "b", "area": "tabletop", "remote": "https://github.com/o/b.git"},
                ]
            }
        ),
        encoding="utf-8",
    )
    assert [p["id"] for p in wf.load_catalog_projects(catalog)] == ["a", "b"]
    assert [p["id"] for p in wf.load_catalog_projects(catalog, area="tooling")] == ["a"]
    assert [p["repo"] for p in wf.load_catalog_projects(catalog, project_ids=["b"])] == ["o/b"]


def test_summarize_check_rollup() -> None:
    assert wf.summarize_check_rollup([]) == ("none", [])
    assert wf.summarize_check_rollup([{"conclusion": "SUCCESS", "name": "ci"}]) == ("passing (1)", [])
    status, failed = wf.summarize_check_rollup(
        [{"conclusion": "FAILURE", "name": "lint"}, {"conclusion": "SUCCESS", "name": "test"}]
    )
    assert status == "failing (1 failed, 1 ok)"
    assert failed == ["lint"]
    sc_status, sc_failed = wf.summarize_check_rollup(
        [
            {"state": "FAILURE", "context": "legacy/ci"},
            {"state": "ERROR", "context": "legacy/err"},
            {"conclusion": "STARTUP_FAILURE", "name": "gha"},
        ]
    )
    assert sc_status == "failing (3 failed, 0 ok)"
    assert sc_failed == ["legacy/ci", "legacy/err", "gha"]
    assert wf.summarize_check_rollup([{"status": "IN_PROGRESS", "conclusion": None}]) == (
        "pending (1 running, 0 ok)",
        [],
    )
    assert wf.summarize_check_rollup([{"status": "COMPLETED", "conclusion": "OTHER"}]) == ("unknown", [])


def test_fetch_open_prs_parallel_and_details() -> None:
    pr_list_json = json.dumps(
        [
            {
                "number": 10,
                "title": "Fix bug",
                "author": {"login": "alice"},
                "headRefName": "fix",
                "baseRefName": "main",
                "isDraft": False,
                "updatedAt": "2026-12-15T00:00:00Z",
                "url": "https://github.com/o/a/pull/10",
                "reviewDecision": "APPROVED",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [{"conclusion": "SUCCESS", "name": "ci"}],
            }
        ]
    )
    detail_json = json.dumps(
        {
            "files": [{"path": "src/a.py", "additions": 3, "deletions": 1}],
            "reviews": [{"author": {"login": "bob"}, "state": "APPROVED"}],
            "comments": [{"author": {"login": "bob"}, "body": "LGTM"}],
        }
    )

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "list" in cmd and "o/a" in cmd:
            return _completed(stdout=pr_list_json)
        if "list" in cmd and "o/bad" in cmd:
            return _completed(stderr="repo not found", returncode=1)
        if "view" in cmd:
            return _completed(stdout=detail_json)
        return _completed(returncode=1)

    with patch("subprocess.run", side_effect=fake_run):
        prs, errs = wf.fetch_open_prs_parallel(["o/a", "o/bad"], include_details=True)

    assert len(prs) == 1
    assert prs[0]["files"] == ["src/a.py (+3/-1)"]
    assert prs[0]["reviews"] == ["bob:APPROVED"]
    assert prs[0]["recent_comments"] == ["bob: LGTM"]
    assert errs == [{"repo": "o/bad", "error": "repo not found"}]
    assert wf.fetch_open_prs_parallel([]) == ([], [])


def test_fetch_open_prs_skips_clean_draft_details() -> None:
    pr_list_json = json.dumps(
        [
            {
                "number": 11,
                "title": "Clean draft",
                "author": {"login": "alice"},
                "headRefName": "wip",
                "baseRefName": "main",
                "isDraft": True,
                "statusCheckRollup": [{"conclusion": "SUCCESS", "name": "ci"}],
            },
            {
                "number": 12,
                "title": "Failing draft",
                "author": {"login": "bob"},
                "headRefName": "wip2",
                "baseRefName": "main",
                "isDraft": True,
                "statusCheckRollup": [{"conclusion": "FAILURE", "name": "lint"}],
            },
        ]
    )
    viewed_prs: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "list" in cmd:
            return _completed(stdout=pr_list_json)
        if "view" in cmd:
            viewed_prs.append(cmd[3])
            return _completed(stdout=json.dumps({"files": [], "reviews": [], "comments": []}))
        return _completed(returncode=1)

    with patch("subprocess.run", side_effect=fake_run):
        prs, errs = wf.fetch_open_prs_parallel(["o/a"], include_details=True, skip_clean_draft_details=True)

    assert not errs
    assert len(prs) == 2
    assert viewed_prs == ["12"]


def test_fetch_pr_details_and_open_prs_error_fallbacks() -> None:
    with patch("subprocess.run", return_value=_completed(returncode=1)):
        assert wf.fetch_pr_details("o/a", 99) == {"files": [], "reviews": [], "recent_comments": []}
    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["gh"], timeout=1)):
        assert wf.fetch_pr_details("o/a", 99) == {"files": [], "reviews": [], "recent_comments": []}
        res = wf.fetch_open_prs("o/a")
        assert res["ok"] is False and "timed out" in str(res["error"])
    with patch("subprocess.run", return_value=_completed(stdout="{bad-json")):
        res_json = wf.fetch_open_prs("o/a")
        assert res_json["ok"] is False and "invalid JSON" in str(res_json["error"])


def test_match_staged_skills_canonical(tmp_path: Path) -> None:
    env = git_mod.clean_env()
    subprocess.run(
        ["git", "-C", str(tmp_path), "init", "--initial-branch=main"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )
    gh_dir = tmp_path / ".github"
    gh_dir.mkdir()
    (gh_dir / "required-skills.json").write_text(
        json.dumps(
            {
                "rules": [
                    {"pattern": "src/a.py", "required_skills": ["tdd"], "enforcement": "advisory"},
                    {"pattern": "src/*.py", "required_skills": ["ce-code-review", "tdd"], "enforcement": "gate"},
                    {"pattern": "*.md", "required_skills": ["writing-for-agents"], "enforcement": "advisory"},
                    {"pattern": "src/a.py", "required_skills": None},
                    "ignored-non-dict",
                    {"pattern": "", "required_skills": ["ignored"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    assert wf.match_staged_skills(tmp_path) == ([], [])

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# hi\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "src/a.py", "README.md"],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )

    staged, matched = wf.match_staged_skills(
        tmp_path,
        extra_skills=[" ce-doc-review ", "  "],
        light_skills=["ce-code-review"],
        heavy_skills=["writing-for-agents", "ce-code-review"],
    )

    assert staged == ["README.md", "src/a.py"]
    by_name = {m["skill"]: m for m in matched}
    assert by_name["tdd"]["enforcement"] == "gate"
    assert by_name["tdd"]["tier"] == "heavy"
    assert by_name["writing-for-agents"]["tier"] == "heavy"
    assert by_name["ce-code-review"]["tier"] == "heavy"
    assert by_name["ce-doc-review"]["enforcement"] == "advisory"
    assert by_name["ce-doc-review"]["tier"] == "light"


def test_get_scoped_staged_diff_inline_and_truncated(tmp_path: Path) -> None:
    assert wf.get_scoped_staged_diff(tmp_path, []) == ""
    with patch("subprocess.run", return_value=_completed(stdout="diff --git a/a.py b/a.py")):
        assert "diff --git" in wf.get_scoped_staged_diff(tmp_path, ["a.py"], max_chars=100)

    def fake_big(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "--stat" in cmd:
            return _completed(stdout=" a.py | 500 +++")
        return _completed(stdout="x" * 200)

    with patch("subprocess.run", side_effect=fake_big):
        out = wf.get_scoped_staged_diff(tmp_path, ["a.py"], max_chars=50)
    assert "Diff truncated" in out
    assert "a.py | 500" in out


def test_get_scoped_staged_diff_survives_undecodable_files(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    # No NUL byte, so git diffs it as text; 0xe2 followed by an ASCII byte is not valid UTF-8.
    (tmp_path / "sample.pdf").write_bytes(b"%PDF-1.7\n\xe2(\xcf\xd3\nendobj\n")
    (tmp_path / "sample.docx").write_bytes(b"PK\x03\x04\x00\x00\xe2(\x00")
    (tmp_path / "notes.md").write_text("caf\u00e9 notes\n", encoding="utf-8")
    _git(tmp_path, "add", ".")

    files = ["notes.md", "sample.docx", "sample.pdf"]
    diff = wf.get_scoped_staged_diff(tmp_path, files)
    assert "+caf\u00e9 notes" in diff
    assert "Binary files /dev/null and b/sample.docx differ" in diff
    assert "+\ufffd(" in diff and "+endobj" in diff

    truncated = wf.get_scoped_staged_diff(tmp_path, files, max_chars=40)
    assert "Diff truncated" in truncated
    assert all(name in truncated for name in files)


def test_run_pre_review_checks_fail_fast(tmp_path: Path) -> None:
    results = wf.run_pre_review_checks(
        tmp_path,
        ["", "python3 -c 'print(1)'", "python3 -c 'import sys; sys.exit(2)'", "echo skipped"],
    )
    assert len(results) == 2
    assert results[0]["ok"] is True
    assert results[1]["ok"] is False
    assert results[1]["exit_code"] == 2

    bad_syntax = wf.run_pre_review_checks(tmp_path, ["echo 'unterminated"])
    assert len(bad_syntax) == 1 and bad_syntax[0]["ok"] is False
    missing_bin = wf.run_pre_review_checks(tmp_path, ["definitely-nonexistent-binary-xyz"])
    assert len(missing_bin) == 1 and missing_bin[0]["ok"] is False


def test_fetch_candidate_issues_and_paths_and_lint(tmp_path: Path) -> None:
    (tmp_path / "outside.py").write_text("# outside\n", encoding="utf-8")
    repo_dir = tmp_path / "repo"
    (repo_dir / "src").mkdir(parents=True)
    (repo_dir / "src" / "real.py").write_text("# ok\n", encoding="utf-8")
    pchk = wf.check_issue_referenced_paths(
        repo_dir,
        "Touch `src/real.py`, `src/*.py`, `../outside.py`, and `src/missing.py`.",
    )
    assert "src/real.py" in pchk["existing"]
    assert "src/*.py" in pchk["existing"]
    assert "src/missing.py" in pchk["missing"]
    assert "../outside.py" not in pchk["existing"]

    with patch("subprocess.run", return_value=_completed(stdout=json.dumps({"number": 5, "title": "T"}))):
        items = wf.fetch_candidate_issues("o/r", issues=[5])
    assert len(items) == 1 and items[0]["number"] == 5

    with patch("subprocess.run", return_value=_completed(stdout=json.dumps([{"number": 6}]))):
        listed = wf.fetch_candidate_issues("o/r", label="needs-triage")
    assert listed == [{"number": 6}]

    with (
        patch("subprocess.run", return_value=_completed(stderr="boom", returncode=1)),
        pytest.raises(RuntimeError, match="gh issue list failed"),
    ):
        wf.fetch_candidate_issues("o/r")

    assert wf.lint_issue_batch_inproc(tmp_path, []) == {}
    with patch(
        "antigravity_guard.issue_lint.lint_issues_batch",
        return_value=(
            False,
            {
                "results": [
                    {"issue": 5, "passed": True, "message": "ok"},
                    {"issue": 50, "passed": True, "message": "ok"},
                    {
                        "issue": 6,
                        "passed": False,
                        "message": "Pre-ready-for-agent lint failed:\n  - missing AC\n  - bad",
                    },
                ],
                "cycle_errors": ["Dependency cycle involving #50"],
            },
        ),
    ):
        normalized = wf.lint_issue_batch_inproc(tmp_path, [5, 50, 6])
    assert normalized[5]["ok"] is True and normalized[5]["passed"] is True
    assert normalized[5]["errors"] == []
    assert normalized[50]["ok"] is False and normalized[50]["passed"] is False
    assert normalized[50]["errors"] == ["Dependency cycle involving #50"]
    assert normalized[6]["ok"] is False
    assert normalized[6]["errors"] == ["missing AC", "bad"]


def test_markdown_formatters() -> None:
    pr_md = wf.format_pr_triage_markdown(
        [
            {
                "ok": True,
                "repo": "o/r",
                "number": 1,
                "priority": "high",
                "ci_status": "passing (2)",
                "review_status": "APPROVED",
                "recommended_action": "ready-to-merge",
                "blockers": [],
            },
            {"ok": False, "repo": "o/r", "number": 2, "error": "timeout"},
        ],
        repo_errors=[{"repo": "o/bad", "error": "404"}],
    )
    assert "`o/r` | #1 | high" in pr_md
    assert "timeout" in pr_md
    assert "o/bad" in pr_md

    sk_md = wf.format_skill_review_markdown(
        [{"command": "pytest", "ok": True, "exit_code": 0}],
        [
            {
                "skill": "tdd",
                "enforcement": "gate",
                "model": "inherit",
                "verdict": "changes_requested",
                "conversation_id": "12345678-aaaa",
                "findings": [{"severity": "high", "file": "a.py", "line": 10, "issue": "missing test"}],
            }
        ],
    )
    assert "`12345678`" in sk_md
    assert "`a.py:10`" in sk_md

    iss_md = wf.format_issue_audit_markdown(
        [
            {"ok": True, "number": 42, "readiness": "ready-for-agent", "lint_passed": True, "already_landed": False},
            {"ok": False, "number": 43, "error": "err"},
        ]
    )
    assert "#42 | ready-for-agent | pass | no | none" in iss_md
    assert "#43 | error" in iss_md


def test_bundled_plugin_workflow_manifests() -> None:
    for name in ("pr-triage", "pre-commit-review", "issue-readiness-audit", "issue-implement"):
        wf_dir = REPO_ROOT / "plugin" / "workflows" / name
        manifest = json.loads((wf_dir / "workflow.json").read_text(encoding="utf-8"))
        assert manifest["name"] == name
        assert (wf_dir / manifest["entry"]).is_file()
        assert manifest["args"]["type"] == "object"

    pcr_props = json.loads((REPO_ROOT / "plugin" / "workflows" / "pre-commit-review" / "workflow.json").read_text())[
        "args"
    ]["properties"]
    assert "light_skills" in pcr_props and "heavy_skills" in pcr_props

    imp_props = json.loads((REPO_ROOT / "plugin" / "workflows" / "issue-implement" / "workflow.json").read_text())[
        "args"
    ]["properties"]
    assert imp_props["draft"]["default"] is False
    assert imp_props["write_audit_ledger"]["default"] is True
    assert imp_props["cleanup_worktree"]["default"] is True

    prt_raw = (REPO_ROOT / "plugin" / "workflows" / "pr-triage" / "workflow.json").read_text(encoding="utf-8")
    assert "tabletop" not in prt_raw and "mct" not in prt_raw


def test_fetch_open_blockers_and_select_ready_issue() -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "blocked_by" in " ".join(cmd):
            if "/issues/10/" in " ".join(cmd):
                return _completed(stdout=json.dumps([{"number": 2, "state": "open"}, {"number": 1, "state": "closed"}]))
            if "/issues/11/" in " ".join(cmd):
                return _completed(stdout=json.dumps([{"number": 3, "state": "closed"}]))
            if "/issues/12/" in " ".join(cmd):
                return _completed(stdout="[]")
            return _completed(returncode=1)
        if "issue" in cmd and "list" in cmd:
            return _completed(
                stdout=json.dumps(
                    [
                        {"number": 10, "title": "Blocked P1", "labels": [{"name": "priority:1"}]},
                        {"number": 11, "title": "Unblocked P3", "labels": [{"name": "priority:3"}]},
                        {"number": 12, "title": "Unblocked P2", "labels": [{"name": "priority:2"}]},
                    ]
                )
            )
        if "issue" in cmd and "view" in cmd:
            return _completed(stdout=json.dumps({"number": 10, "title": "Blocked P1", "labels": []}))
        return _completed(returncode=1)

    with patch("subprocess.run", side_effect=fake_run):
        assert wf.fetch_open_blockers("o/r", 10) == [2]
        with pytest.raises(RuntimeError, match="blocked_by lookup failed"):
            wf.fetch_open_blockers("o/r", 99)

        picked = wf.select_ready_issue("o/r")
        assert picked["issue"]["number"] == 12
        assert picked["open_blockers"] == []
        assert picked["skipped_blocked"] == [{"number": 10, "blockers": [2]}]

        explicit = wf.select_ready_issue("o/r", issue_num=10)
        assert explicit["issue"]["number"] == 10
        assert explicit["open_blockers"] == [2]


def test_select_ready_issue_returns_none_when_all_candidates_blocked() -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        joined = " ".join(cmd)
        if "blocked_by" in joined:
            if "/issues/20/" in joined:
                return _completed(stdout=json.dumps([{"number": 5, "state": "open"}]))
            if "/issues/21/" in joined:
                return _completed(stdout=json.dumps([{"number": 6, "state": "open"}]))
            return _completed(stdout="[]")
        if "issue" in cmd and "list" in cmd:
            return _completed(
                stdout=json.dumps(
                    [
                        {"number": 20, "title": "Blocked A", "labels": [{"name": "priority:1"}]},
                        {"number": 21, "title": "Blocked B", "labels": [{"name": "priority:2"}]},
                    ]
                )
            )
        return _completed(returncode=1)

    with patch("subprocess.run", side_effect=fake_run):
        res = wf.select_ready_issue("o/r")
        assert res["issue"] is None
        assert res["open_blockers"] == []
        assert res["skipped_blocked"] == [
            {"number": 20, "blockers": [5]},
            {"number": 21, "blockers": [6]},
        ]


def test_branch_name_and_extract_issue_review_skills() -> None:
    feat = {"number": 42, "title": "Add New Workflow Helper!", "labels": [{"name": "enhancement"}]}
    bug = {"number": 7, "title": "Fix Crash on Empty Input", "labels": [{"name": "bug"}]}
    assert wf.make_issue_branch_name(feat) == "feat/issue-42-add-new-workflow-helper"
    assert wf.make_issue_branch_name(bug) == "fix/issue-7-fix-crash-on-empty-input"
    assert wf.make_issue_branch_name(feat, prefix="chore") == "chore/issue-42-add-new-workflow-helper"

    body = "## Summary\n\n### Skill Review Criteria\n- `tdd`\n- `ce-code-review`\n\n## Acceptance Criteria\n- done"
    assert wf.extract_issue_review_skills(body) == ["tdd", "ce-code-review"]


def test_format_issue_comments() -> None:
    comments = [
        {"author": {"login": "alice"}, "createdAt": "2026-01-01T00:00:00Z", "body": "ADR 0001: reuse http helper."},
        {"author": {"login": "bob"}, "body": "Also add a unit test."},
    ]
    formatted = wf.format_issue_comments(comments)
    assert "Comment 1 (@alice, 2026-01-01T00:00:00Z):" in formatted
    assert "ADR 0001: reuse http helper." in formatted
    assert "Comment 2 (@bob):" in formatted

    assert wf.format_issue_comments([]) == "(none)"
    assert wf.format_issue_comments(comments, max_chars=25).endswith("... [truncated]")


def test_worktree_lifecycle_and_default_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    assert wf.detect_default_branch(repo) == "main"
    wt = wf.prepare_issue_worktree(repo, 99, "feat/issue-99-demo")
    wt_path = Path(wt["worktree_path"])
    assert wt["created"] is True
    assert wt["branch"] == "feat/issue-99-demo"
    assert wt_path.is_dir()

    reused = wf.prepare_issue_worktree(repo, 99, "feat/issue-99-demo")
    assert reused["created"] is False
    assert reused["worktree_path"] == str(wt_path)
    assert reused["branch"] == "feat/issue-99-demo"

    _git(wt_path, "checkout", "--detach")
    with pytest.raises(RuntimeError, match="detached HEAD"):
        wf.prepare_issue_worktree(repo, 99, "feat/issue-99-demo")

    assert wf.cleanup_issue_worktree(repo, wt_path, force=True) is True
    assert not wt_path.exists()


def test_prepare_issue_worktree_retries_when_config_lock_is_held(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / ".git" / "config.lock").touch()  # another git process writes .git/config
    delays: list[float] = []
    with patch.object(wf, "time", SimpleNamespace(sleep=delays.append)):
        # The first try creates the branch and then fails; the next one must not ask for the branch again.
        wt = wf.prepare_issue_worktree(repo, 99, "feat/issue-99-demo")
    assert len(delays) == 1
    assert (Path(wt["worktree_path"]) / "app.py").is_file()
    assert wt["branch"] == "feat/issue-99-demo"


def test_prepare_issue_worktree_reports_a_lock_that_stays_held(tmp_path: Path) -> None:
    def locked(_repo: object, *args: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("worktree", "add"):
            return _completed(stderr="error: could not lock config file .git/config: File exists", returncode=255)
        return _completed(returncode=1)

    delays: list[float] = []
    with (
        patch.object(wf, "time", SimpleNamespace(sleep=delays.append)),
        patch("antigravity_guard._git.run_git", side_effect=locked),
        pytest.raises(RuntimeError, match="could not lock config file"),
    ):
        wf.prepare_issue_worktree(tmp_path, 99, "feat/issue-99-demo", base_branch="main")
    assert len(delays) == 4 and delays == sorted(delays)


def test_prepare_issue_worktree_does_not_retry_other_errors(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    delays: list[float] = []
    with (
        patch.object(wf, "time", SimpleNamespace(sleep=delays.append)),
        pytest.raises(RuntimeError, match="git worktree add failed"),
    ):
        wf.prepare_issue_worktree(repo, 99, "main")  # already checked out in the primary checkout
    assert delays == []


@pytest.fixture
def dev_tools_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Find the dev dependency `ruff`, also when pytest runs without an activated environment."""
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)


def _repo_with_ruff(tmp_path: Path, config: str = "[tool.ruff]\nline-length = 100\n") -> Path:
    _git(tmp_path, "init", "-q")
    (tmp_path / "pyproject.toml").write_text(config, encoding="utf-8")
    return tmp_path


@pytest.mark.usefixtures("dev_tools_on_path")
def test_format_check_runs_first_and_only_for_python_changes(tmp_path: Path) -> None:
    repo = _repo_with_ruff(tmp_path)
    check = wf.detect_format_check(repo)
    assert check == "ruff format --check ."

    (repo / "notes.md").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "notes.md")
    assert [r["command"] for r in wf.run_pre_review_checks(repo, ["true"], format_check=check)] == ["true"]

    (repo / "bad.py").write_text("x = {  'a':1 }\n", encoding="utf-8")
    _git(repo, "add", "bad.py")
    failed = wf.run_pre_review_checks(repo, ["true"], format_check=check)
    assert [(r["command"], r["ok"]) for r in failed] == [(check, False)]
    assert "bad.py" in failed[0]["output_tail"]

    (repo / "bad.py").write_text('x = {"a": 1}\n', encoding="utf-8")
    results = wf.run_pre_review_checks(repo, ["true"], format_check=check)
    assert [(r["command"], r["ok"]) for r in results] == [(check, True), ("true", True)]


def test_detect_format_check_prefers_the_locked_ruff(tmp_path: Path) -> None:
    repo = _repo_with_ruff(tmp_path, "")
    (repo / "ruff.toml").write_text("", encoding="utf-8")
    (repo / "uv.lock").write_text('[[package]]\nname = "ruff"\n', encoding="utf-8")
    with (
        patch("shutil.which", side_effect=lambda exe: f"/bin/{exe}"),
        patch("subprocess.run", return_value=_completed()),
    ):
        assert wf.detect_format_check(repo) == "uv run --locked ruff format --check ."


@pytest.mark.parametrize("config", ["[project]\nname = 'x'\n", "not toml [", "tool = 3\n"])
def test_detect_format_check_needs_a_ruff_configuration(tmp_path: Path, config: str) -> None:
    assert wf.detect_format_check(_repo_with_ruff(tmp_path, config)) is None


@pytest.mark.usefixtures("dev_tools_on_path")
def test_detect_format_check_skips_a_repository_without_the_tool_or_with_unformatted_files(tmp_path: Path) -> None:
    repo = _repo_with_ruff(tmp_path)
    with patch("shutil.which", return_value=None):
        assert wf.detect_format_check(repo) is None
    (repo / "legacy.py").write_text("x = {  'a':1 }\n", encoding="utf-8")
    assert wf.detect_format_check(repo) is None


@pytest.mark.parametrize(
    "content",
    [None, "{}", '{"install": ""}', '{"install": null, "start": "x"}', "[]", '"echo should-not-run"', "123", "null"],
)
def test_bootstrap_issue_worktree_without_install_command_is_a_no_op(tmp_path: Path, content: str | None) -> None:
    if content is not None:
        (tmp_path / ".agents").mkdir()
        (tmp_path / ".agents" / "environment.json").write_text(content, encoding="utf-8")
    with patch("subprocess.run") as run:
        assert wf.bootstrap_issue_worktree(tmp_path) is None
    run.assert_not_called()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "Could not read"),
        ('{"install": ["uv", "sync"]}', "must be a string"),
        ('{"install": "sleep 5"}', "timed out after 1 seconds"),
    ],
)
def test_bootstrap_issue_worktree_reports_failures(tmp_path: Path, content: str, message: str) -> None:
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents" / "environment.json").write_text(content, encoding="utf-8")
    with pytest.raises(RuntimeError, match=message):
        wf.bootstrap_issue_worktree(tmp_path, timeout_sec=1)


def test_format_check_uses_the_ruff_from_the_worktree_venv(tmp_path: Path) -> None:
    repo = _repo_with_ruff(tmp_path)
    ruff = repo / ".venv" / "bin" / "ruff"
    ruff.parent.mkdir(parents=True)
    ruff.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ruff.chmod(0o755)
    (repo / "uv.lock").write_text('[[package]]\nname = "ruff"\n', encoding="utf-8")
    assert wf.detect_format_check(repo) == "ruff format --check ."


def test_fetch_open_blockers_fails_closed_on_errors() -> None:
    for result in (_completed(returncode=1, stderr="rate limited"), _completed(stdout=""), _completed(stdout="{}")):
        with patch("subprocess.run", return_value=result), pytest.raises(RuntimeError, match="blocked_by"):
            wf.fetch_open_blockers("o/r", 5)
    with (
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="gh", timeout=1)),
        pytest.raises(RuntimeError, match="blocked_by lookup failed"),
    ):
        wf.fetch_open_blockers("o/r", 5)


def test_select_ready_issue_rejects_closed_explicit_issue() -> None:
    closed = json.dumps({"number": 8, "title": "Done", "state": "CLOSED", "labels": []})
    with patch("subprocess.run", return_value=_completed(stdout=closed)):
        res = wf.select_ready_issue("o/r", issue_num=8)
    assert res["issue"] is None


def test_commit_push_and_open_pr_rejects_protected_branch_and_bad_session(tmp_path: Path) -> None:
    common: dict[str, Any] = {
        "repo_slug": "o/r",
        "issue": {"number": 1, "title": "t"},
        "base_branch": "main",
        "validated_skills": [],
        "summary_bullets": [],
    }
    good_sid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    with patch("subprocess.run") as mocked:
        with pytest.raises(RuntimeError, match="protected or base branch"):
            wf.commit_push_and_open_pr(tmp_path, branch="main", session_id=good_sid, **common)
        with pytest.raises(RuntimeError, match="Invalid session_id"):
            wf.commit_push_and_open_pr(tmp_path, branch="feat/issue-1-t", session_id="not-a-uuid", **common)
        mocked.assert_not_called()


def test_snapshot_hashes_and_write_issue_audit_ledger(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    src_file = repo / "mod.py"
    src_file.write_text("def hello() -> str:\n    return 'ok'\n", encoding="utf-8")
    hashes = wf.snapshot_file_hashes(repo, ["mod.py", "missing.py", "../outside.txt"])
    assert "mod.py" in hashes
    assert "missing.py" not in hashes
    assert "../outside.txt" not in hashes

    auditor_uuid = "11111111-2222-4333-8444-555555555555"
    ledger_path = wf.write_issue_audit_ledger(
        repo,
        issue_num=55,
        auditor_conversation_id=auditor_uuid,
        acceptance_criteria=[
            {
                "id": "AC-1",
                "description": "Adds hello()",
                "status": "IMPLEMENTED",
                "artifact": "mod.py",
                "symbols": ["hello"],
            }
        ],
        findings=[],
    )
    assert ledger_path == repo / ".infigraph" / "reviews" / "issue_55_audit.json"
    saved = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert saved["audit_phase"] == "VERIFIED_COMPLETE"
    assert saved["acceptance_criteria"][0]["artifact_sha256"] == hashes["mod.py"]

    invalid_ledger = repo / ".infigraph" / "reviews" / "issue_56_audit.json"
    with pytest.raises(RuntimeError, match="failed validation"):
        wf.write_issue_audit_ledger(
            repo,
            issue_num=56,
            auditor_conversation_id="not-a-uuid",
            acceptance_criteria=[],
            findings=[],
        )
    assert not invalid_ledger.exists()

    # Missing or empty AC status must fail validation rather than defaulting to IMPLEMENTED,
    # and must leave any prior valid ledger untouched.
    prior_content = ledger_path.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="is not IMPLEMENTED"):
        wf.write_issue_audit_ledger(
            repo,
            issue_num=55,
            auditor_conversation_id=auditor_uuid,
            acceptance_criteria=[
                {"id": "AC-1", "description": "Missing status", "artifact": "mod.py", "symbols": ["hello"]}
            ],
            findings=[],
        )
    assert ledger_path.read_text(encoding="utf-8") == prior_content
    assert list((repo / ".infigraph" / "reviews").glob("*.tmp")) == []


def test_commit_push_and_open_pr_and_formatter(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        if "check-ignore" in cmd:
            return _completed(returncode=1)
        if "rev-parse" in cmd:
            return _completed(stdout="abcdef1234567890\n")
        if "pr" in cmd and "create" in cmd:
            return _completed(stdout="https://github.com/o/r/pull/321\n")
        return _completed(stdout="ok\n")

    reviewer_sid = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
    with (
        patch("subprocess.run", side_effect=fake_run),
        patch("shutil.which", return_value="/usr/local/bin/antigravity-guard"),
    ):
        res = wf.commit_push_and_open_pr(
            tmp_path,
            repo_slug="o/r",
            issue={"number": 42, "title": "Add workflow"},
            branch="feat/issue-42-add-workflow",
            base_branch="main",
            session_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            validated_skills=["ce-code-review", "tdd"],
            summary_bullets=["Added workflow"],
            skill_sessions={"ce-code-review": reviewer_sid},
            ledger_rel=".infigraph/reviews/issue_42_audit.json",
            remaining_work=[],
            draft=True,
            post_telemetry=True,
        )

    assert res["commit_sha"] == "abcdef1234567890"
    assert res["pr_number"] == 321
    assert res["pr_url"] == "https://github.com/o/r/pull/321"
    assert res["telemetry_posted"] is True
    commit_cmd = next(c for c in recorded_cmds if "commit" in c)
    commit_msg = commit_cmd[commit_cmd.index("-m") + 1]
    assert "Closes #42" in commit_msg
    assert "Antigravity-Session-ID: aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee" in commit_msg
    validated_lines = [line for line in commit_msg.splitlines() if line.startswith("validated-by:")]
    assert len(validated_lines) == 2
    parsed = {}
    for line in validated_lines:
        m = skill_receipts._VALIDATED_BY_RE.match(line)
        assert m is not None, f"Non-canonical validated-by trailer: {line}"
        assert m.group("rtype") == "run_workflow"
        parsed[m.group("skill")] = m.group("sid")
    assert parsed == {
        "ce-code-review": reviewer_sid,
        "tdd": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
    }
    pr_cmd = next(c for c in recorded_cmds if "pr" in c and "create" in c)
    assert "--draft" in pr_cmd
    pr_body = pr_cmd[pr_cmd.index("--body") + 1]
    assert "**Issue audit ledger:** `.infigraph/reviews/issue_42_audit.json`" in pr_body
    assert "Closes #42" in pr_body

    md = wf.format_issue_implement_markdown(
        {
            "issue_number": 42,
            "title": "Add workflow",
            "status": "pr_opened",
            "branch": "feat/issue-42-add-workflow",
            "base_branch": "main",
            "pr_url": "https://github.com/o/r/pull/321",
            "commit_sha": "abcdef1234567890",
            "ledger_path": ".infigraph/reviews/issue_42_audit.json",
            "worktree_cleaned": True,
        }
    )
    assert "Issue Implementation Report (#42)" in md
    assert "https://github.com/o/r/pull/321" in md
    assert "`abcdef123456`" in md


@pytest.mark.parametrize(
    ("remaining_work", "expected", "last_item"),
    [
        (None, 1, "did not state whether the issue is complete."),
        ([f"slice {n}\nsecond line" for n in range(15)], 13, "... and 3 more"),
    ],
)
def test_commit_push_and_open_pr_partial_or_unknown_work_is_part_of(
    tmp_path: Path, remaining_work: list[str] | None, expected: int, last_item: str
) -> None:
    sent: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        sent.extend(cmd[cmd.index(flag) + 1] for flag in ("-m", "--body") if flag in cmd)
        return _completed(stdout="https://github.com/o/r/pull/1\n")

    with patch("subprocess.run", side_effect=fake_run):
        wf.commit_push_and_open_pr(
            tmp_path,
            repo_slug="o/r",
            issue={"number": 42, "title": "t"},
            branch="feat/issue-42-t",
            base_branch="main",
            session_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            validated_skills=[],
            summary_bullets=["Fixes: o/r#42", "Resolves https://github.com/o/r/issues/42"],
            remaining_work=remaining_work,
            post_telemetry=False,
        )
    commit_msg, pr_body = sent
    for text in (commit_msg, pr_body):
        assert "\nPart of #42\n" in text
        assert "- Fixes: issue o/r#42\n- Resolves issue https://github.com/o/r/issues/42\n" in text
    note = pr_body.split("(this PR does not close the issue):\n", 1)[1].strip().splitlines()
    assert len(note) == expected
    assert note[-1].endswith(last_item)


def test_commit_push_and_open_pr_skips_gitignored_ledger_in_real_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / ".gitignore").write_text(".infigraph/\n", encoding="utf-8")
    (repo / "app.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "app.py")
    _git(repo, "commit", "-m", "init")

    (repo / "app.py").write_text("def run() -> int:\n    return 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    ledger_path = wf.write_issue_audit_ledger(
        repo,
        issue_num=77,
        auditor_conversation_id="11111111-2222-4333-8444-555555555555",
        acceptance_criteria=[
            {
                "id": "AC-1",
                "description": "Updates run()",
                "status": "IMPLEMENTED",
                "artifact": "app.py",
                "symbols": ["run"],
            }
        ],
        findings=[],
    )
    ledger_rel = str(ledger_path.relative_to(repo))

    real_run = subprocess.run
    pr_bodies: list[str] = []

    def intercept_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:1] == ["git"] and "push" in cmd:
            return _completed(stdout="pushed\n")
        if cmd[:3] == ["gh", "pr", "create"]:
            pr_bodies.append(cmd[cmd.index("--body") + 1])
            return _completed(stdout="https://github.com/o/r/pull/777\n")
        return real_run(cmd, **kwargs)

    with (
        patch("subprocess.run", side_effect=intercept_run),
        patch("shutil.which", return_value=None),
    ):
        res = wf.commit_push_and_open_pr(
            repo,
            repo_slug="o/r",
            issue={"number": 77, "title": "Update run"},
            branch="feat/issue-77-update-run",
            base_branch="main",
            session_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            validated_skills=["ce-code-review"],
            summary_bullets=["Updated run()"],
            ledger_rel=ledger_rel,
            post_telemetry=True,
        )

    assert res["pr_number"] == 777
    assert res["telemetry_posted"] is False
    assert len(res["commit_sha"]) == 40
    assert ledger_path.is_file()
    assert pr_bodies and "**Issue audit ledger:**" not in pr_bodies[0]


@pytest.mark.parametrize(
    ("failing_subcmd", "expected_msg"),
    [
        ("add", "git add .infigraph/reviews/issue_42_audit.json failed"),
        ("commit", "git commit failed"),
        ("push", "git push failed"),
        ("create", "gh pr create failed"),
    ],
)
def test_commit_push_and_open_pr_fail_closed_and_telemetry_fallback(
    tmp_path: Path, failing_subcmd: str, expected_msg: str
) -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "check-ignore" in cmd:
            return _completed(returncode=1)
        if failing_subcmd in cmd:
            return _completed(returncode=1, stderr=f"{failing_subcmd} boom")
        if "rev-parse" in cmd:
            return _completed(stdout="abcdef1234567890\n")
        if "pr" in cmd and "create" in cmd:
            return _completed(stdout="https://github.com/o/r/pull/99\n")
        return _completed(stdout="ok\n")

    with (
        patch("subprocess.run", side_effect=fake_run),
        pytest.raises(RuntimeError, match=expected_msg),
    ):
        wf.commit_push_and_open_pr(
            tmp_path,
            repo_slug="o/r",
            issue={"number": 42, "title": "Test"},
            branch="feat/issue-42-test",
            base_branch="main",
            session_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            validated_skills=["tdd"],
            summary_bullets=["Changed"],
            ledger_rel=".infigraph/reviews/issue_42_audit.json",
        )


def test_commit_push_and_open_pr_telemetry_fallback_on_failure(tmp_path: Path) -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "check-ignore" in cmd:
            return _completed(returncode=1)
        if "rev-parse" in cmd:
            return _completed(stdout="abcdef1234567890\n")
        if "pr" in cmd and "create" in cmd:
            return _completed(stdout="https://github.com/o/r/pull/99\n")
        if "post" in cmd:
            return _completed(returncode=1, stderr="telemetry failed")
        return _completed(stdout="ok\n")

    with (
        patch("subprocess.run", side_effect=fake_run),
        patch("shutil.which", return_value="/usr/local/bin/antigravity-guard"),
    ):
        res = wf.commit_push_and_open_pr(
            tmp_path,
            repo_slug="o/r",
            issue={"number": 42, "title": "Test"},
            branch="feat/issue-42-test",
            base_branch="main",
            session_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            validated_skills=["tdd"],
            summary_bullets=["Changed"],
            post_telemetry=True,
        )
    assert res["pr_number"] == 99
    assert res["telemetry_posted"] is False


def test_issue_audit_corroborates_run_workflow_child_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from antigravity_guard import issue_audit

    fake_home = tmp_path / "home"
    repo = tmp_path / "repo"
    repo.mkdir()
    src_file = repo / "mod.py"
    src_file.write_text("def hello() -> str:\n    return 'ok'\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))

    wf_child = "22222222-3333-4444-8555-666666666666"
    stranger_child = "99999999-9999-4999-8999-999999999999"
    for cid in (wf_child, stranger_child):
        sub_log = (
            fake_home / ".gemini" / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        )
        sub_log.parent.mkdir(parents=True, exist_ok=True)
        sub_log.write_text('{"type":"GENERIC","content":"done"}\n', encoding="utf-8")

    parent_log = tmp_path / "transcript.jsonl"
    full_log = tmp_path / "transcript_full.jsonl"
    parent_log.write_text(
        json.dumps(
            {"type": "GENERIC", "status": "DONE", "content": "[agent: Audit]...", "truncated_fields": ["content"]}
        )
        + "\n",
        encoding="utf-8",
    )
    full_log.write_text(
        json.dumps(
            {
                "type": "GENERIC",
                "status": "DONE",
                "content": f"- [agent: Audit AC #42] done, turn 2 ({wf_child})",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    valid_ledger = wf.write_issue_audit_ledger(
        repo,
        issue_num=42,
        auditor_conversation_id=wf_child,
        acceptance_criteria=[
            {
                "id": "AC-1",
                "description": "Adds hello()",
                "status": "IMPLEMENTED",
                "artifact": "mod.py",
                "symbols": ["hello"],
            }
        ],
        findings=[],
    )
    assert (
        issue_audit.validate_audit_ledger(
            valid_ledger,
            repo,
            allow_seeded=False,
            verify_transcripts=True,
            parent_transcript=parent_log,
        )
        == []
    )

    uncorroborated_ledger = wf.write_issue_audit_ledger(
        repo,
        issue_num=43,
        auditor_conversation_id=stranger_child,
        acceptance_criteria=[
            {
                "id": "AC-1",
                "description": "Adds hello()",
                "status": "IMPLEMENTED",
                "artifact": "mod.py",
                "symbols": ["hello"],
            }
        ],
        findings=[],
    )
    errors = issue_audit.validate_audit_ledger(
        uncorroborated_ledger,
        repo,
        allow_seeded=False,
        verify_transcripts=True,
        parent_transcript=parent_log,
    )
    assert any("was not invoked by active parent transcript" in err for err in errors)
