---
description: Triage open PRs across repositories (read-only)
argument-hint: '[canonical workflow arguments as JSON, e.g. {"dry_run": true}]'
allowed-tools: Bash(antigravity-guard workflow:*), Task
---

# `pr-triage` Bundled Workflow (Claude Code adapter)

Follow the shared runner protocol in [docs/workflow-runner.md](../docs/workflow-runner.md) with:
- **Workflow ID:** `pr-triage`
- **Subagent:** one read-only `Explore`-style subagent per PR snapshot using the Task tool.
