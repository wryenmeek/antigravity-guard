"""Regression tests for the review P2 remediations (namespace, footer atomicity, fail-closed hook, ledger, trailer)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from antigravity_guard import hooks, skill_receipts
from antigravity_guard.issue_audit import _verify_claude_subagent

REPO = Path(__file__).resolve().parents[2]
AGENT_ID = "a" * 17


class SkillNamespaceTests(unittest.TestCase):
    def _skill(self, name: str) -> str | None:
        event = skill_receipts._extract_receipt_event("Skill", {"skill": name}, Path("."))
        return event["skill"] if event else None

    def test_foreign_namespace_is_kept_and_cannot_match_bare_name(self) -> None:
        recorded = self._skill("other-plugin:review")
        self.assertEqual(recorded, "other-plugin:review")
        self.assertNotEqual(
            skill_receipts._normalize_skill_name(recorded or ""), skill_receipts._normalize_skill_name("review")
        )

    def test_own_namespace_and_bare_names_normalise_to_bare(self) -> None:
        self.assertEqual(self._skill("antigravity-guard:review"), "review")
        self.assertEqual(self._skill("review"), "review")

    def test_empty_skill_records_nothing(self) -> None:
        self.assertIsNone(self._skill("  "))


class FooterWriteTests(unittest.TestCase):
    def test_footer_append_survives_invalid_utf8_and_leaves_no_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            git_dir = Path(td)
            (git_dir / "SKILL_FOOTERS").write_bytes(b"validated-by: x at t (sessionId s, resultType r)\n\xff\xfe\n")
            skill_receipts._append_footer_line(git_dir, "validated-by: y at t (sessionId s, resultType r)")
            text = (git_dir / "SKILL_FOOTERS").read_text(encoding="utf-8")
            self.assertIn("validated-by: y", text)
            self.assertEqual(list(git_dir.glob("*.tmp")), [])

    def test_rotate_survives_invalid_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "r.jsonl"
            target.write_bytes(b'{"a":1}\n\xff\n{"a":2}\n{"a":3}\n')
            skill_receipts._rotate_jsonl(target, keep_lines=2)
            self.assertEqual(len(target.read_text(encoding="utf-8").splitlines()), 2)


class FailClosedManifestTests(unittest.TestCase):
    def test_pre_tool_command_blocks_with_exit_2_when_binary_missing(self) -> None:
        manifest = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        cmd = manifest["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        with tempfile.TemporaryDirectory() as empty_bin:
            proc = subprocess.run(  # noqa: S603
                ["/bin/sh", "-c", cmd],
                env={"PATH": empty_bin},
                input="{}",
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("fail closed", proc.stderr)


class LedgerErrorTests(unittest.TestCase):
    def _run(self, entry: dict) -> list[str]:
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / "sess.jsonl"
            parent.write_text(json.dumps(entry) + "\n", encoding="utf-8")
            sub_dir = Path(td) / "sess" / "subagents"
            sub_dir.mkdir(parents=True)
            (sub_dir / f"agent-{AGENT_ID}.jsonl").write_text("{}\n", encoding="utf-8")
            return _verify_claude_subagent(AGENT_ID, parent)

    def test_successful_result_verifies(self) -> None:
        entry = {"toolUseResult": {"agentId": AGENT_ID}, "message": {"content": [{"type": "tool_result"}]}}
        self.assertEqual(self._run(entry), [])

    def test_errored_result_is_rejected(self) -> None:
        entry = {
            "toolUseResult": {"agentId": AGENT_ID},
            "message": {"content": [{"type": "tool_result", "is_error": True}]},
        }
        self.assertTrue(self._run(entry))


class TrailerSuppressionTests(unittest.TestCase):
    def test_substring_mention_does_not_suppress_real_trailer(self) -> None:
        cmd = 'git commit -m "mentions Claude-Session-ID only"'
        trailers = hooks._collect_commit_trailers(cmd, "sess-1234", None, trailer_label="Claude")
        self.assertIn("Claude-Session-ID: sess-1234", trailers)

    def test_real_trailer_is_not_duplicated(self) -> None:
        cmd = 'git commit -m "x" -m "Claude-Session-ID: sess-1234"'
        trailers = hooks._collect_commit_trailers(cmd, "sess-1234", None, trailer_label="Claude")
        self.assertNotIn("Claude-Session-ID: sess-1234", trailers)

    def test_key_without_value_does_not_suppress(self) -> None:
        cmd = 'git commit -m "Claude-Session-ID: "'
        trailers = hooks._collect_commit_trailers(cmd, "sess-1234", None, trailer_label="Claude")
        self.assertIn("Claude-Session-ID: sess-1234", trailers)


class BlockedByPaginationTests(unittest.TestCase):
    def test_native_blocked_by_requests_max_page_size(self) -> None:
        from unittest.mock import MagicMock, patch

        from antigravity_guard import issue_lint

        with patch("antigravity_guard.issue_lint.subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            issue_lint._fetch_blocked_by_via_gh(5, Path("."), "o/r")
        self.assertIn("per_page=100", " ".join(run.call_args.args[0]))


if __name__ == "__main__":
    unittest.main()
