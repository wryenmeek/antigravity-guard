# PostToolUse session provenance: one module or several?

Status: design note for [#51](https://github.com/wryenmeek/antigravity-guard/issues/51), non-normative. Parent spec: [#43](https://github.com/wryenmeek/antigravity-guard/issues/43). Code read at `main` 7fe0e35 on 2026-12-28.

**Recommendation: do not build one session-state module.** Keep **Skill Receipts** where they are. Decode the hook payload in one place. Add one small module for the only new fact, touched issues. Do not record child agent IDs in the hook.

Words such as module, interface, depth, and seam follow the `codebase-design` vocabulary.

## What the code does today

| Step | Where | Fact |
| :--- | :--- | :--- |
| Read payload | `hooks.handle_post_tool_hook` | Converts a Claude payload to the Antigravity shape, but only to find a merge command and the working directory |
| Read payload again | `skill_receipts.capture_post_tool_skill_receipt` | Gets the **original** payload, detects the Harness again, and reads tool, arguments, and session ID again |
| Read payload, third copy | `issue_audit.handle_stop_hook` | Has its own session ID, working directory, and transcript lookup for `Stop` |
| Write | `skill_receipts.record_skill_receipt` | Repository state JSONL, `$PLUGIN_DATA` JSONL, and `SKILL_FOOTERS` in the git directory |
| Read back | `load_skill_receipts`, `collect_pending_footers` | Used by the commit gate in `PreToolUse` and by `verify-skills` / `verify` |

Three points matter for this decision:

1. **`Stop` does not read any state that `PostToolUse` writes.** `handle_stop_hook` uses the git log, the **Issue Audit Ledgers**, and the transcript. A "single session snapshot for `Stop`" has no reader today.
2. **`Stop` will probably not get one.** The 2026-12-13 alignment section in #43 says that `Stop` must stay offline and that `post --issue` does the GitHub update. #61 still says that `Stop` runs the sync. The real reader is then `post --issue`.
3. **An `invoke_subagent` receipt row has no child ID.** The row holds `typeName` and `role`. Child IDs come from the parent transcript, through `_extract_child_subagent_ids`.

## Which facts are new?

| Fact in #51 | Owner today | New capture needed? |
| :--- | :--- | :--- |
| Skill Receipt | `skill_receipts` | No |
| Active `issue_refinement_skills` | Not stored. It is the session's Skill Receipts that are also in the config list (#60) | No |
| Child agent IDs | The parent transcript. `telemetry._discover_child_sessions` reads it for `post --pr` | No, see below |
| Touched issues (`owner/repo#N`) | Nobody | **Yes** |

Child IDs are only needed to add child spend. Child spend needs the child's conversation database. Antigravity writes that database and the parent transcript under the same home directory, so both should be on the same machine. So `post --issue` can call the function that `post --pr` calls. A second copy in hook state could only disagree with it. For Claude Code, `claude_usage.read_claude_usage` already includes the child transcripts of the session.

This differs from [ADR-0007](../adr/0007-issue-telemetry-receipts.md) (proposed), from #61, and from the parent spec #43 (user story 7 and "Implementation Decisions"). All three say that `PostToolUse` records child IDs.

So a module for "all provenance" would own one new fact and wrap three facts that have an owner.

## Alternatives

### A. One module and one JSONL file for all event kinds

`session_state.record(event)` writes rows with a `kind`. `session_state.snapshot(session_id)` returns everything.

- For: one file format, one lock, one place to look.
- Against: the readers have different rules. The commit gate must fail closed, uses the rows of the session and its children with a time window as a fallback, and compares times with file times. A `verify-skills` run without a session ID, as in CI, uses all rows of the repository. Issue tracking must fail open and needs an exact session. One interface must then state both sets of rules, so it is wide and not deep.
- Against: `_append_jsonl_line` keeps only the newest 2000 rows after the file passes 1 MiB. In a shared file, other rows push Skill Receipts out. In a test on `main` code, one Skill Receipt was gone after about 6200 issue rows of 170 bytes. That is far away for one repository, but it makes Skill Receipt freshness depend on data that has nothing to do with it.
- Against: "pending in this turn" must be cleared, and a Skill Receipt must never be cleared.

### B. One front module, separate files behind it

`session_provenance` hides `skill_receipts` and the new issue file.

- For: `hooks` has one call.
- Against: deletion test. If you delete the front module, `hooks` makes two calls and nothing else changes. It only passes calls through.
- Against: `verify_skills`, `collect_pending_footers`, `issue_audit`, and `telemetry` still need `skill_receipts` directly.

### C. One payload decoder, separate stores (recommended)

`hooks` decodes the payload once into a `ToolEvent` and gives it to two recorders.

- The duplicated knowledge is the payload shape of each **Harness**. That moves behind one interface. It has two real adapters today, Antigravity and Claude Code, so the seam is real.
- Skill Receipt storage and freshness code do not change.
- Issue tracking can fail without an effect on Skill Receipts.

### D. No shared change; #61 adds its own payload reading

- For: smallest change now.
- Against: a third reader of tool, arguments, output, and session ID in `PostToolUse`. A payload change then needs the same fix in several places.

| | Shared payload knowledge | Freshness code changes | Skill Receipt risk | New interface |
| :--- | :--- | :--- | :--- | :--- |
| A | one place | yes | rotation, mixed rules | wide |
| B | one place | no | low | passes calls through |
| **C** | **one place** | **no** | **low** | **one decoder, one small store** |
| D | several places | no | low | none |

## Proposed interface

```python
# _hook_event.py - the only code that knows PostToolUse payload shapes
@dataclass(frozen=True)
class ToolEvent:
    claude: bool
    tool: str  # raw tool name; receipts store it unchanged
    args: dict[str, Any]
    session_id: str
    cwd: str | None  # not trusted yet; hooks still calls resolve_trusted_cwd
    transcript_path: str | None
    failed: bool  # True only when the Harness reports a failure
    output: str  # "" when the Harness gives no output


def decode_post_tool(payload: dict[str, Any], harness: str | None = None) -> ToolEvent: ...


# skill_receipts.py - the payload function stays, as a wrapper for existing callers and tests
def record_skill_event(event: ToolEvent, repo_root: Path) -> dict[str, Any] | None: ...


# session_issues.py - the one new fact
@dataclass(frozen=True)
class SessionIssues:
    touched: tuple[str, ...]  # all issues of the session, for shared_with
    pending: tuple[str, ...]  # touched after the last successful sync


def record_touched_issues(event: ToolEvent, gh_calls: list[GhCall], repo_root: Path) -> None: ...
def load_session_issues(session_id: str, repo_root: Path) -> SessionIssues: ...
def mark_synced(session_id: str, repo_root: Path, *, through: float) -> None: ...
```

`GhCall` is the `(group, action, args)` tuple that `hooks._gh_subcommand` returns. `hooks` passes it in, so `session_issues` does not import `hooks`.

`mark_synced` adds a row; it does not delete rows. `pending` is every touched issue with a later time than `through`. An issue that is touched during a sync stays pending.

## Prototype result

I built option C in a throwaway copy of the repository. It is not committed. No test file was changed.

- Hook and Skill Receipt tests (`test_hooks_enforcement_integration`, `test_hooks_claude_subprocess_integration`, `test_hooks_claude`, `test_skill_receipts`, `test_skill_receipts_rotation_race`, `test_issue_audit`, `test_hooks_and_worktree_fixes`): 83 passed.
- Full test suite: 701 passed, the same number as before.
- The first version failed `test_ast_complexity_ceiling_under_ten`: `handle_post_tool_hook` went from 8 to 13. The fix was to move the prune step and the recording step into two helpers.
- With a Claude payload, `gh issue create` and `gh issue edit` with an issue URL were recorded. The prototype did not handle `gh issue edit 12` with a plain number. `gh issue view` and `lint-issue` were not. After `mark_synced`, only a new edit was pending. The Skill Receipt file was not touched.
- With an Antigravity payload in the shape that the tests use, `gh issue create` recorded **nothing**, because that shape has no output field and the new issue number is only in the output.

## Migration path

Each step is one PR and leaves the tests green.

1. Add `_hook_event.py`. Make `capture_post_tool_skill_receipt` a wrapper around `decode_post_tool` and `record_skill_event`. No behavior change, no test change.
2. Decode once in `handle_post_tool_hook`. Move the prune step into a helper.
3. Capture one real Antigravity `PostToolUse` payload for `gh issue create`. Add it as a test fixture. If it has no output, #61 needs the transcript for new issues.
4. Correct #43, #61, and ADR-0007: state who runs the sync, and remove child ID capture. The body of #43 still describes the `Stop` sync that its own 2026-12-13 section cancels. The owner decides this.
5. Add `session_issues.py` with #61.
6. Optional: let `issue_audit.handle_stop_hook` use the decoder too. It reads standard input itself, so a second `Stop` step in `handle_stop_hook_cli` must read the input once and pass it as `stdin_text`.

For step 5, use `$PLUGIN_DATA` when configured, but write touched-issue state to its own file. Skill Receipts already write to and read from `$PLUGIN_DATA/skill-receipts.jsonl` (using `CLAUDE_PLUGIN_DATA` as the Claude Code fallback). What does not exist on `main` is the issue-specific store or a generic session-state storage module; sharing the directory does not require combining records or changing Skill Receipt storage. Repository state files are read from the active worktree and the primary checkout only. A `post --issue` run in the primary checkout would not see issues that a session touched from a linked worktree.

For the skill labels, call `load_skill_receipts(..., use_time_fallback=False)` with the parent ID and the child IDs from the transcript. The default can also return rows with another session ID, because it falls back to a time window when it looks for child agents. A label needs an exact match.

## What would make this recommendation wrong

- `Stop` or another hook gets a real need for Skill Receipts, children, and issues together, with one failure rule. Then option B gains depth.
- Conversation databases remain on a machine but transcripts are deleted. Then the hook must record child IDs.
- A third Harness arrives with payloads that `ToolEvent` cannot express without extra fields for that Harness.
- #43 introduces a generic storage module below both the Skill Receipt and issue recorders. That module could be useful; the existing `$PLUGIN_DATA` path alone is not that abstraction. The recorders stay separate.

## Not verified

- The real Antigravity `PostToolUse` payload. The tests and docs in this repository show no output field.
- A test for the real Claude `tool_response` of `Bash`. The live capture of 2026-12-10 in the [Claude Code port note](claude-code-port.md) shows `{stdout, stderr, interrupted, isImage, noOutputExpected}`, and the prototype reads `stdout`. The repository tests only `success`.
- Issue tools of an MCP server. The `PostToolUse` matchers in both hook manifests do not include them, so option C would not see them.
- No `infigraph` run. The callers come from text search and from reading the code.
