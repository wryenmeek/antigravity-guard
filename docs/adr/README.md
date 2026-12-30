# Architecture Decision Records

Consult these records before altering runtime dependencies, telemetry reporting, skill receipt verification, `.infigraph/` integration, harness hook boundaries, product feedback capture, or backwards-compatibility aliases.

| ADR | Decision | When to Read |
| :--- | :--- | :--- |
| [0001](0001-zero-runtime-dependencies.md) | Zero runtime Python dependencies | Adding libraries, changing `pyproject.toml`, or editing `telemetry.py` / `github.py` |
| [0002](0002-pr-comment-telemetry-receipts.md) | PR-comment Telemetry Receipts computed locally | Changing `post`, `verify`, or Antigravity conversation DB discovery |
| [0003](0003-dual-skill-provenance-jsonl-and-commit-trailers.md) | Dual skill provenance via JSONL receipts and commit trailers | Changing `verify-skills`, `audit-skills`, or CI skill verification |
| [0004](0004-infigraph-convention-without-runtime-dependency.md) | `.infigraph/` convention without runtime CLI dependency | Changing `issue_audit.py`, `issue_lint.py`, or AST/hash checks |
| [0005](0005-harness-hooks-and-layered-opt-in.md) | Harness hooks for Baseline Safety and layered opt-in | Changing `plugin/hooks.json`, `hooks.py`, opt-in markers, or Husky guidance |
| [0006](0006-backwards-compatible-aliases-and-floating-tags.md) | Backwards-compatible aliases and floating Action tags | Changing `antigravity_telemetry`, CLI entrypoints, or `release.yml` |
| [0007](0007-issue-telemetry-receipts.md) | Issue Telemetry Receipts for definition and refinement spend *(proposed)* | Changing `post --issue`, `issue_refinement_skills`, or issue-touch telemetry hooks |
| [0008](0008-product-feedback-flywheel.md) | Optional, local-first Product Feedback Flywheel *(proposed)* | Adding `feedback` commands, friction logging, scrubbing rules, or the retrospective plugin skill |
| [0009](0009-stdlib-ast-architecture-ratchets.md) | Stdlib AST architecture ratchets and single-owner internal seams *(proposed)* | Adding `git` subprocesses, transcript parsers, or private-helper test ratchets |
| [0010](0010-claude-code-second-harness-with-list-prices.md) | Claude Code as a second Harness with embedded list prices *(proposed)* | Changing Claude hook payload handling, Estimated Spend, the embedded price table, or `.claude-plugin/` |
| [0011](0011-bundled-dynamic-workflows-for-cache-and-token-efficiency.md) | Bundled dynamic workflows for prompt-cache and token efficiency | Changing `workflows.py`, `plugin/workflows/`, or `run_workflow` orchestration |
| [0012](0012-shared-workflow-engine-and-harness-adapters.md) | Shared workflow engine with native Harness adapters *(proposed)* | Changing cross-harness workflow protocol, run state, or Harness adapters |
