# Antigravity and Mixed-Tool Transcript JSONL Schemas for Friction Signal Extraction

**Issue:** `wryenmeek/antigravity-guard#45` (Wayfinder map `#38`)  
**Status:** Research report (primary-source analysis; recommendations are not yet approved)  
**Privacy constraint:** All schemas, field types, markers, and examples below use structural metadata and sanitized synthetic samples only. No real secrets, tokens, emails, private repository names, user prompts, or raw transcript payloads appear in this document.

---

## 1. Source Inventory (Primary Sources Inspected)

### Repository Source & Test Files
- `src/antigravity_guard/issue_audit.py:1-437` — `_entry_invoked_subagent` (`L49-L60`), `_parent_has_subagent_invocation` (`L63-L76`), `_verify_subagent_transcript` (`L79-L90`), `verify_issue_audits` (`L327-L373`), `handle_stop_hook` (`L403-L437`).
- `src/antigravity_guard/telemetry.py:1-542` — `_SESSION_ID_RE` (`L22`), `_EXTERNAL_SESSION_RE` (`L23-L26`), `_DEFAULT_CONV_DIRS` (`L28-L32`), `_find_conversation_db` (`L89-L99`), `extract_session_ids_from_text` (`L181-L190`), `extract_external_sessions_from_text` (`L193-L206`), `_collect_pr_sessions` (`L209-L219`), `_collect_external_sessions` (`L222-L234`).
- `src/antigravity_guard/hooks.py:1-495` — `_extract_payload_cwd` (`L92-L99`), `_check_commit_gates` (`L206-L243`), `_handle_commit_hook` (`L282-L308`), `_handle_push_hook` (`L311-L327`), `_handle_merge_hook` (`L376-L414`), `_evaluate_pre_tool_payload` (`L417-L443`), `handle_pre_tool_hook` (`L446-L454`), `handle_post_tool_hook` (`L457-L490`), `handle_stop_hook_cli` (`L493-L495`).
- `src/antigravity_guard/skill_receipts.py:126-223` — `_extract_receipt_event` (`L126-L139`), `record_skill_receipt` (`L165-L198`), `capture_post_tool_skill_receipt` (`L201-L223`).
- `src/antigravity_guard/cli.py:120-164` — `--transcript-path`, `--no-verify-transcripts`, `hook-pre-tool`, `hook-post-tool`, `hook-stop`.
- `plugin/hooks.json:1-35` — `PreToolUse` (`run_command`), `PostToolUse` (`run_command|read_file|view_file|invoke_subagent`), and `Stop` hook registrations.
- `tests/unit/test_issue_audit.py:40-78` — `_setup_fake_transcripts` synthetic test fixture shape.
- `tests/unit/test_hooks_and_worktree_fixes.py:176-195` — `test_parent_transcript_ignores_error_denial_entries`.

### Local Runtime Transcript Corpora (Structural Keys & Types Only)
- **Antigravity logs:** 272 `transcript.jsonl` + 272 `transcript_full.jsonl` files under `~/.gemini/antigravity/brain/<uuid>/.system_generated/logs/` (40,515 `tool_calls` items across all 272 files; 18,054 entries sampled in full schema scan; 22,344 entries sampled in marker scan).
- **Claude Code logs:** `~/.claude/projects/` across 125 encoded project directories, 557 top-level `<session-uuid>.jsonl` files, 1,472 nested `<session-uuid>/subagents/*.jsonl` files, and 2,748 `agent-*.jsonl` files (32,325 entries sampled for schema keys/types).

---

## 2. Source Facts: Existing Repo Contracts (`antigravity-guard`)

### 2.1 Hook Stdin Payloads & Guard Denial Prefixes
1. **Common hook stdin keys** read by `hooks.py`, `issue_audit.py`, and `skill_receipts.py`:
   - `conversationId` (`str` UUIDv4): `hooks.py:426`, `issue_audit.py:413`, `skill_receipts.py:220`.
   - `transcriptPath` (`str` filesystem path to parent/active `transcript.jsonl`): `hooks.py:232,352`, `issue_audit.py:425`.
   - `cwd` (`str`) / `workspacePaths` (`list[str]`): `hooks.py:94-99`, `issue_audit.py:414`.
   - `continuationActive` (`bool`): `issue_audit.py:410` (used by `Stop` hook to avoid infinite continuation loops).
   - `toolCall` (`dict` with `name: str` and `args: dict`, e.g., `args.CommandLine`, `args.Cwd`, `args.TypeName`, `args.Role`): `hooks.py:419-424`, `skill_receipts.py:203-206`.
2. **Guard denial & block reason prefixes emitted by `antigravity-guard`** (all ASCII-bracketed tags):
   - `[ANTIGRAVITY COMMIT GUARD BLOCKED]` — `hooks.py:218,278` (`--no-verify`/`-n` or `-F` file update failure).
   - `[ANTIGRAVITY SECURITY GUARD BLOCKED]` — `hooks.py:196,272` (`-F` path traversal outside repo root).
   - `[ANTIGRAVITY SKILL GATE BLOCKED]` — `hooks.py:228` (`verify_skills` failure).
   - `[ANTIGRAVITY ISSUE GATE BLOCKED]` — `hooks.py:242` (`verify_issue_audits` failure at commit time).
   - `[ANTIGRAVITY DIRECT PUSH GUARD BLOCKED]` — `hooks.py:319` (`git push` targeting `main`/`master`).
   - `[ANTIGRAVITY WORKTREE GUARD BLOCKED]` — `hooks.py:388` (merge invoked from inside a linked git worktree).
   - `[ANTIGRAVITY ISSUE MERGE GUARD BLOCKED]` — `hooks.py:361` (open/incomplete issue audit ledgers on merge).
   - `[ANTIGRAVITY MERGE GUARD BLOCKED]` — `hooks.py:410` (`verify_pr_telemetry` failure on `gh pr merge <N>`).
   - `[ANTIGRAVITY STOP GUARD]` — `issue_audit.py:436` (`Stop` hook returning `{"decision": "continue", "reason": ...}`).

### 2.2 Subagent Transcript Verification Contract (`issue_audit.py`)
- Strict UUIDv4 validation (`_UUID4_RE` at `issue_audit.py:18`) and deterministic path resolution (`issue_audit.py:84-86`):
  `~/.gemini/antigravity/brain/<clean_id>/.system_generated/logs/transcript.jsonl`.
- `_parent_has_subagent_invocation` (`issue_audit.py:63-76`) skips any line where `str(entry.get("status", "")).upper() == "ERROR"` (`L72`), preventing prior guard error strings from self-corroborating (`tests/unit/test_hooks_and_worktree_fixes.py:176-195`).
- `_entry_invoked_subagent` (`issue_audit.py:49-60`) checks three shapes:
  1. `entry.get("tool_calls", [])` where `tc.get("name") == "invoke_subagent"` and `subagent_uuid` is in `json.dumps(tc).lower()` (`L51-L53`, matching synthetic unit-test fixtures in `tests/unit/test_issue_audit.py:55-61`).
  2. `entry.get("tool") or entry.get("name") == "invoke_subagent"` excluding `"[ANTIGRAVITY ISSUE"` (`L54-L56`).
  3. `entry.get("type") == "GENERIC"` and `"created the following subagent:"` in `str(entry.get("content", "")).lower()` with `subagent_uuid` present (`L57-L59`, matching real Antigravity transcripts on disk).

### 2.3 Mixed-Tool Session Trailer Contract (`telemetry.py`)
- Antigravity trailer (`telemetry.py:22,181-190`): `Antigravity-Session-ID: <36-char-uuid>`.
- External tool trailers (`telemetry.py:23-26,193-206`):
  - `Claude-Session-ID: <sid>` (defaults `tool` to `"Claude Code"` when optional `(<tool>)` suffix omitted).
  - `External-Session-ID: <sid> (<tool>)` (defaults `tool` to `"External"` when `(<tool>)` omitted; `sid` matches `[a-zA-Z0-9._-]{4,128}`).
- Antigravity SQLite token DB paths (`telemetry.py:28-32,89-99`): `~/.gemini/antigravity/conversations/<cid>.db` (and `-ide`/`-cli` fallbacks). External sessions are attested in PR receipts (`external_session_ids` in `telemetry.py:445`) without requiring local Antigravity `.db` files (`telemetry.py:526`).

---

## 3. Source Facts: Antigravity Transcript JSONL Schema (`transcript.jsonl` & `transcript_full.jsonl`)

### 3.1 File Layout & Compact vs. Full Truncation
Every Antigravity conversation `<uuid>` writes two sibling JSONL files:
- Compact log: `~/.gemini/antigravity/brain/<uuid>/.system_generated/logs/transcript.jsonl`
- Full log: `~/.gemini/antigravity/brain/<uuid>/.system_generated/logs/transcript_full.jsonl`

Observed differences across the 272 local pairs:
- **Compact `transcript.jsonl`** caps `content` at ~4,096 characters (max non-truncated `content` observed: `4,096`; truncated `content` lengths observed: `2,785..4,121`) and records truncated field names in `truncated_fields: list[str]` (`"content"`, `"tool_calls"`, `"thinking"`).
- **Full `transcript_full.jsonl`** omits `truncated_fields`, retains untruncated `content` (observed up to `49,387` chars when compact was truncated) and full `tool_calls` arguments, and may include `media` when multimodal attachments exist.
- **Crucial consequence for `run_command` mining:** Across 2,118 truncated `Created At:`/`Completed At:` entries in compact `transcript.jsonl`, `1,291` omitted or truncated the `Command exited with code <N>` line (which can also occur for non-shell tools like `read_file`/`edit_file` that share the `Created At:` header). Checking `transcript_full.jsonl` (matched by `step_index`) recovers untruncated command outputs and exit status lines.

### 3.2 Top-Level Entry Schema & `type` / `source` / `status` Matrix

Union of top-level keys observed in `transcript.jsonl`:

| Key | Type | Present On | Notes |
| :--- | :--- | :--- | :--- |
| `step_index` | `int` | All entries | Monotonic 0-based step counter; joins compact and full logs |
| `type` | `str` | All entries | One of 6 observed enum values (below) |
| `status` | `str` | All entries | Observed values: `"DONE"`, `"ERROR"`, `"RUNNING"`, `"INVALID"` |
| `source` | `str` | All entries | `"MODEL"`, `"SYSTEM"`, `"USER_EXPLICIT"` |
| `created_at` | `str` | All entries | ISO-8601 UTC timestamp (`...Z`) |
| `content` | `str` | Optional | Prose, tool output text, hook/guard prompt, or system prompt |
| `thinking` | `str` | `PLANNER_RESPONSE` | Model reasoning text (optional) |
| `tool_calls` | `list[dict]` | `PLANNER_RESPONSE` | Outgoing tool calls only (`name`, `args`) |
| `model` | `str` | `PLANNER_RESPONSE` | Model identifier (optional) |
| `input_tokens` | `int` | `PLANNER_RESPONSE`, `CHECKPOINT` | Prompt token count |
| `output_tokens` | `int` | `PLANNER_RESPONSE`, `CHECKPOINT` | Output token count |
| `cache_read_tokens` | `int` | `PLANNER_RESPONSE`, `CHECKPOINT` | Cached prompt token count |
| `error` | `str` | `GENERIC` (`ERROR`/`INVALID`), `ERROR_MESSAGE` | Error or hook-denial message |
| `truncated_fields` | `list[str]` | Compact `transcript.jsonl` only | Subset of `["content", "tool_calls", "thinking"]` |
| `media` | `list`/`dict` | `transcript_full.jsonl` only | Multimodal attachment metadata |

Observed `type:source` pairings across 22,344 entries:
- `SYSTEM_MESSAGE` (`source: "SYSTEM"`): system/harness instructions and `[ANTIGRAVITY STOP GUARD]` continuation injections (`48` observed).
- `USER_INPUT` (`source: "USER_EXPLICIT"`): raw user messages.
- `PLANNER_RESPONSE` (`source: "MODEL"`): model text, optional `thinking`, optional `tool_calls`, and token counts.
- `GENERIC` (`source: "MODEL"`): tool execution outputs, subagent spawn records, tool-level errors (`status: "ERROR"` / `"INVALID"`), and hook denials.
- `CHECKPOINT` (`source: "SYSTEM"`): compaction/checkpoint summaries with token metrics.
- `ERROR_MESSAGE` (`source: "SYSTEM"`): model/API transport retries (`status: "DONE"`, `error: "API error (attempt <N>)..."`).

### 3.3 Tool Calls vs. Tool Results, Failures, Hook Denials & Subagent Boundaries

1. **Tool call vs. tool result separation (critical finding):**
   Across all **40,515** `tool_calls` objects in all 272 local Antigravity transcripts, every item has keys `("args", "name")` (`40,501`) or `("name",)` (`14`). **Zero** `tool_calls` items on disk contain `"result"`, `"status"`, or `"error"`. Instead, tool outcomes appear in subsequent `GENERIC` (`source: "MODEL"`) entries following the `PLANNER_RESPONSE`.
   - *Implication for `issue_audit.py:51-53`:* Checking `tc.get("name") == "invoke_subagent"` + UUID inside `tc` only matches synthetic test mocks (`tests/unit/test_issue_audit.py:55-61`); real transcripts match via the `GENERIC` branch at `issue_audit.py:57-59`.

2. **`run_command` execution & non-zero exit codes:**
   - Outgoing call (`PLANNER_RESPONSE.tool_calls[]`): `{"name": "run_command", "args": {"CommandLine": str, "WaitMsBeforeAsync": int, "toolSummary": str, ...}}`.
   - Outcome (`GENERIC`, `source: "MODEL"`, **`status: "DONE"`** — note that non-zero shell exit codes still have `status: "DONE"`, NOT `"ERROR"`!):
     ```text
     Created At: <ISO8601>
     Completed At: <ISO8601>
     Command exited with code <N>.

     Command output:
     ...
     ```
     Where `<N> == 0` is success and `<N> != 0` (e.g., `1`, `2`, `127`, `128`) is a shell failure. (Note: `IsDaemon` or backgrounded commands may emit `Running command in background...` without an immediate exit line.)

3. **`PreToolUse` hook denials & harness errors:**
   - Emitted as `type: "GENERIC"`, `source: "MODEL"`, `status: "ERROR"`, with top-level `"error": str` (and typically `"content": "Encountered error in tool execution: ..."`):
     - Guard denial: `error` begins with `tool call denied by pre-tool hook: [ANTIGRAVITY <GUARD> BLOCKED]...`
     - Hook runner failure/timeout: `error` begins with `JSON hook "jsonhook__<plugin>_PreToolUse_..." ...`
     - Tool execution/argument errors: `error` begins with e.g. `target content not found in the file...`, `file does not exist...`, `declaring permissions: failed to parse...`.
   - Invalid tool calls emit `type: "GENERIC"`, `status: "INVALID"`, `error: "unknown tool..."` or `"invalid arguments..."`.

4. **`Stop` hook continuations:**
   - When `handle_stop_hook` (`issue_audit.py:434-437`) returns `{"decision": "continue", "reason": "[ANTIGRAVITY STOP GUARD]..."}`, Antigravity injects a `SYSTEM_MESSAGE` (`source: "SYSTEM"`, `status: "DONE"`) whose `content` contains `[ANTIGRAVITY STOP GUARD]`.

5. **`invoke_subagent` boundary:**
   - Outgoing call (`PLANNER_RESPONSE.tool_calls[]`): `{"name": "invoke_subagent", "args": {"Prompt": str, "Role": str, "TypeName": str, ...}}` (does not yet contain child `conversationId`).
   - Spawn confirmation (`GENERIC`, `source: "MODEL"`, `status: "DONE"`): `content` starts with:
     ```text
     Created the following subagent:
     {
       "conversationId": "<uuidv4>",
       "logAbsoluteUri": "file:///.../<uuidv4>/.system_generated/logs/transcript.jsonl",
       "workspaceUris": [...]
     }
     ```
     (Matches `issue_audit.py:57-59`.) The child's execution lives in `~/.gemini/antigravity/brain/<uuidv4>/.system_generated/logs/transcript.jsonl` (`issue_audit.py:84-86`).

---

## 4. Source Facts: Claude Code & Mixed-Tool Transcript Schema (`~/.claude/projects/`)

### 4.1 Directory & File Layout Conventions
- Root: `~/.claude/projects/<encoded-project-dir>/`.
- Top-level session log: `<session-uuid>.jsonl` (557 files observed).
- Subagent logs: `<session-uuid>/subagents/agent-<agent-id>.jsonl` (1,472 files observed; legacy flat `agent-<agent-id>.jsonl` also observed).
- **Directory encoding nuance:** `<encoded-project-dir>` replaces `/` (and punctuation such as `.`/`_`) with `-`, **but** inside a session `entry["cwd"]` can shift mid-session (e.g., entering a git worktree or subdirectory). Resolving a Claude Code session by globbing `~/.claude/projects/*/<session-uuid>.jsonl` (plus sibling `<session-uuid>/subagents/agent-*.jsonl`) is deterministic without needing fragile `cwd` re-encoding.

### 4.2 Structural Entry Shapes & Friction Markers
Across 32,325 sampled Claude Code JSONL lines:
- **Core structural keys:** `type` (`"user"`, `"assistant"`, `"system"`, `"api-request"`, `"api-request-blob"`, `"queue-operation"`, `"worktree-state"`, etc.), `subtype` (on `system` entries: `"stop_hook_summary"`, `"turn_duration"`, `"compact_boundary"`, `"local_command"`, `"permission_retry"`, `"away_summary"`), `uuid`, `parentUuid`, `sessionId`, `isSidechain`, `timestamp`, `cwd`, `gitBranch`.
- **Tool call / result pairing:**
  - `type == "assistant"` carries `message.content[]` blocks with `{"type": "tool_use", "id": str, "name": str, "input": dict}`.
  - `type == "user"` carries `message.content[]` blocks with `{"type": "tool_result", "tool_use_id": str, "content": str|list, "is_error": bool}` plus optional top-level `toolUseResult` (`dict` with keys like `stdout`, `stderr`, `interrupted`, `type`, `agentId`, `worktreePath`, or `str` error text).
- **Hook & permission denial markers (Claude Code native):**
  - `permissionDecision` (`dict` on `user` tool-result entries):
    - Hook rejection: `{"decision": "reject", "source": "hook", "reasonType": "hook", "reasonCode": "hook:PreToolUse"}` (60 observed) or without `reasonCode` (17 observed).
    - Classifier/mode rejection: `decision: "reject"`, `reasonType: "classifier"` / `"mode"`, `classifierCategory: str`.
  - `toolDenialKind` (`str`): `"permission-rule"`, `"automode-blocked"`, `"automode-unavailable"`.
  - `type == "system"`, `subtype == "stop_hook_summary"`: `hookCount: int`, `hookInfos: list`, `hookErrors: list`, `failedHookErrorIndexes: list`, `preventedContinuation: bool`, `stopReason: str`.
  - `tool_result.is_error == True` (`226` observed in sample) paired with `toolUseResult` string or `stderr`.

---

## 5. Recommendations (Not Yet Approved)

> [!NOTE]
> The items below synthesize architectural recommendations for parent Wayfinder map `#38` based on the primary-source facts above. They have not been approved or implemented.

### 5.1 Deterministic Transcript Location Without Parent Context Bloat
1. **Invoke a dedicated retro subagent** (per `AGENTS.md` token-efficient subagent pattern) that runs a local Python stdlib extractor (`ADR-0001` zero-dependency constraint) rather than reading raw JSONL lines into LLM context.
2. **Resolve the active Antigravity session path** in precedence order:
   - Explicit `--transcript-path` / hook `transcriptPath` if provided;
   - Active `conversationId` -> `~/.gemini/antigravity/brain/<cid>/.system_generated/logs/transcript_full.jsonl` (falling back to `transcript.jsonl` if absent);
   - Git commit trailer scan on `HEAD` / branch range (`merge-base..HEAD`) via `telemetry.extract_session_ids_from_text` (`Antigravity-Session-ID: <uuid>`).
3. **Discover child Antigravity subagent transcripts** by scanning the parent transcript for `GENERIC` entries containing `"Created the following subagent:"` (`issue_audit.py:57-59`) and extracting `conversationId` (validated against `_UUID4_RE`), bounded to depth 1-2 to avoid scanning unrelated sessions on disk.
4. **Resolve mixed-tool sessions** by calling `telemetry.extract_external_sessions_from_text` on branch/PR commit messages (`Claude-Session-ID:` / `External-Session-ID:`) and, for `"Claude Code"` sessions, globbing `~/.claude/projects/*/<sid>.jsonl` and `~/.claude/projects/*/<sid>/subagents/agent-*.jsonl`. If a session ID is not found locally (e.g., CI or another machine), skip gracefully and record it as uninspected.

### 5.2 Signal vs. Noise Discrimination
Prioritize high-confidence friction signals over normal development iteration:

| Signal Category | Antigravity Marker | Claude Code Marker | Noise Filter / Threshold |
| :--- | :--- | :--- | :--- |
| **Guard / PreToolUse denial** | `GENERIC` `status=="ERROR"`, `error` starts with `tool call denied by pre-tool hook:` or contains `[ANTIGRAVITY * BLOCKED]` | `permissionDecision.decision=="reject"` (`source=="hook"` or `reasonType=="classifier"`), or `toolDenialKind` | **Always capture** (1+ occurrence = policy/DX friction) |
| **Hook runner failure / timeout** | `GENERIC` `status=="ERROR"`, `error` starts with `JSON hook "jsonhook__"` | `stop_hook_summary` with non-empty `hookErrors` or `failedHookErrorIndexes` | **Always capture** (harness bug/latency) |
| **Stop guard loop** | `SYSTEM_MESSAGE` (`source=="SYSTEM"`) containing `[ANTIGRAVITY STOP GUARD]` | `stop_hook_summary` with `preventedContinuation==True` | **Always capture** (audit/completion friction) |
| **Repeated shell command failure** | `PLANNER_RESPONSE` (`run_command`) followed by `GENERIC` `Command exited with code <N>` (`N != 0`, check `transcript_full.jsonl`) | `tool_use` (`Bash`) paired with `tool_result` `is_error==True` | **Require >=2 failures** on same normalized command stem or `N in {126,127,128}` to filter normal TDD red-green runs and `grep`/`rg` exit-code-1 no-match |
| **Repeated edit/tool loop** | >=2 consecutive `GENERIC` `status=="ERROR"` on `edit_file`/`read_file` (`target content not found`, `file does not exist`) | >=2 consecutive `tool_result.is_error==True` on `Edit`/`Read` | **Require >=2 consecutive** or >=3 per session to filter single typos |
| **API / transport retries** | `ERROR_MESSAGE` (`source=="SYSTEM"`) `API error (attempt N)` | `api-request` retry metadata | Summarize as count/rate only (not actionable repo defect unless persistent) |

### 5.3 Pre-Mining Filtering & Privacy Redaction Pipeline
Before returning mined friction candidates to the retro subagent or persisting a local ledger:
1. **Drop non-friction entry types upfront:** Never forward `USER_INPUT`, `PLANNER_RESPONSE.thinking`, `PLANNER_RESPONSE.content`, file contents from `read_file`/`write_file`, or `Prompt` arguments from `invoke_subagent` into the candidate payload.
2. **Extract structural metadata + bounded sanitized snippets:** Keep only `tool_name`, `exit_code` / `error_prefix`, normalized command verb/subcommand (e.g., `git commit`, `pytest`, `gh pr merge` — stripping `-m "..."` bodies and URLs with query tokens), and a bounded (<=200 char) first-line error summary.
3. **Deterministic regex & path scrubbing prior to LLM handoff:**
   - Redact tokens/secrets (`ghp_`, `gho_`, `github_pat_`, `sk-`, `xox[baprs]-`, `AIza`, `Bearer <tok>`, `AKIA...`, high-entropy hex/base64 assignments like `TOKEN=...` / `KEY=...` / `PASSWORD=...`) -> `<REDACTED_SECRET>`.
   - Redact emails and URL userinfo (`https://user:pass@host`) -> `<REDACTED_EMAIL>` / `<REDACTED_URI_AUTH>`.
   - Relativize or placeholderize local filesystem paths (`~` / `$HOME` / repo root / worktree prefixes) -> `<HOME>/...` or `<REPO>/...`, and mask private `owner/repo` slugs outside the target repository -> `<EXTERNAL_REPO>`.
   - Truncate or omit `CommandLine` string literals beyond the command + flags so user-authored commit prose or ad-hoc data never leaks into candidate records.
