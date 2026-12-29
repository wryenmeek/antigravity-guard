---
description: Implement an unblocked ready-for-agent issue in an isolated worktree and open a PR
argument-hint: '[canonical workflow arguments as JSON, e.g. {"issue": 123}]'
allowed-tools: Bash(antigravity-guard workflow:*), Task
---

# `issue-implement` Bundled Workflow (Claude Code adapter)

Follow the shared runner protocol in [docs/workflow-runner.md](../docs/workflow-runner.md) with:
- **Workflow ID:** `issue-implement`
- **Subagent:** one implementer subagent in the worktree, then read-only review and AC audit subagents using the Task tool.
- **Issue reference:** write `Closes #<N>` in the commit message and PR body only when the AC audit returns `verdict: "pass"`, `issue_complete: true`, `remaining_work: []`, covers all open acceptance criteria, and marks every criterion `IMPLEMENTED`. Otherwise (partial PR): write `Part of #<N>`, list the remaining work, skip writing/committing `.infigraph/reviews/issue_<N>_audit.json`, and disarm closing keywords in the title and summary (e.g., rewrite `Fixes #<N>` as `Fixes issue #<N>`).
