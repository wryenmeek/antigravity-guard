# Multi-Harness Extension Research: Antigravity, Claude Code & GitHub Copilot CLI

Consolidated findings on extending [`antigravity-guard`](../../README.md) across **Antigravity**, **Claude Code**, and **GitHub Copilot CLI**.

---

## 1. Architecture Reality: Why the Harnesses Differ (SDK vs. CLI)

Roughly **80% of runtime differences come from the underlying agent engine/SDK**, not just the CLI wrapper:

| Layer | What Lives Here | Examples |
| :--- | :--- | :--- |
| **Engine / SDK** *(shared across CLI, CI, & embedded apps)* | Hook lifecycle events, JSON stdin/stdout schemas, tool names, permission precedence, session/transcript storage | **Claude Code & Claude Agent SDK** share the `claude` binary (`PreToolUse`, `snake_case`, `Bash`/`Read`/`Edit`/`Agent`, `hooks → deny → ask → mode → allow`).<br>**Copilot CLI & `github/copilot-sdk`** share the JSON-RPC runtime (`preToolUse`/`agentStop`, `camelCase`, `permissionDecision`/`modifiedArgs`, `~/.copilot/session-state/`).<br>**Antigravity** uses its own runtime (`toolCall`, `CommandLine`/`AbsolutePath`, `overwrite`, protobuf SQLite DBs in `~/.gemini/antigravity/conversations/*.db`). |
| **CLI / Surface Wrapper** | Config file locations, plugin manifests, sandboxing, interactive vs. headless constraints | `~/.copilot/hooks/` vs `.claude/settings.json` vs `~/.gemini/config/plugins/`; Copilot `/sandbox`; Copilot `prompt` hooks disabled in `-p`/cloud mode; programmatic SDK hooks (`modifiedPrompt`) dropped in shell/HTTP config hooks. |

**Key takeaway:** Because wire formats and tool vocabularies are baked into each vendor's SDK/engine, **declarative config projection alone cannot bridge `PreToolUse`/`PostToolUse`**. You need a thin runtime adapter (`detect → normalize → translate`), and one adapter per vendor covers both that vendor's CLI and its SDK/CI surfaces.

---

## 2. Extending `antigravity-guard` to GitHub Copilot CLI

Because `antigravity-guard`'s core governance logic (git command parsing, skill receipt verification, issue audit ledgers, PR GraphQL checks, and `lint-issue`) is already harness-agnostic Python, extending to Copilot CLI requires **4 MVP adapter layers** and **2 optional parity layers**:

### Required for MVP

1. **Hook Schema & Payload Adapter ([`hooks.py`](../../src/antigravity_guard/hooks.py), [`plugin/hooks.json`](../../plugin/hooks.json))**
   * **Config format:** Copilot CLI requires `{"version": 1, "hooks": { "preToolUse": [{ "type": "command", "bash": "...", "powershell": "..." }] }}` (or PascalCase `PreToolUse` / `PostToolUse` / `Stop` for VS Code/Claude-compatible `snake_case` payloads).
   * **Input normalization in [`_evaluate_pre_tool_payload`](../../src/antigravity_guard/hooks.py#L417-L443) & [`handle_post_tool_hook`](../../src/antigravity_guard/hooks.py#L457-L491):**
     * Map `bash`/`powershell` (`Bash`) $\to$ `run_command`, `view` (`Read`) $\to$ `read_file`, `task` (`Agent`) $\to$ `invoke_subagent`.
     * Read `toolName`/`tool_name`, `toolArgs`/`tool_input`, `sessionId`/`session_id`, and `command`/`cwd`/`path` instead of `toolCall.name`, `toolCall.args`, `conversationId`, `CommandLine`/`Cwd`/`AbsolutePath`.
   * **Output translation:**
     * `preToolUse`: Emit `{"permissionDecision": "allow" | "deny", "permissionDecisionReason": "...", "modifiedArgs": {...}}` instead of `decision`/`reason`/`overwrite`. Note that Copilot CLI command hooks fail **closed** on non-zero exit (including exit `2`) and fail **open** on timeout.
     * `agentStop` / `Stop`: Emit `{"decision": "block", ...}` when forcing continuation.

2. **Skill Receipts & Discovery ([`skill_receipts.py`](../../src/antigravity_guard/skill_receipts.py), [`skill_discovery.py`](../../src/antigravity_guard/skill_discovery.py))**
   * Update [`_extract_receipt_event`](../../src/antigravity_guard/skill_receipts.py#L126-L139) and [`extract_skill_from_read`](../../src/antigravity_guard/skill_receipts.py#L87-L106) for `view`/`Read` (`path` / `file_path`) and `task`/`Agent` (or `subagentStart`/`subagentStop`, noting Copilot's built-in `general-purpose` agent does not emit subagent hooks).
   * Add `~/.copilot/skills` (or `$COPILOT_HOME/skills`) and Copilot plugin directories to [`_is_allowed_skill_file`](../../src/antigravity_guard/skill_receipts.py#L75-L84) and [`_skill_roots`](../../src/antigravity_guard/skill_discovery.py#L26-L43).
   * Check `$COPILOT_PLUGIN_DATA` alongside `$PLUGIN_DATA` in [`record_skill_receipt`](../../src/antigravity_guard/skill_receipts.py#L165-L198) and [`load_skill_receipts`](../../src/antigravity_guard/skill_receipts.py#L242-L260).

3. **Plugin Packaging & Local Sync ([`plugin_sync.py`](../../src/antigravity_guard/plugin_sync.py))**
   * [`sync_plugin_local`](../../src/antigravity_guard/plugin_sync.py#L105-L143) currently targets `~/.gemini/config/plugins/antigravity-guard/` and [`validate_plugin_bundle`](../../src/antigravity_guard/plugin_sync.py#L66-L92) invokes `agy plugin validate --strict`.
   * Add a `--target copilot` (or dual-sync) path that installs hooks to `~/.copilot/hooks/antigravity-guard.json` (or builds a `.github/plugin/plugin.json` + `hooks/hooks.json` + `skills/` bundle for `copilot plugin install`).
   * Account for Copilot CLI `/sandbox` filesystem policies so `antigravity-guard`, `git`, and `gh` remain accessible inside sandboxed sessions.

4. **Commit Provenance ([`hooks.py`](../../src/antigravity_guard/hooks.py), [`telemetry.py`](../../src/antigravity_guard/telemetry.py))**
   * Emit `External-Session-ID: <sessionId> (copilot-cli)` in [`_collect_commit_trailers`](../../src/antigravity_guard/hooks.py#L246-L256)—already recognized by `_EXTERNAL_SESSION_RE` in [`telemetry.py`](../../src/antigravity_guard/telemetry.py#L23-L26) for 100% PR session provenance.

### Optional for Full Parity

5. **Token-Spend Telemetry ([`telemetry.py`](../../src/antigravity_guard/telemetry.py))**
   * [`get_session_telemetry`](../../src/antigravity_guard/telemetry.py#L137-L150) reads Antigravity protobuf SQLite DBs. Full token parity requires a parser for `~/.copilot/session-state/{session-id}/` (or OpenTelemetry traces).
6. **Subagent Transcript Verification ([`issue_audit.py`](../../src/antigravity_guard/issue_audit.py))**
   * [`_verify_subagent_transcript`](../../src/antigravity_guard/issue_audit.py#L79-L90) hardcodes `~/.gemini/antigravity/brain/<uuid>/.system_generated/logs/transcript.jsonl` and `invoke_subagent`. Strict audit verification in Copilot CLI would need a `~/.copilot/session-state/` transcript locator or `subagentStop` receipt corroboration.

---

## 3. How Other Multi-Harness Projects Approach This

### Reference Projects

| Project | Scope | Approach |
| :--- | :--- | :--- |
| **[`crewrig/crewrig`](https://github.com/crewrig/crewrig/blob/main/DEVELOPMENT.md)** | Antigravity CLI, Gemini CLI, Claude Code, Copilot CLI | Single neutral `extension.json` + `CONTEXT.md` + `AGENT.md` + `hooks/`; renders target-specific trees and tracks unmapped features in `accepted-gaps.json`. |
| **[`mksglu/context-mode`](https://github.com/mksglu/context-mode)** | 11 agents (Claude Code, Copilot CLI, Gemini CLI, Antigravity, Codex, etc.) | Shared core + `setup --agents <target>` / `doctor` CLI distributing via plugin package, hook file, or in-process plugin depending on agent. |
| **[SigmaShake (`ssg`)](https://docs.sigmashake.com/adapters)** | Claude Code, Antigravity, Copilot CLI, Codex, Cursor, OpenCode | Explicit `ClientAdapter` interface (`detect`, `parseInput`, `formatOutput`, `toolCapability`, `install`) mapping all wire formats to one internal `ToolCall`. |
| **[Forkit (`forkit-cli`)](https://forkit-mcp.com/blog/coding-agent-hooks-compared)** | Claude Code, Copilot CLI, Gemini CLI, Codex, Cursor, Devin | Single hook binary that detects the calling agent, normalizes payload, and translates responses; skips `.claude/` hook path when native hook is active. |
| **[`sentry/dotagents`](https://mcpservers.org/agent-skills/sentry/dotagents)** | Claude Code, Cursor, Codex, Copilot | Declarative `agents.toml` projecting skills, subagents, plugins, MCP servers, and hooks. |
| **[`dyoshikawa/rulesync`](https://github.com/dyoshikawa/rulesync)**, **[`intellectronica/ruler`](https://github.com/intellectronica/ruler)**, **[`AgentsMesh`](https://samplexbro.github.io/agentsmesh/)** | 20+ coding tools (rules/instructions/MCP) | Canonical `.rulesync/` / `.ruler/` / `.agentsmesh/` source compiled to `CLAUDE.md`, `.github/copilot-instructions.md`, `GEMINI.md`, `AGENTS.md`, with CI drift checks (`agentsmesh check`). |

### Critical Cross-Harness Gotcha
* **Double-firing on `.claude/settings.json`:** Copilot CLI (plus Cursor and Devin) automatically reads `.claude/settings.json` and `.claude/settings.local.json`. If a repo has both `.claude/settings.json` and `.github/hooks/*.json` (or `~/.copilot/hooks/*.json`), Copilot CLI will fire both hooks and can misattribute itself as Claude Code unless the hook detects the runtime caller first or deduplicates.

---

## 4. Hooks & MCP Tools Across Harnesses

| Harness | Can a hook directly invoke an MCP tool? | Can hooks *intercept* MCP tool calls? |
| :--- | :--- | :--- |
| **Claude Code** *(v2.1.118+)* | **Yes** — native `type: "mcp_tool"` hook calls a running MCP server over RPC (`server`, `tool`, `input` with `${field.path}`). | **Yes** (`PreToolUse`/`PostToolUse` on `mcp__<server>__<tool>`). |
| **GitHub Copilot CLI** | **No** — supports `command`, `http`, and `prompt` (`sessionStart` only). | **Yes** (`preToolUse`/`postToolUse` on MCP `toolName`). |
| **Antigravity** | **No** — supports `command` hooks only. | **Yes** (`PreToolUse`/`PostToolUse`). |

**Portable workaround:** Keep business logic in a shared library/CLI invoked by `command` hooks (as `antigravity-guard` already does), use `http` hooks to hit a local/remote service where supported, or inject `additionalContext` / `Stop` block reasons to instruct the model to invoke an MCP tool on the next turn.
