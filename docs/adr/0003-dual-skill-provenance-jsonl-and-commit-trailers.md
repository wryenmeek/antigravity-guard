---
status: accepted
---

# Dual Skill Provenance via JSONL Receipts and Commit Trailers

`verify-skills` evaluates **Skill Receipt** freshness against `.github/hooks/state/skill-receipts.jsonl` and `$PLUGIN_DATA/skill-receipts.jsonl` compared against filesystem `st_mtime` in staged pre-commit mode. In non-staged / CI mode (`verify --verify-skill-receipts`), `verify-skills` honors immutable `validated-by:` **Commit Receipt** trailers on the newest commit touching matched files (intersected across commits tied at the newest timestamp) alongside pre-commit `(prev_ts, newest_ts]` or post-commit JSONL **Skill Receipts**. Separately, `validated-by:` trailers feed `audit-skills` historical adoption tracking (`Skill Adoption Audit`).

On clean CI clones, `actions/checkout` resets every file's `st_mtime` to the runner's checkout instant, causing mtime-based Skill Receipt freshness checks to false-positive as stale even when skills were legitimately reviewed before commit. Using commit timestamps (`%ct`), parent-commit lower bounds (`%ct` of `<sha>^@`), and commit `validated-by:` trailers keeps non-staged verification deterministic across clones, local post-commit runs, and CI runners.

## Consequences

- Staged commits (`PreToolUse` / `verify-skills --staged-only`) enforce fresh local JSONL **Skill Receipts**—including corroborated child receipts from spawned `invoke_subagent` workers and **Bundled Workflow** (`run_workflow`) child agents ([ADR 0011](0011-bundled-dynamic-workflows-for-cache-and-token-efficiency.md))—before commit trailers are written. Child IDs are extracted from the parent transcript (`transcript.jsonl`, falling back to sibling `transcript_full.jsonl` when `truncated_fields` clips `content`), with `PostToolUse` `invoke_subagent` / `run_workflow` epoch recording as time-window fallback.
- Across linked git worktrees, **Skill Receipt** reading is additive over `{active_worktree_root, common_repo_root}` (canonicalized for symlink parity such as macOS `/var` vs `/private/var`), and `PreToolUse` reads `<common-git-dir>/SKILL_FOOTERS` alongside `<worktree-git-dir>/SKILL_FOOTERS`. Active worktree root resolution remains strictly worktree-scoped for `.github/required-skills.json`, staged/committed file checks, and `st_mtime` freshness, so primary-checkout reviews satisfy linked-worktree commits while unrelated repositories and stale receipts still fail closed.
- Non-staged / CI verification (`verify --verify-skill-receipts` / `verify-skills`) passes on bare CI runners when `validated-by:` **Commit Receipt** trailers cover every newest commit touching matched files, and honors pre-commit JSONL **Skill Receipts** locally without requiring post-commit `SKILL.md` re-reads (failing closed when a root commit or shallow clone has no parent bound and no trailer or post-commit receipt).
- `audit-skills` measures historical rule adoption and **Promotion-Ready** eligibility purely from git `validated-by:` trailers, independent of local JSONL state.
