---
status: proposed
---

# Claude Code as a Second Harness, With Scraped List Prices

Antigravity Guard supports Claude Code as a second Harness beside Antigravity, through a payload adapter, not a rewrite or a Claude-only fork. Claude sessions get the same Commit Receipts, Skill Receipts, and Lifecycle Guards, including the full Issue Audit Ledger gate, and Claude spend is reported as an Estimated Spend, never as Billed Tokens.

Anthropic publishes no price API: the Models API has no price fields, and the Usage and Cost API is org-wide, needs an Admin key, and cannot price one session. The only list-price source is the pricing docs page served as markdown, so `post` scrapes its table by header name, validates every value against sane bounds, caches it for 24 hours, and falls back to an embedded dated table on any failure. A pinned fixture test turns layout drift into a failing test. Every Estimated Spend row states its price source and date.

## Considered Options

- **Claude-only**: Rejected because it breaks current Antigravity users and removes the SQLite telemetry path ADR-0002 depends on.
- **Embedded price table and override file only**: Rejected in favor of live fetch with fallback, accepting a fragile scrape so default output stays current.
- **Fetch on every run**: Rejected because it adds network latency to every `post`.

## Consequences

- Live fetch uses stdlib `urllib` only, so ADR-0001 holds, but `post` gains an optional network call that must fail silently to the embedded table.
- The ledger's `subagent_conversation_id` accepts a UUIDv4 (verified against Antigravity `brain/` logs) or a 17-hex Claude agent ID (verified against `subagents/agent-<id>.jsonl` and the parent transcript's `toolUseResult.agentId`). Existing ledgers stay valid.
- The Claude transcript JSONL schema is undocumented, so its parser must dedupe assistant lines by message id and request id, default missing cache fields to zero, and treat models absent from the price table (for example `claude-gpt-*`) as unpriced.
- Estimates assume standard rates. Batch and fast mode are not detectable from a transcript and are not modeled.
- The Claude plugin lives in a root `.claude-plugin/` sharing `plugin/skills/`, so `validate-plugin` must check both bundles and keep their versions in lockstep.
- Hook commands require `antigravity-guard` on `PATH`, documented as an install prerequisite.
