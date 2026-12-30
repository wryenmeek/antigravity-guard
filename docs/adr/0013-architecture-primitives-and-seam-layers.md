---
status: accepted
---

# Architecture Primitives and Seam Layers

`antigravity-guard` organizes its flat `src/antigravity_guard/` package into four acyclic seam layers—**Tier 0 Substrate Primitives**, **Tier 1 Provenance & Evidence Primitives**, **Tier 2 Governance & Orchestration Engines**, and **Tier 3 Outer Adapters & Entry Seams**—enforced by stdlib AST ratchets in `tests/unit/architecture_ratchets.py` and `tests/unit/test_architecture_invariants.py` ([ADR-0009](0009-stdlib-ast-architecture-ratchets.md)) rather than directory splits or third-party architecture linters.

## Context

The package has grown into a multi-module flat namespace covering git/GitHub substrate helpers, **Commit Receipt** / **Skill Receipt** provenance, governance engines, **Bundled Workflow** orchestration, and **Harness** adapters. [ADR-0009](0009-stdlib-ast-architecture-ratchets.md) establishes the **Single-Owner Seam** pattern (`_git`, `github.run_gh_json`, `telemetry.commit_message_text`, `workflows._untrusted_note`, and shrink-only budgets in `tests/unit/architecture_ratchets.py`), and [ADR-0012](0012-shared-workflow-engine-and-harness-adapters.md) defines the shared workflow engine and host-adapter seam, but neither decision defined the full set of architecture primitives, allowed dependency direction across modules, or cross-module `src/` interface rules.

Without an explicit layer contract:

- Lower-tier modules (`github.py`, `telemetry.py`) and sibling Tier 3 `hooks.py` resolve `cli.py` dynamically via `_cli_mod()` so legacy `@patch.object(cli, ...)` tests keep intercepting calls.
- Modules inside `src/antigravity_guard/` import and call private `_*` members across module seams (both `from mod import _*` and `mod._*` attribute access), eroding locality (`private-helper-test-calls` ratchets `tests/` only, not `src/`-to-`src/` access).
- Before this decision, locally constructed `["gh", ...]` command lists passed via variables to `subprocess.run` fell into [ADR-0009](0009-stdlib-ast-architecture-ratchets.md)'s variable-indirection limit.

## Decision

Every module in `src/antigravity_guard/` belongs to exactly one tier. **Dependencies flow strictly downward** (Tier N -> Tiers < N); same-tier imports are permitted only along the explicit acyclic edges listed below. **Cross-module access inside `src/antigravity_guard/` must use public interfaces**, forbidding both `from antigravity_guard.<mod> import _name` and `<mod>._name` attribute access while permitting imports of package-internal Tier 0 modules (`_git`, `_transcripts`).

| Tier | Role | Canonical `src/antigravity_guard/` Modules | Allowed Intra-Package Imports |
| :--- | :--- | :--- | :--- |
| **Tier 0: Substrate Primitives** | Own shared `git`, worktree/path-trust, `gh` CLI/GraphQL, and (planned) transcript I/O behind narrow, fail-closed interfaces (sanitized env, explicit timeouts, canonical paths), plus package version metadata. Single-owner tool/precheck subprocesses and local SQLite/JSONL storage stay in their Tier 1–2 owners. | `__init__.py` (`__version__`), `_git.py` (`git` **Single-Owner Seam**), `git_worktree.py` (trusted CWD & worktree seam), `github.py` (`gh` CLI & paginated GraphQL seam), `_transcripts.py` *(planned per ADR-0009)* | Stdlib only + Tier 0 edges (`git_worktree`, `github` -> `_git`; `github` -> `git_worktree`). No imports from Tiers 1–3. |
| **Tier 1: Provenance & Evidence Primitives** | Own durable **Skill Receipt**, **Issue Audit Ledger**, and Claude transcript usage schemas, freshness evaluation, and **Harness**-tagged corroboration. | `skill_receipts.py` (**Skill Receipt** & `.github/required-skills.json` seam), `skill_discovery.py` (`SKILL.md` discovery), `claude_usage.py` (Claude transcript usage & **Estimated Spend**), `issue_audit.py` (**Issue Audit Ledger** & **Corroborator** registry `CORROBORATORS`) | Tier 0 + Tier 1 edges (`skill_discovery`, `claude_usage`, `issue_audit` -> `skill_receipts`). |
| **Tier 2: Governance & Orchestration Engines** | Deep policy modules that compose Tier 0–1 primitives into verifiable compliance decisions, **Telemetry Receipt** reports, readiness checks, and workflow state transitions. | `telemetry.py` (**Telemetry Receipt** & **Billed Tokens**), `skill_audit.py` (**Skill Adoption Audit**), `issue_lint.py` (pre-`ready-for-agent` linter), `workflow_engine.py` (**Bundled Workflow** state machine & `WorkflowRunStore`), `workflows.py` (deterministic Phase 1 helpers), `plugin_sync.py` (bundle validation & local sync) | Tiers 0–1 + Tier 2 edge (`workflows` -> `issue_lint`). Never imports Tier 3. |
| **Tier 3: Outer Adapters & Entry Seams** | Thin **Harness** and CLI adapters that translate host payloads or CLI flags into Tier 1–2 calls and format responses. | `hooks.py` (**Harness** **Lifecycle Guard** adapter), `workflow_adapter.py` (`WorkflowSession` & `ADAPTER_CAPABILITIES` seam), `workflow_cli.py` (`antigravity-guard workflow` seam), `cli.py` (top-level CLI dispatch) | Tiers 0–2 + Tier 3 edges (`cli` -> `hooks`, `workflow_cli`; `workflow_cli` -> `workflow_adapter`). Never imported by Tiers 0–2. |

Out-of-package Tier 3 entry seams sit outside `src/antigravity_guard/` and depend inward only: `src/antigravity_telemetry/` -> `cli`, `plugin/workflows/*/workflow.py` -> `workflow_adapter` and Tiers 0–2, and non-Python Claude Code command entrypoints under `commands/*.md`.

### Seam & Interface Invariants

1. **Single-Owner Process Seams:** Every `git` invocation routes through `_git.run_git` / `_git.run_git_stdout`; every `gh` invocation routes through `github.run_gh` / `github.run_gh_json` (or higher-level `github` helpers). This extends [ADR-0009](0009-stdlib-ast-architecture-ratchets.md) by tightening its variable-indirection limit to flag locally assigned `["git"|"gh", ...]` `argv` lists passed to `subprocess` outside their Tier 0 owners (`_git.py` and `github.py` as `GH_OWNER`).
2. **Public cross-module interfaces:** Promote any helper consumed across `src/antigravity_guard/` modules to a documented public symbol (or extract it to a Tier 0/1 primitive such as `_transcripts.py`) instead of importing or accessing `_*` members across modules.
3. **Direct seam imports (no upward or cyclic `cli` back-edges):** Import and patch the owning Tier 0–2 module seam directly—or inject dependencies—instead of resolving `antigravity_guard.cli` via `_cli_mod()` from any module in `src/antigravity_guard/` (Tiers 0–2 upward or Tier 3 sibling cycles such as `hooks.py`).
4. **Uniform Harness adapter seams (design & review invariant):** Route multi-harness dispatch through explicit seams (`ADAPTER_CAPABILITIES` + `WorkflowSession` for **Bundled Workflows**; a single public `issue_audit` corroboration interface for child agents that preserves `subagent_conversation_id` for Antigravity and the **Corroborator** registry `CORROBORATORS` for non-Antigravity **Review Evidence** per [ADR-0010](0010-claude-code-second-harness-with-list-prices.md) and [ADR-0012](0012-shared-workflow-engine-and-harness-adapters.md)).
5. **Enforcement via shrink-only budgets:** Tier direction and Invariants 1–3 are enforced in `tests/unit/architecture_ratchets.py` and `tests/unit/test_architecture_invariants.py` via `check_budget` shrink-only maps (`TIER_IMPORT_BUDGET`, `SRC_PRIVATE_ACCESS_BUDGET`, `GH_SUBPROCESS_BUDGET`, `CLI_MOD_BUDGET`)—preserving [ADR-0001](0001-zero-runtime-dependencies.md) and [ADR-0009](0009-stdlib-ast-architecture-ratchets.md)—while Invariant 4 is enforced through unit tests and design review.

## Considered Options

- **Split `src/antigravity_guard/` into nested subpackages (`substrate/`, `domain/`, `engines/`, `adapters/`):** Rejected because it breaks backwards-compatible module import paths (including [ADR-0006](0006-backwards-compatible-aliases-and-floating-tags.md) re-exports and external workflow scripts) and adds churn without adding enforcement that a flat-package AST tier table cannot already guarantee.
- **Adopt a third-party import linter (`import-linter`, `tach`, `grimp`):** Rejected for the same reason as [ADR-0009](0009-stdlib-ast-architecture-ratchets.md)—stdlib `ast` finders in `tests/unit/architecture_ratchets.py` require zero extra dev tooling, run identically in CI and local `uv run pytest`, and emit violation messages naming the exact canonical seam.
- **Document layers in `CONTRIBUTING.md` only:** Rejected because prose guidelines drift silently as autonomous agents edit individual files without inspecting the full dependency graph.

## Consequences

- **Single source of truth for shrink-only baselines:** Exact per-file violation counts live exclusively in `tests/unit/architecture_ratchets.py` (never duplicated as volatile prose counts). Structural follow-ups to burn down under those budgets are:
  - Remove the sole static upward import (`github.py` -> `telemetry.DEFAULT_TIMEOUT_SEC`) by moving the timeout constant to Tier 0 or passing defaults explicitly, and burn down `TIER_IMPORT_BUDGET` alongside `CLI_MOD_BUDGET` (`github.py`, `telemetry.py`, `hooks.py`).
  - `github.py` is exempted as `GH_OWNER` (matching `GIT_OWNER` for `_git.py`); migrate remaining direct and variable-held `gh` calls (`workflows.py`, `telemetry.py`, `issue_lint.py`) budgeted in `GH_SUBPROCESS_BUDGET` onto `github.run_gh` / `github.run_gh_json`.
  - Promote or extract cross-module `src/` private-member accesses budgeted in `SRC_PRIVATE_ACCESS_BUDGET`—both `from mod import _*` (`hooks.py`, `issue_audit.py`, `issue_lint.py`, `plugin_sync.py`, `skill_audit.py`, `skill_discovery.py`, `workflow_adapter.py`) and `mod._*` attribute calls (`telemetry.py`, `workflows.py`).
  - Expose a public corroboration entry point in `issue_audit.py` so `workflow_adapter._corroborate` drops its private imports and Antigravity branch without widening **Issue Audit Ledger** `review_evidence` to accept Antigravity or weakening offline UUID checks.
- **Upstream follow-ups owned by prior ADRs:** Extracting `_transcripts.py` remains owned by [ADR-0009](0009-stdlib-ast-architecture-ratchets.md); migrating remaining Antigravity `plugin/workflows/*/workflow.py` scripts onto `WorkflowSession` remains owned by [ADR-0012](0012-shared-workflow-engine-and-harness-adapters.md).
- **Adding a new module** in `src/antigravity_guard/` requires assigning it a tier in `MODULE_TIERS`; untiered modules fail `test_architecture_invariants.py`.
- **Enforced AST ratchets:** `tests/unit/architecture_ratchets.py` and `tests/unit/test_architecture_invariants.py` enforce `module-tiers` across `SRC_ROOT`, `src-private-access` across `SRC_ROOT`, and literal plus locally assigned `git`/`gh` `argv` subprocess calls across `SRC_ROOT` and `PLUGIN_WORKFLOWS`, all backed by shrink-only `check_budget` maps.

## Related Decisions

- [ADR-0001: Zero runtime Python dependencies](0001-zero-runtime-dependencies.md)
- [ADR-0005: Harness hooks for Baseline Safety and layered opt-in](0005-harness-hooks-and-layered-opt-in.md)
- [ADR-0006: Backwards-compatible aliases and floating tags](0006-backwards-compatible-aliases-and-floating-tags.md)
- [ADR-0009: Stdlib AST architecture ratchets and single-owner internal seams](0009-stdlib-ast-architecture-ratchets.md)
- [ADR-0010: Claude Code as a second Harness with embedded list prices](0010-claude-code-second-harness-with-list-prices.md)
- [ADR-0011: Bundled dynamic workflows for prompt-cache and token efficiency](0011-bundled-dynamic-workflows-for-cache-and-token-efficiency.md)
- [ADR-0012: Shared workflow engine with native Harness adapters](0012-shared-workflow-engine-and-harness-adapters.md)
