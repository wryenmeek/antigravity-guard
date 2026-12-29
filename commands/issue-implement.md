---
description: Implement an unblocked ready-for-agent issue in an isolated worktree and open a PR
argument-hint: '[canonical workflow arguments as JSON, e.g. {"issue": 123}]'
allowed-tools: Bash(antigravity-guard workflow:*), Task
---

# `issue-implement` Bundled Workflow (Claude Code adapter)

Follow the shared runner protocol in [docs/workflow-runner.md](../docs/workflow-runner.md) with:
- **Workflow ID:** `issue-implement`
- **Subagent:** one implementer subagent in the worktree, then read-only review and AC audit subagents using the Task tool.
- **Landed work:** first run `git fetch` and look for a commit on `origin/<base>` that closes the issue. If there is one and the issue was not reopened, stop and report it.
- **Worktree setup:** unless `bootstrap_env` is `false`, run the `install` command from `.agents/environment.json`, when present, in the new worktree before the implementer starts. Stop if it fails.
- **Issue reference:** write `Closes #<N>` in the commit message and PR body only when the AC audit shows every criterion `IMPLEMENTED` and no deferred slice. Otherwise write `Part of #<N>`, list the remaining work, skip `.infigraph/reviews/issue_<N>_audit.json`, and disarm closing keywords (e.g., `Fixes #N` → `Fixes issue #N`).
