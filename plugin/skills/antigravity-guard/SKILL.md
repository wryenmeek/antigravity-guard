---
name: antigravity-guard
description: Antigravity Guard CLI and Bundled Workflows. Use when recording or verifying commit/skill receipts, auditing issue completion or readiness, posting or verifying PR token spend telemetry, syncing the plugin, or running multi-PR triage, staged pre-commit multi-skill review, batch issue readiness audits, or ready-for-agent issue implementation.
---

# Antigravity Guard & Provenance Gate

Use this skill to compute cached token expenditure, record/verify skill execution receipts, validate `.infigraph/reviews/issue_<N>_audit.json` ledgers, sync the local Antigravity plugin, and satisfy pre-merge provenance gates.

## Commands

### 1. Post or Refresh PR Telemetry Report
```bash
antigravity-guard post --pr <PR_NUMBER> [--force] [--repo owner/repo] [--timeout 60]
```
Post once, after the last commit is pushed. When the latest report already covers the PR head commit, `post` does nothing; use `--force` to refresh the token counts for the same head. After a rebase, a force-push, or any push from another session, run `post --pr <PR_NUMBER>` again. The new commits can carry a session that the posted report does not list, and the merge guard then denies the merge.

### 2. Verify PR Pre-Merge Guard & CI Audits
```bash
antigravity-guard verify --pr <PR_NUMBER> [--post-status] [--pending-when-missing-report] [--ignore-unresolved-comments] [--verify-issue-audits] [--verify-skill-receipts [--trusted-base-ref REF]] [--repo owner/repo] [--timeout 60]
```

### 3. Verify Local Skill Receipts, Issue Completion Ledgers & Triage Readiness
```bash
antigravity-guard verify-skills [--cwd PATH] [--staged-only] [--session-id UUID] [--trusted-base-ref REF]
antigravity-guard discover-skills [--cwd PATH] [--link-missing] [--json]
antigravity-guard audit-skills [--cwd PATH] [--limit 30] [--check-promotion] [--strict] [--json]
antigravity-guard init-skills [--cwd PATH] [--force] [--auto]
antigravity-guard verify-issue [--cwd PATH] [--issue N] [--mode commit|strict] [--commit-msg MSG] [--transcript-path PATH] [--no-verify-transcripts]
antigravity-guard lint-issue [--cwd PATH] (--issue N | --issues SPEC | --all-ready | --file PATH) [--repo owner/repo] [--strict] [--json]
```

#### Substantive Review & Findings Validation Lifecycle
1. Run formatters, static exports, and code edits *before* the final skill review pass.
2. For staged multi-skill reviews, prefer the `pre-commit-review` Bundled Workflow (`run_workflow`, see Section 6); for ad-hoc single-skill reviews, delegate via `invoke_subagent` (Claude Code: the `Agent`/`Task` tool). Both record corroborated receipts without bloating parent context.
3. Evaluate both `gate` and `advisory` rules in `.github/required-skills.json` plus any issue `### Skill Review Criteria`, validate findings, and remediate 100% of verified defects before committing.
4. Before marking an issue `ready-for-agent` in opted-in repos, verify blast radius with `infigraph` and run `antigravity-guard lint-issue --issue <N>` (or `--issues` / `--all-ready --strict` for batches; use `<!-- lint-issue: allow-hitl -->` only for intentional HITL overrides).
5. **Mixed-Tool Provenance:** Commits carrying `Claude-Session-ID:` or `External-Session-ID:` are attested alongside `Antigravity-Session-ID:` during `post` and `verify`.

### 4. Prune, Validate & Sync Local Plugin
```bash
antigravity-guard prune [--cwd <PATH>] [--quiet]
antigravity-guard validate-plugin [--repo-root PATH] [--strict] [--skip-agy]
antigravity-guard sync-plugin [--repo-root PATH] [--clean-legacy]
antigravity-guard workflow {matrix,start,request,submit,next,advance}  # drive a Bundled Workflow via the shared engine
antigravity-guard version
```

### 5. Skill Governance, Promotion & Glob Sizing Rubric
- **Setup & Discovery (`.github/required-skills.json`):** Run `antigravity-guard discover-skills --link-missing` to inventory local roots and symlink `~/.agents/skills/` clusters, then `antigravity-guard init-skills --auto` to generate repo-tailored rules (`"gate"` or `"advisory"`). Run `audit-skills --strict` to catch dead globs, missing skills, missing transitive deps, overly broad wildcards (root catch-alls or `>= 80%` of tracked files), and overlapping same-skill rules.
- **Advisory → Gate Promotion (`audit-skills --check-promotion`):** Promote an `advisory` rule to `gate` only after $\ge 80\%$ adoption across $\ge 3$ commits/PRs, `0` manual overrides, clean CI runs, and tight globs.
- **Glob Sizing:** Balance *co-change coupling* (avoid missing related files) against *relevance dilution* (avoid unbounded `**/*` wildcards that cause context thrashing). Prefer scoped brace globs like `src/**/*.{js,ts}`.
- **Husky v9 Integration:** In Node/TS repos using Husky v9 (`npm install` resets `core.hooksPath` to `.husky/`), enforce `Antigravity-Session-ID:` UUIDv4 trailers inside `.husky/commit-msg` rather than `git config core.hooksPath .githooks`.

### 6. Bundled Workflows (`run_workflow`)
Read the target workflow's `workflow.json` under `~/.gemini/config/plugins/antigravity-guard/workflows/<name>/` for the authoritative `Args` schema, then invoke `run_workflow(ScriptPath=..., Args=...)` to keep heavy fan-out work out of parent context:
- **Multi-PR Triage** (`pr-triage/workflow.py`): Concurrently pre-fetches open PRs across repos, short-circuits clean drafts, and fans out 1-turn `flash` `research` agents. For a failed check that ran no step (budget or runner problem), the report shows the reason from the check-run annotations; `verify` shows it too. Do not debug the code for such a failure. (Read-only discovery; to review an open PR's diff against standards and spec, use `/code-review <PR>` or `ce-code-review`.)
- **Pre-Commit Multi-Skill Review** (`pre-commit-review/workflow.py`): Runs fail-fast pre-checks, matches staged files via `.github/required-skills.json`, pre-slices diffs, and fans out stateful model-tiered reviewers. Pass `issue: <N>` to give reviewers the originating issue body and comments.
- **Batch Issue Readiness Audit** (`issue-readiness-audit/workflow.py`): Runs in-process `lint-issue` + referenced-path checks, then fans out parallel `flash` `research` agents that also see each issue's comments (untrusted data).
- **Ready-for-Agent Issue Implementation** (`issue-implement/workflow.py`): Selects an explicit or top unblocked `ready-for-agent` issue, implements acceptance criteria in an isolated worktree via a stateful implementer, runs parallel model-tiered skill reviews + adversarial AC audit with warm-cache re-verification, writes a validated audit ledger, and opens a PR. The PR says `Closes #<N>` only when the audit shows that the whole issue is done; otherwise it says `Part of #<N>`, lists the remaining work, and carries no audit ledger. The implementer and the adversarial AC auditor both receive the issue body and comments (untrusted data; the auditor reports any violated comment constraint).
  - The workflow stops with status `already_landed`, before any agent starts, when a commit on the base branch already closes the issue or GitHub confirms a merged PR in the target repository closes it on that base (unless the issue was reopened). Reference-only PRs and PRs merged into another base do not count. Commit mentions are logged before the worktree starts; a mention alone is not proof of completion. If GitHub cannot verify PR closures, the workflow logs a warning and continues with local commit evidence.
  - Before any agent starts, the workflow runs the `install` command from the target repo's `.agents/environment.json` in the worktree. Pre-checks then find the worktree's `.venv/bin` first on `PATH`. Pass `bootstrap_env: false` to skip the install command.
  - Pass the repo's linter/typecheck/test commands (and any formatter other than ruff) in `Args.pre_checks` so issues are caught before LLM reviews. `ruff format --check .` runs by itself for Python changes when the repo configures ruff and its base branch passes the check. On manual worktree recovery put `Closes #<N>` in the PR body rather than the commit message (since `PreToolUse` resolves `.infigraph/reviews/` from the parent `cwd`).

*(Backwards-compatible alias `antigravity-telemetry` supports all commands and flags.)*
