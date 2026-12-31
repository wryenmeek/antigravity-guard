# Contributing & Quality Control Standards

Quality, coding, and harness hook standards, architectural contracts, and release verification procedures for `antigravity-guard`. Consult [GLOSSARY.md](GLOSSARY.md) before introducing domain terms and [docs/adr/README.md](docs/adr/README.md) before altering architectural contracts.

---

## 1. Scope Boundary: Plugin Repo vs. Local Config

| Category | Owning Location | Examples |
| :--- | :--- | :--- |
| **Plugin Core & Engine** | `wryenmeek/antigravity-guard` | `src/antigravity_guard/*.py`, `pyproject.toml`, `action.yml` |
| **Legacy Compatibility Shims** | `src/antigravity_telemetry/` | Module alias + `antigravity-telemetry` console entrypoint |
| **Global Agent Rules** | `plugin/rules/AGENTS.md` | Commit receipts, skill receipts & issue audit gate, merge guards, worktree & push discipline, `ready-for-agent` governance, session cache & token efficiency |
| **Skill Definitions** | `plugin/skills/antigravity-guard/SKILL.md` | CLI subcommands and workflow usage |
| **Hook Manifests** | `plugin/hooks.json` (Antigravity), `hooks/hooks.json` (Claude Code) | `PreToolUse` and `PostToolUse` subscriptions in both; `Stop` is declared in the Claude manifest. `validate-plugin` checks version parity across `.claude-plugin/` and `plugin/` but only that `hooks/hooks.json` exists, so keep its matchers and timeouts in step with `plugin/hooks.json` by hand |
| **Local Config & State** | `~/.gemini/config/plugins/antigravity-guard/` | Installed plugin bundle synced via `antigravity-guard sync-plugin` |

> **Single Source of Truth Rule**: Commit changes in `wryenmeek/antigravity-guard`, merge to `main`, and run `antigravity-guard sync-plugin --clean-legacy` to install them. Treat `~/.gemini/config/plugins/antigravity-guard/` as generated output and do not edit it directly.

> **Documentation Rule**: A PR that adds a CLI command or option, an opt-in convention, or a new assumption about an external tool or skill also updates `README.md` and `docs/USER_GUIDE.md`, including [Assumptions, Prerequisites & What's Optional](docs/USER_GUIDE.md#assumptions-prerequisites--whats-optional).

---

## 2. Antigravity Harness Hook Architectural Contracts

1. **Validated Working Directory (`resolve_trusted_cwd`)**:
   - Resolve CWD hierarchically from `payload["cwd"]`, `payload["workspacePaths"][0]`, or `toolCall.args["Cwd"]`.
   - Pass `-C <cwd>` or `cwd=<cwd>` to `subprocess.run`; hooks do not call `os.chdir()`.
   - Reject empty, relative, newline/null-containing, and leading-`-` paths before passing to `git -C`.
2. **Commit Message Path-Traversal Protection**:
   - Resolve `git commit -F <path>` relative to the hook's validated working directory and enforce `is_relative_to` on it (a path outside that directory, even one inside the repository, is denied). Return an explicit deny for each escape and for each `OSError` raised while updating the message file. A message file that cannot be read falls back to the command line's own message.
3. **Complexity & Security Budget**:
   - Every function in `src/` MUST keep McCabe AST complexity `<= 10` (enforced automatically by `uv run --locked ruff check .` via `[tool.ruff.lint.mccabe]` in `pyproject.toml`, with `0` violations `>= 15` under `infigraph`).
   - `infigraph check` / `infigraph taint` must report `0` new security or taint findings in `src/antigravity_guard/`.
4. **Coverage & Dual-Tier Validation**:
   - `pytest --cov=antigravity_guard --cov-fail-under=90` across both `tests/unit/` and `tests/integration/` (real git worktrees, real SQLite protobuf DBs, and clean wheel builds).
   - Commands that write under the user's home directory (today `sync-plugin` and `discover-skills --link-missing`) are covered by the decoy-home sentinel harness in `tests/integration/test_decoy_home_sentinels.py`. It runs the real CLI with `HOME`, `USERPROFILE`, and `XDG_*` pointed at a temporary home seeded with unrelated sentinel files, then requires the expected target artifacts to exist and every path outside the command's permitted targets to keep its SHA-256 hash. Add a test there, with its permitted targets, when a command starts writing under the home directory. `doctor` is covered too, with no permitted target. The harness proves which paths inside the decoy home changed; it is not a filesystem sandbox.
5. **Issue Closure & Plugin Sync Discipline**:
   - PRs closing issues (`Closes #<N>`) must include an Issue Audit Ledger (`.infigraph/reviews/issue_<N>_audit.json`) in Verified Complete (`VERIFIED_COMPLETE`) Audit Phase corroborated by an `invoke_subagent` review, plus fresh Skill Receipts and Commit Receipt `validated-by:` trailers for all rules in `.github/required-skills.json`.
   - After merging to `main`, run `uv run antigravity-guard sync-plugin` and `uv tool install --force .` so local Antigravity and global CLI binaries stay in sync.
   - Version parity is checked at runtime: `validate-plugin`, `sync-plugin`, and the `PreToolUse`/`PostToolUse` hooks warn on stderr (never blocking) when `~/.gemini/config/plugins/antigravity-guard/plugin.json` and the running CLI report different versions. Keep that check local-file-only and non-blocking (ADR-0001, ADR-0005).
   - Content parity is checked only by `validate-plugin`, `sync-plugin`, and `doctor` (when run in, or from, an `antigravity-guard` checkout). They warn when the versions match but the installed bundle's SHA-256 content hash (`plugin_sync.plugin_content_hash`) differs from the repository's `plugin/`. The warning is expected on a branch that changes `plugin/`; sync after the merge, not from the branch. Never call this check from a hook: it reads the whole bundle, and `tests/unit/test_plugin_content_drift.py` fails if `hook-pre-tool` or `hook-post-tool` lists or reads any bundle file other than the installed `plugin.json`.
6. **Dependency & Schema Drift**:
   - `doctor` (`src/antigravity_guard/doctor.py`) checks one machine. Keep it read-only, give every subprocess a time limit, and never print command output, session data, or a home path. Only `cli.py` and `drift_watch.py` may import it (ADR-0005).
   - When you read a new `gh --json` field, add it to `GH_JSON_FIELDS`; a test compares that table with the calls in `src/`. When `verify` reads a new GraphQL field, add it to `GRAPHQL_FIELDS`.
   - `.github/workflows/dependency-drift-watch.yml` runs `src/antigravity_guard/drift_watch.py` each Monday and on demand. It checks `gh`, the GraphQL fields, the REST endpoints for `blocked_by` and `sub_issues`, and the locked `ruff`, `ty`, and `actionlint` through the current `uv`. On drift it opens one tracking issue, or rewrites the body of the issue that it opened before (found by a marker comment in the body and the `github-actions[bot]` author), so put notes in comments. It does not reopen an issue that you closed until the findings change. A run fails, without an issue, when a check could not run.
   - To try the watch without writing an issue, run `PYTHONPATH=src python3 -m antigravity_guard.drift_watch --repo wryenmeek/antigravity-guard`. Only the workflow passes `--update-issue`.

---

## 3. Local Development & Release Workflow

Configure local hooks and run the full quality gate before pushing ([Husky v9 repositories](README.md#husky-v9-repositories) wire the hook through `.husky/commit-msg` instead):

```bash
git config core.hooksPath .githooks
uv sync --locked --dev
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked ty check
uv run --locked actionlint
uv run --locked pytest -q --cov=antigravity_guard --cov-fail-under=90
uv run --locked antigravity-guard validate-plugin --strict   # add --skip-agy if the agy CLI is not installed
```

`pytest` also runs `tests/unit/test_cli_doc_parity.py`, which compares every public `build_parser()` subcommand and option with the usage lines in README.md's `## CLI Reference` and in `plugin/skills/antigravity-guard/SKILL.md`. When you add, rename, or remove a command or option, update both usage blocks in the same change; the failure lists each undocumented or stale entry by surface. Only the harness hook handlers (`hook-pre-tool`, `hook-post-tool`, `hook-stop`) are exempt.

The repository's `.githooks/commit-msg` accepts a native `Antigravity-Session-ID:` Commit Receipt or an explicit `Claude-Session-ID: <id>` / `External-Session-ID: <id> (Tool)` External Session Attestation. External IDs contain 4–128 ASCII letters, digits, dots, underscores, or hyphens; the parenthesized tool label is optional. Put the actual authoring session ID in the final Git trailer block. External attestations are preserved as written, without injecting a native ID, even when `ANTIGRAVITY_SESSION_ID` is set; that variable still supplies native provenance when no accepted trailer is present. Conventional Commits validation remains required.

External Session Attestations declare provenance; the hook does not independently authenticate the session or account for external token spend. They do not waive Skill Receipt freshness, issue audits, or the [PR telemetry `post` / `verify` workflow](README.md#mixed-tool-telemetry--operational-gotchas).

Release tags (`vX.Y.Z`) automatically verify version parity (`pyproject.toml` == `plugin/plugin.json` == tag), run CI checks, build wheels/sdists, publish the GitHub Release, and advance floating `v1`/`v2` compatibility tags.

## Review Guidelines

- **Test Naming Consistency:** Flag negative assertions (e.g. `assert not ok`) inside positively named test functions (`test_*_passes_*`); move them to a negative test or rename the function.
