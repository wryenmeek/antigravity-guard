---
status: proposed
---

# Claude Code as a Second Harness, With Embedded List Prices

Claude Code is a second Harness beside Antigravity, supported through a payload adapter, and its spend is reported as Estimated Spend, never as Billed Tokens. Anthropic publishes no price API and its Usage and Cost APIs (the legacy Admin-key reports and the newer Analytics API) are organization-level and cannot price one local session, so list prices come from an embedded dated table. `post` never touches the network (ADR-0001): a `UsageSource` adapter returns normalized `HarnessUsage`, and a pure `estimate_spend(usage, price_table)` prices it. Every Estimated Spend row states its price source and date.

## Considered Options

- **Claude-only**: Rejected because it breaks current Antigravity users and removes the SQLite telemetry path ADR-0002 depends on.
- **Live-scrape the pricing docs page**: Rejected because it makes `post` depend on the network and on a fragile page layout, against ADR-0001.
- **Payload-shape sniffing for harness routing**: Rejected in favor of an explicit `--harness` flag on the hook commands.

## Consequences

- The embedded price table goes stale and must be refreshed by hand; each report names its date.
- The ledger's top-level `subagent_conversation_id` stays strictly an Antigravity UUIDv4. Other harnesses add an additive `review_evidence: {"harness": "claude", "agent_id": ...}` object, verified through a `CORROBORATORS` registry keyed by harness tag.
- `hook-pre-tool`, `hook-post-tool` and `hook-stop` take `--harness {antigravity,claude}` (default `antigravity`); `hooks/hooks.json` passes `--harness claude`.
- The Claude transcript JSONL schema is undocumented, so parsing is fragile, and models absent from the price table are reported as unpriced rather than estimated.
- Estimates assume standard rates. Batch and fast mode are not detectable from a transcript and are not modeled.
- The Claude plugin lives in a root `.claude-plugin/` sharing `plugin/skills/`, so `validate-plugin` must check both bundles and keep their versions in lockstep.
- Hook commands require `antigravity-guard` on `PATH`, documented as an install prerequisite.
