"""#41: opt-in trusted-base Enforcement Gate verification for `.github/required-skills.json`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import antigravity_guard.cli as cli
from antigravity_guard import skill_receipts
from antigravity_guard.skill_receipts import verify_skills, weakened_gate_rules
from tests.conftest import _clean_git_env

GATE: dict[str, Any] = {"pattern": "src/**/*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}
ADVISORY: dict[str, Any] = {**GATE, "enforcement": "advisory"}
BASE_DATE = "2026-06-01T10:00:00Z"
HEAD_DATE = "2026-06-01T12:00:00Z"


def _git(repo: Path, *args: str, date: str | None = None) -> str:
    env = _clean_git_env()
    if date:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    res = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, timeout=15, env=env
    )
    return res.stdout.strip()


def _write_config(repo: Path, rules: list[dict[str, Any]] | None) -> None:
    cfg = repo / ".github" / "required-skills.json"
    if rules is None:
        cfg.unlink(missing_ok=True)
        return
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"rules": rules}), encoding="utf-8")


def _commit_all(repo: Path, message: str, date: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message, date=date)


def _write_receipt(repo: Path, skill: str, iso_ts: str) -> None:
    state = repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl"
    state.parent.mkdir(parents=True, exist_ok=True)
    epoch = skill_receipts._parse_iso_epoch(iso_ts)
    with state.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"skill": skill, "epoch": epoch, "sessionId": "s1"}) + "\n")


@pytest.fixture
def base_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Repo whose `base` branch gates `src/**/*.py` on `ce-code-review`, checked out on a `feature` branch."""
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    repo = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "--initial-branch=base", str(repo)], check=True, capture_output=True, env=_clean_git_env()
    )
    _git(repo, "config", "user.name", "Test Agent")
    _git(repo, "config", "user.email", "test@example.com")
    _write_config(repo, [GATE])
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("# Repo\n", encoding="utf-8")
    _commit_all(
        repo,
        "feat: base\n\nvalidated-by: ce-code-review at 2026-06-01T09:59:00Z (sessionId s0, resultType read_file)",
        BASE_DATE,
    )
    _git(repo, "checkout", "-b", "feature")
    return repo


def _change_feature(repo: Path, rules: list[dict[str, Any]] | None, *, touch: str = "src/app.py") -> None:
    _write_config(repo, rules)
    target = repo / touch
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        target.read_text(encoding="utf-8") + "y = 2\n" if target.exists() else "z = 3\n", encoding="utf-8"
    )
    _commit_all(repo, "feat: change", HEAD_DATE)


@pytest.mark.parametrize(
    "head_rules",
    [
        pytest.param([ADVISORY], id="downgraded-to-advisory"),
        pytest.param([], id="rule-removed"),
        pytest.param(None, id="config-deleted"),
        pytest.param([{**GATE, "pattern": "src/core/*.py"}], id="pattern-narrowed"),
        pytest.param([{**GATE, "required_skills": ["tdd"]}], id="skill-swapped"),
    ],
)
def test_weakened_base_gate_fails_closed_on_matched_changes(
    base_repo: Path, head_rules: list[dict[str, Any]] | None
) -> None:
    """Weakening or removing a base gate while changing governed files fails without a fresh receipt."""
    _change_feature(base_repo, head_rules)
    _write_receipt(base_repo, "tdd", "2026-06-01T11:00:00Z")  # satisfies the swapped-in head obligation

    ok_default, msg_default = verify_skills(base_repo, staged_only=False)
    assert ok_default, msg_default  # opt-in: default behaviour still trusts the checked-out config

    ok, msg = verify_skills(base_repo, staged_only=False, trusted_base_ref="base")
    assert not ok
    assert "ce-code-review (missing receipt)" in msg
    assert "Trusted base base Enforcement Gates weakened or removed" in msg
    assert "src/**/*.py -> ce-code-review" in msg


def test_weakened_base_gate_passes_with_fresh_receipt_or_trailer(base_repo: Path) -> None:
    """A fresh Skill Receipt or a `validated-by:` trailer satisfies the base gate the change weakens."""
    _change_feature(base_repo, [ADVISORY])
    _write_receipt(base_repo, "ce-code-review", "2026-06-01T11:00:00Z")
    ok, msg = verify_skills(base_repo, staged_only=False, trusted_base_ref="base")
    assert ok, msg
    assert "Verified fresh skill receipts for: ce-code-review" in msg

    (base_repo / ".github" / "hooks" / "state" / "skill-receipts.jsonl").unlink()
    _write_config(base_repo, None)
    (base_repo / "src" / "app.py").write_text("x = 3\n", encoding="utf-8")
    _git(base_repo, "add", "-A")
    _git(
        base_repo,
        "commit",
        "-m",
        "feat: drop config",
        "-m",
        "validated-by: ce_code_review at 2026-06-01T12:59:00Z (sessionId s2, resultType read_file)",
        date="2026-06-01T13:00:00Z",
    )
    ok_trailer, msg_trailer = verify_skills(base_repo, staged_only=False, trusted_base_ref="base")
    assert ok_trailer, msg_trailer


def test_unrelated_changes_gain_no_base_obligations(base_repo: Path) -> None:
    """Base gates weakened by the change apply only to changed files they match, not every tracked file."""
    _change_feature(base_repo, [ADVISORY], touch="README.md")
    ok, msg = verify_skills(base_repo, staged_only=False, trusted_base_ref="base")
    assert ok, msg
    assert "No committed files require skill execution receipts." in msg


def test_satisfied_tightened_and_advisory_rules_pass(base_repo: Path) -> None:
    """Kept and tightened gates add no base obligations; base advisory rules stay advisory."""
    tightened = [GATE, {"pattern": "*.md", "required_skills": ["ce-doc-review"], "enforcement": "gate"}]
    _change_feature(base_repo, tightened)
    _write_receipt(base_repo, "ce-code-review", "2026-06-01T11:00:00Z")
    _write_receipt(base_repo, "ce-doc-review", "2026-06-01T11:00:00Z")
    ok, msg = verify_skills(base_repo, staged_only=False, trusted_base_ref="base")
    assert ok, msg
    assert "Trusted base" not in msg

    assert weakened_gate_rules([ADVISORY], []) == []
    assert weakened_gate_rules([GATE], [{**GATE, "required_skills": ["ce_code_review", "tdd"]}]) == []


def test_weakened_gate_rules_groups_obligations_by_pattern() -> None:
    """Only the `(pattern, skill)` pairs the head no longer gates are returned."""
    base = [
        {"pattern": "src/**/*.py", "required_skills": ["ce-code-review", "ce-simplify-code"], "enforcement": "gate"},
        {"pattern": "*.md", "required_skills": ["ce-doc-review"]},
    ]
    head = [{"pattern": "src/**/*.py", "required_skills": ["ce-code-review"], "enforcement": "gate"}]
    assert weakened_gate_rules(base, head) == [
        {"pattern": "*.md", "required_skills": ["ce-doc-review"], "enforcement": "gate"},
        {"pattern": "src/**/*.py", "required_skills": ["ce-simplify-code"], "enforcement": "gate"},
    ]


def test_base_without_config_adds_nothing(base_repo: Path) -> None:
    """A base that is not opted in has no Enforcement Gates to protect."""
    _write_config(base_repo, None)
    _commit_all(base_repo, "chore: base without config", BASE_DATE)
    _git(base_repo, "branch", "bare-base")
    _change_feature(base_repo, None)
    ok, msg = verify_skills(base_repo, staged_only=False, trusted_base_ref="bare-base")
    assert ok, msg
    assert "not opted in" in msg


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("does-not-exist", "could not be resolved"),
        ("--output=/tmp/x", "Invalid trusted base ref"),
        ("", "Invalid trusted base ref"),
    ],
)
def test_unavailable_or_unsafe_base_ref_fails_clearly(base_repo: Path, ref: str, expected: str) -> None:
    """An enabled check never passes silently when its trusted base cannot be resolved."""
    _change_feature(base_repo, [GATE])
    _write_receipt(base_repo, "ce-code-review", "2026-06-01T11:00:00Z")
    ok, msg = verify_skills(base_repo, staged_only=False, trusted_base_ref=ref)
    assert not ok
    assert expected in msg


def test_unrelated_history_and_invalid_base_config_fail_closed(base_repo: Path) -> None:
    """No merge base, or a malformed base config, fails closed instead of passing."""
    _git(base_repo, "checkout", "--orphan", "orphan")
    _write_config(base_repo, [GATE])
    _commit_all(base_repo, "chore: orphan", BASE_DATE)
    _git(base_repo, "checkout", "feature")
    _change_feature(base_repo, [ADVISORY])
    ok, msg = verify_skills(base_repo, staged_only=False, trusted_base_ref="orphan")
    assert not ok
    assert "no merge base" in msg

    _git(base_repo, "checkout", "-b", "broken-base", "base")
    (base_repo / ".github" / "required-skills.json").write_text("{not json", encoding="utf-8")
    _commit_all(base_repo, "chore: break config", BASE_DATE)
    _git(base_repo, "checkout", "feature")
    ok_bad, msg_bad = verify_skills(base_repo, staged_only=False, trusted_base_ref="broken-base")
    assert not ok_bad
    assert "Trusted base 'broken-base' has an invalid .github/required-skills.json" in msg_bad


def test_staged_mode_enforces_weakened_base_gate(base_repo: Path) -> None:
    """Staged verification applies weakened base gates to staged files using their mtimes."""
    _write_config(base_repo, [ADVISORY])
    (base_repo / "src" / "app.py").write_text("x = 9\n", encoding="utf-8")
    _git(base_repo, "add", "-A")
    ok, msg = verify_skills(base_repo, staged_only=True, trusted_base_ref="base")
    assert not ok
    assert "ce-code-review (missing receipt)" in msg

    _write_receipt(base_repo, "ce-code-review", "2099-01-01T00:00:00Z")
    ok_fresh, msg_fresh = verify_skills(base_repo, staged_only=True, trusted_base_ref="base")
    assert ok_fresh, msg_fresh


def test_verify_skills_cli_accepts_trusted_base_ref(base_repo: Path) -> None:
    """`verify-skills --trusted-base-ref` runs the check end to end and exits non-zero on weakening."""
    _change_feature(base_repo, [ADVISORY])
    env = _clean_git_env()
    env.pop("PLUGIN_DATA", None)
    env.pop("CLAUDE_PLUGIN_DATA", None)
    cmd = [sys.executable, "-m", "antigravity_guard.cli", "verify-skills", "--cwd", str(base_repo)]
    plain = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30, env=env)
    assert plain.returncode == 0, plain.stdout + plain.stderr
    guarded = subprocess.run(
        [*cmd, "--trusted-base-ref", "base"], capture_output=True, text=True, check=False, timeout=30, env=env
    )
    assert guarded.returncode == 1
    assert "Trusted base base Enforcement Gates" in guarded.stderr


def test_verify_cli_requires_skill_receipts_and_forwards_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    """`verify --trusted-base-ref` needs `--verify-skill-receipts` and passes the ref through."""
    monkeypatch.setattr("sys.argv", ["antigravity-guard", "verify", "--pr", "7", "--trusted-base-ref", "origin/main"])
    with patch.object(cli, "verify_pr_telemetry") as m_tel, pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    m_tel.assert_not_called()

    monkeypatch.setattr(
        "sys.argv",
        ["antigravity-guard", "verify", "--pr", "7", "--verify-skill-receipts", "--trusted-base-ref", "origin/main"],
    )
    with (
        patch.object(cli, "verify_pr_telemetry", return_value=(True, "Telemetry OK", None, "abc")),
        patch.object(cli, "verify_skills", return_value=(True, "Skills OK")) as m_sk,
        pytest.raises(SystemExit) as exc_ok,
    ):
        cli.main()
    assert exc_ok.value.code == 0
    assert m_sk.call_args.kwargs["trusted_base_ref"] == "origin/main"
    assert m_sk.call_args.kwargs["staged_only"] is False
