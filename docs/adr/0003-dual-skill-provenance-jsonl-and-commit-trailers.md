---
status: accepted
---

# Dual Skill Provenance via JSONL Receipts and Commit Trailers

`verify-skills` evaluates Skill Receipt freshness against `.github/hooks/state/skill-receipts.jsonl` and `$PLUGIN_DATA/skill-receipts.jsonl`, comparing receipt timestamps against filesystem `st_mtime` in staged mode and against `git log -1 --format=%ct` commit timestamps in non-staged/CI mode. Separately, immutable `validated-by:` trailers injected into Commit Receipts feed `audit-skills` historical adoption tracking (`Skill Adoption Audit`), keeping ephemeral pre-commit freshness separate from permanent git history.

On clean CI clones, `actions/checkout` resets every file's `st_mtime` to the runner's checkout instant, causing mtime-based Skill Receipt freshness checks to false-positive as stale even when skills were legitimately reviewed before commit. Using `git log -1 --format=%ct` keeps non-staged freshness deterministic across clones and CI runners.

## Consequences

- Because `verify-skills` reads JSONL Skill Receipts rather than `validated-by:` Commit Receipt trailers, CI runners invoking `verify --verify-skill-receipts` require restored or committed JSONL receipt state (unless a commit-trailer fallback is implemented in `load_skill_receipts`).
- `audit-skills` measures historical rule adoption and Promotion-Ready eligibility purely from git `validated-by:` trailers, independent of local JSONL state.
