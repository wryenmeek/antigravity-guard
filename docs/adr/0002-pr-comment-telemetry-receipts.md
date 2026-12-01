---
status: accepted
---

# PR-Comment Telemetry Receipts Computed Locally

`antigravity-guard post` reads token and prompt-cache turn records locally from local Antigravity conversation databases (`~/.gemini/antigravity{,-ide,-cli}/conversations/*.db`) and embeds a machine-readable JSON Telemetry Receipt inside a pull request HTML comment; `antigravity-guard verify` then validates that PR comment in CI against 100% of PR commit session trailers (including External Session Attestations).

GitHub Actions runners cannot access local developer conversation databases, and operating a centralized telemetry backend would require persistent hosting, authentication secrets, and private transcript data leaving the developer's machine. Embedding the verified Telemetry Receipt directly on the PR keeps telemetry local-first and self-contained.

## Consequences

- When PR commits carry Antigravity or external session trailers, contributors or agents must run `antigravity-guard post --pr <N>` locally (and refresh it after pushing new session commits) before CI `verify` passes.
- `verify` uses fail-closed GraphQL pagination so PRs exceeding 100 commits cannot silently skip unattested sessions.
