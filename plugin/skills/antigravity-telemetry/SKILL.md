---
name: antigravity-telemetry
description: Legacy alias for antigravity-guard. Generate, post, and verify Antigravity session token spend telemetry reports and pre-merge receipts across pull requests.
---

# Antigravity Telemetry (Legacy Alias for `antigravity-guard`)

`antigravity-telemetry` forwards cleanly to `antigravity-guard`. Prefer `antigravity-guard` for new workflows.

```bash
antigravity-guard post --pr <PR_NUMBER> [--repo owner/repo] [--timeout 60]
antigravity-guard verify --pr <PR_NUMBER> [--post-status] [--pending-when-missing-report] [--ignore-unresolved-comments] [--verify-issue-audits] [--verify-skill-receipts [--trusted-base-ref REF]] [--repo owner/repo] [--timeout 60]
antigravity-guard prune [--cwd <PATH>] [--quiet]
```

`verify --verify-issue-audits` reads `Closes|Fixes|Resolves #<N>` (and the `close[sd]`/`fix(e[sd])`/`resolve[sd]` forms) from the PR body and every commit message. It still scans every active ledger, adds each referenced ledger, and fails closed when the body or commits cannot be read or a referenced ledger is missing or not `VERIFIED_COMPLETE`.
