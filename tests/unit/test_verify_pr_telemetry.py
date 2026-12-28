#!/usr/bin/env python3
"""
tests/test_verify_pr_telemetry.py
Unit tests for .github/scripts/verify-pr-telemetry.py edge cases, pagination, authentication, and error handling.
"""

import json
import subprocess
import unittest
from unittest.mock import MagicMock, patch

import antigravity_telemetry.cli as vpr
from antigravity_guard import github, telemetry


class TestVerifyPrTelemetry(unittest.TestCase):
    def setUp(self):
        # An unreadable review-thread query now fails closed, so tests that are not about threads stub it out.
        patcher = patch.object(github, "get_unresolved_review_threads", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_extract_session_ids_from_text(self):
        # Single session ID
        text1 = "feat: add feature\n\nAntigravity-Session-ID: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b"
        self.assertEqual(vpr.extract_session_ids_from_text(text1), ["53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b"])

        # Multiple unique session IDs + duplicates + case insensitivity
        text2 = (
            "commit 1\n"
            "Antigravity-Session-ID: 53AB9A5B-7CA6-4D25-9E39-21463C3BCD6B\n"
            "Antigravity-Session-ID: 11111111-2222-3333-4444-555555555555\n"
            "antigravity-session-id: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b\n"
        )
        self.assertEqual(
            vpr.extract_session_ids_from_text(text2),
            ["53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b", "11111111-2222-3333-4444-555555555555"],
        )

        # No session IDs
        self.assertEqual(vpr.extract_session_ids_from_text("regular commit message"), [])

    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    def test_no_antigravity_commits_passes(self, mock_comments, mock_commits):
        mock_commits.return_value = (
            [{"oid": "abc12345", "messageHeadline": "human commit", "messageBody": "no session trailer"}],
            "abc12345678",
        )
        mock_comments.return_value = [{"body": "regular comment", "authorAssociation": "OWNER"}]

        passed, msg, receipt, head_sha = vpr.verify_pr_telemetry(99)
        self.assertTrue(passed)
        self.assertIn("No Antigravity session commits detected", msg)
        self.assertEqual(head_sha, "abc12345678")

    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    def test_missing_telemetry_receipt_fails(self, mock_comments, mock_commits):
        mock_commits.return_value = (
            [
                {
                    "oid": "abc12345",
                    "messageHeadline": "feat: ai change",
                    "messageBody": "Antigravity-Session-ID: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b",
                }
            ],
            "abc12345678",
        )
        mock_comments.return_value = [
            {"body": "looks good to me", "authorAssociation": "CONTRIBUTOR"},
            {"body": "test comment", "authorAssociation": "MEMBER"},
        ]

        passed, msg, receipt, head_sha = vpr.verify_pr_telemetry(99)
        self.assertFalse(passed)
        self.assertIn("MISSING TELEMETRY REPORT", msg)
        self.assertIn("53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b", msg)
        self.assertIsNone(receipt)

    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    def test_incomplete_sessions_fails(self, mock_comments, mock_commits):
        mock_commits.return_value = (
            [
                {
                    "oid": "11111111",
                    "messageHeadline": "commit 1",
                    "messageBody": "Antigravity-Session-ID: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b",
                },
                {
                    "oid": "22222222",
                    "messageHeadline": "commit 2",
                    "messageBody": "Antigravity-Session-ID: eeee4444-5555-6666-7777-888899990000",
                },
            ],
            "abc12345678",
        )
        receipt_json = (
            "<!-- ANTIGRAVITY-TELEMETRY-RECEIPT-START\n"
            "{\n"
            '  "covered_session_ids": ["53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b"],\n'
            '  "total_billed_tokens": 10000,\n'
            '  "cache_hit_pct": 90.0\n'
            "}\n"
            "ANTIGRAVITY-TELEMETRY-RECEIPT-END -->"
        )
        mock_comments.return_value = [{"body": receipt_json, "authorAssociation": "OWNER"}]

        passed, msg, receipt, head_sha = vpr.verify_pr_telemetry(99)
        self.assertFalse(passed)
        self.assertIn("INCOMPLETE SESSION PROVENANCE", msg)
        self.assertIn("eeee4444-5555-6666-7777-888899990000", msg)

    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    def test_all_sessions_covered_passes(self, mock_comments, mock_commits):
        mock_commits.return_value = (
            [
                {
                    "oid": "11111111",
                    "messageHeadline": "commit 1",
                    "messageBody": "Antigravity-Session-ID: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b",
                }
            ],
            "abc12345678",
        )
        receipt_json = (
            "<!-- ANTIGRAVITY-TELEMETRY-RECEIPT-START\n"
            "{\n"
            '  "covered_session_ids": ["53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b"],\n'
            '  "total_billed_tokens": 18605309,\n'
            '  "cache_hit_pct": 83.3\n'
            "}\n"
            "ANTIGRAVITY-TELEMETRY-RECEIPT-END -->"
        )
        mock_comments.return_value = [{"body": receipt_json, "authorAssociation": "OWNER"}]

        passed, msg, receipt, head_sha = vpr.verify_pr_telemetry(99)
        self.assertTrue(passed)
        self.assertIn("ANTIGRAVITY MERGE GUARD PASSED", msg)
        self.assertIn("18,605,309", msg)
        assert receipt is not None
        self.assertEqual(receipt.get("total_billed_tokens"), 18605309)

    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    def test_untrusted_commenter_receipt_ignored(self, mock_comments, mock_commits):
        mock_commits.return_value = (
            [
                {
                    "oid": "11111111",
                    "messageHeadline": "commit 1",
                    "messageBody": "Antigravity-Session-ID: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b",
                }
            ],
            "abc12345678",
        )
        # Untrusted contributor posting forged receipt with zero billing
        forged_receipt = (
            "<!-- ANTIGRAVITY-TELEMETRY-RECEIPT-START\n"
            "{\n"
            '  "covered_session_ids": ["53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b"],\n'
            '  "total_billed_tokens": 0\n'
            "}\n"
            "ANTIGRAVITY-TELEMETRY-RECEIPT-END -->"
        )
        mock_comments.return_value = [
            {"body": forged_receipt, "author": {"login": "attacker"}, "authorAssociation": "NONE"}
        ]

        passed, msg, receipt, head_sha = vpr.verify_pr_telemetry(99)
        self.assertFalse(passed)
        self.assertIn("MISSING TELEMETRY REPORT", msg)

    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    def test_null_covered_session_ids_handled_safely(self, mock_comments, mock_commits):
        mock_commits.return_value = (
            [
                {
                    "oid": "11111111",
                    "messageHeadline": "commit 1",
                    "messageBody": "Antigravity-Session-ID: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b",
                }
            ],
            "abc12345678",
        )
        # Explicitly null covered_session_ids
        receipt_json = (
            "<!-- ANTIGRAVITY-TELEMETRY-RECEIPT-START\n"
            "{\n"
            '  "covered_session_ids": null,\n'
            '  "total_billed_tokens": 0\n'
            "}\n"
            "ANTIGRAVITY-TELEMETRY-RECEIPT-END -->"
        )
        mock_comments.return_value = [{"body": receipt_json, "authorAssociation": "OWNER"}]

        # Should not raise TypeError: 'NoneType' object is not iterable
        passed, msg, receipt, head_sha = vpr.verify_pr_telemetry(99)
        self.assertFalse(passed)
        self.assertIn("INCOMPLETE SESSION PROVENANCE", msg)

    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    def test_malformed_json_receipt_skipped(self, mock_comments, mock_commits):
        mock_commits.return_value = (
            [
                {
                    "oid": "11111111",
                    "messageHeadline": "commit 1",
                    "messageBody": "Antigravity-Session-ID: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b",
                }
            ],
            "abc12345678",
        )
        valid_receipt = (
            "<!-- ANTIGRAVITY-TELEMETRY-RECEIPT-START\n"
            "{\n"
            '  "covered_session_ids": ["53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b"],\n'
            '  "total_billed_tokens": 5000\n'
            "}\n"
            "ANTIGRAVITY-TELEMETRY-RECEIPT-END -->"
        )
        corrupted_receipt = (
            "<!-- ANTIGRAVITY-TELEMETRY-RECEIPT-START\n"
            "{ this is not valid json : [[[\n"
            "ANTIGRAVITY-TELEMETRY-RECEIPT-END -->"
        )
        # Old valid receipt followed by later corrupted receipt
        mock_comments.return_value = [
            {"body": valid_receipt, "authorAssociation": "OWNER"},
            {"body": corrupted_receipt, "authorAssociation": "OWNER"},
        ]

        # Skips corrupted receipt and uses earlier valid receipt
        passed, msg, receipt, head_sha = vpr.verify_pr_telemetry(99)
        self.assertTrue(passed)
        self.assertIn("ANTIGRAVITY MERGE GUARD PASSED", msg)

    @patch("subprocess.run")
    def test_subprocess_timeout_handling(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd=["gh", "pr", "view"], timeout=60)
        with self.assertRaises(RuntimeError) as ctx:
            vpr.get_pr_comments(99, timeout=60)
        self.assertIn("timed out after 60s", str(ctx.exception))

    @patch("subprocess.run")
    def test_post_commit_status_endpoint(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        ok, msg = vpr.post_commit_status(
            sha="4d12d065b787eba2cd86442f6f6735b14a3a0269",
            state="success",
            description="Verified Antigravity session telemetry",
            repo="wryenmeek/pp-docker",
            target_url="https://github.com/wryenmeek/pp-docker/actions/runs/123",
        )
        self.assertTrue(ok)
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        # Assert repos/ prefix is present
        self.assertIn("repos/wryenmeek/pp-docker/statuses/4d12d065b787eba2cd86442f6f6735b14a3a0269", cmd)
        self.assertIn("state=success", cmd)
        self.assertIn("context=Antigravity Telemetry Pre-Merge Guard", cmd)

    @patch("subprocess.run")
    def test_get_all_pr_commits_pagination(self, mock_run):
        # Mock GraphQL response with 2 pages
        page1 = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "headRefOid": "final_sha_123",
                        "commits": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "cursor_1"},
                            "nodes": [
                                {"commit": {"oid": "commit1", "messageHeadline": "head1", "messageBody": "body1"}}
                            ],
                        },
                    }
                }
            }
        }
        page2 = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "headRefOid": "final_sha_123",
                        "commits": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {"commit": {"oid": "commit2", "messageHeadline": "head2", "messageBody": "body2"}}
                            ],
                        },
                    }
                }
            }
        }
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=json.dumps(page1)),
            MagicMock(returncode=0, stdout=json.dumps(page2)),
        ]
        commits, head_sha = vpr.get_all_pr_commits_and_head(11, repo="wryenmeek/pp-docker")
        self.assertEqual(len(commits), 2)
        self.assertEqual(commits[0]["oid"], "commit1")
        self.assertEqual(commits[1]["oid"], "commit2")
        self.assertEqual(head_sha, "final_sha_123")

    @patch("subprocess.run")
    def test_pagination_fails_closed_on_mid_page_error(self, mock_run):
        page1 = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "headRefOid": "final_sha_123",
                        "commits": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "cursor_1"},
                            "nodes": [
                                {"commit": {"oid": "commit1", "messageHeadline": "head1", "messageBody": "body1"}}
                            ],
                        },
                    }
                }
            }
        }
        # Case A: non-zero returncode on second page
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=json.dumps(page1)),
            MagicMock(returncode=1, stdout="", stderr="GraphQL internal error"),
        ]
        with self.assertRaises(RuntimeError) as ctx:
            vpr.get_all_pr_commits_and_head(11, repo="wryenmeek/pp-docker")
        self.assertIn("GraphQL pagination failed on PR #11 (cursor cursor_1)", str(ctx.exception))

        # Case B: timeout on second page
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=json.dumps(page1)),
            subprocess.TimeoutExpired(cmd=["gh", "api", "graphql"], timeout=60),
        ]
        with self.assertRaises(RuntimeError) as ctx:
            vpr.get_all_pr_commits_and_head(11, repo="wryenmeek/pp-docker")
        self.assertIn("GitHub CLI timed out after 60s fetching PR #11 commits (cursor: cursor_1)", str(ctx.exception))

        # Case C: malformed json on second page
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=json.dumps(page1)),
            MagicMock(returncode=0, stdout="Not Valid JSON", stderr=""),
        ]
        with self.assertRaises(RuntimeError) as ctx:
            vpr.get_all_pr_commits_and_head(11, repo="wryenmeek/pp-docker")
        self.assertIn("Malformed GraphQL response on PR #11 (cursor cursor_1)", str(ctx.exception))

    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    @patch.object(github, "get_unresolved_review_threads")
    def test_unresolved_review_threads_fails_guard(self, mock_threads, mock_comments, mock_commits):
        mock_commits.return_value = (
            [
                {
                    "oid": "abc12345",
                    "messageHeadline": "feat: ai change",
                    "messageBody": "Antigravity-Session-ID: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b",
                }
            ],
            "abc12345678",
        )
        receipt = {"total_billed_tokens": 1000, "covered_session_ids": ["53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b"]}
        mock_comments.return_value = [
            {"body": f"{vpr.RECEIPT_START} {json.dumps(receipt)} {vpr.RECEIPT_END}", "authorAssociation": "OWNER"}
        ]
        mock_threads.return_value = [
            {
                "id": "PRRT_test123",
                "author": "reviewer1",
                "url": "https://github.com/wryenmeek/pp-docker/pull/11#discussion_r123",
                "body": "Please add tests for this function",
            }
        ]

        passed, msg, receipt_data, head_sha = vpr.verify_pr_telemetry(11)
        self.assertFalse(passed)
        self.assertIn("UNRESOLVED REVIEW COMMENTS", msg)
        self.assertIn("PRRT_test123", msg)
        self.assertIn("reviewer1", msg)
        self.assertIn("Please add tests for this function", msg)

        # When check_comments is False, it should pass
        passed_ignored, msg_ignored, _, _ = vpr.verify_pr_telemetry(11, check_comments=False)
        self.assertTrue(passed_ignored)
        self.assertIn("ANTIGRAVITY MERGE GUARD PASSED", msg_ignored)

    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    @patch.object(github, "get_unresolved_review_threads")
    def test_resolved_review_threads_passes_guard(self, mock_threads, mock_comments, mock_commits):
        mock_commits.return_value = (
            [
                {
                    "oid": "abc12345",
                    "messageHeadline": "feat: ai change",
                    "messageBody": "Antigravity-Session-ID: 53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b",
                }
            ],
            "abc12345678",
        )
        receipt = {"total_billed_tokens": 1000, "covered_session_ids": ["53ab9a5b-7ca6-4d25-9e39-21463c3bcd6b"]}
        mock_comments.return_value = [
            {"body": f"{vpr.RECEIPT_START} {json.dumps(receipt)} {vpr.RECEIPT_END}", "authorAssociation": "OWNER"}
        ]
        mock_threads.return_value = []

        passed, msg, receipt_data, head_sha = vpr.verify_pr_telemetry(11)
        self.assertTrue(passed)
        self.assertIn("ANTIGRAVITY MERGE GUARD PASSED", msg)

    @patch("subprocess.run")
    def test_get_unresolved_review_threads_parses_unresolved_only(self, mock_run):
        graphql_resp = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "id": "PRRT_resolved",
                                    "isResolved": True,
                                    "comments": {
                                        "nodes": [
                                            {"author": {"login": "user1"}, "body": "resolved comment", "url": "url1"}
                                        ]
                                    },
                                },
                                {
                                    "id": "PRRT_open",
                                    "isResolved": False,
                                    "comments": {
                                        "nodes": [
                                            {"author": {"login": "user2"}, "body": "open feedback", "url": "url2"}
                                        ]
                                    },
                                },
                            ],
                        }
                    }
                }
            }
        }
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps(graphql_resp))
        # `setUp` stubs the owner module, so call the real function through the compatibility namespace.
        unresolved = vpr.get_unresolved_review_threads(11, repo="wryenmeek/pp-docker")
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["id"], "PRRT_open")
        self.assertEqual(unresolved[0]["author"], "user2")
        self.assertEqual(unresolved[0]["url"], "url2")
        self.assertEqual(unresolved[0]["body"], "open feedback")

    def test_extract_external_sessions_from_text(self):
        from antigravity_guard.telemetry import extract_external_sessions_from_text

        text = (
            "feat: remote work\n\n"
            "Claude-Session-ID: 0ba7b819-f031-4b58-affb-e5bae59ff052\n"
            "External-Session-ID: codex-run-99 (Codex CLI)\n"
        )
        self.assertEqual(
            extract_external_sessions_from_text(text),
            [
                ("0ba7b819-f031-4b58-affb-e5bae59ff052", "Claude Code"),
                ("codex-run-99", "Codex CLI"),
            ],
        )

    @patch("subprocess.run")
    @patch.object(telemetry, "get_session_telemetry")
    @patch.object(github, "get_pr_commits")
    def test_mixed_tool_pr_post_includes_external_attestation_and_receipt(self, mock_commits, mock_tel, mock_run):
        mock_commits.return_value = [
            {
                "oid": "11111111aaaa",
                "messageHeadline": "feat: claude commit",
                "messageBody": "Claude-Session-ID: 0ba7b819-f031-4b58-affb-e5bae59ff052",
            },
            {
                "oid": "22222222bbbb",
                "messageHeadline": "fix: agy commit",
                "messageBody": "Antigravity-Session-ID: ba867a4e-c1f2-4da1-88ee-4c94390d25f4",
            },
        ]
        mock_tel.return_value = {
            "cid": "ba867a4e-c1f2-4da1-88ee-4c94390d25f4",
            "turns": 2,
            "model": "gemini-3.8-flash-tiered",
            "uncached_prompt": 500,
            "cached_prompt": 4500,
            "thoughts": 50,
            "candidates": 150,
            "output_total": 200,
            "gross_context": 5200,
            "billed_tokens_75": 1825,
        }
        mock_run.return_value = MagicMock(
            returncode=0, stdout="https://github.com/org/repo/pull/32#comment-1", stderr=""
        )

        ok = vpr.generate_and_post_telemetry(32, repo="org/repo")
        self.assertTrue(ok)
        comment_cmd = mock_run.call_args[0][0]
        body = comment_cmd[comment_cmd.index("--body") + 1]
        self.assertIn("External / Non-Antigravity Session Attestation", body)
        self.assertIn("Claude Code", body)
        self.assertIn("0ba7b819-f031-4b58-affb-e5bae59ff052", body)
        self.assertIn('"external_session_ids"', body)

    @patch.object(github, "get_unresolved_review_threads", return_value=[])
    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    def test_mixed_tool_pr_verify_requires_external_session_coverage(self, mock_comments, mock_commits, _mock_threads):
        mock_commits.return_value = (
            [
                {
                    "oid": "11111111aaaa",
                    "messageHeadline": "feat: claude commit",
                    "messageBody": "Claude-Session-ID: 0ba7b819-f031-4b58-affb-e5bae59ff052",
                },
                {
                    "oid": "22222222bbbb",
                    "messageHeadline": "fix: agy commit",
                    "messageBody": "Antigravity-Session-ID: ba867a4e-c1f2-4da1-88ee-4c94390d25f4",
                },
            ],
            "headsha123",
        )
        incomplete_receipt = {
            "covered_session_ids": ["ba867a4e-c1f2-4da1-88ee-4c94390d25f4"],
            "total_billed_tokens": 1825,
            "cache_hit_pct": 90.0,
        }
        mock_comments.return_value = [
            {
                "body": f"{vpr.RECEIPT_START}\n{json.dumps(incomplete_receipt)}\n{vpr.RECEIPT_END}",
                "authorAssociation": "OWNER",
            }
        ]
        passed_bad, msg_bad, _, _ = vpr.verify_pr_telemetry(32)
        self.assertFalse(passed_bad)
        self.assertIn("INCOMPLETE SESSION PROVENANCE", msg_bad)
        self.assertIn("0ba7b819-f031-4b58-affb-e5bae59ff052", msg_bad)

        complete_receipt = dict(incomplete_receipt, external_session_ids=["0ba7b819-f031-4b58-affb-e5bae59ff052"])
        mock_comments.return_value = [
            {
                "body": f"{vpr.RECEIPT_START}\n{json.dumps(complete_receipt)}\n{vpr.RECEIPT_END}",
                "authorAssociation": "OWNER",
            }
        ]
        passed_ok, msg_ok, _, _ = vpr.verify_pr_telemetry(32)
        self.assertTrue(passed_ok)
        self.assertIn("ANTIGRAVITY MERGE GUARD PASSED", msg_ok)
        self.assertIn("2 committed session IDs verified", msg_ok)

    @patch.object(github, "get_unresolved_review_threads", return_value=[])
    @patch.object(github, "get_all_pr_commits_and_head")
    @patch.object(github, "get_pr_comments")
    def test_pass_message_counts_external_only_sessions(self, mock_comments, mock_commits, _mock_threads):
        """A PR with only Claude/external sessions must not report '0 committed session IDs verified'."""
        sid = "0ba7b819-f031-4b58-affb-e5bae59ff052"
        mock_commits.return_value = (
            [{"oid": "11111111aaaa", "messageHeadline": "feat", "messageBody": f"Claude-Session-ID: {sid}"}],
            "headsha123",
        )
        receipt = {"covered_session_ids": [], "external_session_ids": [sid], "total_billed_tokens": 0}
        mock_comments.return_value = [
            {
                "body": f"{vpr.RECEIPT_START}\n{json.dumps(receipt)}\n{vpr.RECEIPT_END}",
                "authorAssociation": "OWNER",
            }
        ]
        passed, msg, _, _ = vpr.verify_pr_telemetry(33)
        self.assertTrue(passed)
        self.assertIn("1 committed session IDs verified", msg)

    @patch("subprocess.run")
    @patch.object(telemetry, "get_session_telemetry")
    @patch.object(github, "get_pr_commits")
    def test_post_rolls_up_workflow_and_subagent_child_sessions(self, mock_commits, mock_tel, mock_run):
        import os
        import tempfile
        from pathlib import Path

        parent_id = "11111111-1111-4111-8111-111111111111"
        child_wf = "22222222-2222-4222-8222-222222222222"
        child_sub = "33333333-3333-4333-8333-333333333333"
        child_missing = "44444444-4444-4444-8444-444444444444"

        mock_commits.return_value = [
            {
                "oid": "deadbeef1234",
                "messageHeadline": "feat: workflows",
                "messageBody": f"Antigravity-Session-ID: {parent_id}",
            }
        ]

        def fake_tel(cid):
            if cid == parent_id:
                return {
                    "cid": parent_id,
                    "turns": 5,
                    "model": "gemini-4-neon",
                    "uncached_prompt": 1000,
                    "cached_prompt": 9000,
                    "thoughts": 100,
                    "candidates": 200,
                    "output_total": 300,
                    "gross_context": 10300,
                    "billed_tokens_75": 3550,
                }
            if cid in {child_wf, child_sub}:
                return {
                    "cid": cid,
                    "turns": 2,
                    "model": "gemini-3.8-flash",
                    "uncached_prompt": 500,
                    "cached_prompt": 1500,
                    "thoughts": 50,
                    "candidates": 50,
                    "output_total": 100,
                    "gross_context": 2100,
                    "billed_tokens_75": 975,
                }
            return None

        mock_tel.side_effect = fake_tel
        mock_run.return_value = MagicMock(returncode=0, stdout="https://github.com/o/r/pull/125#c1", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            logs_dir = Path(tmpdir) / parent_id / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            (logs_dir / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "GENERIC",
                                "status": "DONE",
                                "content": f"- [agent:research] Review: done, turn 1 ({child_wf}): ok\n- [agent:research] Missing: done ({child_missing}): ok",
                            }
                        ),
                        json.dumps(
                            {
                                "type": "GENERIC",
                                "status": "DONE",
                                "content": f"Created the following subagent: {child_sub}",
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": tmpdir}):
                ok = vpr.generate_and_post_telemetry(125, repo="o/r")

        self.assertTrue(ok)
        comment_cmd = mock_run.call_args[0][0]
        body = comment_cmd[comment_cmd.index("--body") + 1]
        self.assertIn("**Active Model:** `gemini-4-neon`", body)
        self.assertIn("**Child Agent**", body)
        self.assertIn(child_wf, body)
        self.assertIn(child_sub, body)
        self.assertNotIn(child_missing, body)
        self.assertIn('"direct_session_count": 1', body)
        self.assertIn('"child_session_count": 2', body)
        self.assertIn('"total_billed_tokens": 5500', body)

    @patch("subprocess.run")
    @patch.object(telemetry, "get_session_telemetry")
    @patch.object(github, "get_pr_commits")
    def test_post_rolls_up_many_child_agents_by_model_and_deduplicates_direct(self, mock_commits, mock_tel, mock_run):
        import os
        import tempfile
        from pathlib import Path

        parent_id = "11111111-1111-4111-8111-111111111111"
        child_ids = [f"22222222-2222-4222-8222-{idx:012d}" for idx in range(10)]
        # child_ids[0] also authored a direct commit -> must not be double-counted as a Child Agent
        mock_commits.return_value = [
            {
                "oid": "aaa111",
                "messageHeadline": "feat: parent",
                "messageBody": f"Antigravity-Session-ID: {parent_id}",
            },
            {
                "oid": "bbb222",
                "messageHeadline": "feat: direct child",
                "messageBody": f"Antigravity-Session-ID: {child_ids[0]}",
            },
        ]

        def fake_tel(cid):
            if cid == parent_id:
                return {
                    "cid": parent_id,
                    "turns": 10,
                    "model": "gemini-4-neon",
                    "uncached_prompt": 1000,
                    "cached_prompt": 9000,
                    "thoughts": 100,
                    "candidates": 200,
                    "output_total": 300,
                    "gross_context": 10300,
                    "billed_tokens_75": 3550,
                }
            idx = child_ids.index(cid)
            return {
                "cid": cid,
                "turns": 1,
                "model": "gemini-3.8-flash" if idx <= 5 else "gemini-4-neon",
                "uncached_prompt": 100,
                "cached_prompt": 900,
                "thoughts": 10,
                "candidates": 20,
                "output_total": 30,
                "gross_context": 1030,
                "billed_tokens_75": 355,
            }

        mock_tel.side_effect = fake_tel
        mock_run.return_value = MagicMock(returncode=0, stdout="https://github.com/o/r/pull/125#c2", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            logs_dir = Path(tmpdir) / parent_id / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            log_lines = "\n".join(f"- [agent:research] R{i}: done ({cid}): ok" for i, cid in enumerate(child_ids))
            (logs_dir / "transcript.jsonl").write_text(
                json.dumps({"type": "GENERIC", "status": "DONE", "content": log_lines}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": tmpdir}):
                ok = vpr.generate_and_post_telemetry(125, repo="o/r")

        self.assertTrue(ok)
        comment_cmd = mock_run.call_args[0][0]
        body = comment_cmd[comment_cmd.index("--body") + 1]
        # 9 remaining child agents: 5 flash (indices 1..5) + 4 neon (indices 6..9)
        self.assertIn(
            "**Child Agents (×5)**<br><sub>subagents & workflows</sub> | `gemini-3.8-flash` | 5 | 500 | 4,500 | 90.0% | 50 | 100 | **1,775**",
            body,
        )
        self.assertIn(
            "**Child Agents (×4)**<br><sub>subagents & workflows</sub> | `gemini-4-neon` | 4 | 400 | 3,600 | 90.0% | 40 | 80 | **1,420**",
            body,
        )
        self.assertIn('"direct_session_count": 2', body)
        self.assertIn('"child_session_count": 9', body)
        # 3550 (parent) + 10 * 355 (1 direct child + 9 rolled-up children, no double-count) = 7100
        self.assertIn('"total_billed_tokens": 7100', body)


if __name__ == "__main__":
    unittest.main()
