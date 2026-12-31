---
status: accepted
---

# Harness Hooks for Baseline Safety and Layered Repository Opt-In

Always-on Baseline Safety protections and Skill Receipt capture are delivered through Antigravity harness hooks (`PreToolUse`, `PostToolUse`, `Stop`) synced from `plugin/` as the single source of truth for the Antigravity hooks (the root `hooks/hooks.json` is the separate Claude Code manifest with the same `PreToolUse`, `PostToolUse`, `Stop` events; `plugin_sync.py` checks it for existence only, so matchers and timeouts are kept in step by hand), while repository-level governance activates only via explicit opt-in markers: `.github/required-skills.json` (`verify-skills`, `audit-skills`, `lint-issue`), `.infigraph/` (`lint-issue`), and `.infigraph/reviews/issue_*_audit.json`, `Closes|Fixes|Resolves #<N>`, or CI `--verify-issue-audits` (`verify-issue`). Repositories using Husky v9 integrate Commit Receipt checks inside `.husky/commit-msg` rather than overwriting `core.hooksPath`.

Pure git hooks cannot observe `read_file` or `invoke_subagent` tool calls needed for unforgeable Skill Receipts, and overwriting `core.hooksPath` breaks `npm install` workflows in Husky v9 repositories. Separating always-on harness protections from marker-gated repository rules ensures zero friction in repositories without opt-in markers while failing closed in Opted-In Repositories.

## Amendment: closing-keyword scope (#169)

The `Closes|Fixes|Resolves #<N>` opt-in marker is read as GitHub reads it: the verbs also match `close[sd]`, `fix(e[sd])` and `resolve[sd]`. In `verify --pr --verify-issue-audits` the marker is read from the PR body as well as commit messages, and it adds target ledgers to the full strict scan without narrowing it. This widens the marker's reach and leaves the layered opt-in model unchanged.

## Amendment: merge guard scope (#201)

In a checkout with ledgers, the `PreToolUse` merge guard checks the ledgers of the pull request being merged: those of the issues it closes and those its commits change. The full strict scan blocked unrelated pull requests on a stale ledger from another session. The guard keeps the full scan for `git merge` and a pull request of a different repository. For a pull request in this checkout, it requires a full head commit SHA and a successful scope diff; if either is indeterminate, it denies the merge instead of checking local ledger contents. Each selected ledger and its file-backed evidence are checked against that pinned head, and reviewer evidence must be corroborated against the supplied parent transcript. A pull request that closes no issue is still denied while a ledger is open, and one that cannot be read or corroborated is denied. The markers, the `verify` scan and the `Stop` hook are unchanged.
