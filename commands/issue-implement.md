---
description: Implement a ready-for-agent issue in a worktree and open a PR
argument-hint: '[canonical workflow arguments as JSON, e.g. {"dry_run": true}]'
allowed-tools: Bash(antigravity-guard workflow:*), Task
---

# `issue-implement` Bundled Workflow (Claude Code adapter)

Runs the shared `issue-implement` workflow engine from ADR-0012 with Claude Code's active agents.
Arguments (`$ARGUMENTS`) are the same canonical JSON arguments as `plugin/workflows/issue-implement/workflow.json`.
Policy (phase order, gates, result validation) is owned by `antigravity-guard workflow`; do not re-implement it.

1. Capability check and run creation (stops with an error if a required capability — `agent.edit, agent.review, host.git_mutation` — is unavailable; never fall back to inline or sequential review):
   `antigravity-guard workflow start issue-implement --harness claude --mode <terminal|ide|noninteractive> --args '$ARGUMENTS'`
2. For each phase: gather deterministic inputs, then `antigravity-guard workflow request <run_id> --payload '<json>'`.
3. Execute each request with an implementer subagent then reviewer subagents using the Task tool. Build a `WorkResult` JSON object echoing the request's correlation fields, with `harness: "claude"`, `agent_id` (the 17-hex Claude agent ID), `evidence: {"harness": "claude", "agent_id": "<same id>"}`, and the schema-conforming `payload`.
4. `antigravity-guard workflow submit <run_id> --result @result.json --parent-transcript <session transcript>` then `antigravity-guard workflow advance <run_id>`.
5. After an interruption, resume with `antigravity-guard workflow next <run_id>` (works from any linked worktree). Pending requests flagged `verify_prior_outcome` are mutations (commit, push, PR): check whether the effect already happened and report `outcome: "already_completed"` with `verified: true` instead of repeating it. Commit, push, and PR steps honor Claude Code's normal permission prompts; never bypass them.
6. Report completion, blocked gates, unsupported capabilities, and recovery steps from the JSON output. Completing this workflow does not by itself mean an issue is Verified Complete.
