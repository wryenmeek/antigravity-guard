"""#80: the `antigravity-guard feedback` CLI and its local ledger, driven through `cli.main`."""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

import antigravity_guard.cli as cli
import antigravity_telemetry.cli as legacy_cli
from antigravity_guard import feedback, feedback_cli
from antigravity_guard.feedback import unreviewed_feedback_summary
from antigravity_guard.plugin_data import read_jsonl, rewrite_jsonl

# Assembled at run time, so this file holds nothing that a secret scanner would report.
TOKEN = "".join(["gh", "p_", "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7cF0iL3oR6"])


class Cli:
    """Runs `antigravity-guard feedback ...` in process and returns `(exit code, stdout, stderr)`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], data: Path) -> None:
        self.monkeypatch, self.capsys, self.data = monkeypatch, capsys, data

    def __call__(self, *args: str, stdin: str | None = None, module: Any = cli) -> tuple[int, str, str]:
        self.monkeypatch.setattr(sys, "argv", ["antigravity-guard", "feedback", *args])
        self.monkeypatch.setattr(sys, "stdin", io.StringIO(stdin or ""))
        with pytest.raises(SystemExit) as exit_info:
            module.main()
        out, err = self.capsys.readouterr()
        return int(exit_info.value.code or 0), out, err

    @property
    def entries(self) -> list[dict[str, Any]]:
        return read_jsonl(self.data / "feedback.jsonl")


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Cli:
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("AGY_BIN", str(tmp_path / "missing-agy"))
    monkeypatch.delenv("ANTIGRAVITY_GUARD_PUBLIC_REPOS", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    return Cli(monkeypatch, capsys, tmp_path / "data")


def test_capture_stores_a_scrubbed_entry_with_every_field(run: Cli, tmp_path: Path) -> None:
    code, out, err = run("blocked at /home/bob/x", "--component", "hooks", "--command", "verify --repo acme/app")
    assert (code, err) == (0, "")
    [entry] = run.entries
    assert entry["id"] in out
    assert set(entry) == {
        "id", "status", "timestamp", "text", "component", "command", "workspace_hash", "env_fingerprint",
    }  # fmt: skip
    assert entry["text"] == "blocked at <HOME>/x"
    assert (entry["status"], entry["component"]) == ("unreviewed", "hooks")
    assert entry["command"] == "verify --repo <PRIVATE_REPO>"
    assert entry["env_fingerprint"]["env_hash"]
    assert str(tmp_path) not in (run.data / "feedback.jsonl").read_text(encoding="utf-8")


def test_command_whitespace_is_normalized_to_none_and_over_limit_is_rejected(run: Cli) -> None:
    code, _, err = run("note", "--command", "  \t\n  ")
    assert (code, err) == (0, "")
    assert run.entries[-1]["command"] is None

    code, _, err = run("note", "--command", "x" * (feedback.MAX_COMMAND_CHARS + 1))
    assert code == 1
    assert f"{feedback.MAX_COMMAND_CHARS} characters" in err
    assert len(run.entries) == 1


@pytest.mark.parametrize("text", ["list is what broke", "delete\n", "scrub", "env", "--stdin"])
def test_stdin_always_captures_even_reserved_words(run: Cli, text: str) -> None:
    code, _, err = run("--stdin", stdin=text)
    assert code == 0, err
    assert [entry["text"] for entry in run.entries] == [text.strip("\n")]


def test_quoted_text_that_starts_with_a_reserved_word_is_captured(run: Cli) -> None:
    assert run("list is broken")[0] == 0
    assert run("--", "list")[0] == 0
    assert [entry["text"] for entry in run.entries] == ["list is broken", "list"]


@pytest.mark.parametrize("text", ["", "   ", "\n\t\n", "\x1b[0m\u200b"])
def test_empty_input_is_refused(run: Cli, text: str) -> None:
    for args, stdin in (((text,), None), (("--stdin",), text)):
        code, _, err = run(*args, stdin=stdin)
        assert code == 1
        assert "empty" in err
    assert not run.data.exists()


def test_oversized_input_needs_truncate(run: Cli) -> None:
    code, _, err = run("--stdin", stdin="x" * 4001)
    assert code == 1
    assert "4000 characters" in err
    assert not run.data.exists()
    assert run("--stdin", stdin="x" * 4000)[0] == 0
    assert run("--stdin", "--truncate", stdin="START" + "x" * 9000 + "END")[0] == 0
    text = run.entries[-1]["text"]
    assert len(text) <= 4000
    assert text.startswith("START") and text.endswith("END")


def test_text_that_grows_past_the_limit_when_redacted_is_refused(run: Cli) -> None:
    code, _, err = run("--stdin", stdin="a/b#1 " * 660)
    assert code == 1
    assert "longer than 4000" in err


def test_truncation_cannot_hide_a_secret_in_the_removed_part(run: Cli) -> None:
    code, _, err = run("--stdin", "--truncate", stdin="\n".join(["x"] * 50 + [TOKEN] + ["x"] * 50))
    assert code == 1
    assert "stdin line 51, column 1: github_token" in err
    assert not run.data.exists()


def test_truncate_refuses_an_oversized_marker(run: Cli) -> None:
    name = "ANTIGRAVITY-FEEDBACK-META"
    code, _, err = run("--stdin", "--truncate", stdin=f"<!-- {name}-START {'a' * 5000} {name}-END -->")
    assert code == 1
    assert "no room" in err


@pytest.mark.parametrize(
    "args",
    [
        ("--truncate", "text"),
        ("text", "--stdin"),
        (),
        ("scrub",),
        ("scrub", "text", "--stdin"),
    ],
)
def test_conflicting_or_missing_input_is_refused(run: Cli, args: tuple[str, ...]) -> None:
    code, _, err = run(*args)
    assert code == 1
    assert err.startswith("ERROR: ")
    assert not run.data.exists()


def test_invalid_text_encoding_is_refused(run: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["antigravity-guard", "feedback", "--stdin"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"\xff\xfe"), encoding="utf-8"))
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 1


@pytest.mark.parametrize(
    ("args", "stdin", "location"),
    [
        ((f"a {TOKEN}",), None, "text line 1, column 3: github_token"),
        (("--dry-run", TOKEN), None, "text line 1, column 1: github_token"),
        (("--stdin",), f"a\n{TOKEN}", "stdin line 2, column 1: github_token"),
        (("note", "--command", f"x {TOKEN}"), None, "--command line 1, column 3: github_token"),
        (("scrub", TOKEN), None, "text line 1, column 1: github_token"),
        (("scrub", "--stdin"), f"a\n{TOKEN}", "stdin line 2, column 1: github_token"),
    ],
)
def test_secrets_fail_with_location_and_pattern_only(
    run: Cli, args: tuple[str, ...], stdin: str | None, location: str
) -> None:
    code, out, err = run(*args, stdin=stdin)
    assert code == 1
    assert location in err
    assert out == ""
    assert not any(TOKEN[i : i + 8] in err for i in range(len(TOKEN) - 7))
    assert not run.data.exists()


def test_many_secrets_are_summarized(run: Cli) -> None:
    code, _, err = run("scrub", "--stdin", stdin=f"{TOKEN}\n" * 30)
    assert code == 1
    assert err.count("github_token") == 20
    assert "and 10 more" in err


@pytest.mark.parametrize(
    "args",
    [
        ("login", "--with-token", TOKEN),
        ("login", TOKEN),
        ("text", f"--{TOKEN}"),
        ("--component", TOKEN, "text"),
        ("list", TOKEN),
        ("list", "--limit", TOKEN),
        ("delete", "fb-1", TOKEN),
    ],
)
def test_usage_errors_never_repeat_a_secret(run: Cli, args: tuple[str, ...]) -> None:
    """argparse normally prints the arguments it rejects, and unquoted pasted text ends up there."""
    code, out, err = run(*args)
    assert code == 2
    assert TOKEN not in out + err


def test_dry_run_prints_scrubbed_text_and_writes_nothing(run: Cli) -> None:
    code, out, err = run("--dry-run", "mail bob@example.com")
    assert (code, out) == (0, "mail <EMAIL>\n")
    assert "nothing was written" in err
    assert not run.data.exists()


def test_scrub_prints_clean_text_and_writes_nothing(run: Cli) -> None:
    assert run("scrub", "at 10.0.0.1") == (0, "at <LOCAL_IP>\n", "")
    assert run("scrub", "--stdin", stdin="acme/app#1\n") == (0, "<PRIVATE_REPO>#1\n", "")
    assert run("scrub", "--stdin", stdin=" \n")[0] == 1
    assert run("scrub", "\x1b[0m\u200b")[0] == 1
    assert not run.data.exists()


def test_list_is_newest_first_limited_and_shows_both_statuses(run: Cli) -> None:
    for text in ("one", "two\nlines " + "x" * 200, "three"):
        run(text, "--component", "cli")
    first = run.entries[0]["id"]
    rewrite_jsonl(run.data / "feedback.jsonl", lambda e: {**e, "status": "filed"} if e["id"] == first else e)

    code, out, err = run("list")
    lines = out.splitlines()
    assert (code, err) == (0, "")
    assert lines[0] == "Feedback Entries: 2 unreviewed, 1 filed"
    assert [line.split()[1] for line in lines[1:]] == ["unreviewed", "unreviewed", "filed"]
    assert "[cli]  three" in lines[1]
    assert "two lines" in lines[2] and lines[2].endswith("...")

    code, out, _ = run("list", "--limit", "1", "--json")
    payload = json.loads(out)
    assert code == 0
    assert (payload["unreviewed"], payload["filed"]) == (2, 1)
    assert [entry["text"] for entry in payload["entries"]] == ["three"]


@pytest.mark.parametrize("limit", ["0", "-1", "x"])
def test_list_rejects_a_bad_limit(run: Cli, limit: str) -> None:
    code, _, err = run("list", f"--limit={limit}")
    assert code == 2
    assert "1 or more" in err


def test_list_cue_appears_on_stderr_at_the_threshold(run: Cli) -> None:
    for i in range(feedback.UNREVIEWED_CUE_THRESHOLD):
        assert run("list")[2] == ""
        run(f"note {i}")
    code, out, err = run("list", "--json")
    assert code == 0
    assert "5 Feedback Entries are unreviewed." in err
    assert json.loads(out)["unreviewed"] == 5


def test_list_skips_corrupt_and_foreign_lines_with_one_warning(run: Cli) -> None:
    run("good")
    with (run.data / "feedback.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"id": \n{"id":"x","status":"other","text":"t"}\n')
    code, out, err = run("list")
    assert code == 0
    assert "good" in out
    assert err.count("skipped 2 corrupt line(s)") == 1


def test_delete_one_entry_then_clear(run: Cli) -> None:
    for text in ("one", "two", "three"):
        run(text)
    assert run("delete", run.entries[1]["id"])[0] == 0
    assert [entry["text"] for entry in run.entries] == ["one", "three"]

    code, _, err = run("delete", "fb-unknown")
    assert code == 1
    assert "fb-unknown" not in err

    assert run("delete", "--clear") == (0, "Deleted every Feedback Entry.\n", "")
    assert not (run.data / "feedback.jsonl").exists()
    assert run("delete", "--clear") == (0, "There are no Feedback Entries.\n", "")


@pytest.mark.parametrize("args", [("delete",), ("delete", "fb-1", "--clear")])
def test_delete_needs_exactly_one_target(run: Cli, args: tuple[str, ...]) -> None:
    assert run(*args)[0] == 2


def test_env_prints_the_fingerprint(run: Cli) -> None:
    code, out, _ = run("env", "--json")
    assert code == 0
    payload = json.loads(out)
    assert {"guard_version", "os", "python", "agy", "gh", "git", "infigraph_dir", "env_hash"} == set(payload)
    code, text, _ = run("env")
    assert code == 0
    assert "agy: unknown" in text
    assert f"env_hash: {payload['env_hash']}" in text


def test_symlinked_storage_is_refused(run: Cli, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    run.data.symlink_to(tmp_path / "elsewhere")
    for args in (("note",), ("list",), ("delete", "--clear")):
        code, _, err = run(*args)
        assert code == 1
        assert "symlink" in err
    assert list((tmp_path / "elsewhere").iterdir()) == []
    assert unreviewed_feedback_summary() == {"unreviewed": 0, "filed": 0, "cue": None}


def test_summary_is_importable_and_reads_the_ledger(run: Cli) -> None:
    assert unreviewed_feedback_summary() == {"unreviewed": 0, "filed": 0, "cue": None}
    assert not run.data.exists()
    run("note")
    assert unreviewed_feedback_summary() == {"unreviewed": 1, "filed": 0, "cue": None}


def test_new_subcommands_plug_into_the_dispatch_table(run: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    """Later features add one table entry; the parser, help text, and dispatch pick it up."""

    def add_arguments(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--times", type=int)

    extra = feedback_cli.FeedbackSubcommand("Do more", add_arguments, lambda args: args.times)
    monkeypatch.setitem(cli.FEEDBACK_SUBCOMMANDS, "extra", extra)
    assert run("extra", "--times", "7")[0] == 7
    assert "Do more" in run("--help")[1]
    assert "usage: antigravity-guard feedback extra" in run("extra", "--help")[1]


def test_telemetry_alias_runs_the_same_feedback_command(run: Cli) -> None:
    """ADR-0006: `antigravity-telemetry feedback` behaves like `antigravity-guard feedback`."""
    assert run("via the alias", module=legacy_cli)[0] == 0
    code, out, _ = run("list", module=legacy_cli)
    assert code == 0
    assert "via the alias" in out
    assert out == run("list")[1]
