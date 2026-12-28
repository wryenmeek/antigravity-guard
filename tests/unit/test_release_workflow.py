"""#35: release notes keep GitHub's generated notes and append a Documentation & CLI Reference section."""

from __future__ import annotations

import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

RELEASE_YML = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "release.yml"
_RUN_KEY_RE = re.compile(r"^(?P<indent>\s*(?:-\s+)?)run:\s*(?P<inline>.*)$")


_GITHUB_CONTEXT_EXPR_RE = re.compile(r"\$\{\{(?:(?!\}\}).)*\bgithub\.", re.DOTALL)


def _run_scripts(workflow: str) -> list[tuple[int, str]]:
    """Returns `(start line number, script text)` for every inline or block `run:` value in a workflow."""
    found: list[tuple[int, str]] = []
    block_start: int | None = None
    block_indent: int | None = None
    block_lines: list[str] = []
    for num, line in enumerate(workflow.splitlines(), start=1):
        if block_indent is not None:
            if not line.strip() or len(line) - len(line.lstrip()) > block_indent:
                block_lines.append(line)
                continue
            assert block_start is not None
            found.append((block_start, "\n".join(block_lines)))
            block_start = block_indent = None
            block_lines = []
        match = _RUN_KEY_RE.match(line)
        if match:
            block_start = num
            block_indent = len(match["indent"])
            block_lines = [match["inline"]]
    if block_indent is not None and block_start is not None:
        found.append((block_start, "\n".join(block_lines)))
    return found


def _step_run_script(workflow: str, step_name: str) -> str:
    """Returns the dedented `run: |` block of the named step (stdlib-only YAML block-scalar extraction)."""
    lines = workflow.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {step_name}")
    run_idx = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == "run: |")
    key_indent = len(lines[run_idx]) - len(lines[run_idx].lstrip())
    block: list[str] = []
    for line in lines[run_idx + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= key_indent:
            break
        block.append(line)
    return textwrap.dedent("\n".join(block)) + "\n"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required to run the workflow step")
def test_publish_step_appends_documentation_links_after_generated_notes(tmp_path: Path) -> None:
    """The publish step writes generated notes, then tag-pinned doc links, and passes them via --notes-file."""
    script = _step_run_script(RELEASE_YML.read_text(encoding="utf-8"), "Publish GitHub Release")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "gh-calls.txt"
    stub = bin_dir / "gh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{calls}"\n'
        'if [ "$1" = api ]; then printf "## What\'s Changed\\n* feat: generated entry\\n"; fi\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "RUNNER_TEMP": str(tmp_path),
        "TAG_NAME": "v9.8.7",
        "REPO": "owner/repo",
    }
    res = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr

    notes = (tmp_path / "release-notes.md").read_text(encoding="utf-8")
    assert notes.index("* feat: generated entry") < notes.index("## Documentation & CLI Reference")
    base = "https://github.com/owner/repo/blob/v9.8.7"
    for link in (
        f"[User Guide]({base}/docs/USER_GUIDE.md)",
        f"[CLI Reference]({base}/README.md#cli-reference)",
        f"[Antigravity Guard skill]({base}/plugin/skills/antigravity-guard/SKILL.md)",
        f"[Contributing guide]({base}/CONTRIBUTING.md)",
        "`antigravity-guard --help`",
    ):
        assert link in notes

    api_call, create_call = calls.read_text(encoding="utf-8").splitlines()
    assert api_call == "api repos/owner/repo/releases/generate-notes -f tag_name=v9.8.7 --jq .body"
    assert create_call.startswith("release create v9.8.7 ")
    assert f"--notes-file {tmp_path / 'release-notes.md'}" in create_call
    assert "--generate-notes" not in create_call


def test_documentation_link_targets_exist() -> None:
    """Every repository path linked from the release notes exists, so the tag-pinned links resolve."""
    root = RELEASE_YML.parents[2]
    for rel in ("docs/USER_GUIDE.md", "README.md", "plugin/skills/antigravity-guard/SKILL.md", "CONTRIBUTING.md"):
        assert (root / rel).is_file(), rel
    assert "\n## CLI Reference\n" in (root / "README.md").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required to run the workflow step")
def test_floating_tag_step_treats_the_tag_name_as_data(tmp_path: Path) -> None:
    """#162: the step moves v1 and v2, and a tag name with shell syntax is not executed."""
    script = _step_run_script(
        RELEASE_YML.read_text(encoding="utf-8"), "Update floating major compatibility tags (v1 & v2)"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "git-calls.txt"
    stub = bin_dir / "git"
    stub.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{calls}"\n', encoding="utf-8")
    stub.chmod(0o755)
    tag = "v2.$(touch${IFS}injected)"
    res = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "TAG_NAME": tag},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert not (tmp_path / "injected").exists()
    assert calls.read_text(encoding="utf-8").splitlines()[-3:] == [
        f"tag -fa v1 -m Update floating v1 compatibility tag to {tag}",
        f"tag -fa v2 -m Update floating v2 compatibility tag to {tag}",
        "push --force origin v1 v2",
    ]


def test_floating_tag_step_gets_the_tag_name_from_env() -> None:
    """The step binds TAG_NAME in `env:`; without it the tag messages would be empty."""
    step = RELEASE_YML.read_text(encoding="utf-8").split("- name: Update floating major compatibility tags", 1)[1]
    header = step.split("run: |", 1)[0]
    assert "TAG_NAME: ${{ github.ref_name }}" in header


@pytest.mark.parametrize("workflow", sorted(RELEASE_YML.parent.glob("*.y*ml")), ids=lambda p: p.name)
def test_run_scripts_do_not_interpolate_github_context(workflow: Path) -> None:
    """`${{ github.* }}` in a `run:` script is shell injection; pass the value through `env:`."""
    bad = [
        f"{workflow.name}:{n}"
        for n, script in _run_scripts(workflow.read_text(encoding="utf-8"))
        if _GITHUB_CONTEXT_EXPR_RE.search(script)
    ]
    assert not bad, f"move these expressions to env: {bad}"


@pytest.mark.parametrize(
    "snippet",
    [
        "      - run: echo ${{ github.ref_name }}\n",
        "      - name: x\n        run: |\n          true\n\n          echo ${{ github.ref_name }}\n        env:\n          A: b\n",
        "      - run: >-\n          echo ${{ format('{0}', github.ref_name) }}\n",
        "      - run: |\n          echo ${{\n            github.ref_name\n          }}\n",
    ],
)
def test_run_script_scan_finds_inline_and_block_scripts(snippet: str) -> None:
    assert any(_GITHUB_CONTEXT_EXPR_RE.search(script) for _, script in _run_scripts(snippet))


def test_run_script_scan_ignores_env_values() -> None:
    snippet = "      - run: |\n          echo hi\n        env:\n          TAG: ${{ github.ref_name }}\n"
    assert not any(_GITHUB_CONTEXT_EXPR_RE.search(script) for _, script in _run_scripts(snippet))
