---
status: accepted
---

# Harness Hooks for Baseline Safety and Layered Repository Opt-In

Always-on Baseline Safety protections and Skill Receipt capture are delivered through Antigravity harness hooks (`PreToolUse`, `PostToolUse`, `Stop`) synced from `plugin/` as the single source of truth for the Antigravity hooks (the root `hooks/hooks.json` is the separate Claude Code manifest with the same `PreToolUse`, `PostToolUse`, `Stop` events; `plugin_sync.py` checks it for existence only, so matchers and timeouts are kept in step by hand), while repository-level governance activates only via explicit opt-in markers: `.github/required-skills.json` (`verify-skills`, `audit-skills`, `lint-issue`), `.infigraph/` (`lint-issue`), and `.infigraph/reviews/issue_*_audit.json`, `Closes|Fixes|Resolves #<N>`, or CI `--verify-issue-audits` (`verify-issue`). Repositories using Husky v9 integrate Commit Receipt checks inside `.husky/commit-msg` rather than overwriting `core.hooksPath`.

Pure git hooks cannot observe `read_file` or `invoke_subagent` tool calls needed for unforgeable Skill Receipts, and overwriting `core.hooksPath` breaks `npm install` workflows in Husky v9 repositories. Separating always-on harness protections from marker-gated repository rules ensures zero friction in repositories without opt-in markers while failing closed in Opted-In Repositories.

## Amendment: closing-keyword scope (#169)

The `Closes|Fixes|Resolves #<N>` opt-in marker is read as GitHub reads it: the verbs also match `close[sd]`, `fix(e[sd])` and `resolve[sd]`. In `verify --pr --verify-issue-audits` the marker is read from the PR body as well as commit messages, and it adds target ledgers to the full strict scan without narrowing it. This widens the marker's reach and leaves the layered opt-in model unchanged.

## Amendment: duplicate-PR check (#178)

`PreToolUse` denies `gh pr create` when the PR body has a Closing Keyword for an issue that a commit on `origin/<base>` already closes. The keyword in the PR body is the opt-in marker, as for `verify-issue`. The check blocks because neither Harness shows a hook warning to the agent reliably, and the denial names the way forward (`Refs #<N>` or `Part of #<N>`). It reads only local git refs. It saves duplicate work and is not a security boundary, so it allows every command that it cannot read.
