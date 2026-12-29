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
- A **Single-Owner Seam** (see `GLOSSARY.md`) is one canonical helper that every call site must route through. #183 added seven: commit-message join, untrusted-data framing, `verify_issue_audits` call shape, subprocess JSON parsing, Bundled Workflow `args` keys, issue-comment blocks, and private-helper test calls. #97 added transcript parsing: `_transcripts.py` alone owns the UUIDv4 patterns and the rules that decide which transcript entries prove a child agent. The finders live in `tests/unit/architecture_ratchets.py` (known limits in its docstring); `tests/unit/test_architecture_invariants.py` asserts each one against the real tree and a synthetic one. Their budgets follow the shrink-only rule above.
- `0008` remains reserved for `#79`'s product feedback flywheel ADR.
