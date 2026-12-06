---
status: proposed
---

# Issue Telemetry Receipts for Definition and Refinement Spend

`antigravity-guard post --issue <N>` (and automatic `Stop`-hook triggers paired with `issue_refinement_skills` in `.github/required-skills.json`) will attach and update a machine-readable JSON + Markdown **Telemetry Receipt** comment on GitHub issues to make definition and refinement costs (triage, grilling, domain modeling, and `/to-issues` breakdown) transparent without gating issue readiness or closure.

Pull requests discover sessions from `Antigravity-Session-ID` commit trailers, whereas issues have no commits and are often refined across multiple sessions, multiple machines, child `invoke_subagent` workers, and even multiple repositories in a single session. Therefore:

- **Scope separation**: Issue Telemetry Receipts measure definition and refinement sessions only; double-counting with PR Telemetry Receipts (where `post --pr` aggregates the full conversation DB for any `Antigravity-Session-ID` commit trailer) is avoided by keeping definition and refinement in separate sessions from implementation commits rather than turn-level filtering.
- **Explicit, user-validated skill triggers**: Skills belonging to the definition and refinement loop are configured explicitly under `"issue_refinement_skills"` in `.github/required-skills.json` (assisted by semantic suggestions in `discover-skills` / `init-skills`) and used as refinement labels when `PostToolUse` observes their invocation.
- **Issue-touch `Stop` cadence**: `PostToolUse` records active `"issue_refinement_skills"`, child `invoke_subagent` IDs, and touched issue references (`owner/repo#N`) locally; `Stop` posts or refreshes receipts only when an `"issue_refinement_skills"` entry is active for the session/turn **and** the turn touched an issue (plus manual `post --issue`), avoiding comment-edit noise on intermediate Q&A or implementation turns.
- **Cross-machine merging and sibling sharing**: Re-posting merges by `session_id` (refreshing locally present DBs while preserving stored metrics for sessions from other machines), rolls up child subagent spend, and records explicit `shared_with` references (`owner/repo#N`) for both same-repo and cross-repo sibling issues alongside full session spend and estimated `1/N` share. Backfilling earlier sibling issues relies on explicit `--shared-with` targets or locally recorded `PostToolUse` references (cross-machine sibling discovery is not inferred from another machine's local state).

## Consequences

- When accepted and implemented, `GLOSSARY.md` will generalize **Telemetry Receipt**, **Antigravity Guard**, and **Billed Tokens** across pull requests and issues.
- `antigravity-guard post` will gain mutually exclusive `--pr` / `--issue` targets, repeatable `--session`, and `--shared-with` flags for same-repo or cross-repo sibling issues.
- Because Issue Telemetry Receipts are informational by default, `lint-issue` and `verify-issue` remain non-blocking unless an explicit opt-in gate is added later.
