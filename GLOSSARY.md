# Antigravity Guard

Canonical domain language shared across Antigravity Guard documentation, policies, and issue lifecycle.

## Language

### Product & Scope

**Antigravity Guard**:
The governance and provenance layer for commit authorship, skill reviews, issue readiness, issue completion, and pull request token spend across repositories.
_Avoid_: `antigravity-telemetry`, `antigravity-telemetry-guard`, `antigravity-shield`

**Baseline Safety**:
The always-on repository protections active everywhere Antigravity Guard is installed, without requiring per-repository opt-in configuration.
_Avoid_: default gate, global config

**Opted-In Repository**:
A repository that has explicitly enabled repository-level governance capabilities such as skill verification, issue readiness linting, or issue completion audits.
_Avoid_: managed repo, tracked repo, guarded repo

**Bundled Workflow**:
A plugin-shipped orchestration workflow that performs deterministic local pre-work before fanning out isolated child agents, keeping heavy read-only, review, or end-to-end implementation and shipping work out of the parent conversation context.
_Avoid_: bare workflow, legacy workflow, ad-hoc script

**Single-Owner Seam**:
One canonical helper that every call site must route through, enforced by an AST ratchet so a second copy of the logic fails the test suite instead of drifting.
_Avoid_: boundary

### Provenance & Receipts

**Commit Receipt**:
Provenance metadata attached to a git commit identifying the authoring AI session and any skills validated prior to committing.
_Avoid_: bare receipt, commit tag, session note

**Skill Receipt**:
Verifiable proof recorded during a session—by the parent agent or a corroborated child agent (subagent or Bundled Workflow agent)—that a required skill was read or executed, evaluated for freshness against changed files.
_Avoid_: bare receipt, skill log, review claim

**Telemetry Receipt**:
A verifiable summary attached to a pull request reporting billed token spend, prompt-cache efficiency, and complete commit-session coverage.
_Avoid_: bare receipt, cost comment, spend log

**Harness**:
A coding-agent runtime that Antigravity Guard integrates with natively. Antigravity and Claude Code are the Harnesses.
_Avoid_: tool, agent, platform, IDE

**Review Evidence**:
The additive ledger record, tagged with its Harness, that identifies the child agent that independently verified an issue when the Harness has no Antigravity subagent conversation UUID.
_Avoid_: harness evidence, agent proof, alt-UUID

**Corroborator**:
The per-Harness verifier that confirms Review Evidence refers to a real, independent child agent session, registered by Harness tag.
_Avoid_: validator, checker, attestor

**External Session Attestation**:
Provenance credit given to commits authored by coding tools that are not a Harness so mixed-tool pull requests still achieve full session accountability.
_Avoid_: foreign commit, third-party receipt, manual override

**Billed Tokens**:
Effective token expenditure after applying the prompt-cache discount to cached input tokens, used as the canonical spend metric on pull requests.
_Avoid_: raw tokens, total tokens

**Estimated Spend**:
A priced, labeled approximation of a session's cost derived from a Harness transcript, stating where and when its prices came from. It is never combined with Billed Tokens.
_Avoid_: billed cost, exact spend, token cost

### Skill Governance

**Enforcement Gate**:
A blocking skill rule requiring a fresh Skill Receipt for matched files before a commit or pull request is accepted.
_Avoid_: hard rule, bare gate, strict check

**Advisory Obligation**:
A mandatory skill review rule tracked for adoption and promotion readiness without blocking commits or merges.
_Avoid_: optional skill, warning-only rule, soft suggestion

**Skill Adoption Audit**:
A historical evaluation of skill rule compliance, configuration drift, and promotion readiness across recent commits.
_Avoid_: bare audit, skill check, receipt check

**Promotion-Ready**:
The maturity state of an Advisory Obligation that has met sustained adoption, zero-override, and narrow-scope criteria to become an Enforcement Gate.
_Avoid_: ready-to-enforce, graduated rule

### Issue Lifecycle

**Lifecycle Guard**:
A protective check enforced at key workflow transitions—such as committing, pushing, merging, or transitioning an issue to ready.
_Avoid_: bare gate, hook check

**Issue Audit Ledger**:
The structured per-issue completion record attesting independent verification by a corroborated child agent (subagent or Bundled Workflow agent), full findings remediation, and verified implementation of every acceptance criterion.
_Avoid_: bare audit, completion ledger, review ledger

**Closing Keyword**:
A GitHub closing phrase (`close[sd]`, `fix(e[sd])`, `resolve[sd]` followed by `#<N>`) found in a commit message or PR body. It opts issue N in to its Issue Audit Ledger check and adds that ledger to the strict scan without narrowing it.
_Avoid_: close marker, closing tag

**Audit Phase**:
The completion state of an Issue Audit Ledger: **Seeded Open** while work is still in progress, or **Verified Complete** once all findings are remediated and all acceptance criteria are verified.
_Avoid_: audit status, ledger stage

**Bootstrap Commit**:
An early commit containing only tests, documentation, configuration metadata, or audit ledgers that is permitted before an Issue Audit Ledger reaches Verified Complete.
_Avoid_: red commit, setup commit, wip commit

**HITL Override**:
An explicit annotation acknowledging that a human-in-the-loop prerequisite is intentional on an issue otherwise evaluated for autonomous agent readiness.
_Avoid_: manual bypass, lint skip

### Product Feedback

**Product Feedback Flywheel**:
The optional, local-first loop beside the governance lifecycle where **Feedback Entries** and **Friction Events** stay on the user's machine until a retrospective triages them into a **Retro Proof** and only user-confirmed findings are filed as GitHub issues or **Recurrence Comments**.
_Avoid_: telemetry pipeline, auto-filing, feedback stage

**Feedback Entry**:
A note about friction with Antigravity Guard itself that a user or agent deliberately records and that stays local until someone reviews it.
_Avoid_: bug report, feedback issue, survey response

**Friction Event**:
A passively recorded occurrence of Antigravity Guard getting in the way, such as a Lifecycle Guard denial or an unexpected Harness payload, described only by fixed categories and never by free text.
_Avoid_: error log, telemetry event, crash report

**Recurrence Comment**:
A comment on an already filed feedback issue recording that the same friction was seen again, so repeat sightings add weight instead of duplicate issues.
_Avoid_: duplicate report, +1 comment, bump

**Retro Proof**:
The local record of one retrospective: which Feedback Entries and Friction Events it considered, what it concluded, and what it filed.
_Avoid_: retro report, retro notes, bare proof
