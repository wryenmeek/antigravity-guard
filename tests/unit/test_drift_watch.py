"""#53: the scheduled compatibility watch, its single tracking issue, and its workflow file."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from antigravity_guard import doctor, drift_watch
from antigravity_guard.doctor import FAIL, PASS, WARN, Check

REPO = "owner/repo"
RUN_URL = "https://github.com/owner/repo/actions/runs/7"
WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "dependency-drift-watch.yml"

OK = Check("gh", PASS, "fine")
UNKNOWN = Check("github_graphql", WARN, "could not be read")
DRIFT = Check("github_rest_blocked_by", FAIL, "was not found")
OTHER_DRIFT = Check("ruff", FAIL, "fails")


def _issue(number: int, body: str = "", *, login: str = drift_watch.ISSUE_AUTHOR, **extra: Any) -> dict[str, Any]:
    return {"number": number, "body": body, "user": {"login": login}, "state": "open", **extra}


class GitHub:
    """Stands in for `gh`: serves canned replies and applies issue writes to its own issue list."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = [_issue(1, "an ordinary issue", login="someone")]
        self.replies: dict[str, Any] = {"dependencies/blocked_by": [], "sub_issues": [{"number": 1}]}
        self.graphql: Any = {
            "data": {t: {"fields": [{"name": f} for f in names]} for t, names in doctor.GRAPHQL_FIELDS.items()}
        }
        self.writes: list[tuple[str, str]] = []
        self.tool_calls: list[tuple[str, ...]] = []
        self.tool_codes: dict[str, int] = {}

    def run_gh(self, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        listing = "".join(f"  {f}\n" for f in sorted(set().union(*doctor.GH_JSON_FIELDS.values())))
        return subprocess.CompletedProcess(args, 0, "gh version 2.89.0\n", listing)

    def run_gh_json(self, cmd: list[str], **_kwargs: object) -> Any:
        if "graphql" in cmd:
            return self._reply(self.graphql)
        if "--method" in cmd:
            return self._write(cmd)
        if "--paginate" in cmd:
            return self._reply([self.issues[:1], self.issues[1:]])
        return self._reply(next(reply for suffix, reply in self.replies.items() if cmd[-1].endswith(suffix)))

    @staticmethod
    def _reply(reply: Any) -> Any:
        if isinstance(reply, Exception):
            raise reply
        return reply

    def _write(self, cmd: list[str]) -> dict[str, Any]:
        method, path = cmd[cmd.index("--method") + 1 :][:2]
        fields = dict(cmd[i + 1].split("=", 1) for i, word in enumerate(cmd) if word == "--raw-field")
        self.writes.append((method, path))
        if method == "POST":
            self.issues.append(_issue(max(i["number"] for i in self.issues) + 1))
            self.issues[-1].update(fields)
            return self.issues[-1]
        issue = next(i for i in self.issues if path.endswith(f"/{i['number']}"))
        issue.update(fields)
        return issue

    def run_tool(self, argv: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        self.tool_calls.append(tuple(argv))
        code = next((c for word, c in self.tool_codes.items() if word in argv), 0)
        return subprocess.CompletedProcess(argv, code)


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> GitHub:
    fake = GitHub()
    monkeypatch.setattr(drift_watch.github, "run_gh", fake.run_gh)
    monkeypatch.setattr(drift_watch.github, "run_gh_json", fake.run_gh_json)
    monkeypatch.setattr(drift_watch.subprocess, "run", fake.run_tool)
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.delenv("GITHUB_SERVER_URL", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    return fake


def _watch(*flags: str) -> int:
    return drift_watch.main(["--repo", REPO, *flags])


# --- whole runs ----------------------------------------------------------------------------------------------------


def test_healthy_run_writes_no_issue(hub: GitHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _watch("--update-issue") == 0
    assert hub.writes == []
    out = capsys.readouterr().out
    for name in ("gh", "gh_json_fields", "github_graphql", "github_rest_blocked_by", "github_rest_sub_issues"):
        assert f"[PASS] {name}" in out
    for name in ("uv", "ruff", "ty", "actionlint"):
        assert f"[PASS] {name}" in out
    assert "[PASS] uv" in (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_repeated_drift_keeps_one_issue_through_its_whole_life(hub: GitHub) -> None:
    hub.replies["dependencies/blocked_by"] = RuntimeError("gh: Not Found (HTTP 404)")
    assert _watch("--update-issue") == 0
    assert _watch("--update-issue") == 0
    assert hub.writes == [("POST", f"repos/{REPO}/issues")]  # the second run changes nothing
    tracking = hub.issues[-1]
    assert tracking["title"] == drift_watch.ISSUE_TITLE and "github_rest_blocked_by" in tracking["body"]
    assert RUN_URL in tracking["body"]

    hub.tool_codes["ruff"] = 1
    _watch("--update-issue")
    assert "**ruff**" in tracking["body"]

    tracking["state"] = "closed"  # the owner accepts these findings
    _watch("--update-issue")
    assert tracking["state"] == "closed"

    hub.tool_codes.clear()
    hub.replies["dependencies/blocked_by"] = []
    _watch("--update-issue")
    assert "found no drift" in tracking["body"] and tracking["state"] == "closed"

    hub.tool_codes["ty"] = 1
    _watch("--update-issue")
    assert tracking["state"] == "open" and "**ty**" in tracking["body"]

    assert [method for method, _ in hub.writes] == ["POST", "PATCH", "PATCH", "PATCH"]
    assert sum(drift_watch.MARKER in i["body"] for i in hub.issues) == 1


def test_without_the_flag_drift_is_only_printed(hub: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    hub.replies["sub_issues"] = {"unexpected": "shape"}
    assert _watch() == 1
    assert hub.writes == []
    assert "[FAIL] github_rest_sub_issues" in capsys.readouterr().out


def test_unreachable_github_fails_the_run_and_opens_no_issue(hub: GitHub) -> None:
    hub.graphql = RuntimeError("gh: Bad Gateway (HTTP 502)")
    hub.replies["sub_issues"] = RuntimeError("gh timed out")
    assert _watch("--update-issue") == 1
    assert hub.writes == []


@pytest.mark.parametrize("listing", [RuntimeError("HTTP 500"), {"message": "unexpected"}, [{"number": 1}]])
def test_no_issue_is_written_when_the_list_fails(
    hub: GitHub, monkeypatch: pytest.MonkeyPatch, listing: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the list, a second tracking issue could be opened beside an existing one."""
    hub.tool_codes["ruff"] = 1
    real = hub.run_gh_json

    def _run(cmd: list[str], **kwargs: object) -> Any:
        return hub._reply(listing) if "--paginate" in cmd else real(cmd, **kwargs)

    monkeypatch.setattr(drift_watch.github, "run_gh_json", _run)
    assert _watch("--update-issue") == 1
    assert hub.writes == []
    assert "Could not list issues" in capsys.readouterr().err


def test_failed_issue_write_fails_the_run(
    hub: GitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.tool_codes["ruff"] = 1

    def _refused(_cmd: list[str]) -> dict[str, Any]:
        raise RuntimeError("Resource not accessible: ghp_SECRET (HTTP 403)")

    monkeypatch.setattr(hub, "_write", _refused)
    assert _watch("--update-issue") == 1
    captured = capsys.readouterr()
    assert "Could not write" in captured.err and "SECRET" not in captured.out + captured.err


def test_repo_is_required_outside_actions(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit) as exc:
        drift_watch.main([])
    assert exc.value.code == 2
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    assert drift_watch.main([]) == 0


# --- probes --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ([], PASS),
        ([{"number": 4}], PASS),
        ([{"id": 4}], FAIL),
        ({"items": []}, FAIL),
        (RuntimeError("gh: Not Found (HTTP 404)"), FAIL),
        (RuntimeError("gh: Gone (HTTP 410)"), FAIL),
        (RuntimeError("gh: API rate limit exceeded (HTTP 403)"), WARN),
        (RuntimeError("gh api failed: timed out after 20 seconds"), WARN),
    ],
)
def test_rest_surface(hub: GitHub, reply: Any, status: str) -> None:
    hub.replies["sub_issues"] = reply
    assert drift_watch.check_rest_surface(REPO, 1, "sub_issues").status == status


def test_rest_surface_is_not_checked_without_an_issue(hub: GitHub) -> None:
    for issues in ([], None):
        checks = drift_watch.check_github(REPO, issues)
        assert checks[-1].status == WARN and "not checked" in checks[-1].detail


def test_missing_gh_stops_the_github_checks(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: None)
    assert [(c.name, c.status) for c in drift_watch.check_github(REPO, [_issue(1)])] == [("gh", FAIL)]


def test_list_issues_flattens_pages_and_drops_pull_requests(hub: GitHub) -> None:
    hub.issues = [_issue(1), _issue(2, pull_request={}), _issue(3)]
    issues = drift_watch.list_issues(REPO)
    assert issues is not None and [i["number"] for i in issues] == [1, 3]


def test_dev_tools_run_locked_and_report_the_failing_command(hub: GitHub) -> None:
    hub.tool_codes["format"] = 1
    checks = {c.name: c for c in drift_watch.check_dev_tools()}
    assert hub.tool_calls[0] == ("uv", "sync", "--locked", "--dev")
    assert all(argv[:3] == ("uv", "run", "--no-sync") for argv in hub.tool_calls[1:])
    assert checks["ruff"].status == FAIL and "ruff format --check" in checks["ruff"].detail
    assert "ruff check" not in checks["ruff"].detail
    assert checks["ty"].status == checks["actionlint"].status == PASS


def test_broken_uv_is_one_finding(hub: GitHub) -> None:
    hub.tool_codes["sync"] = 2
    checks = drift_watch.check_dev_tools()
    assert [(c.name, c.status) for c in checks] == [("uv", FAIL), ("dev_tools", WARN)]
    assert len(hub.tool_calls) == 1


@pytest.mark.parametrize("exc", [FileNotFoundError("uv"), subprocess.TimeoutExpired("uv", 1)])
def test_tool_that_cannot_run_is_not_drift(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    def _raise(*_args: object, **_kwargs: object) -> None:
        raise exc

    monkeypatch.setattr(drift_watch.subprocess, "run", _raise)
    assert {c.status for c in drift_watch.check_dev_tools()} == {WARN}


# --- tracking issue ------------------------------------------------------------------------------------------------


def test_only_an_issue_opened_by_the_workflow_is_the_tracking_issue() -> None:
    marked = drift_watch.render_body([DRIFT], None)
    assert drift_watch.find_tracking_issue([_issue(1, marked, login="stranger"), _issue(2, "no marker")]) is None
    assert drift_watch.find_tracking_issue([_issue(3, marked, user=None), {"number": 4, "body": None}]) is None
    found = drift_watch.find_tracking_issue([_issue(9, marked), _issue(5, marked), _issue(1, marked, login="stranger")])
    assert found is not None and found["number"] == 5


def test_plan_covers_open_and_closed_issues() -> None:
    def plan(tracking: dict[str, Any] | None, *checks: Check) -> tuple[str, str, str | None] | None:
        write = drift_watch.plan_issue_write(tracking, list(checks), RUN_URL)
        return (write.method, write.path, write.fields.get("state")) if write else None

    drifted = _issue(5, drift_watch.render_body([DRIFT], None))
    healthy = _issue(5, drift_watch.render_body([], None))
    assert plan(None, OK) is None
    assert plan(None, OK, DRIFT) == ("POST", "issues", None)
    assert plan(drifted, DRIFT, OK) is None
    assert plan(drifted, DRIFT, OTHER_DRIFT) == ("PATCH", "issues/5", "open")
    assert plan(drifted, OK) == ("PATCH", "issues/5", None)
    assert plan(healthy, OK) is None
    assert plan(healthy, DRIFT) == ("PATCH", "issues/5", "open")
    assert plan(_issue(5, drift_watch.MARKER), DRIFT) == ("PATCH", "issues/5", "open")


def test_incomplete_run_does_not_clear_known_drift() -> None:
    drifted = _issue(5, drift_watch.render_body([DRIFT], None))
    assert drift_watch.plan_issue_write(drifted, [OK, UNKNOWN], RUN_URL) is None


def test_fingerprint_does_not_depend_on_order_or_run() -> None:
    bodies = (
        drift_watch.render_body([DRIFT, OTHER_DRIFT], RUN_URL),
        drift_watch.render_body([OTHER_DRIFT, DRIFT], None),
    )
    first, second = (re.findall(r"drift-fingerprint:(\w+)", body) for body in bodies)
    assert first == second and len(first) == 1


# --- workflow file -------------------------------------------------------------------------------------------------


def test_workflow_triggers_permissions_and_entry_point() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    triggers = text.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == ["schedule", "workflow_dispatch"]
    blocks = re.findall(r"^( *)permissions:\n((?:\1  .+\n)+)", text, re.MULTILINE)
    assert blocks == [("", "  contents: read\n  issues: write\n")]
    assert "run: python3 -m antigravity_guard.drift_watch --update-issue\n" in text
    assert "group: dependency-drift-watch\n  cancel-in-progress: false" in text  # two runs must not both open an issue
    assert "timeout-minutes:" in text


def test_workflow_pins_the_same_action_commits_as_ci() -> None:
    uses = re.findall(r"uses: (.+)", WORKFLOW.read_text(encoding="utf-8"))
    assert uses and all(re.fullmatch(r"[\w/-]+@[0-9a-f]{40} # v[\d.]+", line) for line in uses)
    assert set(uses) <= set(re.findall(r"uses: (.+)", (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")))
