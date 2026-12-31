"""Unit tests for Pre-ready-for-agent issue governance (`antigravity-guard lint-issue`, #14)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from antigravity_guard import github, issue_lint
from tests.conftest import _clean_git_env


def _write_required_skills(repo: Path) -> None:
    cfg = repo / ".github" / "required-skills.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps(
            {
                "rules": [
                    {"pattern": "src/**/*.py", "required_skills": ["tdd", "code-review"], "enforcement": "gate"},
                    {"pattern": "README.md", "required_skills": ["writing-for-agents"], "enforcement": "advisory"},
                ]
            }
        ),
        encoding="utf-8",
    )


def test_lint_issue_passes_through_for_non_opted_in_repo(tmp_path: Path) -> None:
    """Repositories without `.github/required-skills.json` or `.infigraph/` pass through."""
    issue_md = tmp_path / "issue.md"
    issue_md.write_text("Minimal issue without sections\n", encoding="utf-8")
    ok, msg = issue_lint.lint_issue(tmp_path, file_path=issue_md)
    assert ok, msg
    assert "not opted in" in msg.lower()


def test_lint_issue_fails_when_blast_radius_skills_or_docs_missing(tmp_path: Path) -> None:
    """Opted-in repo fails closed when blast-radius, matched skills, or doc criteria are missing."""
    _write_required_skills(tmp_path)
    issue_md = tmp_path / "issue.md"
    issue_md.write_text("Modify `src/app/handler.py` to fix bug.\n", encoding="utf-8")

    ok, msg = issue_lint.lint_issue(tmp_path, file_path=issue_md)
    assert not ok
    assert "blast-radius" in msg.lower()
    assert "code-review" in msg
    assert "tdd" in msg
    assert "documentation" in msg.lower()


def test_lint_issue_passes_when_all_governance_criteria_present(tmp_path: Path) -> None:
    """Issue with infigraph blast-radius, matched skills (including advisory), and doc criteria passes."""
    _write_required_skills(tmp_path)
    issue_md = tmp_path / "issue.md"
    issue_md.write_text(
        "## Blast Radius (infigraph)\n"
        "- `src/app/handler.py` and `README.md` checked via `infigraph file-deps`.\n\n"
        "## Acceptance Criteria\n"
        "- [ ] Skill reviews completed: `tdd`, `code-review`, `writing-for-agents`.\n"
        "- [ ] Documentation: N/A — no doc changes beyond README.md.\n",
        encoding="utf-8",
    )
    ok, msg = issue_lint.lint_issue(tmp_path, file_path=issue_md)
    assert ok, msg


def test_lint_issue_cli_fetches_via_gh_and_exits_one_on_failure(tmp_path: Path) -> None:
    """CLI `lint-issue --file` exits 0 on valid issue and 1 on incomplete issue."""
    _write_required_skills(tmp_path)
    bad_md = tmp_path / "bad.md"
    bad_md.write_text("Touch `src/core.py` only.\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "antigravity_guard.cli", "lint-issue", "--cwd", str(tmp_path), "--file", str(bad_md)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=_clean_git_env(),
    )
    assert proc.returncode == 1
    assert "Pre-ready-for-agent lint failed" in proc.stderr

    gh_payload = {
        "title": "feat: update handler",
        "body": "Blast radius checked with infigraph for `src/core.py`.\nSkills: tdd, code-review.\nDocumentation: README.md updated.",
        "labels": [{"name": "ready-for-agent"}],
    }
    with patch(
        "antigravity_guard.github.subprocess.run",
        return_value=MagicMock(returncode=0, stdout=json.dumps(gh_payload), stderr=""),
    ):
        ok, msg = issue_lint.lint_issue(tmp_path, issue_num=14)
    assert ok, msg


def test_lint_issue_skill_ac_parity_and_hitl_strictness(tmp_path: Path) -> None:
    """Enforces `### Skill Review Criteria` parity in ACs and HITL-vs-ready-for-agent checks (#24)."""
    _write_required_skills(tmp_path)
    missing_ac = (
        "## Blast Radius (infigraph)\nChecked.\n\n"
        "### Skill Review Criteria\n- `codebase-design`, `tdd`\n\n"
        "## Acceptance Criteria\n- [ ] `tdd` done.\n- [ ] Documentation: N/A — no doc changes.\n"
    )
    ok, msg = issue_lint.lint_issue_body(missing_ac, tmp_path)
    assert not ok
    assert "codebase-design" in msg

    hitl_body = (
        "## Blast Radius (infigraph)\nChecked `src/app/handler.py`.\n\n"
        "Requires manual human curation and private Google Drive upload.\n\n"
        "## Acceptance Criteria\n"
        "- [ ] Skill reviews: `tdd`, `code-review`.\n"
        "- [ ] Documentation: N/A — no doc changes.\n"
    )
    ok_warn, msg_warn = issue_lint.lint_issue_body(hitl_body, tmp_path, labels=["ready-for-agent"], strict=False)
    assert ok_warn
    assert "Warning:" in msg_warn

    ok_strict, msg_strict = issue_lint.lint_issue_body(hitl_body, tmp_path, labels=["ready-for-agent"], strict=True)
    assert not ok_strict
    assert "HITL" in msg_strict

    ok_override, msg_override = issue_lint.lint_issue_body(
        hitl_body + "\n<!-- lint-issue: allow-hitl -->\n", tmp_path, labels=["ready-for-agent"], strict=True
    )
    assert ok_override, msg_override


def test_lint_issue_blocked_by_dag_and_batch_mode(tmp_path: Path) -> None:
    """Validates blocked_by consistency, cycle detection, and parallel batch linting (#24, #25)."""
    _write_required_skills(tmp_path)
    assert issue_lint.parse_issue_spec("10, 12..14") == [10, 12, 13, 14]

    issue_10 = {
        "title": "Issue 10",
        "body": "## Blocked by\n- #11\n## Blast Radius\ninfigraph\n## Acceptance Criteria\n- [ ] Documentation: N/A — no doc changes.\n",
        "labels": [{"name": "ready-for-agent"}],
    }
    issue_11 = {
        "title": "Issue 11",
        "body": "## Blocked by\n- #10\n## Blast Radius\ninfigraph\n## Acceptance Criteria\n- [ ] Documentation: N/A — no doc changes.\n",
        "labels": [{"name": "ready-for-agent"}],
    }

    def _fake_run(cmd: list[str], **_kwargs: object) -> MagicMock:
        joined = " ".join(cmd)
        if "issue view 10" in joined:
            return MagicMock(returncode=0, stdout=json.dumps(issue_10), stderr="")
        if "issue view 11" in joined:
            return MagicMock(returncode=0, stdout=json.dumps(issue_11), stderr="")
        if "issues/10/dependencies/blocked_by" in joined:
            return MagicMock(returncode=0, stdout=json.dumps([{"number": 11}]), stderr="")
        if "issues/11/dependencies/blocked_by" in joined:
            return MagicMock(returncode=0, stdout=json.dumps([{"number": 10}]), stderr="")
        if "issue list" in joined:
            return MagicMock(returncode=0, stdout=json.dumps([]), stderr="")
        return MagicMock(returncode=1, stdout="", stderr="not found")

    with (
        patch("antigravity_guard.github.subprocess.run", side_effect=_fake_run),
        patch("antigravity_guard.issue_lint.get_repo_owner_and_name", return_value=("o", "r")),
    ):
        # Batch with cycle 10 <-> 11 fails closed and stays ordered
        ok_batch, batch = issue_lint.lint_issues_batch(tmp_path, issue_nums=[11, 10])
        assert not ok_batch
        assert [r["issue"] for r in batch["results"]] == [10, 11]
        assert batch["cycle_errors"]

        # Partial failure (404 on #99) fails closed while returning #10
        ok_partial, partial = issue_lint.lint_issues_batch(tmp_path, issue_nums=[10, 99])
        assert not ok_partial
        assert [r["issue"] for r in partial["results"]] == [10, 99]
        assert partial["results"][1]["passed"] is False

        # --all-ready with 0 matches exits cleanly (ok=True)
        ok_empty, empty = issue_lint.lint_issues_batch(tmp_path, all_ready=True)
        assert ok_empty
        assert empty["results"] == []

        # Single issue cycle detection via bounded BFS
        ok_single, msg_single = issue_lint.lint_issue(tmp_path, issue_num=10)
        assert not ok_single
        assert "cycle" in msg_single.lower()

        # In-process CLI coverage for --issues, --json, invalid spec, and --all-ready
        import argparse

        from antigravity_guard import cli

        assert (
            cli._run_lint_issue(
                argparse.Namespace(
                    cwd=tmp_path,
                    issue=None,
                    issues="10,11",
                    all_ready=False,
                    file=None,
                    repo=None,
                    strict=False,
                    as_json=True,
                )
            )
            == 1
        )
        assert (
            cli._run_lint_issue(
                argparse.Namespace(
                    cwd=tmp_path,
                    issue=None,
                    issues="bad..spec",
                    all_ready=False,
                    file=None,
                    repo=None,
                    strict=False,
                    as_json=False,
                )
            )
            == 1
        )
        assert (
            cli._run_lint_issue(
                argparse.Namespace(
                    cwd=tmp_path,
                    issue=None,
                    issues=None,
                    all_ready=True,
                    file=None,
                    repo=None,
                    strict=False,
                    as_json=False,
                )
            )
            == 0
        )
        assert (
            cli._run_lint_issue(
                argparse.Namespace(
                    cwd=tmp_path,
                    issue=10,
                    issues=None,
                    all_ready=False,
                    file=None,
                    repo=None,
                    strict=False,
                    as_json=True,
                )
            )
            == 1
        )


def test_lint_issue_blocked_by_mismatch_and_all_ready_list(tmp_path: Path) -> None:
    """Detects markdown vs GitHub blocked_by mismatches and lists ready issues (#24, #25)."""
    _write_required_skills(tmp_path)
    issue_20 = {
        "title": "Issue 20",
        "body": "## Blocked by\n- #21\n## Blast Radius\ninfigraph\n## Acceptance Criteria\n- [ ] Documentation: N/A — no doc changes.\n",
        "labels": [{"name": "ready-for-agent"}],
    }

    def _fake_run(cmd: list[str], **_kwargs: object) -> MagicMock:
        joined = " ".join(cmd)
        if "issue view 20" in joined:
            return MagicMock(returncode=0, stdout=json.dumps(issue_20), stderr="")
        if "issues/20/dependencies/blocked_by" in joined:
            return MagicMock(returncode=0, stdout=json.dumps([{"number": 22}]), stderr="")
        if "issue list" in joined:
            return MagicMock(
                returncode=0,
                stdout=json.dumps([{"number": 20, "labels": [{"name": "ready-for-agent"}]}]),
                stderr="",
            )
        return MagicMock(returncode=0, stdout="[]", stderr="")

    with patch("antigravity_guard.github.subprocess.run", side_effect=_fake_run):
        ok, msg = issue_lint.lint_issue(tmp_path, issue_num=20, repo="o/r")
        assert not ok
        assert "missing from `## Blocked by`" in msg
        assert "missing from GitHub blocked_by" in msg
        assert github.fetch_all_ready_issue_numbers(tmp_path, "o/r") == [20]


def test_lint_issue_strict_fails_when_ac_section_or_checklist_missing(tmp_path: Path) -> None:
    """`--strict` fails closed when `## Acceptance Criteria` or `- [ ]` checklist items are missing (#114)."""
    _write_required_skills(tmp_path)
    no_ac_body = (
        "## Blast Radius\ninfigraph\n### Skill Review Criteria\n- `tdd`\nDocumentation: N/A — no doc changes.\n"
    )
    ok_non_strict, _ = issue_lint.lint_issue_body(no_ac_body, tmp_path, strict=False)
    assert not ok_non_strict  # _check_skill_ac_parity catches missing AC when Skill Review Criteria is present

    vacuous_no_ac = "## Blast Radius\ninfigraph\nDocumentation: N/A — no doc changes.\n"
    ok_nonstrict_vacuous, _ = issue_lint.lint_issue_body(vacuous_no_ac, tmp_path, strict=False)
    assert ok_nonstrict_vacuous

    ok_strict, msg_strict = issue_lint.lint_issue_body(vacuous_no_ac, tmp_path, strict=True)
    assert not ok_strict
    assert "Acceptance Criteria" in msg_strict
    assert "- [ ]" in msg_strict

    empty_ac_body = (
        "## Blast Radius\ninfigraph\n"
        "## Acceptance Criteria\n"
        "Prose without any checklist item. Documentation: N/A — no doc changes.\n"
    )
    ok_empty_ac, msg_empty_ac = issue_lint.lint_issue_body(empty_ac_body, tmp_path, strict=True)
    assert not ok_empty_ac
    assert "- [ ]" in msg_empty_ac


def test_lint_issue_strict_fails_on_vacuous_skill_match(tmp_path: Path) -> None:
    """`--strict` fails closed when no required skills match and `### Skill Review Criteria` is absent (#114)."""
    _write_required_skills(tmp_path)
    vacuous_body = "## Blast Radius\ninfigraph\n## Acceptance Criteria\n- [ ] Documentation: N/A — no doc changes.\n"
    ok_non_strict, _ = issue_lint.lint_issue_body(vacuous_body, tmp_path, strict=False)
    assert ok_non_strict

    ok_strict, msg_strict = issue_lint.lint_issue_body(vacuous_body, tmp_path, strict=True)
    assert not ok_strict
    assert "ready-for-human" in msg_strict
    assert "Skill Review Criteria" in msg_strict


def test_lint_issue_strict_passes_for_valid_issues(tmp_path: Path) -> None:
    """Valid `ready-for-agent` issues with ACs and matched skills or explicit Skill Review Criteria pass `--strict` (#114)."""
    _write_required_skills(tmp_path)
    with_matched_paths = (
        "## Blast Radius\ninfigraph checked `src/app/handler.py`.\n"
        "## Acceptance Criteria\n"
        "- [ ] Skill reviews: `tdd`, `code-review`.\n"
        "- [ ] Documentation: N/A — no doc changes.\n"
    )
    ok_paths, msg_paths = issue_lint.lint_issue_body(with_matched_paths, tmp_path, strict=True)
    assert ok_paths, msg_paths

    with_explicit_criteria = (
        "## Blast Radius\ninfigraph\n"
        "### Skill Review Criteria\n- `tdd`\n"
        "## Acceptance Criteria\n"
        "- [ ] Complete `tdd` review.\n"
        "- [ ] Documentation: N/A — no doc changes.\n"
    )
    ok_explicit, msg_explicit = issue_lint.lint_issue_body(with_explicit_criteria, tmp_path, strict=True)
    assert ok_explicit, msg_explicit

    empty_skill_criteria = (
        "## Blast Radius\ninfigraph\n"
        "### Skill Review Criteria\nNone\n"
        "## Acceptance Criteria\n"
        "- [ ] Documentation: N/A — no doc changes.\n"
    )
    ok_empty_criteria, msg_empty_criteria = issue_lint.lint_issue_body(empty_skill_criteria, tmp_path, strict=True)
    assert not ok_empty_criteria
    assert "Skill Review Criteria" in msg_empty_criteria

    ok_human, msg_human = issue_lint.lint_issue_body(
        empty_skill_criteria, tmp_path, labels=["ready-for-human"], strict=True
    )
    assert ok_human, msg_human


def test_github_issue_adapter_fails_closed(tmp_path: Path) -> None:
    """TimeoutExpired, OSError, malformed JSON, and non-zero exits fail closed in github.py (#92)."""
    import subprocess as _subprocess

    import pytest

    for side_effect in (
        _subprocess.TimeoutExpired(cmd=["gh"], timeout=15),
        OSError("gh not found"),
        MagicMock(returncode=1, stdout="", stderr="boom"),
        MagicMock(returncode=0, stdout="{not-json", stderr=""),
    ):
        with (
            patch("antigravity_guard.github.subprocess.run", side_effect=side_effect)
            if isinstance(side_effect, Exception)
            else patch("antigravity_guard.github.subprocess.run", return_value=side_effect)
        ):
            with pytest.raises(RuntimeError):
                github.fetch_issue_via_gh(1, tmp_path, "o/r")
            with pytest.raises(RuntimeError):
                github.fetch_all_ready_issue_numbers(tmp_path, "o/r")
            assert github.fetch_blocked_by_via_gh(1, tmp_path, "o/r") is None


def test_lint_issues_batch_all_ready_non_empty_uses_github_adapter(tmp_path: Path) -> None:
    """Positive test: lint_issues_batch(all_ready=True) lints issues returned by github.fetch_all_ready_issue_numbers."""
    valid_body = "## Acceptance criteria\n- [ ] done\n## Blocked by\nNone\n"
    with (
        patch.object(issue_lint, "fetch_all_ready_issue_numbers", return_value=[20]),
        patch.object(
            issue_lint, "fetch_issue_via_gh", return_value={"title": "Ready", "body": valid_body, "labels": []}
        ),
        patch.object(issue_lint, "fetch_blocked_by_via_gh", return_value=set()),
    ):
        ok, results = issue_lint.lint_issues_batch(tmp_path, all_ready=True)
    assert ok
    assert results["results"][0]["issue"] == 20


def test_github_gh_adapter_enforces_timeout_15_and_strips_git_hook_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive test: github.run_gh_json passes timeout=15 and strips _GIT_HOOK_ENV_VARS."""
    monkeypatch.setenv("GIT_DIR", "/tmp/fake-git-dir")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/fake-work-tree")
    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        captured["timeout"] = kwargs.get("timeout")
        captured["env"] = kwargs.get("env")
        return SimpleNamespace(returncode=0, stdout='{"title": "T", "body": "", "labels": []}', stderr="")

    with patch.object(github.subprocess, "run", side_effect=fake_run):
        data = github.fetch_issue_via_gh(1, tmp_path)

    assert data["title"] == "T"
    assert captured["timeout"] == 15
    env = captured["env"]
    assert isinstance(env, dict)
    assert "GIT_DIR" not in env
    assert "GIT_WORK_TREE" not in env


_FOOTER = "\n## Blast Radius\ninfigraph checked.\n## Acceptance Criteria\n- [ ] Documentation: N/A — no doc changes.\n"
_SRC_SKILLS = ("tdd", "code-review")


def _missing_skills(repo: Path, body: str) -> set[str]:
    """Skills that `lint_issue_body` reports as missing for `body`, which names no skill itself."""
    _write_required_skills(repo)
    _, msg = issue_lint.lint_issue_body(body + _FOOTER, repo)
    return {skill for skill in (*_SRC_SKILLS, "writing-for-agents") if skill in msg}


@pytest.mark.parametrize(
    "heading", ["## Reference-only paths", "### reference only paths:", "###### Reference-Only Paths"]
)
def test_reference_only_section_requires_no_skill_criteria(tmp_path: Path, heading: str) -> None:
    """A docs ticket can cite source files as context without their skill criteria (#58)."""
    body = f"Write the ADR.\n\n{heading}\n- `src/app/handler.py`\n- src/app/other.py\n"
    assert _missing_skills(tmp_path, body) == set()
    assert _missing_skills(tmp_path, body.replace("\n", "\r\n")) == set()


@pytest.mark.parametrize(
    "body",
    [
        "Change `src/app/handler.py`.",
        "Change src/app/handler.py now.",
        # Context wording and near-miss headings do not declare anything.
        "For context only, see `src/app/handler.py` (read-only).",
        "## Context\n- `src/app/handler.py`",
        "## Reference-only paths and targets\n- `src/app/handler.py`",
        # A second mention outside the section wins.
        "### Reference-only paths\n- `src/app/handler.py`\n### Plan\nEdit `src/app/handler.py`.",
        # The section ends at the next heading or horizontal rule and at a checklist item.
        "### Reference-only paths\n- `docs/a.md`\n\n---\nEdit `src/app/handler.py`.",
        "### Reference-only paths\n- `docs/a.md`\n1. [ ] Refactor `src/app/handler.py`",
        "### Reference-only paths\n- `docs/a.md`\n#### Targets\n- `src/app/handler.py`",
        "### Reference-only paths\n- `docs/a.md`\n- [ ] Refactor\n  `src/app/handler.py`",
        # A heading inside a code fence is an example, and an unclosed fence hides nothing after a heading.
        "```md\n### Reference-only paths\n```\n- `src/app/handler.py`",
        "````md\n```\n### Reference-only paths\n```\n- `src/app/handler.py`\n````",
        "### Reference-only paths\n```\nx\n## Plan\n- `src/app/handler.py`",
        "### Reference-only paths\n- `docs/a.md`\n\n ## Plan\nEdit `src/app/handler.py`.",
        "<!--\n### Reference-only paths\nList context files.\n-->\nEdit `src/app/handler.py`.",
        "<!--\n### Reference-only paths\n- `src/app/handler.py`\n-->",
        "<!-- never closed\n### Reference-only paths\n- `src/app/handler.py`",
    ],
)
def test_undeclared_or_ambiguous_source_paths_still_require_skills(tmp_path: Path, body: str) -> None:
    """Every path without an unambiguous reference-only declaration enforces the matching rules (#58)."""
    assert _missing_skills(tmp_path, body) == set(_SRC_SKILLS)


def test_double_quoted_literal_is_not_a_referenced_path(tmp_path: Path) -> None:
    """Only a path that is the whole quoted literal is skipped, and only where it is quoted (#58)."""
    assert _missing_skills(tmp_path, 'Use the fixtures "README.md" and `{"pattern": "src/a.py"}`.') == set()
    assert _missing_skills(tmp_path, 'Set "README.md" in the fixture, then edit `README.md`.') == {"writing-for-agents"}
    assert _missing_skills(tmp_path, 'Rename the "old name" in src/a.py to "new name".') == set(_SRC_SKILLS)
    assert _missing_skills(tmp_path, 'Do "edit src/a.py today".') == set(_SRC_SKILLS)


def _write_test_rule(repo: Path) -> None:
    (repo / ".github").mkdir()
    rule = {"pattern": "tests/**/*.py", "required_skills": ["tdd"], "enforcement": "gate"}
    (repo / ".github" / "required-skills.json").write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_release.py").write_text("", encoding="utf-8")


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/test_release.py",
        "uv run --locked pytest -q tests/test_release.py::test_tag",
        "python -m pytest tests/test_release.py -k tag",
    ],
)
def test_existing_test_that_is_only_run_requires_no_skill_criteria(tmp_path: Path, command: str) -> None:
    """A verification command does not make an existing test file a deliverable (#58, seen in #162)."""
    _write_test_rule(tmp_path)
    ok, msg = issue_lint.lint_issue_body(f"Bind the variable.\n- [ ] `{command}` passes.\n{_FOOTER}", tmp_path)
    assert ok, msg


@pytest.mark.parametrize(
    "body",
    [
        "`pytest tests/test_new.py` passes.",  # must be created first
        "`pytest tests/test_release.py` passes. Then see `tests/test_release.py`.",
        "Add a regression case, then run `pytest tests/test_release.py`.",
        "- [ ] Extend the unit tests.\n- [ ] `pytest tests/test_release.py` passes.",
        "**Negative test:** a bad tag fails.\n`pytest tests/test_release.py` passes.",
        *(
            f"- [ ] {line}\n- [ ] `pytest tests/test_release.py` passes."
            for line in (
                "Rewrite the tag tests.",
                "Replace the flaky test.",
                "Introduce a test for a bad tag.",
                "This needs a test for a bad tag.",
                "Add coverage for a bad tag.",
                "Add a case to `test_tag`.",
                "Move the tag tests.",
            )
        ),
        "`pytest --snapshot-update tests/test_release.py` passes.",
        "`pytest --junitxml tests/test_release.py` passes.",
        "`pytest --junitxml=tests/test_release.py` passes.",
        "`pytest --junit-xml=tests/test_release.py` passes.",
        "`pytest --log-file tests/test_release.py` passes.",
        "`pytest --log-file=tests/test_release.py` passes.",
        "`pytest --result-log tests/test_release.py` passes.",
        "`pytest --basetemp tests/test_release.py` passes.",
        "`pytest -q > tests/test_release.py`",
        "`pytest -q; rm tests/test_release.py`",
        "`ruff format tests/test_release.py` is clean.",
        "Run pytest tests/test_release.py by hand.",
        "```bash\npytest tests/test_release.py\n```",
    ],
)
def test_test_path_that_could_change_still_requires_skills(tmp_path: Path, body: str) -> None:
    """`pytest` arguments stay deliverables whenever the issue could edit them (#58)."""
    _write_test_rule(tmp_path)
    ok, msg = issue_lint.lint_issue_body(body + "\n" + _FOOTER, tmp_path)
    assert not ok
    assert "required skill(s): tdd" in msg


def test_reference_only_paths_are_still_checked_for_existence(tmp_path: Path) -> None:
    """The readiness audit keeps reporting a cited file that does not exist (#58)."""
    from antigravity_guard import workflows

    checked = workflows.check_issue_referenced_paths(tmp_path, "### Reference-only paths\n- `src/gone.py`\n")
    assert checked["missing"] == ["src/gone.py"]


def test_strict_file_lint_rejects_draft_that_only_cites_reference_paths(tmp_path: Path) -> None:
    """Moving every path to the reference-only section cannot satisfy `--strict` vacuously (#58)."""
    _write_required_skills(tmp_path)
    draft = tmp_path / "draft.md"
    draft.write_text("### Reference-only paths\n- `src/app/handler.py`\n" + _FOOTER, encoding="utf-8")
    ok, msg = issue_lint.lint_issue(tmp_path, file_path=draft, strict=True)
    assert not ok
    assert "Strict mode requires at least one matched required skill" in msg
