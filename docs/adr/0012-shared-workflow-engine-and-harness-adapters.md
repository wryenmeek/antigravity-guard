---
status: proposed
---

# Shared Workflow Engine with Native Harness Adapters

## Context

The four Bundled Workflows are currently orchestrated by Antigravity's `run_workflow` runtime. Supporting Claude Code must preserve their governance behavior without copying phase logic into a second orchestrator or replacing Claude Code's active agent runtime. The accepted workflow requirements and certification scope are tracked in [issue #136](https://github.com/wryenmeek/antigravity-guard/issues/136), under the parity foundation in [issue #63](https://github.com/wryenmeek/antigravity-guard/issues/63).

## Decision

One executable, harness-neutral engine owns canonical arguments, deterministic work, phase ordering, policy gates, run-state transitions, validation of agent results, and completion decisions. It communicates with a Harness adapter through a versioned, typed request/result protocol. Requests and results carry run and correlation identity so the engine can reject stale, duplicate, malformed, mismatched, or out-of-order responses.

The engine persists recoverable, versioned active-run state in the repository's shared Git directory, outside tracked files and worktree-specific storage. It validates repository identity and workflow/version before resuming. Run state is not a replacement for durable Skill Receipts or Issue Audit Ledgers.

Each adapter delegates work to the active Harness through its native execution seam: Antigravity keeps its existing `run_workflow` entry points, while Claude Code uses its native skill/command entry points. The adapters translate Harness capabilities and evidence to the shared protocol; they do not duplicate or weaken engine-owned policy.

A required capability that is unavailable in a Harness mode fails closed with an actionable diagnostic. Equivalent supported runs must preserve governed outcomes, required gates, evidence requirements, result schemas, and side-effect ordering; Harness-native models, sessions, identifiers, and permission evaluation may differ.

The four existing Bundled Workflow identifiers and Antigravity argument contracts remain compatible. Delivery starts with read-only PR triage, then proceeds through issue-readiness audit, pre-commit review, and issue implementation. Commit, push, and PR actions continue to honor the active Harness's permission controls and must be safe to recover without repeating completed external effects.

## Implementation scope

The shared engine (`workflow_engine`) owns the versioned request/result protocol, canonical arguments, `Phase` metadata (`mutates`, `validate`) on `WorkflowSpec`, run state, and `WorkflowRunStore` for all four Bundled Workflows. `workflow_adapter` is the single host-adapter seam: it declares per-(Harness, mode) capabilities, fails closed on missing ones, corroborates child evidence through the existing `Corroborator` registry (explicit `harness` tag; Antigravity UUIDv4 `subagent_conversation_id` is never populated from Claude IDs), delegates schema validation to `WorkflowSpec.phase(...)`, and refuses to reissue or complete mutation phases (`commit`, `push`, `pr`) without a `verified` outcome. Claude Code reaches it through `antigravity-guard workflow` and the `commands/` entry points (documented in `docs/workflow-runner.md`); all four Antigravity `run_workflow` scripts drive `WorkflowSession` directly.

The Antigravity scripts use four `WorkflowSession` helpers on top of `issue_request` and `submit`:

- `record_work` issues a request for finished agent work and submits its result as one state change. A run has one open request at a time, so a script that fans out agents records their results one by one afterwards. A rejected result raises `WorkflowProtocolError` and leaves the run unchanged; when the host gives no agent id, `record_work` returns `False` and records no work because there is no evidence to corroborate.
- `record_fan_out` records every `ok` item of a finished fan-out via `record_work` and converts any engine rejection into an error row (`{"ok": False, "error": ...}`) so it cannot pass; items without an agent id are still reported without recording work.
- `record_reviews` validates and records each skill review via `record_work`, turning any rejection into a review with a high-severity finding whose verdict cannot pass (`changes_requested` if already so, otherwise `error`).
- `run_mutation` saves the `commit`, `push` or `pr` request before the step runs. If the step fails, the request stays open with `verify_prior_outcome`.

`workflow_engine` owns every agent result schema. An AST ratchet (`workflow-schemas`, [ADR-0009](0009-stdlib-ast-architecture-ratchets.md)) stops a workflow script from defining its own. A run that completes removes its state file; a run that stops early keeps it for `antigravity-guard workflow next <run_id>`. The scripts themselves always start a new run.

Host-scoped exceptions are declared per workflow via `WorkflowSpec.host_scoped_reason`; none of the four current workflows needs one. Support claims in the matrix (`antigravity-guard workflow matrix`) are capability declarations, not certification: real installed-host certification per Claude mode and workflow remains tracked under #75 and has not been inferred from these tests.

## Consequences

- Bundled Workflow policy and deterministic phase transitions have one executable owner; Harness adapters are narrow translation and execution boundaries.
- The request/result protocol and persisted state become compatibility contracts that require explicit versioning and migration or rejection behavior.
- Recovery and retry behavior must validate prior side effects before repeating them.
- Claude support is limited to the terminal, IDE-integrated, and noninteractive CLI modes in #63/#75. Support claims require genuine Harness certification per Bundled Workflow and mode; fixtures alone do not certify a Harness mode.
- Existing Antigravity UUIDv4 `subagent_conversation_id` retains its meaning. Cross-harness provenance uses the explicit harness-tagged Review Evidence and existing `Corroborator` seam; identifier-shape sniffing is not permitted.
- ADR-0011 remains authoritative for Bundled Workflow discovery, cache-conscious deterministic pre-work, and the existing runner contract. This ADR extends it to cross-harness execution rather than rewriting it.
- Runtime Python dependencies remain zero, and the implementation adds no hosted service or mandatory provider credentials.

## Related decisions

- [ADR-0001: Zero runtime dependencies](0001-zero-runtime-dependencies.md)
- [ADR-0010: Claude Code as a second Harness](0010-claude-code-second-harness-with-list-prices.md)
- [ADR-0011: Bundled dynamic workflows](0011-bundled-dynamic-workflows-for-cache-and-token-efficiency.md)
- [Issue #75: Claude host-mode certification](https://github.com/wryenmeek/antigravity-guard/issues/75)
- [Issue #136: Cross-harness Bundled Workflows](https://github.com/wryenmeek/antigravity-guard/issues/136)
