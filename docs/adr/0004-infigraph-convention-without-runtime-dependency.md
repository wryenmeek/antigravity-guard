---
status: accepted
---

# Infigraph Directory Convention Without Runtime Binary Dependency

Issue Audit Ledgers are stored at `.infigraph/reviews/issue_<N>_audit.json`, and the presence of `.infigraph/` acts as an opt-in marker for issue readiness linting (`lint-issue`), while `antigravity-guard` never shells out to the `infigraph` CLI at runtime.

Sharing the `.infigraph/` convention lets repositories that already use Infigraph for blast-radius analysis adopt issue governance seamlessly, without requiring every contributor or CI runner to install Infigraph as a runtime prerequisite.

## Consequences

- `antigravity-guard` verifies acceptance-criteria file hashes (SHA-256) and Python AST symbols directly using the Python standard library.
- `infigraph` remains an optional agent-workflow companion for pre-triage blast-radius checks rather than a hard CLI dependency.
