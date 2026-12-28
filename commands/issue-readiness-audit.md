---
description: Audit open issues for readiness before implementation (read-only)
argument-hint: '[canonical workflow arguments as JSON, e.g. {"dry_run": true}]'
allowed-tools: Bash(antigravity-guard workflow:*), Task
---

# `issue-readiness-audit` Bundled Workflow (Claude Code adapter)

Follow the shared runner protocol in [docs/workflow-runner.md](../docs/workflow-runner.md) with:
- **Workflow ID:** `issue-readiness-audit`
- **Subagent:** one read-only `Explore`-style subagent per issue snapshot using the Task tool.
