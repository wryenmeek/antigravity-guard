"""#42: CLI parity between `build_parser()`, README.md `## CLI Reference`, and the plugin skill."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import cast

import pytest

from antigravity_guard.cli import build_parser

REPO_ROOT = Path(__file__).resolve().parents[2]
README = REPO_ROOT / "README.md"
SKILL_MD = REPO_ROOT / "plugin" / "skills" / "antigravity-guard" / "SKILL.md"

# Harness hook handlers are invoked by hook manifests, not by people, so they stay out of the CLI references.
INTERNAL_COMMANDS = frozenset({"hook-pre-tool", "hook-post-tool", "hook-stop"})

_FENCE_RE = re.compile(r"^```[^\n]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
_COMMAND_LINE_RE = re.compile(r"^antigravity-guard\s+(?P<command>[a-z][a-z0-9-]*)(?P<rest>.*)$")
_OPTION_RE = re.compile(r"(?<![\w-])--[a-z0-9][a-z0-9-]*")

CommandInventory = dict[str, list[tuple[str, ...]]]
DocInventory = dict[str, set[str]]


def subcommands(parser: argparse.ArgumentParser) -> argparse._SubParsersAction[argparse.ArgumentParser]:
    """Returns the parser's subcommand action."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return cast("argparse._SubParsersAction[argparse.ArgumentParser]", action)
    raise AssertionError("build_parser() defines no subcommands")


def parser_inventory(parser: argparse.ArgumentParser) -> CommandInventory:
    """Maps each public subcommand to its option-string groups (one tuple per argparse action, aliases kept)."""
    inventory: CommandInventory = {}
    for name, sub in subcommands(parser).choices.items():
        if name in INTERNAL_COMMANDS:
            continue
        inventory[name] = [
            tuple(action.option_strings)
            for action in sub._actions
            if action.option_strings and not isinstance(action, argparse._HelpAction)
        ]
    return inventory


def doc_inventory(markdown: str) -> DocInventory:
    """Collects `antigravity-guard <command> --flags` usage lines from fenced code blocks."""
    inventory: DocInventory = {}
    for block in _FENCE_RE.findall(markdown):
        for line in block.splitlines():
            match = _COMMAND_LINE_RE.match(line.strip())
            if match and match.group("command") not in INTERNAL_COMMANDS:
                options = set(_OPTION_RE.findall(match.group("rest").split("#", 1)[0]))
                inventory.setdefault(match.group("command"), set()).update(options)
    return inventory


def readme_cli_reference(text: str) -> str:
    """Returns the `## CLI Reference` section of README.md."""
    start = text.index("## CLI Reference")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def parity_drift(expected: CommandInventory, documented: DocInventory, surface: str) -> list[str]:
    """Lists undocumented and stale subcommands/options for one documentation surface."""
    drift = [f"{surface}: undocumented subcommand `{cmd}`" for cmd in sorted(expected.keys() - documented.keys())]
    drift += [f"{surface}: stale subcommand `{cmd}`" for cmd in sorted(documented.keys() - expected.keys())]
    for cmd in sorted(expected.keys() & documented.keys()):
        groups, flags = expected[cmd], documented[cmd]
        drift += [
            f"{surface}: undocumented option `{cmd} {group[-1]}`" for group in groups if not flags.intersection(group)
        ]
        known = {opt for group in groups for opt in group}
        drift += [f"{surface}: stale option `{cmd} {flag}`" for flag in sorted(flags - known)]
    return drift


def _surfaces() -> dict[str, DocInventory]:
    return {
        "README.md (## CLI Reference)": doc_inventory(readme_cli_reference(README.read_text(encoding="utf-8"))),
        "plugin/skills/antigravity-guard/SKILL.md": doc_inventory(SKILL_MD.read_text(encoding="utf-8")),
    }


@pytest.mark.parametrize("surface", sorted(_surfaces()))
def test_cli_reference_matches_parser(surface: str) -> None:
    """Every public subcommand and option is documented, and nothing documented is stale."""
    drift = parity_drift(parser_inventory(build_parser()), _surfaces()[surface], surface)
    assert not drift, "CLI documentation drift:\n" + "\n".join(f"  - {d}" for d in drift)


def test_internal_hook_commands_are_allowlisted_not_documented() -> None:
    """Only the three harness hook handlers are excluded, and they do exist on the parser."""
    assert set(subcommands(build_parser()).choices) >= INTERNAL_COMMANDS
    assert INTERNAL_COMMANDS.isdisjoint(parser_inventory(build_parser()))


def test_undocumented_subcommand_and_option_fail_with_named_drift() -> None:
    """Injected parser additions are reported by name for the affected surface."""
    parser = build_parser()
    sub_action = subcommands(parser)
    sub_action.choices["prune"].add_argument("--dry-run", action="store_true")
    sub_action.add_parser("brand-new")

    drift = parity_drift(parser_inventory(parser), _surfaces()["plugin/skills/antigravity-guard/SKILL.md"], "SKILL")
    assert "SKILL: undocumented subcommand `brand-new`" in drift
    assert "SKILL: undocumented option `prune --dry-run`" in drift


def test_stale_documentation_entries_fail_with_named_drift() -> None:
    """Documented commands or options the parser no longer has are reported as stale."""
    doc = (
        "```bash\n"
        "antigravity-guard prune [--cwd PATH] [--quiet] [--legacy-flag]\n"
        "antigravity-guard retired-command [--x]\n"
        "antigravity-guard hook-stop --harness claude\n"
        "```\n"
    )
    expected = {k: v for k, v in parser_inventory(build_parser()).items() if k == "prune"}
    drift = parity_drift(expected, doc_inventory(doc), "README")
    assert drift == ["README: stale subcommand `retired-command`", "README: stale option `prune --legacy-flag`"]


def test_aliases_and_prose_mentions() -> None:
    """Any alias documents an option; usage outside fenced code blocks and after `#` is ignored."""
    doc = (
        "Run `antigravity-guard audit-skills --bogus` in prose.\n\n"
        "```bash\n"
        "antigravity-guard audit-skills [--repo-root PATH] [--limit 30] [--check-promotion] [--strict] [--json]"
        "  # --also-ignored\n"
        "```\n"
    )
    expected = {k: v for k, v in parser_inventory(build_parser()).items() if k == "audit-skills"}
    assert parity_drift(expected, doc_inventory(doc), "doc") == []
