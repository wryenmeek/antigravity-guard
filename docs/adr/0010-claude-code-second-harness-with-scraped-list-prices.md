---
status: accepted
---

# Claude Code as a Second Harness, With Scraped List Prices

Claude Code is a second Harness beside Antigravity, supported through a payload adapter, and its spend is reported as Estimated Spend, never as Billed Tokens. Anthropic publishes no price API and its Usage and Cost APIs (the legacy Admin-key reports and the newer Analytics API) are organization-level and cannot price one local session, so list prices are fetched from the pricing docs page with an embedded dated table as the fallback. Live fetch is accepted despite scrape fragility so default output stays current. Every Estimated Spend row states its price source and date.

## Considered Options

- **Claude-only**: Rejected because it breaks current Antigravity users and removes the SQLite telemetry path ADR-0002 depends on.
- **Embedded price table and override file only**: Rejected in favor of live fetch with fallback, accepting a fragile scrape so default output stays current.
- **Fetch on every run**: Rejected because it adds network latency to every `post`.

## Consequences

- Live fetch uses stdlib `urllib` only, so ADR-0001 holds, but `post` gains an optional network call that must fail silently to the embedded table.
- The ledger's `subagent_conversation_id` now also accepts a 17-hex Claude agent ID alongside UUIDv4; existing UUIDv4 ledgers stay valid.
- The Claude transcript JSONL schema is undocumented, so parsing is fragile, and models absent from the price table are reported as unpriced rather than estimated.
- Estimates assume standard rates. Batch and fast mode are not detectable from a transcript and are not modeled.
- The Claude plugin lives in a root `.claude-plugin/` sharing `plugin/skills/`, so `validate-plugin` must check both bundles and keep their versions in lockstep.
- Hook commands require `antigravity-guard` on `PATH`, documented as an install prerequisite.
