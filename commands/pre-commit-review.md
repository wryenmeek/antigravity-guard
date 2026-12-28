---
description: Run staged pre-commit skill reviews against the current diff
argument-hint: '[canonical workflow arguments as JSON, e.g. {"dry_run": true}]'
allowed-tools: Bash(antigravity-guard workflow:*), Task
---

# `pre-commit-review` Bundled Workflow (Claude Code adapter)

Follow the shared runner protocol in [docs/workflow-runner.md](../docs/workflow-runner.md) with:
- **Workflow ID:** `pre-commit-review`
- **Subagent:** one read-only review subagent per matching skill using the Task tool.
