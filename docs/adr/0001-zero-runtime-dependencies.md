---
status: accepted
---

# Zero Runtime Python Dependencies

`antigravity-guard` declares zero runtime Python dependencies (`dependencies = []` in `pyproject.toml`), relying strictly on Python 3.11+ standard library modules plus `git` and `gh` CLI subprocesses—including custom protobuf varint decoding (`parse_varints`) and direct `gh api graphql` queries.

Keeping the runtime footprint dependency-free guarantees fast, deterministic wheel installation inside composite GitHub Actions (`action.yml`) and global tool installs (`uv tool install`), keeps harness hooks offline-capable with minimal startup latency, and eliminates third-party runtime supply-chain exposure.

## Considered Options

- **Third-party libraries (`protobuf`, `PyGithub`, `requests`)**: Rejected because composite GitHub Action installs would slow every CI run, introduce transitive dependency churn, and expand the security surface of a governance tool.
