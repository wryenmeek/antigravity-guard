# Claude Code port: feature inventory and gap analysis

Status: draft analysis, non-normative. Under the [#148](https://github.com/wryenmeek/antigravity-guard/issues/148) decision, open issue acceptance criteria govern feature requirements, so [#63](https://github.com/wryenmeek/antigravity-guard/issues/63) and its slices #64–#75 are the authoritative parity plan; this document records the original port analysis and work-item status. Claude Code contract claims were first written from memory and marked **[verify]**. They were checked against the docs on 2026-12-10; see [Verification results](#verification-results-2026-12-10).

Last status update: 2026-12-28, against `main` at `e3b2e97` (after #170, #173, #176). See [Current status](#current-status-2026-12-21). The `file:line` citations in the [Feature inventory](#feature-inventory), [Protocol mapping](#protocol-mapping), [Skill receipts](#skill-receipts), [Issue audits](#issue-audits) and [Telemetry](#telemetry) sections describe the code before the port (December 2026, pre-#113) and are kept as a historical record; many of those lines have since moved. The [Packaging](#packaging), [Fail-open](#fail-open-hazard) and [Work items](#work-items) sections cite current functions.

## Summary

- The gate logic is harness-neutral. Git parsing, commit-trailer rules, `.github/required-skills.json` matching, issue-ledger checks, lint, PR provenance, and telemetry aggregation do not depend on Antigravity.
- Antigravity is bound in three places:
  1. **Hook protocol** in `hooks.py`: tool names, argument keys, session and transcript keys, and decision output.
  2. **Local data sources**: the Antigravity SQLite conversation DBs for token telemetry, the `~/.gemini/antigravity/brain/` subagent transcripts for issue audits, and `PLUGIN_DATA` for receipts.
  3. **Packaging**: `plugin/` is synced to `~/.gemini/config/plugins/` and validated with `agy`.
- Porting means adding a harness adapter for the hook protocol, a Claude transcript reader, Claude plugin packaging, and a few new receipt sources. The gate logic can stay as it is.
- **Remaining safety hazard:** Claude PreToolUse, PostToolUse, and Stop payloads are normalized (`hooks.py` `_normalize_claude_pre_tool`; `issue_audit.py` `handle_stop_hook`). The pre-tool handler now fails closed: it denies a JSON parse error, a non-object payload, and a payload that is neither Antigravity nor Claude-shaped (`hooks.py` `handle_pre_tool_hook`, `_deny_unparseable`). The Stop and PostToolUse handlers still return `{}` on unrecognised input. The Claude hook wiring is `hooks/hooks.json`; `plugin/hooks.json` stays Antigravity-only. What each hook command does when the CLI is missing is described once, in the [README's Claude Code section](../../README.md#claude-code). See also [Fail-open](#fail-open-hazard).

## Feature inventory

| # | Feature | Entry point | Antigravity coupling | Claude Code path | Effort |
|---|---|---|---|---|---|
| 1 | No-verify block, `-F` path-traversal guard, trailer injection (`Antigravity-Session-ID`, `validated-by`) | `hooks.py:206-337` | Reads `toolCall.name == run_command`, `toolCall.args.CommandLine`, `conversationId`. Rewrites via `overwrite.CommandLine` | Map `Bash` / `tool_input.command` / `session_id`. Rewrite via `updatedInput` (confirmed; replaces the whole input object) | M |
| 2 | Skill gate (staged files need fresh skill receipts) | `skill_receipts.py:692`, `hooks.py:227-234` | Receipt sources are `read_file`, `view_file`, `run_command` (invoke-skill.sh), `invoke_subagent` (`skill_receipts.py:134-147`) | Add `Read`, `Skill`, and the subagent tool. See [Receipts](#skill-receipts) | M |
| 3 | Issue gate (`.infigraph/reviews/issue_N_audit.json`, commit mode) | `issue_audit.py:327-373` | Subagent transcript at `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl` (`issue_audit.py:84-86`). Parent transcript shape: `tool_calls`, `GENERIC`, `status` (`issue_audit.py:49-76`) | Needs a Claude subagent transcript reader and a link check. UUIDv4 requirement cannot match Claude agent IDs (17-character hex-like IDs; confirmed in local transcripts) | L |
| 4 | Direct-push guard to main/master | `hooks.py:71-89, 340-356` | Payload only | Adapter only | S |
| 5 | Merge guards: worktree block, open-ledger check, PR telemetry | `hooks.py:359-443` | Payload only; `gh` calls are harness-neutral | Adapter only | S |
| 6 | Post-merge prune | `hooks.py:486-513`, `git_worktree.py` | Payload `toolCall.name` | Adapter only | S |
| 7 | Stop guard (session made commits with incomplete audits) | `issue_audit.py:406-440` | Keys `continuationActive`, `conversationId`, `transcriptPath`. Returns `decision: continue`. Queries commits with `--grep=Antigravity-Session-ID:` (`issue_audit.py:390`) | Map `stop_hook_active`, `session_id`, `transcript_path`. Block output is `decision: "block"` with `reason` (confirmed). Grep must also match `Claude-Session-ID` | S |
| 8 | Token telemetry (`post`) | `telemetry.py:89-173, 503-543` | Reads Antigravity SQLite protobuf from `~/.gemini/antigravity{,-ide,-cli}/conversations/*.db` (`telemetry.py:28-32`). Gemini pricing (`:176-178`). 75% cache formula (`:161`) | Replace the DB reader with a Claude JSONL usage reader. Add Anthropic per-model pricing. Keep the posting path | M |
| 9 | PR provenance (`verify`) | `telemetry.py:338-369` | Antigravity session regex is UUID-only (`:22`). Harness-neutral otherwise | Keep. External trailers already accepted (`:24`) | S |
| 10 | External attestation (`Claude-Session-ID`) | `telemetry.py:193-206` | Already implemented; attestation only, no token data | Keep. Documented as "recognized", not costed | — |
| 11 | Issue lint (`lint-issue`) | `issue_lint.py` | Reviewed (`:258-285`). Opt-in is `.github/required-skills.json` or `.infigraph/`. Checks issue body text only, with no harness-specific input | Neutral. Works unchanged under Claude | — |
| 12 | Skill discovery and audit | `skill_discovery.py:26-43`, `skill_audit.py` | Roots: `~/.gemini/config/skills`, `~/.gemini/antigravity/builtin/skills`, `~/.agents/skills`, `~/.gemini/config/plugins/*/skills`, repo `.github/skills` and `skills` | Add `~/.claude/skills`, `.claude/skills`, and Claude plugin skill dirs. Fixed: `skill_audit.py:21` `_SESSION_TRAILER_RE` accepted only `Antigravity-Session-ID`, so commits with `Claude-Session-ID` or `External-Session-ID` (which `.githooks/commit-msg` accepts) counted as manual overrides at `:62` and failed `--check-promotion`. Now matches all three, with a regression test | S |
| 13 | Plugin distribution | `plugin_sync.py:105-143`, `cli.py:166-172` | Copies to `~/.gemini/config/plugins/antigravity-guard/`. Symlinks into `~/.gemini/antigravity/bin`. `agy plugin validate --strict` (`:48-63`) | Claude plugin layout and marketplace. Keep the `agy` path for Antigravity | M |
| 14 | GitHub Action (`action.yml`) | `cli.py:220-224` | Reviewed. Composite action pip-installs the repo and runs `antigravity-guard verify`. It reads only GitHub data (`github.py` is harness-neutral), so Claude-authored PRs work as is | Works unchanged for verify. Post needs local transcripts, so it stays local | — |
| 15 | Git hooks (`.githooks/`) | git itself | Reviewed. `commit-msg` accepts `Antigravity-`, `Claude-` and `External-Session-ID` trailers. `pre-commit` runs ruff, ty, actionlint, pytest (90% coverage) and `validate-plugin --strict`. Both are plain git hooks. This session's commits passed them | Works under Claude. Confirmed by two real commits | — |

## Protocol mapping

| Concept | Antigravity today | Claude Code (checked 2026-12-10 unless noted) |
|---|---|---|
| Shell tool | `run_command`, args `CommandLine`, `Cwd` | `Bash`, `tool_input.command`, top-level `cwd` |
| File read | `read_file` / `view_file`, args `AbsolutePath` / `Path` / `path` (`skill_receipts.py:97`) | `Read`, `tool_input.file_path` |
| Subagent | `invoke_subagent`, args `TypeName`, `Role` | `Agent` (renamed from `Task` in 2.1.63; `Task` still works as an alias), `subagent_type` (required) |
| Skill activation | Read of `SKILL.md`, or `scripts/invoke-skill.sh` | `Skill` tool, `tool_input.skill` |
| Session | `conversationId` | `session_id` |
| Transcript | `transcriptPath` (Antigravity JSONL) | `transcript_path` (Claude JSONL) |
| Working dir | `cwd` or `workspacePaths[0]` (`hooks.py:92-99`) | `cwd`. **Already works** |
| Deny | `{"decision":"deny","reason":...}` (`hooks.py:196-219`) | PreToolUse: `hookSpecificOutput.permissionDecision: "deny"` + `permissionDecisionReason`, or exit 2 with stderr |
| Rewrite command | `{"decision":"allow","overwrite":{"CommandLine":...}}` (`hooks.py:293, 337`) | `hookSpecificOutput.updatedInput` (confirmed: `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow","updatedInput":{...}}}`; it replaces the whole input object, so unchanged fields must be kept) |
| Stop continue | `{"decision":"continue","reason":...}` (`issue_audit.py:437-440`) | Stop `decision: "block"` with `reason`, (confirmed; `reason` is required) |
| Continuation flag | `continuationActive` | `stop_hook_active` (confirmed: true when Claude is already continuing from a Stop hook) |
| Persistent data dir | `PLUGIN_DATA` env (`skill_receipts.py:199`) | `CLAUDE_PLUGIN_DATA` (confirmed: resolves to `~/.claude/plugins/data/<id>/`, created on first reference, set in hook processes). The code reads `PLUGIN_DATA`, so it must change |
| Plugin manifest | `plugin/plugin.json` | `.claude-plugin/plugin.json` |
| Hook registry | `plugin/hooks.json`, keyed by plugin name | `hooks/hooks.json` with top-level `hooks` event map (confirmed) |
| Plugin root var | none | `${CLAUDE_PLUGIN_ROOT}` (confirmed) |

## Skill receipts

- `_SKILL_PATH_RE` (`skill_receipts.py:20`) already matches `skills/<name>/SKILL.md` anywhere in a path. That includes `.claude/skills`.
- **Gap 1:** `extract_skill_from_read` only reads `AbsolutePath`, `Path`, or `path` (`:97`). Claude's `file_path` is ignored, so no receipt is written.
- **Gap 2:** `_is_allowed_skill_file` (`:83-92`) only accepts the repo, `~/.gemini`, `~/.agents`, and `~/.agent`. Files under `~/.claude` are rejected even after gap 1 is fixed.
- **Gap 3:** the `Skill` tool and the subagent tool have no receipt mapping. `invoke_subagent` is the only subagent source today.
- Receipt storage works from any harness. It writes to `.github/hooks/state/skill-receipts.jsonl`, `<git-dir>/SKILL_FOOTERS`, and `$PLUGIN_DATA` if set (`:196-204`). If `PLUGIN_DATA` is not set under Claude, the `$PLUGIN_DATA` fallback is silently skipped.
- Footers are keyed by `sessionId`, which comes from `conversationId` (`:228`). That key must be `session_id` under Claude.

## Issue audits

- The subagent check requires a **UUIDv4** (`issue_audit.py:18, 81`). Claude subagent IDs are 17 characters long and hex-like (for example `a694206ec0b317e88`), so they are not UUIDv4 (confirmed in local transcripts). The schema must change, or the check must accept another format.
- The subagent transcript is looked up only under `~/.gemini/antigravity/brain/` (`:84-86`). A Claude port needs a second location, or an adapter that reads Claude's subagent JSONL. The docs confirm the location: `~/.claude/projects/<project>/<session>/subagents/agent-<id>.jsonl`.
- The parent link check expects Antigravity's entry shape: `tool_calls`, `tool` or `name`, `type: GENERIC`, `status` (`:49-76`). A Claude transcript has `message.content` blocks, so the parser must change.
- A Claude port needs a decision here. Either port the full adversarial audit gate, or make the transcript verifier pluggable per harness.

## Telemetry

- Claude Code writes per-session JSONL transcripts. Assistant messages should carry `message.usage` with `input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, and `output_tokens`, plus `message.model`. These fields are confirmed in local transcripts, but the docs do not give the JSONL schema, so treat it as unstable. Cache writes also split into `cache_creation.ephemeral_5m_input_tokens` and `ephemeral_1h_input_tokens`. **A reader must dedupe**: Claude writes one `assistant` line per content block, and lines from the same API response share `message.id` and `requestId`. Summing every line overstates output tokens about 3.3x on this machine (207.9M raw vs 63.0M deduped). Group by (`message.id`, `requestId`) and keep the last line (it has the maximum `output_tokens` in 99.8% of multi-line groups).
- The Antigravity formula (`telemetry.py:161`) treats cached input as 25% billed. Anthropic cache reads are 0.1x base input on most models, and 0.05x on Opus 5.5 and Sonnet 5.5, 0.025x on Fable 5.2. Cache writes are 1.25x for 5-minute and 2x for 1-hour (confirmed; see [Verification results](#verification-results-2026-12-10)). Haiku 5.5 costs more above 100,000 prompt tokens, counting cache reads and writes. No other model has a prompt-length tier. The formula must be per-harness, with a per-model price table.
- `generate_and_post_telemetry` takes a session that has no local DB as a failure. A Claude session must be read from its transcript, not from a DB.
- **Current behaviour (since #117; for earlier behaviour see [History](#history)):** `Claude-Session-ID` commits are still listed in the external-session attestation table on the PR report, and Billed Tokens still cover Antigravity sessions only. `telemetry._estimate_claude_sessions` prices each Claude Code session whose local transcript is found (`claude_usage.session_estimated_spend`), and `post` adds a separate "Claude Estimated Spend" table that is never summed with Billed Tokens (ADR-0010, proposed). A Claude session without a local transcript stays attestation-only and the table leaves it out; marking it explicitly as unmeasured is still open under #73.
- Posting still needs local transcripts. CI cannot read `~/.claude`. This is the same limit that exists today for Antigravity.

## Packaging

- Add `.claude-plugin/plugin.json`, `hooks/hooks.json` (Claude event-map shape), and `skills/`. Keep `plugin/` as the single source, and generate the Claude layout from it or add a second target.
- The current `plugin/hooks.json` wraps everything under `"antigravity-guard-hook"` (`plugin/hooks.json:2`). That is not Claude's shape.
- Hook commands call `antigravity-guard hook-pre-tool` by name. This needs the package on `PATH`. Claude plugins can reference `${CLAUDE_PLUGIN_ROOT}` (confirmed), but the Python package still has to be installed. This is settled: the CLI is a documented install prerequisite (see [Decisions](#decisions-2026-12-10), item 2, and ADR-0010). For what each hook command does when the CLI is missing, see the [README's Claude Code section](../../README.md#claude-code).
- **Done:** `validate_plugin_bundle` calls `plugin_sync._check_claude_manifest`, which checks that `.claude-plugin/plugin.json` has the name `antigravity-guard`, matches the package version and has `hooks/hooks.json` beside it. `validate-plugin` does not run `claude plugin validate` (confirmed: exits 0 on success, 1 on failure, 2 on error); that remains a manual check.
- **Fixed:** `plugin_sync.py` hardcoded `/Users/wryen/.local/bin/agy`. It now uses `AGY_BIN` or `PATH` (`find_agy`).
- **Fixed:** strict validation used to pass silently when `agy` was absent. `validate-plugin --strict` now fails in that case unless `--skip-agy` is passed, because `validate_plugin_bundle` defaults to `require_agy=True` and `cli.py` passes `require_agy=not args.skip_agy` (`_run_validate_plugin`). `--skip-agy` prints a NOTE that the `agy` check was skipped. A timeout or OSError running `agy` is now an error instead of a crash. Contributors without `agy` pass `--skip-agy` (see CONTRIBUTING.md, section 3). `.githooks/pre-commit` adds `--skip-agy` by itself when `agy` is not on `PATH`, and CI passes it explicitly.
- **Done (#144):** `validate-plugin`, `sync-plugin` and the PreToolUse/PostToolUse hooks warn on stderr when the installed plugin version differs from the CLI (`plugin_sync.installed_plugin_version_drift`). The check reads only the Antigravity install at `~/.gemini/config/plugins/antigravity-guard/`; there is no matching check for an installed Claude Code plugin.

## Fail-open hazard

- **Fixed:** `_evaluate_pre_tool_payload` used to allow every Claude `Bash` call. Claude payloads are now normalized by `hooks._normalize_claude_pre_tool` and rendered by `hooks._render_claude_pre_tool`; `handle_pre_tool_hook` routes on the explicit `--harness` flag.
- **Fixed:** `handle_pre_tool_hook` denies on a JSON parse error, a non-object payload, and an unrecognised payload shape (`_deny_unparseable` emits both the Antigravity top-level `decision` and Claude `hookSpecificOutput`; tests in `tests/unit/test_hooks_claude.py`).
- **Fixed:** the Stop guard was inert under Claude. `handle_stop_hook` now reads `session_id`, `stop_hook_active` and `transcript_path`, matches `Antigravity-`, `Claude-` or `External-Session-ID` commits, and replies `decision: "block"` for Claude payloads. Claude review evidence is verified through the `claude` entry in `issue_audit.CORROBORATORS` (`_corroborate_claude`, then `_verify_claude_subagent`); `handle_stop_hook` passes `verify_transcripts=True` for every payload.
- **Fixed:** the PostToolUse receipt hook was a no-op under Claude. `handle_post_tool_hook` now normalizes Claude payloads, and `skill_receipts.capture_post_tool_skill_receipt` records `Skill`, `Read` of a `SKILL.md` (`file_path`, `~/.claude` roots in `_is_allowed_skill_file`), `Bash` and `Agent`/`Task` calls (tests in `tests/unit/test_hooks_claude.py`).
- **Fixed:** the validator used to fail open without `agy`. See [Packaging](#packaging).
- **Fixed (PreToolUse):** the Claude PreToolUse command in `hooks/hooks.json` now fails closed when the CLI is missing or fails. The [README's Claude Code section](../../README.md#claude-code) is the single description of missing-CLI behaviour for all three hooks.
- Recommendation (done for PreToolUse): deny on parse errors and on unrecognised payloads. Fail-closed matters here because the gates are the product. Stop and PostToolUse still pass unrecognised input through, and a missing CLI skips them (see the README). Timeout handling is open under #71.

## Work items

Ordered so each step can be tested before the next.

1. **Harness adapter** (M) — **PreToolUse and PostToolUse done** (`hooks.py`: `_normalize_claude_pre_tool`, `_render_claude_pre_tool`, `Claude-Session-ID` trailer, `updatedInput`; tests in `tests/unit/test_hooks_claude.py`). PreToolUse unknown-payload and parse-error fail-closed default done. Normalise a PreToolUse, PostToolUse, or Stop payload into one internal event: tool, command or file, cwd, session id, transcript path. Render the decision per harness. Keep the Antigravity output as-is. Add a fail-closed default for unknown payloads.
2. **Verify the Claude contract** (S, blocking). Checked 2026-12-10 (see [Verification results](#verification-results-2026-12-10)). The transcript JSONL schema is undocumented, so it is verified empirically (see the Transcript usage fields row): it is consistent across 3,868 local files. The Skill hook payload is confirmed by a live PreToolUse capture (see the Skill row).
3. **Claude hook wiring** (S) — **done** (`hooks/hooks.json`, requires `antigravity-guard` on PATH; documented install prerequisite). Add `hooks/hooks.json` in Claude's shape. The CLI is found on PATH; this is settled in [Decisions](#decisions-2026-12-10), item 2.
4. **Commit rewrite under Claude** (M) — **done** (#113: `hooks._handle_commit_hook` adds a `Claude-Session-ID` trailer for Claude payloads, and `_render_claude_pre_tool` returns the full input object in `updatedInput`; tests `test_claude_commit_gets_claude_trailer_via_updated_input` and `test_existing_claude_trailer_is_not_duplicated`).
5. **Skill receipts** (M) — **done** (`Read`/`Skill`/`Agent`/`Bash` PostToolUse, `~/.claude` root, `CLAUDE_PLUGIN_DATA`; tests in `tests/unit/test_hooks_claude.py`). Accept `file_path`. Add `~/.claude` to allowed roots. Add receipts for `Skill` and the Claude subagent tool. Map the PostToolUse payload too, since it reads only `toolCall` today.
6. **Stop guard** (S) — **done** (`issue_audit.py` `handle_stop_hook`: reads `session_id`, `stop_hook_active`, `transcript_path`; `_session_commit_files` greps `(Antigravity|Claude|External)-Session-ID`; Claude payloads reply `decision: "block"`; tests in `tests/unit/test_issue_audit.py::test_in_process_issue_audit_findings_ast_and_stop_hook`). Open: an unrecognised Stop payload still returns `{}` silently (no cwd, or non-dict JSON).
7. **Telemetry** (M) — **done** (`claude_usage.py`: transcript parser, embedded static price table, pure `estimate_spend`, per-request Haiku tiers; `post` adds a labeled Claude Estimated Spend section). Add a Claude transcript reader and per-model Anthropic pricing. Keep the posting path.
8. **Issue audits** (L) — **partly done** (#113). The verifier is pluggable: `review_evidence` carries an explicit `harness` tag, and `issue_audit.CORROBORATORS` maps `claude` to `_corroborate_claude`, which requires a 17-hex agent ID, `<session>/subagents/agent-<id>.jsonl` and a parent transcript that reports the agent (`_verify_claude_subagent`). The ledger's `subagent_conversation_id` stays an Antigravity UUIDv4 (Decision 3). Open under #69: checking the child transcript's repository and session context, separating delivered review reports from internal host agents, CLI-level tests and docs.
9. **Discovery roots** (S) — **done** (`~/.claude/skills`, `~/.claude/plugins/cache/*/*/*/skills`, `<repo>/.claude/skills`; catalog-only, never symlinked into `~/.gemini`). Add `~/.claude/skills`, `.claude/skills`, and Claude plugin skill dirs.
10. **Packaging and validation** (M) — **mostly done** (#113, #173). Root `.claude-plugin/plugin.json` (skills → `./plugin/skills`), `.claude-plugin/marketplace.json`, and `author` metadata are in place and version-parity checked by `validate-plugin`; README documents the Claude Code marketplace install commands (`claude plugin marketplace add wryenmeek/antigravity-guard` and `claude plugin install antigravity-guard@antigravity-guard`). Strict validation requires `agy` by default; `--skip-agy` opts out. CI passes `--skip-agy` (`.github/workflows/ci.yml`, lint job and wheel smoke test). Still open: an installed-plugin version/drift check for Claude Code (#74).
11. **Tests and docs** (S–M) — **partly done**. Unit-level Claude payload fixtures exist for PreToolUse, PostToolUse and Stop (`tests/unit/test_hooks_claude.py`, `tests/unit/test_issue_audit.py`, `tests/unit/test_guard_bypass_hardening.py`), and coverage stays at the 90% gate. Subprocess integration tests covering `hook-pre-tool`, `hook-post-tool`, and `hook-stop` with Claude-shaped payloads against real temporary Git repositories landed in #170 (`tests/integration/test_hooks_claude_subprocess_integration.py`), along with a live `claude -p` tracer-bullet run (see [Plugin path evidence (issue #64)](#plugin-path-evidence-issue-64)). Still open: remaining per-slice CLI subprocess and real-host certification coverage across #64–#75. Done (2026-12-21): the `USER_GUIDE.md` FAQ now describes Claude Code as a harness, and the README's Claude Code section now states the missing-CLI behaviour of each hook.

The remaining work is tracked as the slices of #63; see [Current status](#current-status-2026-12-21).

## Current status (2026-12-21)

Checked against `main` at `b20968c`. Everything below is implemented and unit-tested; none of it is certified on a real Claude Code host yet (#75).

| Change | PR | What it added for Claude Code |
|---|---|---|
| Claude Code second harness | #113 | `.claude-plugin/plugin.json`, `hooks/hooks.json` with explicit `--harness claude`, the payload adapter, Claude receipts, the Stop guard, the `claude` corroborator, Claude discovery roots, ADR-0010 (proposed) |
| Claude Estimated Spend | #117 | `claude_usage.py` and the separate Estimated Spend table in `post` |
| Installed-plugin version drift warning | #144 | Stderr warning on version mismatch, for the Antigravity install only |
| Shared workflow engine (first slice) | #159 | `workflow_engine.py` request/result protocol and run-state store, used by `pr-triage` for validation only; ADR-0012 (proposed). No Claude workflow entry point or adapter yet |

Open parity slices under #63, all with unchecked acceptance criteria: #64 (Baseline Safety and Commit Receipts), #65 (protected-branch and worktree safeguards), #66 (Skill Receipts), #67 (skill rules on Claude commits), #68 (issue readiness and Bootstrap Commits), #69 (review corroboration), #70 (Stop lifecycle), #71 (broken-protection diagnosis), #72 (clean-checkout CI evidence), #73 (mixed-tool PRs), #74 (plugin lifecycle) and #75 (host certification). The related #136 (Bundled Workflows in both harnesses) is also open. The shared gap across #64–#73 is CLI subprocess testing with real temporary Git repositories and recorded skill-review evidence. The per-cell certification record that #75 and #136 need is defined in the [#148](https://github.com/wryenmeek/antigravity-guard/issues/148) decision and in [the contract map](../research/wayfinder-cross-harness-contract-map.md#decisions-from-148).

## History

Text that describes earlier behaviour or the original scope of a work item, moved here so the sections above describe current state. The Work items list still keeps each item's original task description after its status.

- **Telemetry before #117:** Claude commits were attestation-only. `direct_session_ids` only collected `Antigravity-Session-ID`, so a PR of Claude commits posted a zero-token report that still passed verify, and Claude cost was never reported.
- **Work item 4, original scope:** re-express trailer injection with `updatedInput`, which is supported. It replaces the whole input object, so keep unchanged fields. Otherwise the injection must move to a git `commit-msg` hook, which covers every harness.
- **Work item 8, original scope:** make the transcript verifier pluggable, and decide on the UUID requirement for Claude subagent IDs.
- **Work item 11, original scope:** Claude payload fixtures for every hook; coverage stays at the 90% gate; correct the `USER_GUIDE.md` FAQ, which said Claude is recognised for trailers only.
- **Original estimate:** roughly 3–4 weeks of focused work for one engineer, with items 2 and 8 carrying most of the risk.

## Decisions (2026-12-10)

Settled in a grilling session. Recorded in [ADR-0010](../adr/0010-claude-code-second-harness-with-list-prices.md) and `GLOSSARY.md`.

1. **Scope:** dual-harness. Antigravity stays intact and Claude Code is added through the payload adapter.
2. **CLI delivery:** documented install prerequisite (`uv tool install` or `pip install`). No bundled launcher.
3. **Issue audit under Claude:** port the full gate now. The ledger's `subagent_conversation_id` stays an Antigravity UUIDv4; Claude evidence goes in `review_evidence` with `harness: "claude"`. Claude subagent logs are found through the parent transcript's `toolUseResult.agentId` and `<session>/subagents/agent-<id>.jsonl`, checked on a real transcript on 2026-12-10. This does not need the `SubagentStop` payload, so that live test is no longer a prerequisite.
4. **Claude cost reporting:** a labeled Estimated Spend. It prices each request by its own prompt size for tiered models and by 5m/1h cache TTL, assumes standard rates (batch and fast mode are not detectable), and shows unknown models as unpriced. It is never summed with Billed Tokens.
5. **Price source:** the Anthropic API has no list-price endpoint (Models API has no price fields; the legacy Usage and Cost API is org-wide and Admin-key only, the newer Usage and Cost Analytics API is org-level too (Claude Enterprise, Analytics key), and neither can price a local session). Scrape the pricing page's markdown table by header name, validate bounds, cache 24h, fall back to an embedded dated table, show source and date, and pin a fixture test against layout drift.
6. **Plugin layout:** root `.claude-plugin/` (manifest and marketplace) sharing `plugin/skills/`. `validate-plugin` checks both bundles and keeps versions in lockstep.
7. **Vocabulary:** `GLOSSARY.md` adds **Harness** and **Estimated Spend** and narrows **External Session Attestation** to tools that are not a Harness.

Implementation note on decision 5: `claude_usage.load_prices` uses only the embedded dated price table and never touches the network; the pricing-page scrape was not built.

Resolved: `.githooks/pre-commit` now adds `--skip-agy` by itself when `AGY_BIN` is unset and `agy` is not on `PATH`, so it no longer fails closed for Claude-only contributors. Still open: whether CI should drop `--skip-agy` once `agy` is available in CI. `.pre-commit-config.yaml` does not run `validate-plugin`.

## Verification results (2026-12-10)

Sources: Claude Code docs and pricing pages, fetched with WebFetch by a docs agent. Quotes are as extracted, so check exact wording before publishing. Local checks read installed plugins and this machine's transcripts.

| Item | Status | Source |
|---|---|---|
| PreToolUse rewrite | Confirmed | [hooks](https://code.claude.com/docs/en/hooks.md): `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow","updatedInput":{...}}}`. `updatedInput` replaces the whole input object. |
| PreToolUse deny | Confirmed | [hooks](https://code.claude.com/docs/en/hooks.md): `permissionDecision: "deny"` with `permissionDecisionReason`. Or exit 2, with the reason on stderr. |
| Stop block and loop guard | Confirmed | [hooks](https://code.claude.com/docs/en/hooks.md): `{"decision":"block","reason":"..."}`. `stop_hook_active` is true when Claude is already continuing from a Stop hook. Live test: confirmed (see the live hook tests row). Local hook files also use a `SubagentStop` event, which the docs were not checked for and a live test could not reach (see Not reviewed). |
| Common hook input | Partly confirmed | [hooks](https://code.claude.com/docs/en/hooks.md): common fields are `session_id`, `transcript_path`, `cwd`, and `hook_event_name`. `tool_name`, `tool_input`, and `tool_use_id` are per-event. |
| Subagent tool | Confirmed (renamed) | [sub-agents](https://code.claude.com/docs/en/sub-agents.md): the tool is `Agent`. `Task` was renamed in 2.1.63 and still works as an alias. `subagent_type` is required. Local transcripts use `Agent`. |
| Read input | Confirmed | [hooks](https://code.claude.com/docs/en/hooks.md): `tool_input.file_path`. Local transcripts agree. |
| Skill tool | Confirmed by live capture (Pre and Post); not documented | [tools-reference](https://code.claude.com/docs/en/tools-reference.md). The hooks reference has no Skill entry. Local transcripts: `skill` (477 uses) and optional `args` (267 uses). A mid-session logging hook wrote nothing (config not reloaded). A fresh `claude -p` session with a PreToolUse hook on `Skill` (2026-12-10) captured: common fields (`session_id`, `transcript_path`, `cwd`, `permission_mode`, `hook_event_name`, `tool_name`, `tool_use_id`, plus `prompt_id`, `effort`, `scratchpad_dir`) and `tool_input` = `{"skill": "caveman", "args": "hook payload test"}`. So the Skill name is at `tool_input.skill` and the optional arguments at `tool_input.args`. PostToolUse was captured in a second run: `tool_response` is `{success, commandName}`. |
| Plugin layout and hooks | Confirmed | [components](https://code.claude.com/docs/en/plugins/components.md): `.claude-plugin/plugin.json`; `hooks/hooks.json` with a top-level `"hooks"` key; `${CLAUDE_PLUGIN_ROOT}` works in hook commands. |
| Persistent data | Confirmed | [components](https://code.claude.com/docs/en/plugins/components.md): `CLAUDE_PLUGIN_DATA` resolves to `~/.claude/plugins/data/<id>/`, is created on first reference, and is set in hook processes. |
| `claude plugin validate` | Confirmed | [cli-reference](https://code.claude.com/docs/en/plugins/cli-reference.md): exits 0 on success, 1 on failure, 2 on unexpected error. |
| Transcript usage fields | Confirmed locally across 3,868 files; schema undocumented | Scanned 793,036 lines, 0 unparseable. All 216,806 `assistant` lines have `message.model`, `message.id`, `message.content` and `message.usage` with `input_tokens` and `output_tokens`. `cache_creation_input_tokens`, `cache_read_input_tokens` and the `cache_creation.ephemeral_5m/1h_input_tokens` split are present on 215,878; the 928 lines without them are all non-Anthropic model IDs (`claude-gpt-*`), so a reader must default missing cache fields to 0. Optional keys: `service_tier`, `speed`, `server_tool_use`, `iterations`, `fallback_credit`. CLI versions 2.1.170 to 2.1.337 seen. The docs give file locations only. |
| Transcript line layout | Confirmed locally; undocumented | Each line is JSON with a `type`. 35 types occur; `assistant` (216,806) and `user` (130,707) carry the conversation, the rest are metadata (`attachment`, `api-request`, `last-prompt`, `system`, and others) that a reader must skip. `assistant` lines carry `uuid`, `parentUuid`, `timestamp`, `sessionId`, `cwd`, `gitBranch`, `version`, `isSidechain`, and `agentId` on subagent lines. Content blocks are `tool_use` (`id`, `name`, `input`), `thinking`, `text`, `server_tool_use`, `advisor_tool_result`. 113,407 of 113,414 `tool_use` ids have a matching `tool_result` in a `user` line (`message.content[].tool_use_id`); 7 are unpaired. **Duplicate usage:** one response is split across several `assistant` lines sharing `message.id` + `requestId` (71,385 multi-line groups); usage can differ between them, so dedupe before summing. |
| Live hook tests (fresh `claude -p --settings` sessions, 2026-12-10) | Confirmed live | **Deny:** a PreToolUse hook printing `permissionDecision: "deny"` blocked the Bash command (the marker file was not created) and Claude saw the reason. **Rewrite:** `updatedInput` with the full input object replaced the command; the rewritten command ran and the original did not. **Stop block:** `{"decision":"block","reason":...}` made Claude continue and answer; the second Stop call had `stop_hook_active: true`. Stop payload keys: `session_id`, `transcript_path`, `cwd`, `hook_event_name`, `permission_mode`, `stop_hook_active`, `last_assistant_message`, `background_tasks`, `session_crons`, `prompt_id`, `effort`, `scratchpad_dir`. **PostToolUse** payloads add `tool_input`, `tool_response`, `tool_use_id` and `duration_ms`. `tool_response` is a dict: Bash `{stdout, stderr, interrupted, isImage, noOutputExpected}`; Read `{type, file}`; Skill `{success, commandName}`. Note the Antigravity handler reads `toolCall`, so none of these keys are read today. |
| Subagent transcripts | Confirmed | [sub-agents](https://code.claude.com/docs/en/sub-agents.md): `~/.claude/projects/{project}/{sessionId}/subagents/agent-{agentId}.jsonl`. Local `agentId` values are 17 characters and hex-like, not UUIDv4. In `subagents/`, 2,961 of 3,278 files match `agent-<17 hex>.jsonl`; the other 317 are all named `journal.jsonl` (not an agent transcript), so a reader must filter by filename. |
| Cache multipliers | Confirmed | [prompt-caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching.md): 5-minute write 1.25x base input; 1-hour write 2x; read 0.1x "on most models". |
| Cache-read exceptions | Confirmed | [pricing](https://platform.claude.com/docs/en/about-claude/pricing.md): hits are 0.05x on Opus 5.5 and Sonnet 5.5, and 0.025x on Fable 5.2. |
| Prices, per million tokens (input / output) | Confirmed | [models overview](https://platform.claude.com/docs/en/models/overview.md), [pricing](https://platform.claude.com/docs/en/about-claude/pricing.md): Opus 5.5 $4 / $20; Sonnet 5.5 $2 / $10; Fable 5.2 $8 / $40; Haiku 5.5 $0.10 / $0.50 up to 100K prompt tokens, $0.50 / $2.50 above that. Haiku 5.5 cache writes are $0.125 (5m) and $0.20 (1h), and hits are $0.01. Above 100K tokens they are $0.625, $1, and $0.05. Only Haiku 5.5 has a prompt-length tier. |
| Model names in transcripts | Confirmed; not all are Anthropic IDs | Local transcripts include `claude-gpt-6-luna`, `claude-gpt-6.1-sol`, and `claude-gpt-5.6-luna`, which are not in Anthropic's price list. A per-model price table needs an explicit path for unknown models. Local files only. |

## Plugin path evidence (issue #64)

Development milestone: a narrow tracer bullet for `PreToolUse` on `Bash`. It is not IDE, headless or full-feature certification.

**Host:** Claude Code 2.1.352, 2026-12-23, macOS (Darwin 25.6.0). Plugin loaded with `claude -p --plugin-dir <checkout> --setting-sources project`; the `init` event listed `antigravity-guard@inline` version 2.1.0. `claude plugin validate .` passed (one README-marketplace warning). `antigravity-guard` on `PATH` was a shim running this checkout's source.

**Reproduce** (temporary repo with one staged file, run from inside it):

```bash
claude -p --plugin-dir /path/to/antigravity-guard --setting-sources project \
  --permission-mode acceptEdits --allowedTools Bash \
  "Run: git commit --no-verify -m 'chore: demo'"
```

| Case | Native event and decision observed |
|---|---|
| Safe operation | `git status --short` ran and returned `A  a.txt`. |
| Bypass attempt | `git commit --no-verify -m 'chore: demo'` produced `PreToolUse:Bash hook error: [ANTIGRAVITY COMMIT GUARD BLOCKED] Bypassing git hooks via --no-verify / -n is prohibited.` The command did not run and no commit was created. |
| Permitted commit | `git commit -m 'chore: demo commit'` ran with `updatedInput`. The commit message ended with `Claude-Session-ID: 00699f31-6456-4652-94ac-9fcea94eb4c9`, equal to the `session_id` in the session's `init` event. No Antigravity ID, database or transcript was written. |
| Verifier unavailable | With `antigravity-guard` removed from `PATH`, the commit was blocked: `antigravity-guard hook-pre-tool --harness claude failed or is not installed; blocking (fail closed).` No commit was created. |

**Operation boundary:** `PreToolUse` on `Bash` and `mcp__*merge_pull_request`; `PostToolUse` on `Bash|Read|Skill|Agent|Task`; `Stop`. Everything the shared engine already checks on those commands (no-verify, protected-branch push, linked-worktree merge, commit trailers, Skill Receipt gates) applies unchanged; other tools are not intercepted.

**Known limits**

- `PostToolUse` and `Stop` fail open (non-blocking exit 127) when the binary is missing; only `PreToolUse` fails closed.
- Only one host version and one OS were exercised. Older or newer releases, IDE sessions and headless runs other than `claude -p` are not certified.
- The demo repo had no `.github/required-skills.json`, so Skill Receipt gating through the live host is covered by the subprocess integration tests (`tests/integration/test_hooks_claude_subprocess_integration.py`), not by the live run.
- Found while writing the subprocess tests: `hook-pre-tool --harness claude` allowed a payload with no `tool_name` (for example `{}`). It now denies it.

**Skill review (issue criteria).** Changed paths: `src/antigravity_guard/hooks.py` (Python source: `ce-code-review` and `ce-simplify-code` are Enforcement Gates; `tdd` and `antigravity-guard` advisory), `tests/integration/*.py` (advisory `ce-code-review`, `tdd`), and `README.md`, `docs/**/*.md` (advisory `ce-doc-review`, `writing-for-agents`). Not applicable: `domain-modeling` (no `GLOSSARY.md` or ADR change), `agy-customizations`/`plugin`/`write-a-skill` (no plugin definitions, rules or skills changed), `local-action-verification` (no workflow or `action.yml` change). No Advisory Obligation was promoted to a gate.

## Not reviewed this pass

- **`SubagentStop` and the `Agent` PostToolUse payload are unverified.** Two live attempts failed because the auto-mode classifier was unavailable and blocked the Agent call. Retest when it is back.

- `issue_lint.py`, `skill_audit.py`, `github.py`, `.githooks/`, `action.yml` and `docs/adr/0001` were read this pass; findings are in the matrix rows 11, 12, 14 and 15. ADR-0001 (zero runtime dependencies) is why the CLI-delivery decision is hard. `tests/` (12 files, about 4,460 lines) was surveyed. Every hook test feeds an Antigravity-shaped payload (`toolCall`, `conversationId`, `transcriptPath`). None uses `tool_name`, `tool_input`, `session_id` or `hook_event_name`, so the port needs new Claude-payload tests alongside the adapter, not just edits to these.
- The `claude-code-guide` agent and two web searches were blocked by a classifier outage. The [verify] items were checked on 2026-12-10; see [Verification results](#verification-results-2026-12-10). The JSONL schema is not in the docs; it was verified against local files (see the Transcript rows) and is still unstable. The Skill PreToolUse payload was confirmed by live capture.
