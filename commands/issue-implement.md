---
description: Implement an unblocked ready-for-agent issue in an isolated worktree and open a PR
argument-hint: '[canonical workflow arguments as JSON, e.g. {"issue": 123}]'
allowed-tools: Bash(antigravity-guard workflow:*), Task
---

# `issue-implement` Bundled Workflow (Claude Code adapter)

Follow the shared runner protocol in [docs/workflow-runner.md](../docs/workflow-runner.md) with:
- **Workflow ID:** `issue-implement`
- **Subagent:** one implementer subagent in the worktree, then read-only review and AC audit subagents using the Task tool.
- **Worktree setup:** unless `bootstrap_env` is `false`, run the `install` command from `.agents/environment.json` in the new worktree when present before the implementer starts (a missing file or `install` key is a no-op). Stop if the command fails.
- **Issue reference:** write `Closes #<N>` in the commit message and PR body only when the AC audit shows every criterion `IMPLEMENTED` and no deferred slice. Otherwise, write `Part of #<N>`, list the remaining work, skip `.infigraph/reviews/issue_<N>_audit.json`, and disarm closing keywords in the PR title, commit message, and summary.
