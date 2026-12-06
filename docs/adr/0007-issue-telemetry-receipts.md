---
status: proposed
---

# Issue Telemetry Receipts for Definition and Refinement Spend

`antigravity-guard post --issue <N>` (and automatic `Stop`-hook triggers paired with `issue_refinement_skills` in `.github/required-skills.json`) will attach and update a machine-readable JSON + Markdown **Telemetry Receipt** comment on GitHub issues to make definition and refinement costs (triage, grilling, domain modeling, and `/to-issues` breakdown) transparent without gating issue readiness or closure.

Pull requests discover sessions from `Antigravity-Session-ID` commit trailers, whereas issues have no commits and are often refined across multiple sessions, multiple machines, child `invoke_subagent` workers, and even multiple repositories in a single session. Therefore:

- **Scope separation**: Issue Telemetry Receipts measure definition and refinement sessions only, keeping them separate from implementation PR Telemetry Receipts to avoid double-counting.
- **Explicit, user-validated skill triggers**: Skills belonging to the discovery/refinement loop are configured explicitly under `"issue_refinement_skills"` in `.github/required-skills.json` (assisted by semantic suggestions in `discover-skills` / `init-skills`) and used as refinement labels when `PostToolUse` observes their invocation.
- **Issue-touch `Stop` cadence**: `PostToolUse` records active refinement skills, child `invoke_subagent` IDs, and touched issue references (`owner/repo#N`) locally; `Stop` posts or refreshes receipts only on turns that touched an issue (plus manual `post --issue`), avoiding comment-edit noise on intermediate Q&A turns.
- **Cross-machine merging and cross-repo sharing**: Re-posting merges by `session_id` (refreshing locally present DBs while preserving stored metrics for sessions from other machines), rolls up child subagent spend, and records explicit cross-repo `shared_with` references (`owner/repo#N`) alongside both full session spend and estimated `1/N` share—backfilling earlier issues touched by the same session when new sibling issues are added.

## Consequences

- `GLOSSARY.md` generalizes **Telemetry Receipt** across pull requests and issues.
- `antigravity-guard post` gains mutually exclusive `--pr` / `--issue` targets, repeatable `--session`, and cross-repo `--shared-with` flags.
- Because Issue Telemetry Receipts are informational by default, `lint-issue` and `verify-issue` remain non-blocking unless an explicit opt-in gate is added later.
