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
    skill_md = tmp_path / ".github" / "skills" / "codebase-design" / "SKILL.md"  # not from the machine's own skills
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\nname: codebase-design\ndescription: Design modules.\n---\n", encoding="utf-8")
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
        patch.object(issue_lint, "fetch_blocked_by_via_gh", return_value={}),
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


@pytest.mark.parametrize("word", ["gate", "advisory", "strict", "required", "optional", "Gate"])
def test_governance_words_in_skill_criteria_are_not_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, word: str
) -> None:
    """Backticked enforcement words need no acceptance criterion, and alone they do not satisfy `--strict` (#116)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_required_skills(tmp_path)
    body = f"### Skill Review Criteria\n- `tdd` (`{word}` on source)\n- [ ] x\n## Blast Radius\ninfigraph\n"
    criteria = "## Acceptance Criteria\n- [ ] `tdd` done.\n- [ ] Documentation: N/A — no doc changes.\n"
    ok, msg = issue_lint.lint_issue_body(body + criteria, tmp_path, strict=True)
    assert ok, msg

    ok_alone, msg_alone = issue_lint.lint_issue_body((body + criteria).replace("`tdd`", "tests"), tmp_path, strict=True)
    assert not ok_alone
    assert "Strict mode requires at least one matched required skill" in msg_alone


def test_unknown_or_configured_skill_tokens_still_need_a_criterion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only tokens in the allowlist (discovered skills or `.github/required-skills.json`) are checked (#116)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_required_skills(tmp_path)
    body = "### Skill Review Criteria\n- `not-installed-here`, `gate`\n" + _FOOTER
    ok, msg = issue_lint.lint_issue_body(body, tmp_path)
    assert ok, msg
    assert "not-installed-here" not in msg

    rule = {"pattern": "src/**", "required_skills": ["gate"], "enforcement": "gate"}
    (tmp_path / ".github" / "required-skills.json").write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
    ok_configured, msg_configured = issue_lint.lint_issue_body(body, tmp_path)
    assert not ok_configured
    assert "missing from `## Acceptance Criteria`: gate." in msg_configured


def _write_import_style(repo: Path, style: str) -> None:
    _write_required_skills(repo)
    if style == "sys-path":
        (repo / "run.py").write_text("import sys\nsys.path.insert(0, 'lib')\nimport build as b\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "run.py"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=_clean_git_env())
    elif style != "none":
        (repo / "package.json").write_text(style, encoding="utf-8")


@pytest.mark.parametrize("style", ["{}", '{"type": "commonjs"}', "{broken", "sys-path"])
@pytest.mark.parametrize(
    "claim",
    [
        "`infigraph file-deps` reports `0 callers`.",
        "infigraph impact: zero direct callers.",
        "**0** callers per `find-refs`.",
        "No callers (file_deps).",
        "`impact` shows no other in-repo callers.",
    ],
)
def test_zero_caller_claim_needs_search_code_where_imports_are_hidden(tmp_path: Path, style: str, claim: str) -> None:
    """Import-graph commands miss `require()` and `sys.path` imports, so "0 callers" needs `search-code` (#116)."""
    _write_import_style(tmp_path, style)
    ok, msg = issue_lint.lint_issue_body(claim + _FOOTER, tmp_path)
    assert ok
    assert "Warning: Blast-radius note claims 0 callers" in msg

    ok_strict, msg_strict = issue_lint.lint_issue_body(claim + _FOOTER, tmp_path, strict=True)
    assert not ok_strict
    assert "  - Blast-radius note claims 0 callers" in msg_strict

    _, msg_cited = issue_lint.lint_issue_body(
        claim.removesuffix(".") + "; `infigraph search-code` agrees." + _FOOTER, tmp_path
    )
    assert "0 callers" not in msg_cited


@pytest.mark.parametrize(
    "mention",
    [
        "Run `infigraph search-code` to verify.",
        "Do not run `infigraph search-code`.",
        "`infigraph search-code` was not run.",
        "`infigraph search-code` did not find any callers.",
        "The result was verified without `infigraph search-code`.",
        "`infigraph search-code` will confirm this.",
        "If `infigraph search-code` confirms this, there are no callers.",
        "The documentation mentions `infigraph search-code`.",
        "\n\n## Acceptance Criteria\n- [ ] `infigraph search-code` confirms the result.\n",
        "<!-- `infigraph search-code` confirms the result -->",
        "\n```text\n`infigraph search-code` confirms the result.\n```",
    ],
)
def test_zero_caller_claim_needs_affirmative_search_code_evidence(tmp_path: Path, mention: str) -> None:
    """Only visible, affirmative evidence in the caller note satisfies the search-code requirement."""
    _write_import_style(tmp_path, "{}")
    note = f"`infigraph file-deps`: 0 callers. {mention}{_FOOTER}"
    _, msg = issue_lint.lint_issue_body(note, tmp_path)
    assert "Warning: Blast-radius note claims 0 callers" in msg


def test_each_visible_zero_caller_paragraph_needs_its_own_evidence(tmp_path: Path) -> None:
    _write_import_style(tmp_path, "{}")
    body = (
        "`infigraph file-deps`: 0 callers; `infigraph search-code` confirms no callers.\n\n"
        "`infigraph impact`: zero direct callers." + _FOOTER
    )

    ok, msg = issue_lint.lint_issue_body(body, tmp_path)
    assert ok
    assert "Warning: Blast-radius note claims 0 callers" in msg

    ok_strict, msg_strict = issue_lint.lint_issue_body(body, tmp_path, strict=True)
    assert not ok_strict
    assert "  - Blast-radius note claims 0 callers" in msg_strict


@pytest.mark.parametrize(
    "hidden_claim",
    [
        "<!-- `infigraph file-deps`: 0 callers. -->",
        "<!-- `infigraph file-deps`: 0 callers.",
        "```text\n`infigraph file-deps`: 0 callers.\n```",
        "\n    `infigraph file-deps`: 0 callers.",
    ],
)
def test_hidden_zero_caller_claims_do_not_trigger_the_guard(tmp_path: Path, hidden_claim: str) -> None:
    _write_import_style(tmp_path, "{}")
    _, msg = issue_lint.lint_issue_body(_FOOTER + "\n\n" + hidden_claim, tmp_path, strict=True)
    assert "Blast-radius note claims 0 callers" not in msg


@pytest.mark.parametrize(
    ("style", "note"),
    [
        ('{"type": "module"}', "`infigraph file-deps`: 0 callers."),
        ("none", "`infigraph file-deps`: 0 callers."),
        ("{}", "`infigraph file-deps`: 10 callers."),
        ("{}", "No impact on callers."),
        ("{}", "No impact. The change has 0 callers in the docs."),
        ("{}", "`infigraph impact`: 0 of 12 callers need changes."),
        ("{}", "`infigraph file-deps`: 12 callers. No changes to callers needed."),
        ("{}", "`infigraph file-deps`: 3 callers."),
    ],
)
def test_caller_notes_without_a_hidden_import_risk_are_accepted(tmp_path: Path, style: str, note: str) -> None:
    _write_import_style(tmp_path, style)
    ok, msg = issue_lint.lint_issue_body(note + _FOOTER, tmp_path)
    assert ok
    assert "Warning" not in msg


class _FakeGitHub:
    """In-memory issues and blocked_by edges behind `github.subprocess.run`; never calls the network."""

    def __init__(self, bodies: dict[int, str], edges: dict[int, list[int]] | None = None) -> None:
        self.bodies = bodies
        self.edges = edges or {}
        self.closed: set[int] = set()
        self.pull_requests: set[int] = set()
        self.moved: set[int] = set()
        self.edges_readable = True
        self.writes: list[tuple[int, int]] = []
        self.commands: list[list[str]] = []

    def issue(self, num: int) -> dict[str, object]:
        repo = "o/elsewhere" if num in self.moved else "O/R"
        found: dict[str, object] = {
            "id": num + 1000,
            "number": num,
            "state": "closed" if num in self.closed else "open",
            "repository_url": f"https://api.github.com/repos/{repo}",
        }
        if num in self.pull_requests:
            found["pull_request"] = {"url": "x"}
        return found

    def run(self, cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "gh"
        self.commands.append(cmd)
        payload = self._view(cmd) if cmd[1:3] == ["issue", "view"] else self._api(cmd)
        return subprocess.CompletedProcess(cmd, 1 if payload is None else 0, json.dumps(payload), "HTTP 404")

    def _view(self, cmd: list[str]) -> object:
        return {"title": "T", "body": self.bodies[int(cmd[3])] + _FOOTER, "labels": []}

    def _api(self, cmd: list[str]) -> object:
        endpoint = next(arg for arg in cmd if arg.startswith("repos/")).split("?")[0].split("/")
        assert endpoint[1:3] == ["o", "r"]
        num = int(endpoint[4])
        if "POST" in cmd:
            blocker = int(cmd[-1].removeprefix("issue_id=")) - 1000
            self.writes.append((num, blocker))
            self.edges.setdefault(num, []).append(blocker)
            return self.issue(num)
        if endpoint[-1] == "blocked_by":
            return [self.issue(n) for n in self.edges.get(num, [])] if self.edges_readable else None
        return self.issue(num) if num < 900 else None


def _lint_with(fake: _FakeGitHub, repo: Path, num: int = 5, *, sync: bool = True) -> tuple[bool, str]:
    _write_required_skills(repo)
    with (
        patch.object(github, "run_gh", side_effect=lambda args, **kw: fake.run(["gh", *args], **kw)),
        patch.object(issue_lint, "get_repo_owner_and_name", return_value=("o", "r")),
    ):
        return issue_lint.lint_issue(repo, issue_num=num, sync_blockers=sync)


def test_sync_blockers_creates_only_missing_edges_and_is_idempotent(tmp_path: Path) -> None:
    """Missing `## Blocked by` edges are created with the database ID before validation, once (#116)."""
    body = "Mentions #77.\n## Blocked by\n- #6\n- o/r#7\n- https://github.com/O/r/issues/8\n"
    fake = _FakeGitHub({5: body}, {5: [6]})
    ok, msg = _lint_with(fake, tmp_path)
    assert ok, msg
    assert fake.writes == [(5, 7), (5, 8)]
    assert "Created native blocked_by edge(s): #7, #8." in msg

    ok_again, msg_again = _lint_with(fake, tmp_path)
    assert ok_again
    assert len(fake.writes) == 2
    assert "Created" not in msg_again


def test_lint_never_writes_without_the_flag(tmp_path: Path) -> None:
    fake = _FakeGitHub({5: "## Blocked by\n- #6\n"})
    ok, msg = _lint_with(fake, tmp_path, sync=False)
    assert not ok
    assert "missing from GitHub blocked_by edges" in msg
    assert fake.writes == []
    assert not any("POST" in cmd for cmd in fake.commands)


@pytest.mark.parametrize(
    "ref",
    [
        "#5",
        "other/repo#9",
        "https://github.com/other/repo/issues/9",
        "[#9](https://github.com/other/repo/issues/9)",
        "<!-- for example #9 -->",
        "<!-- never closed #9",
        "repo#9",
    ],
)
def test_sync_blockers_skips_references_outside_this_repository(tmp_path: Path, ref: str) -> None:
    """A reference that may not name another issue here is reported, never linked (#116)."""
    fake = _FakeGitHub({5: f"## Blocked by\n- {ref}\n"})
    ok, msg = _lint_with(fake, tmp_path)
    assert not ok
    assert fake.writes == []
    assert "`--sync-blockers` skipped #" in msg


@pytest.mark.parametrize(
    "body",
    [
        "<!--\n## Blocked by\n- #9 (example)\n-->\n## Blocked by\n- #7\n",
        "```md\n## Blocked by\n- #9\n```\n## Blocked by\n- #7\n",
        "- ~~~md\n  ## Blocked by\n  - #9\n  ~~~\n## Blocked by\n- #7\n",
        "````md\n```\n## Blocked by\n- #9\n```\n````\n## Blocked by\n- #7\n",
        "Use `<!--` to start a comment.\n## Blocked by\n- #7\n",
        "```md\n<!--\n```\n## Blocked by\n- #7\n",
        "## Blocked by\n<!--\n## Notes\n-->\n- #7\n",
    ],
)
def test_sync_blockers_reads_only_the_section_that_a_reader_sees(tmp_path: Path, body: str) -> None:
    """A `## Blocked by` heading in an HTML comment or a fenced block is an example, not the section (#116)."""
    fake = _FakeGitHub({5: body})
    ok, msg = _lint_with(fake, tmp_path)
    assert ok, msg
    assert fake.writes == [(5, 7)]


@pytest.mark.parametrize(
    "example",
    [
        "\n    #9\n",
        "\n\t#9\n",
        "\n1. ```md\n   - #9\n   ```\n",
        "\n> ```md\n> - #9\n> ```\n",
    ],
)
def test_sync_blockers_ignores_indented_and_container_fenced_examples(tmp_path: Path, example: str) -> None:
    fake = _FakeGitHub({5: f"## Blocked by\n{example}- #7\n"})
    ok, msg = _lint_with(fake, tmp_path)
    assert ok, msg
    assert fake.writes == [(5, 7)]


def test_sync_blockers_ignores_unclosed_fenced_code_to_end_of_body(tmp_path: Path) -> None:
    fake = _FakeGitHub({5: "## Blocked by\n- #7\n\n```md\n- #9\n"})
    ok, msg = _lint_with(fake, tmp_path)
    assert ok, msg
    assert fake.writes == [(5, 7)]


def test_sync_blockers_preserves_nested_list_references(tmp_path: Path) -> None:
    fake = _FakeGitHub({5: "## Blocked by\n- #6\n  - #7\n"})
    ok, msg = _lint_with(fake, tmp_path)
    assert ok, msg
    assert fake.writes == [(5, 6), (5, 7)]


def test_commented_example_section_lists_no_blockers(tmp_path: Path) -> None:
    fake = _FakeGitHub({5: "<!--\n## Blocked by\n- #9 (example)\n-->\n## Blocked by\nNone\n"})
    ok, msg = _lint_with(fake, tmp_path)
    assert ok, msg
    assert fake.writes == []


def test_sync_blockers_writes_to_the_repository_of_the_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`GITHUB_REPOSITORY` does not redirect the reads and writes away from the origin of `--cwd` (#116)."""
    fake = _FakeGitHub({5: "## Blocked by\n- #7\n"})
    _write_required_skills(tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=_clean_git_env())
    origin = ["remote", "add", "origin", "https://github.com/o/r.git"]
    subprocess.run(["git", "-C", str(tmp_path), *origin], check=True, env=_clean_git_env())
    monkeypatch.setenv("GITHUB_REPOSITORY", "other/repo")
    with patch.object(github, "run_gh", side_effect=lambda args, **kw: fake.run(["gh", *args], **kw)):
        ok, msg = issue_lint.lint_issue(tmp_path, issue_num=5, sync_blockers=True)
    assert ok, msg
    assert fake.writes == [(5, 7)]


@pytest.mark.parametrize(
    ("kind", "blocker", "reason"),
    [
        ("pull_requests", 9, "#9 is a pull request"),
        ("moved", 9, "#9 is not in o/r"),
        ("", 901, "HTTP 404"),
    ],
)
def test_sync_blockers_reports_blockers_it_cannot_link(tmp_path: Path, kind: str, blocker: int, reason: str) -> None:
    """One bad reference fails the lint and does not stop the other edges (#116)."""
    fake = _FakeGitHub({5: f"## Blocked by\n- #{blocker}\n- #6\n"})
    if kind:
        getattr(fake, kind).add(blocker)
    ok, msg = _lint_with(fake, tmp_path)
    assert not ok
    assert fake.writes == [(5, 6)]
    assert reason in msg
    assert "Created native blocked_by edge(s): #6." in msg


def test_sync_blockers_writes_nothing_when_existing_edges_are_unreadable(tmp_path: Path) -> None:
    fake = _FakeGitHub({5: "## Blocked by\n- #6\n"})
    fake.edges_readable = False
    ok, msg = _lint_with(fake, tmp_path)
    assert not ok
    assert "could not read the existing blocked_by edges" in msg
    assert fake.writes == []


def test_sync_blockers_accepts_an_issue_without_blockers(tmp_path: Path) -> None:
    fake = _FakeGitHub({5: "## Blocked by\nNone\n"})
    ok, msg = _lint_with(fake, tmp_path)
    assert ok, msg
    assert fake.writes == []


def test_sync_blockers_rejects_a_local_file(tmp_path: Path) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text("## Blocked by\n- #6\n", encoding="utf-8")
    ok, msg = issue_lint.lint_issue(tmp_path, file_path=draft, sync_blockers=True)
    assert not ok
    assert "`--sync-blockers` needs a published issue" in msg


def test_closed_blocker_is_a_warning(tmp_path: Path) -> None:
    """A closed native blocker does not fail the lint, but it is reported (#116)."""
    fake = _FakeGitHub({5: "## Blocked by\n- #6\n- #7\n"}, {5: [6, 7]})
    fake.closed = {6}
    ok, msg = _lint_with(fake, tmp_path, sync=False)
    assert ok, msg
    assert "Warning: blocker(s) already closed: #6." in msg


def test_repository_is_resolved_from_cwd_option(tmp_path: Path) -> None:
    """Edges are read from and written to the repository in `--cwd`, not the process directory (#116)."""
    fake = _FakeGitHub({5: "## Blocked by\n- #6\n"})
    _write_required_skills(tmp_path)
    with (
        patch.object(github, "run_gh", side_effect=lambda args, **kw: fake.run(["gh", *args], **kw)),
        patch.object(issue_lint, "get_repo_owner_and_name", return_value=("o", "r")) as resolve,
    ):
        issue_lint.lint_issue(tmp_path, issue_num=5, sync_blockers=True)
        assert resolve.call_args.kwargs["cwd"] == str(tmp_path.resolve())
        with patch.object(issue_lint, "fetch_all_ready_issue_numbers", return_value=[5]) as list_ready:
            issue_lint.lint_issues_batch(tmp_path, all_ready=True, sync_blockers=True)
    assert list_ready.call_args.args[1] == "o/r"
    view = next(cmd for cmd in fake.commands if cmd[1:3] == ["issue", "view"])
    assert view[-2:] == ["-R", "o/r"]
