---
description: Implement an unblocked ready-for-agent issue in an isolated worktree and open a PR
argument-hint: '[canonical workflow arguments as JSON, e.g. {"issue": 123}]'
allowed-tools: Bash(antigravity-guard workflow:*), Task
---

# `issue-implement` Bundled Workflow (Claude Code adapter)

Follow the shared runner protocol in [docs/workflow-runner.md](../docs/workflow-runner.md) with:
- **Workflow ID:** `issue-implement`
- **Subagent:** one implementer subagent in the worktree, then read-only review and AC audit subagents using the Task tool.
- **Landed work:** first run `git fetch` and check `origin/<base_branch>` for a commit with a closing keyword (`Closes|Fixes|Resolves #<N>`), excluding reverted commits. If there is one and the issue was not reopened, stop and report it.
- **Worktree setup:** unless `bootstrap_env` is `false`, run the `install` command from `.agents/environment.json` when present in the new worktree before the implementer starts. Stop if it fails.
- **Issue reference:** write `Closes #<N>` in the commit message and PR body only when the AC audit returns `verdict: "pass"`, `issue_complete: true`, `remaining_work: []`, every criterion `IMPLEMENTED`, and all open criteria in the issue covered. Otherwise write `Part of #<N>`, skip writing the audit ledger, disarm closing keywords in the PR title and summary bullets, and list the remaining work.
