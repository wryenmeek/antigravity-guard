---
status: proposed
---

# Product Feedback Flywheel as an Optional, Local-First Companion

Antigravity Guard friction (false-positive **Enforcement Gate** blocks, misleading **Lifecycle Guard** diagnostics, and Harness schema drift) is captured in an optional **Product Feedback Flywheel** beside the governance lifecycle, never as a stage of it: **Feedback Entries** and **Friction Events** stay on the user's machine, a retrospective triages them into a **Retro Proof**, and only findings the user confirms are filed as GitHub issues, where a repeat sighting becomes a **Recurrence Comment**. Deterministic Python CLI commands own every security invariant (secret refusal, redaction, storage permissions, issue markers, idempotency), because a rule that lives only in a skill's Markdown depends on an agent choosing to follow it.

This record sets the decisions. The full specification is [#77](https://github.com/wryenmeek/antigravity-guard/issues/77); its parts ship in separate changes.

## Boundaries kept from earlier records

- **[ADR-0001](0001-zero-runtime-dependencies.md):** Zero runtime Python dependencies. Scrubbing, storage, and submission use the standard library plus `git` and `gh` subprocesses.
- **[ADR-0004](0004-infigraph-convention-without-runtime-dependency.md):** The flywheel never shells out to the `infigraph` CLI. An environment fingerprint may record only whether an `.infigraph/` directory exists.
- **[ADR-0005](0005-harness-hooks-and-layered-opt-in.md):** Layered opt-in is unchanged. **Friction Events** are logged by default only in an **Opted-In Repository**, and an environment variable can turn logging on elsewhere or off everywhere. Harness hooks make no network calls for the flywheel, and a logging failure never changes a hook's decision.

## Considered Options

- **Hosted telemetry service:** Rejected because it needs a server and credentials, and would move private repository details off the machine without a per-item decision.
- **Filing issues automatically:** Rejected because target-repository misconfiguration looks like a Guard defect until someone triages it, and a public issue cannot be fully taken back.
- **Scrubbing by prompt instructions in a skill:** Rejected because one missed instruction can publish a secret.
- **Redacting secrets and continuing:** Rejected for capture and submission. A detected secret stops the command and the message names only its location and pattern, so the user removes it at the source. Pre-scrubbing session transcripts is the one exception: it replaces each secret with a flagged placeholder, because its input is not hand-edited.
- **Entropy-based secret detection:** Rejected because it flags session UUIDs, git SHAs, and SHA-256 hashes, which are normal evidence here. Detection uses vendor-specific and structural patterns.

## Consequences

- Repository names are redacted by default against an offline allowlist, so a public repository appears as private until the user adds it. That is the safe direction for a tool that files public issues.
- `verify` and the hooks never mention unreviewed feedback; only explicit interactive commands do.
- Filed issues start as `needs-triage`. The flywheel never promotes an issue to `ready-for-agent`; `lint-issue` and a maintainer decide that.
- The retrospective ships as a nested plugin skill (`phases/`, `references/`), so the plugin rule in `.github/required-skills.json` covers `skills/**`, not only `SKILL.md` files.
