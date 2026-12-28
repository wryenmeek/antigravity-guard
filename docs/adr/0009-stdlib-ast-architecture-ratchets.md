---
status: proposed
---

# Stdlib AST Architecture Ratchets and Single-Owner Internal Seams

To prevent autonomous agents from copying adjacent anti-patterns when modifying a single module, cross-cutting safety invariants (raw `git` subprocess execution, duplicate `_run_git` / `_clean_env` / `_cli_mod` helpers, duplicate transcript UUID extraction, and newly added direct test calls to private `._*` helpers) will be owned by dedicated internal modules (`_git.py`, `_transcripts.py`) and enforced by a stdlib `ast` test suite inside `tests/unit/` using shrinking allowlists where legacy callers remain.

## Considered Options

- **Documentation & agent rules only**: Rejected because agents inspecting a single source file copy the nearest helper rather than reading external rule files.
- **Third-party import/architecture linters or custom Ruff plugins**: Rejected to preserve zero extra dev/plugin packaging complexity and keep all architecture rules inspectable and runnable inside `pytest`.

## Consequences

- Violation messages in the AST test suite must name the exact canonical internal module and function to use instead (for example, `antigravity_guard._git.run_git`).
- Allowlists for pre-existing legacy sites (such as `_cli_mod` before `#55` or legacy private-helper tests) can only shrink, never grow, on subsequent pull requests.
- A single-owner seam is one canonical helper that every call site must route through. #183 added these seams; the ratchet functions in `tests/unit/test_architecture_invariants.py` are the source of truth for the exact patterns, and the baselines follow the shrink-only rule above:
  - Commit-message join: only `telemetry.commit_message_text` may join `messageHeadline` and `messageBody` (`find_commit_message_join_violations`).
  - Untrusted-data framing: the wording lives only in `workflows._untrusted_note` (`find_untrusted_wording_violations`).
  - `verify_issue_audits` calls: use `closing_text=` (never `commit_msg=`), pass everything after `cwd` by keyword, and give `mode` as a string literal or the CLI's `args.mode` (`find_verify_issue_audits_call_violations`).
  - Subprocess JSON: `json.loads` of subprocess stdout stays in `github.py` and `workflows.py`; `issue_lint.py` is the one exempt legacy file (`find_gh_json_violations`). Indirect forms such as `out = p.stdout; json.loads(out)` are not detected.
  - Bundled Workflow arguments: every `args` key a `workflow.py` reads must be declared in its sibling `workflow.json`, and scripts embed issue comments through `wf.issue_comments_block` / `wf.issue_context_block` (`find_workflow_arg_violations`, `find_ad_hoc_comment_format_violations`).
  - Private-helper test calls: a per-file baseline of direct calls to `antigravity_guard` `_x` helpers (`find_private_helper_test_violations`).
- `0008` remains reserved for `#79`'s product feedback flywheel ADR.
