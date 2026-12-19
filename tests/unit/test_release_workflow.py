"""#35: release notes keep GitHub's generated notes and append a Documentation & CLI Reference section."""

from __future__ import annotations

import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

RELEASE_YML = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "release.yml"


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
