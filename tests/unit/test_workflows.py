"""Unit tests for `antigravity_guard.workflows` and bundled `plugin/workflows/` manifests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from antigravity_guard import skill_receipts
from antigravity_guard import workflows as wf

REPO_ROOT = Path(__file__).resolve().parents[2]


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=returncode, stdout=stdout, stderr=stderr)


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
    env = skill_receipts._clean_env()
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
    for name in ("pr-triage", "pre-commit-review", "issue-readiness-audit"):
        wf_dir = REPO_ROOT / "plugin" / "workflows" / name
        manifest = json.loads((wf_dir / "workflow.json").read_text(encoding="utf-8"))
        assert manifest["name"] == name
        assert (wf_dir / manifest["entry"]).is_file()
        assert manifest["args"]["type"] == "object"

    pcr_props = json.loads((REPO_ROOT / "plugin" / "workflows" / "pre-commit-review" / "workflow.json").read_text())[
        "args"
    ]["properties"]
    assert "light_skills" in pcr_props and "heavy_skills" in pcr_props

    prt_raw = (REPO_ROOT / "plugin" / "workflows" / "pr-triage" / "workflow.json").read_text(encoding="utf-8")
    assert "tabletop" not in prt_raw and "mct" not in prt_raw
