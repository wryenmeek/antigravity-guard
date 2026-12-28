"""Global skill catalog audit: a deterministic Bundled Workflow with no agent phase (0 LLM tokens).

It measures the `SKILL.md` frontmatter that every session loads, compares it with the budget and with skill use in
recent session transcripts, and prints a recommendation plan. It is read-only: it changes no skill or plugin.
"""

from __future__ import annotations

import shutil
import site
import sys
from pathlib import Path


def _ensure_ag_importable() -> None:
    try:
        import antigravity_guard.workflows  # noqa: F401

        return
    except ImportError:
        pass
    exe = shutil.which("antigravity-guard")
    if exe:
        venv_lib = Path(exe).resolve().parent.parent / "lib"
        for sp in sorted(venv_lib.glob("python*/site-packages"), reverse=True):
            site.addsitedir(str(sp))
            try:
                import antigravity_guard.workflows  # noqa: F401

                return
            except ImportError:
                pass
    for ws in WORKSPACES:
        src_cand = Path(ws) / "src"
        if (src_cand / "antigravity_guard").is_dir():
            sys.path.insert(0, str(src_cand))
            return
    raise RuntimeError("Could not locate `antigravity_guard` Python package.")


_ensure_ag_importable()
from antigravity_guard import workflows as wf

phase("Scan Global Skills & Session Transcripts")

report = wf.audit_skill_catalog(
    token_budget=args.get("token_budget"),
    skill_budget=args.get("skill_budget"),
    days=args.get("days", wf.DEFAULT_USAGE_DAYS),
)
log(f"Scanned {report['global_skills']} global skill(s) and {report['sessions_scanned']} recent session(s).")
print(wf.format_skill_catalog_markdown(report))
