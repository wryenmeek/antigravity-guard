# Antigravity Guard, Skill Receipt & Issue Audit Rules

## 1. Deterministic Commit Receipts & `--no-verify` Prohibition

- Every git commit executed by an Antigravity agent or subagent must include `Antigravity-Session-ID: <session-conversation-uuid>` plus any fresh `validated-by:` footers recorded by `PostToolUse`.
- `PreToolUse` denies `git commit --no-verify` (`-n`), validates `-F` commit-message files strictly inside `repo_root`, and auto-injects commit receipts.

## 2. Skill Receipts & Issue Audit Gate (3-Rule Activation)

- `PostToolUse` captures reads of `SKILL.md`, repo-provided `scripts/invoke-skill.sh` (not shipped with this plugin) calls, and `invoke_subagent` / Claude `Agent`/`Task` delegations to `.github/hooks/state/skill-receipts.jsonl`, `$PLUGIN_DATA/skill-receipts.jsonl`, and `.git/SKILL_FOOTERS`.
- Repositories with `.github/required-skills.json` require fresh skill receipts newer than staged changes; repositories without it pass through as not opted in.
- **Substantive Review & Remediation Invariant:** Skill receipts must represent genuine reviews against the diff, explicit findings validation, and 100% remediation of validated defects prior to commit—never superficial timestamp-touching reads. Execute and stage formatters, static exports, and code edits *before* the final review pass.
- **Advisory & Issue Skill Review Policy:** Files matched by `"enforcement": "advisory"` in `.github/required-skills.json` and architectural skills specified in an issue's `### Skill Review Criteria` are mandatory review obligations; evaluate changes against them and cite validation in commit receipts and audit logs.
- **Token-Efficient Subagent Delegation:** Prefer `invoke_subagent` (Claude Code: the `Agent`/`Task` tool) for multi-skill reviews so `PostToolUse` captures receipts natively without bloating the parent orchestrator's context window, returning a compact digest of acceptance criteria and actionable findings.
- Issue closure (`Closes|Fixes|Resolves #<N>` and the `close[sd]`/`fix(e[sd])`/`resolve[sd]` forms, in a commit message or the PR body), `gh pr merge`, and `Stop` (scoped to current-branch session commits) require `.infigraph/reviews/issue_<N>_audit.json` in `VERIFIED_COMPLETE` phase with parent-corroborated `subagent_conversation_id` (Antigravity UUIDv4) or harness-tagged `review_evidence` (e.g. 17-hex Claude agent ID), 100% adjudicated & remediated findings, and 100% `IMPLEMENTED` acceptance criteria (each naming an existing `artifact`) with matching SHA-256 hashes and AST symbols.

## 3. Worktree Merge Discipline & Protected Branch Push Prohibition

- Never run `gh pr merge` or `git merge` from inside a linked git worktree (e.g. `.worktrees/` or `.claude/worktrees/`) or push directly to `main`/`master`. Always pass `--repo <owner>/<repo>` on `gh pr merge`.
- Before you resume paused work or open a PR, run `git fetch origin`. `PreToolUse` denies `gh pr create` when `origin/<base>` already has a commit that closes the same issue. Read that commit first; if work remains, write `Refs #<N>` or `Part of #<N>` in the body.
- Run `antigravity-guard post --pr <N>` once, after the last commit is pushed, not after each intermediate commit.
- After a rebase or force-push of a PR branch, run `antigravity-guard post --pr <N>` before `verify` or merge. The report must list the session of every commit now on the PR; a subagent that rebased the branch can carry a new session ID.

## 4. Pre-`ready-for-agent` Governance Gate

- Applies to opted-in repositories (containing `.github/required-skills.json` and/or `.infigraph/`).
- **Blast-Radius & Assumption Verification (`infigraph`):** Before transitioning an issue to `ready-for-agent` or publishing specs/tickets, run `infigraph` (`index`, `file-deps`, `search-code`, `impact`) on implicated files and symbols to validate assumptions, detect already-landed fixes, and document ripple effects.
- **Skill Best-Practice Review:** Map implicated file patterns against `.github/required-skills.json`, read each matching `SKILL.md`, and remediate alignment gaps before marking `ready-for-agent`.
- **Explicit Skill & Documentation Acceptance Criteria:** Every `ready-for-agent` issue/ticket must include acceptance criteria covering all matching required skills from `.github/required-skills.json`, any `### Skill Review Criteria`, and impacted documentation updates (e.g., `CODING_STANDARDS.md`, `GLOSSARY.md`, `docs/`, `README.md`, or explicit `N/A — no doc/standard/glossary changes`). Use `antigravity-guard lint-issue --issue <N>` (or `--issues` / `--all-ready --strict`) to validate before labeling, and annotate intentional HITL mentions only with `<!-- lint-issue: allow-hitl -->`.

## 5. Session Cache & Token Efficiency

- **Compact or Restart Long Threads:** Run `/compact` or start a fresh session pinned to one model once context nears ~150k tokens, between PRs, or after more than 30 minutes idle on a 200k+ thread. Cached re-reads of long threads dominate billed spend, and cache misses climb past 50% after 30 idle minutes (ADR 0011).
- **One Model per Warm Thread:** To change models, start a fresh session; a mid-session switch re-sends the whole context uncached.
- **Batch Subagent Calls:** Issue independent `invoke_subagent` calls (Claude Code: `Agent`/`Task`) together in a single turn so the parent wakes once for all results.
- **Prefer Bundled Workflows for Fan-Outs:** Use `run_workflow` with a Bundled Workflow (`pr-triage`, `pre-commit-review`, `issue-readiness-audit`, `issue-implement`) for multi-item work; it runs deterministic I/O in Python before any model turn.
- **Flash for Read-Only Triage:** Default read-only triage and log-scan subagents to `Model="flash"`; keep heavier models for edits and substantive reviews.
- **Targeted Reads on Large Files:** For files over ~400 lines, locate symbols with `infigraph` (`search-code`, `file-deps`) or `grep`, then read only the needed line ranges.
