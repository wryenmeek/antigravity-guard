"""`antigravity-guard feedback` CLI: local capture plus the `FEEDBACK_SUBCOMMANDS` dispatch table.

`feedback "<text>"` captures a note, and `feedback <subcommand>` runs an entry of `FEEDBACK_SUBCOMMANDS`. Only the
first argument is compared with the subcommand names, so `feedback --stdin` always captures, whatever the text says.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from antigravity_guard.env_fingerprint import env_fingerprint
from antigravity_guard.feedback import (
    COMPONENTS,
    FeedbackError,
    clear_feedback,
    delete_feedback,
    list_feedback,
    prepare_feedback,
    record_feedback,
    unreviewed_feedback_summary,
)
from antigravity_guard.scrubber import (
    PUBLIC_REPOS_ENV,
    SecretFoundError,
    find_secrets,
    local_scrub_context,
    normalize_text,
    scrub_text,
)

_MAX_REPORTED_SECRETS = 20
_PREVIEW_CHARS = 100


@dataclass(frozen=True)
class FeedbackSubcommand:
    """One `feedback <name>` command: its help line, its arguments, and its handler."""

    help: str
    add_arguments: Callable[[argparse.ArgumentParser], None]
    run: Callable[[argparse.Namespace], int]


class FeedbackArgumentParser(argparse.ArgumentParser):
    """An argument parser whose errors never repeat a secret from the command line."""

    def parse_known_args(self, args: Any = None, namespace: Any = None) -> tuple[Any, list[str]]:
        parsed, extras = super().parse_known_args(args, namespace)
        if extras:  # the top-level parser would print them
            self.error('unexpected arguments; quote the text as one argument ("<text>") or pass it with --stdin')
        return parsed, []

    def error(self, message: str) -> NoReturn:
        super().error(
            "invalid arguments (details withheld: they may hold a secret)" if find_secrets(message) else message
        )


class _RoutingParser(FeedbackArgumentParser):
    """The `feedback` parser: hands over to a subcommand's own parser when the first argument names one."""

    def parse_known_args(self, args: Any = None, namespace: Any = None) -> tuple[Any, list[str]]:
        argv = list(sys.argv[1:] if args is None else args)
        if argv and argv[0] in FEEDBACK_SUBCOMMANDS:
            return _subcommand_parser(self.prog, argv[0]).parse_known_args(argv[1:], namespace)
        return super().parse_known_args(argv, namespace)


def _subcommand_parser(prog: str, name: str) -> FeedbackArgumentParser:
    subcommand = FEEDBACK_SUBCOMMANDS[name]
    parser = FeedbackArgumentParser(prog=f"{prog} {name}", description=subcommand.help)
    subcommand.add_arguments(parser)
    parser.set_defaults(run_feedback=subcommand.run)
    return parser


def add_feedback_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    summary = "Record a local note about Antigravity Guard friction, or manage recorded notes"
    listed = subparsers.add_parser("feedback", help=summary)
    lines = [f"  {name:<8} {sub.help}" for name, sub in FEEDBACK_SUBCOMMANDS.items()]
    parser = _RoutingParser(
        prog=listed.prog,
        description=f"{summary}. Everything stays on this machine.",
        epilog="subcommands (`feedback <subcommand> --help` for options):\n"
        + "\n".join(lines)
        + f"\n\nRepository names are redacted unless listed as owner/name in {PUBLIC_REPOS_ENV}."
        "\nRedaction is pattern-based: read the text with --dry-run first if it may name a private project.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_text_arguments(parser)
    parser.add_argument(
        "--truncate", action="store_true", help="With --stdin: shorten long input (first and last lines)"
    )
    parser.add_argument("--component", choices=COMPONENTS, default=None, help="Part of Antigravity Guard concerned")
    # `dest` must not be `command`: the top-level parser uses that name for the subcommand.
    parser.add_argument("--command", dest="guard_command", default=None, metavar="NAME", help="Command concerned")
    parser.add_argument("--dry-run", action="store_true", help="Print the scrubbed text and write nothing")
    parser.set_defaults(run_feedback=_run_capture)
    subparsers.choices["feedback"] = parser  # keep the listing entry, but parse with the routing parser


def _add_text_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", nargs="?", default=None, help="The text, quoted as one argument")
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read the text from standard input (keeps pasted logs out of shell history)",
    )


def _read_text(args: argparse.Namespace) -> tuple[str, str]:
    """Returns the input and the name its secret locations are reported under."""
    if args.stdin == (args.text is not None):
        raise FeedbackError('Pass either "<text>" or --stdin.')
    if not args.stdin:
        return args.text, "text"
    try:
        return sys.stdin.read(), "stdin"
    except UnicodeDecodeError:
        raise FeedbackError("Standard input is not valid text.") from None


def _run_capture(args: argparse.Namespace) -> int:
    if args.truncate and not args.stdin:
        raise FeedbackError("--truncate requires --stdin.")
    text, source = _read_text(args)
    cwd = Path.cwd()
    draft = prepare_feedback(
        text, cwd, component=args.component, command=args.guard_command, truncate=args.truncate, source=source
    )
    if args.dry_run:
        print(draft.text)
        sys.stderr.write("Dry run: nothing was written.\n")
        return 0
    entry = record_feedback(draft, cwd)
    print(f"Recorded Feedback Entry {entry['id']} on this machine; nothing was sent.")
    return 0


def _positive_int(value: str) -> int:
    if not value.isdecimal() or int(value) < 1:
        raise argparse.ArgumentTypeError("must be a whole number, 1 or more")
    return int(value)


def _add_list_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=_positive_int, default=20, help="Newest entries to show (default: 20)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")


def _preview(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= _PREVIEW_CHARS else line[: _PREVIEW_CHARS - 3] + "..."


def _run_list(args: argparse.Namespace) -> int:
    entries = list_feedback()
    shown = entries[: args.limit]
    summary = unreviewed_feedback_summary(entries)
    if args.as_json:
        counts: dict[str, Any] = {key: summary[key] for key in ("unreviewed", "filed")}
        print(json.dumps({**counts, "entries": shown}, indent=2))
    else:
        print(f"Feedback Entries: {summary['unreviewed']} unreviewed, {summary['filed']} filed")
        for entry in shown:
            component = f" [{entry['component']}]" if entry.get("component") else ""
            print(
                f"  {entry['id']}  {entry['status']}  {entry.get('timestamp', '')}{component}  {_preview(entry['text'])}"
            )
    if summary["cue"]:
        sys.stderr.write(f"{summary['cue']}\n")
    return 0


def _add_delete_arguments(parser: argparse.ArgumentParser) -> None:
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "entry_id", nargs="?", default=None, metavar="ID", help="Feedback Entry ID, from `feedback list`"
    )
    target.add_argument("--clear", action="store_true", help="Delete every Feedback Entry")


def _run_delete(args: argparse.Namespace) -> int:
    if args.clear:
        print("Deleted every Feedback Entry." if clear_feedback() else "There are no Feedback Entries.")
        return 0
    if not delete_feedback(args.entry_id):
        raise FeedbackError("No Feedback Entry has that ID; see `feedback list`.")
    print("Deleted 1 Feedback Entry.")
    return 0


def _run_scrub(args: argparse.Namespace) -> int:
    text, source = _read_text(args)
    if not normalize_text(text).strip():
        raise FeedbackError("There is no text to scrub.")
    clean = scrub_text(text, local_scrub_context(Path.cwd()), source=source)
    sys.stdout.write(clean if clean.endswith("\n") else clean + "\n")
    return 0


def _add_env_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")


def _run_env(args: argparse.Namespace) -> int:
    fingerprint = env_fingerprint(Path.cwd())
    if args.as_json:
        print(json.dumps(fingerprint, indent=2))
    else:
        for key, value in fingerprint.items():
            print(f"{key}: {'unknown' if value is None else str(value).lower() if isinstance(value, bool) else value}")
    return 0


FEEDBACK_SUBCOMMANDS: dict[str, FeedbackSubcommand] = {
    "list": FeedbackSubcommand("List recorded Feedback Entries, newest first", _add_list_arguments, _run_list),
    "delete": FeedbackSubcommand("Delete one Feedback Entry, or all of them", _add_delete_arguments, _run_delete),
    "scrub": FeedbackSubcommand(
        "Print text with private details redacted, or fail if it holds a secret", _add_text_arguments, _run_scrub
    ),
    "env": FeedbackSubcommand("Print the environment fingerprint stored with feedback", _add_env_arguments, _run_env),
}


def run_feedback_command(args: argparse.Namespace) -> int:
    """Runs the parsed `feedback` command; returns 1 with a stderr message on any refusal."""
    try:
        return args.run_feedback(args)
    except SecretFoundError as exc:
        sys.stderr.write("Refused: the input holds a secret. Remove it and try again.\n")
        for hit in exc.hits[:_MAX_REPORTED_SECRETS]:
            sys.stderr.write(f"  - {hit}\n")
        if len(exc.hits) > _MAX_REPORTED_SECRETS:
            sys.stderr.write(f"  ... and {len(exc.hits) - _MAX_REPORTED_SECRETS} more\n")
    except (FeedbackError, OSError) as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
    return 1
