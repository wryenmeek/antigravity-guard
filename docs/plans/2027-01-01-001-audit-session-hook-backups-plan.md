# Audit accumulated session-hook data before pruning

Created: 2027-01-01

**Target repo:** `wryenmeek/antigravity-guard`  
**Read-only source repo:** `job-flywheel`

## Problem frame

Antigravity Guard is considering ownership and replacement of legacy global Claude Code session hooks. The existing SessionEnd/PreCompact save behavior has accumulated `unsaved-transcript-*.md` records that SessionStart can inspect for recovery. Before deciding what Guard must preserve—or what legacy data can be pruned—we need an evidence-backed account of the writer, reader, stored information, and actual restoration behavior over time.

A previous inventory labeled a second-clean-run check as the possible unique follow-up. Treat that as an unverified, likely unrelated lead; do not use it as the basis for retention decisions.

## Goal and success criteria

Produce a read-only audit that:

- Establishes which events and hook versions create the accumulated records, and which SessionStart paths consume them.
- Separates data that was merely saved from data demonstrably restored or acted on.
- Maps the backup set’s time span, categories, overlap with named/consolidated notes, and any unique unresolved facts.
- Recommends what must be preserved, what can be represented in maintained records, and what is a prune candidate—with evidence and uncertainty called out.
- Makes no code, settings, hook-registration, or backup-file changes. Deletion remains a separate, explicit decision after the audit.

## Scope boundaries

**In scope:** the legacy SessionEnd and PreCompact writers; SessionStart recovery behavior; the accumulated local `unsaved-transcript-*.md` set; corresponding activity/metadata records; and relevant named/consolidated notes used to determine duplication or preservation.

**Out of scope:** implementing Guard hooks, changing global registrations, migrating or rewriting backup content, changing retention configuration, deleting files, and unrelated job-flywheel workflow or clean-run outcomes.

## Audit sequence

1. **Reconstruct the lifecycle contract.** Read the current source for the save hook and SessionStart consumer, the installed-event mapping and relevant tests. Record event/source distinctions (including compact, clear, and startup), paths, selection rules, and what each path emits or restores. Distinguish source behavior from installed configuration and from historical behavior.
2. **Inventory accumulated records.** Enumerate the existing unsaved-transcript records and related activity metadata. For each record, capture only audit metadata: stable filename/reference, date or range, worktree/session identity if present, save-trigger evidence, content category, and whether restoration is evidenced. Do not copy sensitive transcript text into the plan or report.
3. **Trace preservation and overlap.** Compare each record’s durable facts or unresolved actions with named/consolidated notes and any authoritative Guard records. Verify the original source for any potentially unique item; do not infer “restored” merely because a record was saved or referenced by a hook.
4. **Classify retention.** Assign each record (or defensible group) one outcome: preserve as-is pending owner decision; extract a specific durable fact into an approved maintained record; redundant/prune candidate; or unresolved pending evidence. Include rationale, confidence, and any privacy or recovery concern.
5. **Recommend a boundary, not deletion.** Summarize the lifecycle behavior, data classes, unique items, gaps, proposed retention window or grouping, and exact candidate set. Identify any decision that requires owner approval. Stop before modifying or deleting anything.

## Evidence standard

- Treat the current hook implementation, active event mappings, and tests as evidence of current behavior; use transcript records as evidence of historical content and outcomes.
- Correlate producer and consumer by session/worktree identity and timestamps where available.
- Label findings as **saved**, **selected for recovery**, **emitted to the session**, or **confirmed used**; these are distinct claims.
- Preserve uncertainty when the old records do not prove which event produced them or whether restoration succeeded.
- Report aggregate counts plus record-level references so the recommendation can be checked without reproducing private transcript content.

## Deliverables

- A concise lifecycle/data-flow map for SessionEnd/PreCompact → backup records → SessionStart recovery.
- A record inventory with overlap and restoration-evidence classifications.
- A preserve/extract/prune-candidate/unresolved recommendation with confidence and explicit approval boundary.
- A short list of facts that Guard’s replacement must preserve, separated from legacy implementation details that may be retired.

## Assumptions and open questions

- The 36-record inventory is a starting count, not a verified current count; recount before classifying.
- The legacy backup corpus may contain sensitive context; keep detailed excerpts local and out of the Guard plan.
- The old clean-run lead is not presumed to be the unique follow-up; re-evaluate the corpus around session-hook behavior.
- The audit may recommend a preservation format, but creating or migrating that format is a separate authorized task.

## Audit progress (2027-01-01)

### Verified lifecycle

- Active `~/.claude/settings.json` maps `PreCompact` and `SessionEnd` to `infigraph-session-end-save.sh`, and `SessionStart` to `infigraph-session-start.sh`; no matcher is configured for these entries.
- The writer requires an Infigraph session store and an existing transcript. It skips a session when its save counter is zero; otherwise it writes the last 40 user/assistant messages to `.infigraph/sessions/unsaved-transcript-<worktree-key>-<session-id>-<reason>.md`. This is sensitive transcript-derived data, not a compact metadata record.
- SessionStart `startup`/`resume` does not select a transcript backup: it asks for a narrow Infigraph session lookup. `compact` and `clear` select the newest matching file for the same worktree key and session ID, ask the model to save a concise named session, and instruct deletion after successful recovery. Other sources exit without emitting recovery context.
- `job-flywheel/scripts/claude-hooks/` is the source of truth and matches the installed writer/consumer logic. The tests only assert startup and clear prompt text; they do not exercise backup selection, transcript extraction, successful save, or deletion.

### Current record inventory

The current `.infigraph/sessions/` inventory is **42** backups (not the starting estimate of 36), with filesystem modification dates from **2026-12-12 through 2027-01-01**: 24 `clear`, 16 `other`, and 2 `manual`. Grouped by worktree key and reason:

| Worktree key | clear | other | manual |
|---|---:|---:|---:|
| `worktree-claude-amazing-tharp-5f12e0-753afe6fc693` | 0 | 1 | 0 |
| `worktree-claude-architecture-ratchets-pr183-e09a818eab7a` | 0 | 1 | 0 |
| `worktree-claude-cranky-hellman-35ca86-648aa6d63f3f` | 0 | 5 | 2 |
| `worktree-claude-marketplace-and-hook-timeout-3cf8bf46df52` | 0 | 1 | 0 |
| `worktree-feat-169-audit-comments-prbody-f5fc4f5a63f7` | 0 | 1 | 0 |
| `worktree-feat-dynamic-workflows-eb01b636c3cd` | 3 | 0 | 0 |
| `worktree-feat-issue-implement-workflow-c1ab1d1435c3` | 1 | 0 | 0 |
| `worktree-main-ad7312a33f8c` | 10 | 5 | 0 |
| `worktree-pr113-latest-main-820dd8812854` | 3 | 0 | 0 |
| `worktree-research-wayfinder-contract-map-55cd76bf0b6e` | 1 | 1 | 0 |
| `worktree-worktree-cross-functional-review-pr113-ef18be16fadc` | 0 | 1 | 0 |
| `worktree-worktree-cross-harness-pr-triage-52947026fa28` | 1 | 0 | 0 |
| `worktree-worktree-hook-compat-audit-resume-b9980b4cd52c` | 5 | 0 | 0 |

Exact record references are the 42 basenames matching `.infigraph/sessions/unsaved-transcript-*.md`; dates above are filesystem mtimes, not guaranteed creation or event times. For every record, the producer event and hook version are unknown: the filename reason is not authoritative provenance, and no per-record event/version evidence was found. Activity logs cover 588 Infigraph calls but contain no `save_session` call records. No log proves a backup was selected, emitted, or successfully used. Retention of a file is not proof that recovery failed, because the hook's instructed deletion may not have run or completed. The corpus is under `.infigraph/`, which is gitignored; all 42 files currently have mode `0644`. This establishes a local access-control fact, not whether that mode is appropriate: an owner-approved access decision is required; this audit makes no permission changes.

### Record-level comparison and classification

Every backup was compared with maintained notes and relevant local project records. Restoration status is **unknown for all 42**: a filename reason, content overlap, or continued file presence does not establish that the consumer selected the file, emitted its recovery prompt, or that recovery was successfully used. Where the exact maintained-note reference or fact-level overlap is unverified, classify the record as **Unresolved** rather than treating related context as proof of redundancy. “Redundant candidate” is not deletion authorization. “Extract” means a durable fact should be represented in an approved maintained record before any later pruning decision. Any extraction must be limited to the minimum necessary facts, omit transcript excerpts and personal/sensitive context, and go only to an owner-approved maintained destination.

| Backup basename | Category | Maintained-note overlap | Unique durable facts | Restoration | Classification / confidence | Rationale |
|---|---|---|---|---|---|---|
| `unsaved-transcript-worktree-claude-amazing-tharp-5f12e0-753afe6fc693-80152239-c5bd-4c57-a902-7ba491cb5b32-other.md` | PR review batch | None identified | No | Unknown | Unresolved — Medium | No maintained-note overlap was identified, so this record does not meet the plan’s redundant-candidate precondition. |
| `unsaved-transcript-worktree-claude-architecture-ratchets-pr183-e09a818eab7a-03d65f2a-a3ac-420e-8d6f-3fe378a4a900-other.md` | PR readiness | `named_workflow-worktree-claude-compassionate-kalam-621d8c-issue-64-claude-baseline.md` | Unknown | Unknown | Unresolved — Medium | Related context exists, but exact follow-through is not established. |
| `unsaved-transcript-worktree-claude-cranky-hellman-35ca86-648aa6d63f3f-062f0ed3-2267-4df9-a827-149ca842c0ba-manual.md` | PR review remediation | `named_workflow-worktree-claude-cranky-hellman-35ca86-648aa6d63f3f-ce-code-review.md`; `consolidated_1796184896` (unverified) | Yes | Unknown | Unresolved — Medium | Potentially unique remediation status/follow-up is not named or mapped to an approved destination; retain pending that verification. |
| `unsaved-transcript-worktree-claude-cranky-hellman-35ca86-648aa6d63f3f-3816ec6f-3c38-4bc2-8994-89fad91e460f-other.md` | PR #113 review and fixes | `consolidated_1796184896`; `named_workflow-cranky-hellman-35ca86-context-checkpoint.md` | No | Unknown | Redundant candidate — High | Findings, proposed adjustments, and implementation are represented in maintained history. |
| `unsaved-transcript-worktree-claude-cranky-hellman-35ca86-648aa6d63f3f-735115e2-0324-4566-97c1-ce3f4bc11330-other.md` | PR split / scope | `consolidated_1796184896` (unverified); `named_workflow-cranky-hellman-35ca86-context-checkpoint.md` | Unknown | Unknown | Unresolved — Medium | Split recommendation/caveat and exact overlap are not verified; do not extract or consider pruning yet. |
| `unsaved-transcript-worktree-claude-cranky-hellman-35ca86-648aa6d63f3f-76ac0c2e-c2bf-4321-ab49-95c9939b3510-manual.md` | PR #113 guard-integrity follow-up | `consolidated_1796184896`; `named_workflow-cranky-hellman-35ca86-context-checkpoint.md` | No | Unknown | Redundant candidate — High | Guard fixes and remaining follow-ups appear in maintained PR history. |
| `unsaved-transcript-worktree-claude-cranky-hellman-35ca86-648aa6d63f3f-76ac0c2e-c2bf-4321-ab49-95c9939b3510-other.md` | Hook hardening | `consolidated_1796184896`; `named_workflow-cranky-hellman-35ca86-context-checkpoint.md` | No | Unknown | Redundant candidate — High | Rotation, payload handling, verification, and commits are represented in maintained history. |
| `unsaved-transcript-worktree-claude-cranky-hellman-35ca86-648aa6d63f3f-7c3555a5-0193-4306-ae00-15d05443b2c2-other.md` | Commit guard / tests | `consolidated_1796184896`; `named_workflow-cranky-hellman-35ca86-context-checkpoint.md` | No | Unknown | Redundant candidate — High | Tested changes and follow-up are represented in maintained history. |
| `unsaved-transcript-worktree-claude-cranky-hellman-35ca86-648aa6d63f3f-bf33ae34-6291-4660-b05d-b295851cc5c9-other.md` | Cross-functional review blocker | `named_workflow-cranky-hellman-35ca86-context-checkpoint.md`; `consolidated_1796184896` | No | Unknown | Redundant candidate — High | Maintained notes capture launch prerequisites and that no review or commit ran. |
| `unsaved-transcript-worktree-claude-marketplace-and-hook-timeout-3cf8bf46df52-d5bc5f52-b121-4cc1-afe9-17b567419be0-other.md` | Marketplace packaging | `consolidated_1796184896` (unverified) | Unknown | Unknown | Unresolved — Medium | Install-path verification and caveat are not mapped to a verified note or destination. |
| `unsaved-transcript-worktree-feat-169-audit-comments-prbody-f5fc4f5a63f7-c8744749-54c3-4ce5-87f4-1517d68d22bd-other.md` | Branch cleanup | No exact matching note identified | Unknown | Unknown | Unresolved — Medium | Cleanup/follow-up details are specific, but no matching maintained record was located. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-03d65f2a-a3ac-420e-8d6f-3fe378a4a900-other.md` | Duplicate PR-readiness backup | Same-content duplicate of `…architecture-ratchets-pr183…03d65f2a…other.md`; related note `named_workflow-worktree-claude-compassionate-kalam-621d8c-issue-64-claude-baseline.md` | Unknown | Unknown | Unresolved — Medium | Mirror the original’s unresolved status; a duplicate backup is not itself a maintained-note overlap. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-11c60828-375b-4b58-941e-86e97769935c-clear.md` | Issue-implement specification audit | `named_workflow-worktree-main-ad7312a33f8c-hook-backup-audit-plan.md` | Yes | Unknown | Preserve — Medium | Blocked reconciliation and evidence limitations are not shown as preserved in matching notes. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-252e0171-f639-425c-b093-7c6385512f29-clear.md` | Workflow evidence audit | `consolidated_1796184896` (unverified) | Unknown | Unknown | Unresolved — Medium | Batch and validation details are not mapped to a verified note or destination. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-2d7a6180-bcfe-4fa4-a01c-25ca7e98ad5d-clear.md` | Evidence audit continuation | `consolidated_1796184896` (unverified); `named_workflow-worktree-main-ad7312a33f8c-hook-backup-audit-plan.md` | Unknown | Unknown | Unresolved — Medium | Progress and validation details are not mapped to verified maintained-note content. |
| `unsaved-transcript-worktree-feat-dynamic-workflows-eb01b636c3cd-51eb2a0a-cf7c-4bbd-8baf-b6c40bebe00e-clear.md` | Review orchestration | `named_workflow-worktree-feat-dynamic-workflows-eb01b636c3cd-ce-open-specs-verified-orchestration.md` | No | Unknown | Redundant candidate — High | Restore/validation state is covered by the named audit note. |
| `unsaved-transcript-worktree-feat-dynamic-workflows-eb01b636c3cd-98ca50d1-7ffe-42e0-b4f5-04053de6394e-clear.md` | Review batch validation | `named_workflow-worktree-feat-dynamic-workflows-eb01b636c3cd-ce-open-specs-verified-orchestration.md` | No | Unknown | Redundant candidate — High | Same audit thread and checkpoints are maintained. |
| `unsaved-transcript-worktree-feat-dynamic-workflows-eb01b636c3cd-d35a4310-4c1d-4852-b186-1c6e21bafea7-clear.md` | Output validation | `named_workflow-worktree-feat-dynamic-workflows-eb01b636c3cd-ce-open-specs-verified-orchestration.md` | No | Unknown | Redundant candidate — High | Continuation is represented in the named audit record. |
| `unsaved-transcript-worktree-feat-issue-implement-workflow-c1ab1d1435c3-ee041b31-33f0-49b5-9622-f12fd258f7bd-clear.md` | Review checkpoint | `named_workflow-worktree-feat-dynamic-workflows-eb01b636c3cd-ce-open-specs-verified-orchestration.md` | No | Unknown | Redundant candidate — High | Captured continuation aligns with the maintained checkpoint. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-334c0b27-b097-4ae7-9edc-03a66f0157b3-other.md` | Outstanding-review follow-up | `named_worktree-outstanding-review` (exact note reference unverified) | Yes | Unknown | Unresolved — Medium | Clean-tree/branch status may be durable, but the exact note and approved destination are not established. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-414fdd78-8283-471e-856b-dd9899e0f22d-clear.md` | Issue/spec review | `named_ce-open-specs-verified-orchestration.md` (exact note reference unverified) | Unknown | Unknown | Unresolved — Medium | The abbreviated note reference and fact-level overlap are unverified. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-7e124c53-7f79-461a-a1ce-fae2ff0642fb-clear.md` | Environment blocker | No clear matching note identified | Unknown | Unknown | Unresolved — Medium | Blocker is visible in the backup; no resolution was established. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-8fde4a29-a1f8-40b0-a3c8-87eab9e7500f-other.md` | Publish-spec status | `named_workflow-worktree-main-ad7312a33f8c-publish-spec-resume.md` | No | Unknown | Redundant candidate — High | Maintained note covers the completed task; no pending action surfaced. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-9305efed-9ecb-4648-b13d-ae69d6c38dec-other.md` | Issue triage | `named_workflow-worktree-main-ad7312a33f8c-open-issue-triage.md` | Unknown | Unknown | Unresolved — Medium | Matching triage notes exist, but distinct outcomes and follow-up status are unclear. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-acac8dea-caa5-4645-9466-f055bd0f20a1-clear.md` | Parallel review status | `named_workflow-cranky-hellman-ce-code-review.json` | Unknown | Unknown | Unresolved — Medium | Notes show review context, but final results/actions are not established. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-affeca69-9b69-421f-9ad9-ee2a87756124-clear.md` | Review checkpoint | `named_ce-open-specs-verified-orchestration.md` (exact note reference unverified) | Unknown | Unknown | Unresolved — Medium | Batch coverage and continuation are not independently verified against a stable note reference. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-c2460e37-e1a5-4a88-bd20-af5c60c62ad9-clear.md` | Workflow backlog | `named_workflow-worktree-main-ad7312a33f8c-planned-workflows-backlog.json` | No | Unknown | Redundant candidate — High | Named note covers the planned workflow set and shared stage. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-ccccc53e-23e8-49bc-b8d7-85231c4e2e6f-clear.md` | Review checkpoint | `named_ce-open-specs-verified-orchestration.md` (exact note reference unverified) | Unknown | Unknown | Unresolved — Medium | The abbreviated note reference and fact-level overlap are unverified. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-cf1a1840-4b59-440d-b7a7-210eae652ff0-clear.md` | PR readiness | No matching note confirmed | Unknown | Unknown | Unresolved — Medium | Review was in progress; final outcome was not established. |
| `unsaved-transcript-worktree-main-ad7312a33f8c-d487bf0f-e4bb-4a18-8844-f6a51279eefa-other.md` | Historical-change review | `named_ce-open-specs-verified-orchestration.md` (exact note reference unverified) | Unknown | Unknown | Unresolved — Medium | Scope is explicit, but the reference and closure of this later review are unverified. |
| `unsaved-transcript-worktree-pr113-latest-main-820dd8812854-5f233b4e-0622-4c22-bcc5-8755bc0df739-clear.md` | PR review / merge | `named_workflow-worktree-pr113-latest-main-820dd8812854-hook-history.md`; `…-findings-validation.md`; `…-squash-merge.md` | No | Unknown | Redundant candidate — High | Review and merge status are covered; no additional open action was evident. |
| `unsaved-transcript-worktree-pr113-latest-main-820dd8812854-f505fb12-1824-4003-98db-8f7361751071-clear.md` | PR findings / docs question | `…-findings-validation.md`; `…-hook-history.md`; `…-squash-merge.md` | Unknown | Unknown | Unresolved — Medium | Validation conclusions may overlap, but later follow-up coverage is not established. |
| `unsaved-transcript-worktree-pr113-latest-main-820dd8812854-ff1d553d-1c4b-4e19-8524-76b5ce644d84-clear.md` | Hook behavior | `…-hook-history.md`; `…-findings-validation.md` | No | Unknown | Redundant candidate — High | Hook-history conclusion and validation are represented in maintained notes. |
| `unsaved-transcript-worktree-research-wayfinder-contract-map-55cd76bf0b6e-2a6185fc-a0c6-4e49-b67e-8d786a7e5523-other.md` | Contract research | `named_workflow-worktree-main-ad7312a33f8c-wayfinder-contract-map.md`; `docs/research/wayfinder-cross-harness-contract-map.md` | Unknown | Unknown | Unresolved — Medium | Publication/ticket status is noted, but workflow details may be unique and require fact-level verification. |
| `unsaved-transcript-worktree-research-wayfinder-contract-map-55cd76bf0b6e-967e8080-64ac-4d8e-9220-19af7b4efa5e-clear.md` | Contract decision / follow-up | `…-wayfinder-contract-map.md`; `…-afk-report.json`; `…-hitl-148.json`; `docs/research/wayfinder-cross-harness-contract-map.md` | Unknown | Unknown | Unresolved — Medium | Maintained records cover research and decision context, but exact residual facts/actions are not fully reconciled. |
| `unsaved-transcript-worktree-worktree-cross-functional-review-pr113-ef18be16fadc-b24b22cd-7f01-4d65-9ea1-ea717aee6c86-other.md` | Cross-functional review | `named_workflow-worktree-claude-cranky-hellman-35ca86-pr113-cross-functional-review.json` (exact match not verified) | Unknown | Unknown | Unresolved — Medium | A related review note exists, but exact fact overlap and follow-up completion are unconfirmed. |
| `unsaved-transcript-worktree-worktree-cross-harness-pr-triage-52947026fa28-d704f8a9-0a31-4058-9abe-d4d77cc5c32d-clear.md` | Shared workflow engine | `named_workflow-worktree-cross-harness-pr-triage-implementation.md`; `docs/research/wayfinder-cross-harness-contract-map.md` | Yes | Unknown | Preserve — High | Maintained notes retain a checkpoint and next steps; backup may contain extra implementation decisions or diagnostics. |
| `unsaved-transcript-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-2b92a9a6-1907-4d83-9f4a-9402c4e0445e-clear.md` | Hook compatibility audit | `named_workflow-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-ce-open-specs-verified-orchestration.md` | Unknown | Unknown | Unresolved — Medium | A related hook-compatibility note exists; this audit plan is not independent overlap evidence, and per-file facts remain unverified. |
| `unsaved-transcript-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-2d576cee-1160-4333-ace1-bee4565a89da-clear.md` | Audit checkpoint | `named_workflow-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-ce-open-specs-verified-orchestration.md` | Unknown | Unknown | Unresolved — Medium | Related maintained note is identified; exact snapshot coverage remains unverified. |
| `unsaved-transcript-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-3621b659-26b4-4e6c-aa2a-d9016985beb9-clear.md` | Audit validation | `named_workflow-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-ce-open-specs-verified-orchestration.md` | Unknown | Unknown | Unresolved — Medium | Progress is noted there, but this backup’s unique facts and restoration evidence are unestablished. |
| `unsaved-transcript-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-629f52b0-de82-4439-b9ae-33039287b507-clear.md` | Audit validation | `named_workflow-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-ce-open-specs-verified-orchestration.md` | Unknown | Unknown | Unresolved — Medium | Related history is identified, but exact snapshot coverage is not confirmed. |
| `unsaved-transcript-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-ea33a040-efb2-4e42-88f5-7b195a6ab531-clear.md` | Audit validation | `named_workflow-worktree-worktree-hook-compat-audit-resume-b9980b4cd52c-ce-open-specs-verified-orchestration.md` | Unknown | Unknown | Unresolved — Medium | Related history is identified, but exact snapshot coverage is not confirmed. |

### Retention boundary and replacement requirements

- **No deletion is authorized by this audit.** Keep preserve/extract/unresolved records intact pending owner review. A redundant-candidate record may be considered for pruning only after a fact-by-fact comparison confirms that every durable fact and unresolved action is present in a verified, durable maintained note; confirm the note’s exact identity and accessibility, and record that comparison. Similar topic, same session, duplicate backup content, or broad overlap alone is insufficient. Extract only minimum, non-sensitive durable facts into an owner-approved maintained destination; do not copy transcript excerpts. Any later prune still requires explicit owner approval and a separately defined candidate set.
- The replacement must preserve the lifecycle distinctions: saved vs. selected vs. emitted vs. confirmed used; key records by worktree and session identity; keep transcript-derived content scoped and short-lived; and retain recovery evidence without treating a prompt or filename as proof of successful recovery.
- The record-level classification is complete, but actual extraction of durable facts into maintained notes and any later pruning are separate tasks requiring explicit approval. No code, settings, hooks, or backup files were changed during this audit.

### Deferred / Open Questions

- What retention bound is safe for this corpus, considering recovery usefulness, sensitivity, and the currently observed `0644` file modes? Decide only after the owner-approved access review and fact-level reconciliation; no duration is selected by this plan.
