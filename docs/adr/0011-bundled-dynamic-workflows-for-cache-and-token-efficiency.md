---
status: accepted
---

# Bundled Dynamic Workflows for Prompt-Cache and Token Efficiency

`antigravity-guard` ships **Bundled Workflows** (`pr-triage`, `pre-commit-review`, `issue-readiness-audit`, `issue-implement`, `skill-catalog-audit`) under `plugin/workflows/` backed by a shared stdlib helper module (`antigravity_guard.workflows`) and documented inside the existing `plugin/skills/antigravity-guard/SKILL.md` (`0` new global `<skills>` entries).

## Empirical Observations (14-Day Fleet Telemetry Audit, 113 Sessions / 128.7M Billed Tokens)

- **Context snowballing dominates billed spend:** 6 parent sessions (98–457 turns, 254k–524k peak context—3 started as multi-PR review threads) produced 72.8% of total billed tokens (93.7M). Turns above 200k context were 25.6% of turns but 52.8% of billed spend (68.0M), because cached re-reads (`0.25x`) were 66.6% of total spend.
- **Mid-session model switches bust full caches:** 51 dual-model Plan-Mode transitions in warm 150k–490k threads caused 11.0M uncached tokens (27.2% of all uncached input), often burning ~450k uncached across two consecutive `cache=0` turns on a short follow-up.
- **Subagent wakeups & idle gaps erode cache hit rates:** `SYSTEM_MESSAGE` wakeups produced 13 prefix-only (~25k cached) busts (3.03M uncached) plus 48 short-gap misses (7.64M). Measured same-model cache miss rates rose from 2.1% (<1m gap) to 8.2% (1–3m), 17.1% (5–10m), and 57.1% (>30m).
- **Repeated `SKILL.md` reads & global catalog cold-start tax:** Iterative parent-context edits invalidated skill receipts and caused up to 7x re-reads of the same `SKILL.md` in one 355k session; 89 global `SKILL.md` frontmatter blocks added ~9.1k tokens to every turn-1 cold start (25.0k median parent, 16.6k median subagent).

## Considered Options

- **Keep standalone scripts in an external personal workspace repo:** Rejected because it duplicated `.github/required-skills.json` matching, `lint-issue`, and `github` helpers outside their canonical owner and lacked automatic global distribution via `sync-plugin`.
- **Add separate global skills per workflow for discovery:** Rejected because each skill adds frontmatter to every session's turn-1 `<skills>` catalog; documenting triggers in the existing `antigravity-guard` `SKILL.md` adds zero new global skill entries.
- **Let workflow agents run `gh` / `git diff` themselves:** Rejected because each tool call adds a full LLM turn (re-reading the 16k–25k system prompt) and lengthens parent idle time past the 1m cache-warm window.

## Consequences

- Phase 1 I/O runs deterministically in stdlib Python (with `ThreadPoolExecutor` concurrency for GitHub API `gh pr list`, PR detail pre-fetch, and explicit issue views; ADR-0001 preserved), cutting `pr-triage` to 1-turn `type_name="research"` `flash` agents and protecting the parent's prompt cache TTL.
- `pre-commit-review` runs fail-fast `pre_checks` before any LLM call, isolates skill reviews in `type_name="research"` stateful agents with `conversation_id` provenance and configurable `light_skills` / `heavy_skills` tier overrides, and when `fix_and_reverify` is enabled, aborts on post-fix `pre_checks` failures and re-verifies every reviewer whose matched files changed.
- `run_workflow` child-agent **Skill Receipts** are corroborated in `skill_receipts.py` via parent-transcript child-ID extraction (with `transcript_full.jsonl` fallback on truncated entries) and `PostToolUse` `run_workflow` recording (see [ADR 0003](0003-dual-skill-provenance-jsonl-and-commit-trailers.md)), while **Issue Audit Ledgers** in `issue_audit.py` corroborate child agents strictly via parent-transcript child-ID extraction (with `transcript_full.jsonl` fallback).
- `issue-implement` runs deterministic Phase 1 issue selection (respecting open native `blocked_by` edges and `priority:1`..`priority:5` bands), in-process `lint-issue`, and isolated `.worktrees/issue-<N>` creation; uses a single stateful Implementer agent for warm-cache remediation across pre-check and review rounds; fans out parallel model-tiered `research` skill reviewers alongside an Adversarial AC Auditor; and deterministically writes/validates `.infigraph/reviews/issue_<N>_audit.json`, commits with provenance trailers, pushes, and opens a PR.
- `skill-catalog-audit` answers the catalog cold-start tax measured above. It is fully deterministic: a synthesis agent would only restate the computed plan, so it runs with `0` LLM tokens. It compares global `SKILL.md` frontmatter (`ceil(len / 4)` tokens) with a budget (`4000` tokens / `35` skills by default) and with 30 days of transcript use, and it only recommends. `discover-skills` shares the same scan and budget for its non-blocking warning.
- `sync-plugin` copies `plugin/workflows/` automatically into `~/.gemini/config/plugins/antigravity-guard/workflows/`; workflow scripts resolve `antigravity_guard` via `site.addsitedir` from the `antigravity-guard` executable's venv so both wheel and editable installs work.
- `pyproject.toml` ignores `F704`, `F821`, `E402`, and `C901` on `plugin/workflows/*/workflow.py` because `run_workflow` executes top-level `await` with runner-injected primitives.
