"""`antigravity-guard workflow` CLI: the Claude Code adapter's native entry seam.

All subcommands print JSON and exit non-zero with an actionable `error` on any
protocol, capability, or provenance failure (fail closed).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from antigravity_guard.workflow_adapter import WorkflowSession, json_dumps, support_matrix
from antigravity_guard.workflow_engine import WORKFLOW_SPECS, WorkflowProtocolError


def add_workflow_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = subparsers.add_parser("workflow", help="Drive a Bundled Workflow through the shared engine (host adapters)")
    sub = p.add_subparsers(dest="workflow_command", required=True)
    sub.add_parser("matrix", help="Print the workflow x host-mode support matrix")

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--repo-root", type=Path, default=Path.cwd())
        sp.add_argument("--harness", choices=("antigravity", "claude"), default="claude")
        sp.add_argument(
            "--mode",
            choices=("run_workflow", "terminal", "ide", "noninteractive"),
            default=None,
            help="Host mode (default: run_workflow for antigravity, terminal for claude)",
        )
        sp.add_argument(
            "--grant",
            action="append",
            default=[],
            help="Attest a host capability backed by the host's own permission controls (host.git_mutation)",
        )

    sp = sub.add_parser("start", help="Create a persisted run from canonical workflow arguments")
    common(sp)
    sp.add_argument("workflow_id", choices=sorted(WORKFLOW_SPECS))
    sp.add_argument("--args", default="{}", help="Canonical workflow arguments as a JSON object")
    for name, helptext in (
        ("next", "Show pending requests / status for a run (resume entry point)"),
        ("advance", "Advance a run whose current phase is fully answered"),
    ):
        sp = sub.add_parser(name, help=helptext)
        common(sp)
        sp.add_argument("run_id")
    sp = sub.add_parser("request", help="Issue (or re-fetch) the work request for the current phase")
    common(sp)
    sp.add_argument("run_id")
    sp.add_argument("--payload", default="{}", help="Request payload as a JSON object")
    sp = sub.add_parser("submit", help="Submit a correlated work result as JSON")
    common(sp)
    sp.add_argument("run_id")
    sp.add_argument("--result", required=True, help="WorkResult JSON, or @path to a JSON file")
    sp.add_argument("--parent-transcript", type=Path, default=None, help="Parent transcript for corroboration")


def _json_arg(value: str) -> Any:
    if value.startswith("@"):
        value = Path(value[1:]).read_text(encoding="utf-8")
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise WorkflowProtocolError(f"invalid JSON argument: {exc}") from exc


def _dispatch(args: argparse.Namespace) -> Any:
    if args.workflow_command == "matrix":
        return support_matrix()
    mode = args.mode or ("run_workflow" if args.harness == "antigravity" else "terminal")
    session = WorkflowSession(args.repo_root, harness=args.harness, mode=mode, granted=tuple(args.grant))
    if args.workflow_command == "start":
        state = session.start(args.workflow_id, _json_arg(args.args))
        return {"run_id": state.run_id, "phase": state.current_phase, "phases": list(state.phases)}
    if args.workflow_command == "next":
        return session.next_action(args.run_id)
    if args.workflow_command == "advance":
        return session.advance(args.run_id)
    if args.workflow_command == "request":
        return session.issue_request(args.run_id, _json_arg(args.payload)).to_dict()
    transcript = args.parent_transcript
    return session.submit(
        args.run_id, _json_arg(args.result), verify_transcripts=transcript is not None, parent_transcript=transcript
    )


def run_workflow_command(args: argparse.Namespace) -> int:
    try:
        print(json_dumps(_dispatch(args)))
    except (WorkflowProtocolError, OSError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    return 0
