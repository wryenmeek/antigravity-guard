---
description: Implement an unblocked ready-for-agent issue in an isolated worktree and open a PR
argument-hint: '[canonical workflow arguments as JSON, e.g. {"issue": 123}]'
allowed-tools: Bash(antigravity-guard workflow:*), Task
---

# `issue-implement` Bundled Workflow (Claude Code adapter)

Follow the shared runner protocol in [docs/workflow-runner.md](../docs/workflow-runner.md) with:
- **Workflow ID:** `issue-implement`
- **Subagent:** one implementer subagent in the worktree, then read-only review and AC audit subagents using the Task tool.
- **Issue reference:** write `Closes #<N>` in the commit message and PR body (and write `.infigraph/reviews/issue_<N>_audit.json`) only when the AC audit returns `issue_complete: true`, exactly empty `remaining_work: []`, `verdict: "pass"`, and uniquely matches every open checklist criterion by its full text, including nested acceptance sections but excluding `Skill Review Criteria`, with status `IMPLEMENTED`. Otherwise write `Part of #<N>`, list the remaining work, skip writing/committing `.infigraph/reviews/issue_<N>_audit.json`, and avoid closing keywords (`Closes`/`Fixes`/`Resolves #<N>`) in the PR title and summary.
