"""#118: global skill-catalog budget in `discover-skills` and the `skill-catalog-audit` Bundled Workflow."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from antigravity_guard import cli, plugin_sync, skill_discovery
from antigravity_guard import workflows as wf

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = 1_800_000_000.0
DAY = 86_400
SKILLS = ".gemini/config/skills"
PLUGINS = ".gemini/config/plugins"
RECENT = "2027-01-14T00:00:00Z"  # one day before NOW
OLD = "2026-11-01T00:00:00Z"  # more than 30 days before NOW

Entry = dict[str, Any]


@pytest.fixture(autouse=True)
def _no_live_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keeps every test away from the real home directory and environment."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for var in ("AGY_SKILL_TOKEN_BUDGET", "AGY_SKILL_COUNT_BUDGET", "ANTIGRAVITY_BRAIN_DIR"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


def _skill(home: Path, name: str, description: str = "", *, root: str = SKILLS) -> Path:
    skill_dir = home / root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    text = f"---\nname: {name}\ndescription: {description or 'About ' + name}\n---\nBody that is not always loaded.\n"
    (skill_dir / "SKILL.md").write_text(text, encoding="utf-8")
    return skill_dir


def _call(tool: str, **args: Any) -> Entry:
    return {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": tool, "args": args}]}


def _transcript(
    home: Path, cid: str, *entries: Entry | str, name: str = "transcript.jsonl", age_days: float = 1, app: str = ""
) -> Path:
    path = home / ".gemini" / f"antigravity{app}" / "brain" / cid / ".system_generated" / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(e if isinstance(e, str) else json.dumps(e) for e in entries), encoding="utf-8")
    modified = NOW - age_days * DAY
    os.utime(path, (modified, modified))
    return path


def _audit(home: Path, **kwargs: Any) -> dict[str, Any]:
    return wf.audit_skill_catalog(home=home, now=NOW, **kwargs)


# --- token estimate, scan, and budget -------------------------------------------------------------------------------


def test_frontmatter_tokens_are_ceil_of_a_quarter_of_the_length() -> None:
    assert skill_discovery.estimate_frontmatter_tokens("---\nname: ab\n---\nlong body " + "x" * 400) == 2  # 8 / 4
    assert skill_discovery.estimate_frontmatter_tokens("---\nname: abc\n---\n") == 3  # ceil(9 / 4)
    assert skill_discovery.estimate_frontmatter_tokens("no frontmatter") == 0


def test_scan_counts_only_always_loaded_global_skills(home: Path) -> None:
    _skill(home, "standalone")
    _skill(home, "from-plugin", root=f"{PLUGINS}/demo/skills")
    _skill(home, "copy", root=f"{PLUGINS}/broken-manifest/skills")
    (home / PLUGINS / "broken-manifest" / "plugin.json").write_text("{bad", encoding="utf-8")
    _skill(home, "off", root=f"{PLUGINS}/off/skills")
    (home / PLUGINS / "off" / "plugin.json").write_text('{"disabled": true}', encoding="utf-8")
    _skill(home, "agents-only", root=".agents/skills")
    _skill(home, "claude-only", root=".claude/skills")
    _skill(home, ".hidden")
    (home / SKILLS / "gone").symlink_to(home / "nowhere")
    found = {s.name: s.plugin for s in skill_discovery.scan_global_skills(home)}
    assert found == {"standalone": None, "from-plugin": "demo", "copy": "broken-manifest"}


def test_scan_of_a_missing_home_is_empty(home: Path) -> None:
    assert skill_discovery.scan_global_skills(home / "missing") == []


def test_budget_comes_from_args_then_env_then_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    assert skill_discovery.resolve_skill_budget() == (4000, 35)
    monkeypatch.setenv("AGY_SKILL_TOKEN_BUDGET", "1234")
    monkeypatch.setenv("AGY_SKILL_COUNT_BUDGET", "7")
    assert skill_discovery.resolve_skill_budget() == (1234, 7)
    assert skill_discovery.resolve_skill_budget(token_budget=9, skill_budget=2) == (9, 2)


@pytest.mark.parametrize("value", ["", "lots", "4.5", "0", "-1", "9" * 5000], ids=lambda v: v[:5] or "empty")
def test_unusable_env_budget_falls_back_to_the_default(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("AGY_SKILL_TOKEN_BUDGET", value)
    monkeypatch.setenv("AGY_SKILL_COUNT_BUDGET", value)
    assert skill_discovery.resolve_skill_budget() == (4000, 35)


@pytest.mark.parametrize("kwargs", [{"token_budget": 0}, {"skill_budget": "35"}, {"days": True}, {"days": -1}])
def test_invalid_arguments_are_rejected_by_name(home: Path, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=f"{next(iter(kwargs))} must be a positive integer"):
        _audit(home, **kwargs)


# --- discover-skills ------------------------------------------------------------------------------------------------


def _run_discover(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    with patch("sys.argv", ["antigravity-guard", "discover-skills", *args]), pytest.raises(SystemExit) as exit_info:
        cli.main()
    code = exit_info.value.code
    assert isinstance(code, int)
    return code, capsys.readouterr().out


def test_discover_skills_is_silent_within_budget(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _skill(home, "one")
    code, out = _run_discover(capsys)
    assert code == 0 and "WARNING" not in out
    code, out = _run_discover(capsys, "--json")
    catalog = json.loads(out)
    expected = math.ceil(len("name: one\ndescription: About one") / 4)
    assert code == 0
    assert catalog["estimated_frontmatter_tokens"] == expected and catalog["budget_exceeded"] is False


@pytest.mark.parametrize("var", ["AGY_SKILL_TOKEN_BUDGET", "AGY_SKILL_COUNT_BUDGET"])
def test_discover_skills_warns_but_exits_zero_over_either_budget(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    _skill(home, "one")
    _skill(home, "two")
    monkeypatch.setenv(var, "1")
    code, out = _run_discover(capsys)
    assert code == 0
    assert "WARNING: global SKILL.md frontmatter" in out and "2 skill(s)" in out and "skill-catalog-audit" in out
    code, out = _run_discover(capsys, "--json")
    assert code == 0 and json.loads(out)["budget_exceeded"] is True


def test_discover_skills_budget_includes_skills_linked_by_the_same_run(home: Path) -> None:
    _skill(home, "loose", root=".agents/skills")
    assert skill_discovery.discover_skills(None, home=home)["global_skills"] == 0
    assert skill_discovery.discover_skills(None, home=home, link_missing=True)["global_skills"] == 1


# --- transcript use -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "entry",
    [
        _call("view_file", AbsolutePath="/h/.gemini/config/skills/tidy-code/SKILL.md"),
        _call("view_file", AbsolutePath='"/h/.gemini/config/skills/tidy-code/SKILL.md"'),  # value kept JSON-quoted
        _call("run_command", CommandLine="cat ~/.gemini/config/skills/tidy-code/SKILL.md"),
        _call("run_command", CommandLine="cat /h/tidy-code/SKILL.md 2>/dev/null | head > /tmp/x"),
        _call("run_command", CommandLine="cd /h && git status; sed -n 1,40p skills/tidy-code/SKILL.md"),
        _call("run_command", CommandLine="./scripts/invoke-skill.sh tidy-code --all"),
        _call("Skill", skill="demo:tidy-code"),
        _call("invoke_subagent", Subagents=[{"Prompt": "Run the tidy_code skill on src/"}]),
        _call("invoke_subagent", Prompt="Use `tidy-code`."),
        {"type": "USER_INPUT", "content": "<USER_REQUEST>\n/tidy-code src\n</USER_REQUEST>"},
        {"tool": "view_file", "args": {"AbsolutePath": "/p/skills/tidy-code/SKILL.md"}},
    ],
    ids=[
        "read",
        "quoted",
        "cat",
        "cat-redirect",
        "sed-print",
        "invoke",
        "skill-tool",
        "delegate",
        "delegate-code",
        "slash",
        "top-level",
    ],
)
def test_usage_counts_each_way_a_skill_is_used(home: Path, entry: Entry) -> None:
    _transcript(home, "s1", entry, entry)
    usage = wf.collect_skill_usage(now=NOW)
    assert (usage.sessions, usage.by_skill["tidy_code"], usage.skipped_lines) == (1, 1, 0)


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "SYSTEM_MESSAGE", "content": "Skills:\n- tidy-code (/h/skills/tidy-code/SKILL.md)"},
        {"type": "GENERIC", "content": "found /h/skills/tidy-code/SKILL.md"},
        _call("write_to_file", TargetFile="/h/skills/tidy-code/SKILL.md"),
        *(
            _call("run_command", CommandLine=command)
            for command in (
                "sed -i 's/a/b/' skills/tidy-code/SKILL.md",
                "sed -E -i.bak 's/a/b/' skills/tidy-code/SKILL.md",
                "cat > skills/tidy-code/SKILL.md <<EOF\nx\nEOF",
                "echo x | tee -a skills/tidy-code/SKILL.md",
                "cd /h && rm skills/tidy-code/SKILL.md",
                "git add skills/tidy-code/SKILL.md && git commit -m x",
            )
        ),
        {**_call("view_file", AbsolutePath="/h/skills/tidy-code/SKILL.md"), "status": "ERROR"},
        {**_call("view_file", AbsolutePath="/h/skills/tidy-code/SKILL.md"), "created_at": OLD},
        {"type": "USER_INPUT", "content": "Open /srv/tidy-code/main.py and https://x.io/tidy-code/a"},
        {"tool_calls": "SKILL.md", "args": ["SKILL.md"]},
        {"tool_calls": [{"name": {"SKILL.md": 1}}]},
        ["SKILL.md"],
    ],
    ids=[
        "catalog",
        "output",
        "edit",
        "sed",
        "sed-e",
        "cat-to",
        "tee",
        "rm",
        "git",
        "error",
        "old",
        "path",
        "bad-shape",
        "bad-name",
        "not-object",
    ],
)
def test_usage_ignores_listings_edits_errors_and_old_entries(home: Path, entry: Any) -> None:
    _transcript(home, "s1", entry)
    usage = wf.collect_skill_usage(now=NOW)
    assert usage.sessions == 1 and usage.by_skill["tidy_code"] == 0


def test_usage_window_and_all_default_brain_dirs(home: Path) -> None:
    read = {**_call("view_file", AbsolutePath="/s/tdd/SKILL.md"), "created_at": RECENT}
    for app in ("", "-ide", "-cli"):
        _transcript(home, "s1", read, app=app)
    _transcript(home, "stale", read, age_days=31)
    assert wf.collect_skill_usage(now=NOW)[:2] == (3, {"tdd": 3})
    assert wf.collect_skill_usage(60, now=NOW).sessions == 4


def test_usage_honors_brain_dir_env_and_missing_directories(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert wf.collect_skill_usage(now=NOW) == (0, {}, 0)
    _transcript(tmp_path, "s1", _call("view_file", Path="/s/tdd/SKILL.md"))
    monkeypatch.setenv("ANTIGRAVITY_BRAIN_DIR", str(tmp_path / ".gemini" / "antigravity" / "brain"))
    assert wf.collect_skill_usage(now=NOW).by_skill == {"tdd": 1}


def test_corrupt_and_cut_lines_are_skipped_and_counted(home: Path) -> None:
    whole = json.dumps(_call("view_file", AbsolutePath="/s/tdd/SKILL.md"))
    path = _transcript(home, "s1", "\x00\x01 SKILL.md {", whole, "[" * 100_000 + " SKILL.md", whole[:-20])
    with path.open("ab") as fh:
        fh.write(b"\n\xff\xfe SKILL.md")
    os.utime(path, (NOW, NOW))
    usage = wf.collect_skill_usage(now=NOW)
    assert (usage.sessions, usage.by_skill, usage.skipped_lines) == (1, {"tdd": 1}, 4)


def test_unreadable_transcript_is_counted_as_skipped(home: Path) -> None:
    logs = _transcript(home, "s1", "x").parent
    (logs / "transcript.jsonl").unlink()
    (logs / "transcript.jsonl").mkdir()
    os.utime(logs / "transcript.jsonl", (NOW, NOW))
    assert wf.collect_skill_usage(now=NOW) == (1, {}, 1)


@pytest.mark.parametrize(
    ("compact", "reads_full"),
    [
        ([{"type": "PLANNER_RESPONSE", "truncated_fields": ["tool_calls"]}], True),
        ([{"type": "USER_INPUT", "content": "/tr", "truncated_fields": ["content"]}], True),
        (['{"tool_calls": [{"name": "view_file", "args": {"AbsolutePath": "/s/tdd/SKILL.md'], True),
        (None, True),
        ([{"type": "GENERIC", "content": "SKILL.md", "truncated_fields": ["content"]}], False),
        ([_call("view_file", AbsolutePath="/s/grilling/SKILL.md")], False),
    ],
    ids=["cut-call", "cut-input", "cut-line", "absent", "cut-output", "complete"],
)
def test_full_transcript_is_read_only_when_the_compact_one_can_hide_use(
    home: Path, compact: list[Entry | str] | None, reads_full: bool
) -> None:
    if compact is not None:
        _transcript(home, "s1", *compact)
    _transcript(home, "s1", _call("view_file", AbsolutePath="/s/tdd/SKILL.md"), name="transcript_full.jsonl")
    usage = wf.collect_skill_usage(now=NOW)
    assert usage.sessions == 1 and usage.skipped_lines == 0
    assert (usage.by_skill["tdd"] == 1) is reads_full


def test_cut_transcript_without_a_full_one_is_reported(home: Path) -> None:
    """Use that a cut entry hides cannot be recovered, so the report must say that some use may be missing."""
    _transcript(home, "s1", {"type": "PLANNER_RESPONSE", "truncated_fields": ["tool_calls"]})
    assert wf.collect_skill_usage(now=NOW) == (1, {}, 1)


def test_transcripts_are_streamed_line_by_line(home: Path) -> None:
    """The scan never asks for the whole file at once."""
    _transcript(home, "s1", _call("view_file", AbsolutePath="/s/tdd/SKILL.md"))
    with (
        patch.object(Path, "read_text", side_effect=AssertionError("read whole file")),
        patch.object(Path, "read_bytes", side_effect=AssertionError("read whole file")),
    ):
        assert wf.collect_skill_usage(now=NOW).by_skill == {"tdd": 1}


# --- duplicates and the zero-use plan -------------------------------------------------------------------------------


def test_duplicates_by_name_and_by_description(home: Path) -> None:
    _skill(home, "to-issues", "Slice a plan.")
    _skill(home, "to_issues", "Another text.", root=f"{PLUGINS}/demo/skills")
    _skill(home, "slicer", "slice  a PLAN.")
    _skill(home, "unique")
    duplicates = _audit(home)["duplicates"]
    assert [(d["match"], d["skills"]) for d in duplicates] == [
        ("name", ["to-issues", "to_issues"]),
        ("description", ["slicer", "to-issues"]),
    ]
    assert len(duplicates[0]["paths"]) == 2


def test_zero_use_plan_clusters_skills_by_plugin(home: Path) -> None:
    for name in ("used", "loose-a", "loose-b"):
        _skill(home, name)
    _skill(home, "idle", root=f"{PLUGINS}/idle/skills")
    _skill(home, "hooked", root=f"{PLUGINS}/hooked/skills")
    (home / PLUGINS / "hooked" / "hooks.json").write_text("{}", encoding="utf-8")
    _skill(home, "active", root=f"{PLUGINS}/mixed/skills")
    _skill(home, "asleep", root=f"{PLUGINS}/mixed/skills")
    (home / PLUGINS / "mixed" / "rules").mkdir()
    _transcript(home, "s1", *(_call("view_file", AbsolutePath=f"/s/{n}/SKILL.md") for n in ("used", "active")))
    report = _audit(home)
    plan = {item["plugin"]: (item["action"], item["skills"], item["other_parts"]) for item in report["zero_use"]}
    assert plan == {
        None: ("prune-or-group", ["loose-a", "loose-b"], []),
        "idle": ("disable-plugin", ["idle"], []),
        "hooked": ("review-plugin", ["hooked"], ["hooks.json"]),
        "mixed": ("prune-from-plugin", ["asleep"], ["rules"]),
    }
    assert report["zero_use"][0]["plugin"] is None  # the largest saving comes first
    text = wf.format_skill_catalog_markdown(report)
    assert 'Set `"disabled": true`' in text and "also ships hooks.json" in text
    assert "Plugin `mixed`: other skills in it are in use" in text and "Nothing was changed" in text


def test_use_is_matched_by_directory_name_too(home: Path) -> None:
    skill_dir = _skill(home, "folder-name")
    (skill_dir / "SKILL.md").write_text("---\nname: display-name\n---\n", encoding="utf-8")
    _transcript(home, "s1", _call("view_file", AbsolutePath="/s/folder-name/SKILL.md"))
    report = _audit(home)
    assert report["skills"][0]["name"] == "display-name" and report["skills"][0]["sessions_used"] == 1
    assert report["zero_use"] == []


def test_no_transcripts_means_unknown_use_not_zero_use(home: Path) -> None:
    _skill(home, "one")
    report = _audit(home)
    assert report["sessions_scanned"] == 0 and report["zero_use"] == []
    assert report["skills"][0]["sessions_used"] is None
    text = wf.format_skill_catalog_markdown(report)
    assert "skill use is unknown" in text and "| unknown |" in text


def test_report_is_compact_and_escapes_skill_metadata(home: Path) -> None:
    for i in range(20):
        _skill(home, f"skill-{i:02}")
    odd = _skill(home, "odd")
    (odd / "SKILL.md").write_text(f"---\nname: a|b`c\ndescription: {'long ' * 50}\n---\n", encoding="utf-8")
    _transcript(home, "s1", "cut SKILL.md")
    report = _audit(home, token_budget=1, skill_budget=100, days=5)
    text = wf.format_skill_catalog_markdown(report)
    assert "**OVER BUDGET:**" in text and "/ 1 tokens, 21 / 100 skills" in text and "last 5 days" in text
    assert "| a\\|b'c | standalone |" in text
    assert "6 smaller skill(s) not shown." in text
    assert "1 transcript line(s) could not be read" in text
    assert "**within budget:**" in wf.format_skill_catalog_markdown(_audit(home))


# --- Bundled Workflow -----------------------------------------------------------------------------------------------


def _run_workflow(args: dict[str, Any]) -> None:
    script = REPO_ROOT / "plugin" / "workflows" / "skill-catalog-audit" / "workflow.py"
    no_op: Callable[[str], None] = lambda _msg: None  # noqa: E731
    namespace = {"WORKSPACES": [], "args": args, "phase": no_op, "log": no_op}
    exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), namespace)  # noqa: S102


def test_workflow_script_prints_the_report_and_changes_nothing(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _skill(home, "one")
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    _run_workflow({"token_budget": 1, "skill_budget": 7, "days": 3})
    out = capsys.readouterr().out
    assert "OVER BUDGET" in out and "/ 1 tokens, 1 / 7 skills" in out and "last 3 days" in out
    _run_workflow({})
    assert "within budget" in capsys.readouterr().out
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before


def test_workflow_manifest_and_sync(tmp_path: Path) -> None:
    source = REPO_ROOT / "plugin" / "workflows" / "skill-catalog-audit"
    manifest = json.loads((source / "workflow.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "skill-catalog-audit" and manifest["entry"] == "workflow.py"
    properties = manifest["args"]["properties"]
    assert set(properties) == {"token_budget", "skill_budget", "days"}
    assert properties["days"]["default"] == wf.DEFAULT_USAGE_DAYS
    assert "default" not in properties["token_budget"]  # the default depends on the environment
    target = tmp_path / "plugins" / "antigravity-guard"
    plugin_sync.sync_plugin_local(repo_root=REPO_ROOT, target_config_dir=target)
    for name in ("workflow.json", "workflow.py"):
        assert (target / "workflows" / "skill-catalog-audit" / name).read_bytes() == (source / name).read_bytes()
