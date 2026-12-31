"""`post` writes one Telemetry Receipt per head commit."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import cli

SESSION = "ba867a4e-c1f2-4da1-88ee-4c94390d25f4"
OTHER_SESSION = "0ba7b819-f031-4b58-8ffb-e5bae59ff052"
METRICS = {
    "turns": 1,
    "model": "gemini-3.8-flash-tiered",
    "uncached_prompt": 1,
    "cached_prompt": 1,
    "thoughts": 1,
    "candidates": 1,
    "output_total": 2,
    "gross_context": 4,
    "billed_tokens_75": 3,
}


def _commit(sha: str, session: str = SESSION) -> dict[str, str]:
    return {"oid": sha, "messageHeadline": "feat: x", "messageBody": f"Antigravity-Session-ID: {session}"}


class FakePr:
    """The commits and report comments of one PR; a posted comment is stored like on GitHub."""

    def __init__(self) -> None:
        self.commits = [_commit("aaa111")]
        self.comments: list[dict[str, Any]] = []

    def run(self, cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert cmd[:3] == ["gh", "pr", "comment"]
        self.comments.append({"body": cmd[cmd.index("--body") + 1], "authorAssociation": "OWNER"})
        return subprocess.CompletedProcess(cmd, 0, "url", "")

    def edit_receipt(self, **changes: Any) -> None:
        body = self.comments[-1]["body"]
        start, end = body.index(cli.RECEIPT_START) + len(cli.RECEIPT_START), body.index(cli.RECEIPT_END)
        receipt = {k: v for k, v in (json.loads(body[start:end]) | changes).items() if v is not None}
        self.comments[-1]["body"] = f"{body[:start]}\n{json.dumps(receipt)}\n{body[end:]}"


@pytest.fixture
def pr() -> Iterator[FakePr]:
    fake = FakePr()
    with (
        patch.object(cli, "get_pr_commits", side_effect=lambda *_a, **_k: fake.commits),
        patch.object(cli, "get_pr_comments", side_effect=lambda *_a, **_k: fake.comments),
        patch.object(cli, "get_session_telemetry", side_effect=lambda cid: {"cid": cid, **METRICS}),
        patch("subprocess.run", side_effect=fake.run),
    ):
        yield fake


def test_second_post_for_the_same_head_is_a_no_op(pr: FakePr, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.generate_and_post_telemetry(5, "o/r") is True
    assert cli.generate_and_post_telemetry(5, "o/r") is True
    assert len(pr.comments) == 1
    assert "already covers the head commit" in capsys.readouterr().out


def test_force_posts_again_for_the_same_head(pr: FakePr, monkeypatch: pytest.MonkeyPatch) -> None:
    for flags in ([], ["--force"]):
        monkeypatch.setattr("sys.argv", ["antigravity-guard", "post", "--pr", "5", "--repo", "o/r", *flags])
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        assert exit_info.value.code == 0
    assert len(pr.comments) == 2


def test_new_or_rebased_head_gets_a_new_report(pr: FakePr) -> None:
    cli.generate_and_post_telemetry(5, "o/r")
    pr.commits = [_commit("aaa111"), _commit("bbb222")]
    cli.generate_and_post_telemetry(5, "o/r")
    pr.commits = [_commit("ccc333"), _commit("ddd444", OTHER_SESSION)]
    cli.generate_and_post_telemetry(5, "o/r")
    assert len(pr.comments) == 3
    assert OTHER_SESSION in pr.comments[-1]["body"]


@pytest.mark.parametrize("changes", [{"head_sha": None}, {"covered_session_ids": []}])
def test_report_without_head_or_with_a_missing_session_is_replaced(pr: FakePr, changes: dict[str, Any]) -> None:
    cli.generate_and_post_telemetry(5, "o/r")
    pr.edit_receipt(**changes)
    cli.generate_and_post_telemetry(5, "o/r")
    assert len(pr.comments) == 2


def test_unreadable_comments_do_not_stop_the_post(pr: FakePr) -> None:
    cli.generate_and_post_telemetry(5, "o/r")
    with patch.object(cli, "get_pr_comments", side_effect=RuntimeError("timeout")):
        assert cli.generate_and_post_telemetry(5, "o/r") is True
    assert len(pr.comments) == 2


def test_empty_head_sha_skips_comment_fetch(pr: FakePr) -> None:
    pr.commits = []
    with patch.object(cli, "get_pr_comments", side_effect=AssertionError("should not fetch comments")):
        assert cli.generate_and_post_telemetry(5, "o/r") is False
        pr.commits = [_commit("")]
        assert cli.generate_and_post_telemetry(5, "o/r") is True
    assert len(pr.comments) == 1
