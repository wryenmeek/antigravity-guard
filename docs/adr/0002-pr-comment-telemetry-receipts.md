---
status: accepted
---

# PR-Comment Telemetry Receipts Computed Locally

`antigravity-guard post` reads token and prompt-cache turn records locally from local Antigravity conversation databases (`~/.gemini/antigravity{,-ide,-cli}/conversations/*.db`) and embeds a machine-readable JSON Telemetry Receipt inside a pull request HTML comment; `antigravity-guard verify` then validates that PR comment in CI against 100% of PR commit session trailers (including External Session Attestations).

GitHub Actions runners cannot access local developer conversation databases, and operating a centralized telemetry backend would require persistent hosting, authentication secrets, and private transcript data leaving the developer's machine. Embedding the verified Telemetry Receipt directly on the PR keeps telemetry local-first and self-contained.

## Consequences

- When PR commits carry Antigravity or external session trailers, contributors or agents must run `antigravity-guard post --pr <N>` locally (and refresh it after pushing new session commits) before CI `verify` passes.
- `verify` uses fail-closed GraphQL pagination so PRs exceeding 100 commits cannot silently skip unattested sessions.
- Because the report can only come from the authoring machine, a new PR has no report when CI first runs. With the opt-in `--pending-when-missing-report` (Action input `pending-when-missing-report`, which requires `--post-status`), `verify` posts a **pending** Pre-Merge Guard status and passes the job when the only failure is a missing report, instead of failing. The status turns success only when a covering report is posted (the `issue_comment` trigger re-runs `verify`); an invalid or incomplete report, unresolved threads, a failed audit gate, or a pending status that cannot be posted still fail. The local merge hook still blocks merges without a report.
