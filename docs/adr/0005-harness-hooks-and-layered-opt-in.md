---
status: accepted
---

# Harness Hooks for Baseline Safety and Layered Repository Opt-In

Always-on Baseline Safety protections and Skill Receipt capture are delivered through Antigravity harness hooks (`PreToolUse`, `PostToolUse`, `Stop`) synced from `plugin/` as the single source of truth for the Antigravity hooks (the root `hooks/hooks.json` is the separate Claude Code manifest with the same `PreToolUse`, `PostToolUse`, `Stop` events; `plugin_sync.py` checks it for existence only, so matchers and timeouts are kept in step by hand), while repository-level governance activates only via explicit opt-in markers: `.github/required-skills.json` (`verify-skills`, `audit-skills`, `lint-issue`), `.infigraph/` (`lint-issue`), and `.infigraph/reviews/issue_*_audit.json`, `Closes|Fixes|Resolves #<N>`, or CI `--verify-issue-audits` (`verify-issue`). Repositories using Husky v9 integrate Commit Receipt checks inside `.husky/commit-msg` rather than overwriting `core.hooksPath`.

Pure git hooks cannot observe `read_file` or `invoke_subagent` tool calls needed for unforgeable Skill Receipts, and overwriting `core.hooksPath` breaks `npm install` workflows in Husky v9 repositories. Separating always-on harness protections from marker-gated repository rules ensures zero friction in repositories without opt-in markers while failing closed in Opted-In Repositories.
