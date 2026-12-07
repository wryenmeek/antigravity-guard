---
status: accepted
---

# Dual Skill Provenance via JSONL Receipts and Commit Trailers

`verify-skills` evaluates **Skill Receipt** freshness against `.github/hooks/state/skill-receipts.jsonl` and `$PLUGIN_DATA/skill-receipts.jsonl` compared against filesystem `st_mtime` in staged pre-commit mode. In non-staged / CI mode (`verify --verify-skill-receipts`), `verify-skills` honors immutable `validated-by:` **Commit Receipt** trailers on the newest commit touching matched files (intersected across commits tied at the newest timestamp) alongside pre-commit `(prev_ts, newest_ts]` or post-commit JSONL **Skill Receipts**. Separately, `validated-by:` trailers feed `audit-skills` historical adoption tracking (`Skill Adoption Audit`).

On clean CI clones, `actions/checkout` resets every file's `st_mtime` to the runner's checkout instant, causing mtime-based Skill Receipt freshness checks to false-positive as stale even when skills were legitimately reviewed before commit. Using commit timestamps (`%ct`), parent-commit lower bounds (`%ct` of `<sha>^@`), and commit `validated-by:` trailers keeps non-staged verification deterministic across clones, local post-commit runs, and CI runners.

## Consequences

- Staged commits (`PreToolUse` / `verify-skills --staged-only`) enforce fresh local JSONL **Skill Receipts** (including spawned `invoke_subagent` worker receipts) before commit trailers are written.
- Non-staged / CI verification (`verify --verify-skill-receipts` / `verify-skills`) passes on bare CI runners when `validated-by:` **Commit Receipt** trailers cover every newest commit touching matched files, and honors pre-commit JSONL **Skill Receipts** locally without requiring post-commit `SKILL.md` re-reads (failing closed when a root commit or shallow clone has no parent bound and no trailer or post-commit receipt).
- `audit-skills` measures historical rule adoption and **Promotion-Ready** eligibility purely from git `validated-by:` trailers, independent of local JSONL state.
