# Antigravity Guard — User Guide

**Antigravity Guard** is a lightweight safety net and accountability layer for repositories where AI coding agents (and humans) open PRs, close issues, and ship code.

Instead of trusting an agent's summary that *"tests passed and everything was reviewed,"* Antigravity Guard gives you **verifiable proof** at every stage—without getting in your way when a repository hasn't opted in.

---

## The Problem It Solves

When AI agents work autonomously across branches, worktrees, and pull requests, five things commonly go wrong:

1. **Agents skip checks when under pressure** — running `git commit --no-verify`, pushing directly to `main`, or merging from inside a temporary linked worktree.
2. **Reviews are claimed, not performed** — an agent says it followed your coding or security checklist, with no way to verify it actually read and applied those instructions after its last edit.
3. **Token spend is invisible** — you don't know how many tokens a PR consumed, whether prompt caching actually worked, or which AI sessions authored which commits.
4. **Issues are half-baked before coding starts** — agents pick up `ready-for-agent` issues that secretly require human approvals, have circular blockers, or omit documentation/testing criteria.
5. **Issues are closed prematurely** — a PR says `Closes #42`, even though some acceptance criteria were skipped or review findings were left unresolved.

Antigravity Guard solves all five automatically.

---

## What You Get (and Why It's Valuable)

### 1. Real Token Spend & Session Provenance on Every PR
Every pull request gets an automated telemetry report posted as a PR comment, calculated directly from Antigravity's local conversation databases—not estimates.

- **True billed-cost math:** Accounts for Antigravity's 75% cached prompt discount (`Uncached + 0.25 * Cached + Output`) and shows your cache hit percentage.
- **100% commit accountability:** Every commit carries an `Antigravity-Session-ID:` (or `Claude-Session-ID:` / `External-Session-ID:` for mixed-tool teams). Before a PR can merge, `antigravity-guard verify` confirms every commit's session is accounted for and all review threads are resolved.
- **One report per head commit:** Running `post` again without new commits does nothing. Use `--force` to refresh the token counts.
- **Refresh after a rebase:** A rebase or force-push can add commits from a new session. Run `antigravity-guard post --pr <N>` again after the push, or the merge guard denies the merge.
- **No red check on a brand-new PR (opt-in):** CI runs before anyone can post the report, so a new PR used to fail the guard first. With `--pending-when-missing-report` (Action input `pending-when-missing-report`, requires `post-status`), the Pre-Merge Guard status stays **pending** until the report is posted, then turns green. An incomplete report, unresolved threads, a failed audit gate, or a status that cannot be posted still fail. See the [README](../README.md#pending-status-for-a-missing-telemetry-report-opt-in).

### 2. Proof That Required Skills & Reviews Actually Ran
Instead of hoping an agent followed your team's standards, `.github/required-skills.json` lets you declare which skills apply to which files (for example, `ce-code-review` on `src/**/*.py` or `ce-doc-review` on `*.md`).

- **Tamper-resistant receipts:** Whenever an agent reads a `SKILL.md` or delegates a review to a subagent, a receipt is recorded automatically. If code is edited *after* a review, the old receipt becomes stale so the agent must re-verify the final diff.
- **Zero-guesswork setup:** `discover-skills --link-missing` finds skills across all your local folders and symlinks missing dependencies; `init-skills --auto` inspects your repository's files and generates a tailored `.github/required-skills.json` for you.
- **Rules a PR cannot quietly weaken (opt-in):** With `--trusted-base-ref origin/main` (Action input `trusted-base-ref`), a PR that downgrades, removes, or re-scopes a base-branch `"gate"` rule, or deletes `.github/required-skills.json`, still needs fresh receipts for that base rule on the files it changes. The ref and the merge base must be fetched (`fetch-depth: 0`); otherwise the check fails instead of passing. See the [README](../README.md#trusted-base-enforcement-gates-opt-in).
- **Track drift over time:** `audit-skills` tells you which rules are actually being followed, flags dead globs or missing skills, and shows when an `advisory` rule is mature enough (`PROMOTION_READY`) to become a blocking `gate`.

### 3. Catch Bad Issues Before an Agent Wastes Tokens (`lint-issue`)
Running `antigravity-guard lint-issue` before labeling an issue `ready-for-agent` catches structural problems early—whether for one issue (`--issue 23`) or an entire backlog in parallel (`--all-ready`, `--issues 10..25`):

- **Detects human-only work:** Flags `ready-for-agent` issues that mention manual curation, private uploads, or paid approvals (suggesting `ready-for-human`, or `<!-- lint-issue: allow-hitl -->` if intentional).
- **Keeps dependency graphs honest:** Cross-checks `## Blocked by` links in the issue text against GitHub's native `blocked_by` edges and catches dependency cycles.
- **Checks completeness:** Verifies blast-radius notes, documentation criteria, and parity between `### Skill Review Criteria` and `## Acceptance Criteria`. With `--strict`, also fails closed if `## Acceptance Criteria` lacks `- [ ]` checklist items or if no required skills match and no `### Skill Review Criteria` section is present (catching unsliced specs before `ready-for-agent`).

### 4. Confidence That Closed Issues Are Truly Complete (`verify-issue`)
When a PR or commit closes an issue (`Closes|Fixes|Resolves #N` and their `close`/`fix`/`resolve` variants, in a commit message or the PR description), Antigravity Guard checks `.infigraph/reviews/issue_<N>_audit.json` to verify:
- An independent subagent review actually ran and corroborated the result.
- Every finding was adjudicated and resolved.
- Every acceptance criterion is marked `IMPLEMENTED`. When a criterion names an `artifact`, that file must exist inside the repository, and its `artifact_sha256` and `symbols` (when given) must still match; an `IMPLEMENTED` criterion with no `artifact` is rejected.

### 5. Safer Git & Worktree Habits Out of the Box
Even in repositories with **no** extra configuration files, installing the Antigravity Guard plugin gives you immediate protection:
- Blocks `git commit --no-verify` (`-n`).
- Blocks direct `git push` to `main` or `master`.
- Blocks `gh pr create` when its body closes an issue (`Closes #N`) that a commit on the base branch already closes, so an agent does not open a duplicate PR.
- Blocks `git merge` / `gh pr merge` from inside any linked git worktree (while still allowing `git merge --abort`).
- Cleans up clean local branches that are merged into the default branch or whose upstream is gone, plus unlocked worktrees, in one command (`antigravity-guard prune`; also run automatically after a merge command). Branches whose upstream is gone are deleted with `git branch -D` without a merge check, which fits squash-merged pull requests, and untracked `VERIFIED_COMPLETE` issue audit ledgers are removed. It skips the main and invoking worktrees' checked-out branches, dirty/staged/untracked checkouts, locked worktrees, and worktrees with unreadable status.

---

## Adopt at Your Own Pace

You don't have to turn everything on at once:

| Level | Setup | What You Get Immediately |
| :--- | :--- | :--- |
| **1. Baseline Safety** | Install CLI + `sync-plugin` + GitHub Action | Commit session receipts, `--no-verify` / `main` / linked-worktree merge protection, and PR token spend + provenance gates. |
| **2. Observe Without Blocking** | Run `discover-skills --link-missing` and `init-skills --auto` | See which skills are used across your codebase (`audit-skills`), without blocking commits (`"enforcement": "advisory"`). |
| **3. Full Governance** | Promote proven rules to `"gate"`, enable `verify-skill-receipts` & `verify-issue-audits`, run `lint-issue --all-ready --strict` | Full enforcement: ready issues, fresh skill reviews, verified issue closures, and clean PR merges. |

---

## Assumptions, Prerequisites & What's Optional

Antigravity Guard is designed to work out of the box with minimal setup, but it does make specific assumptions about your tools, local directory layout, and repository conventions:

### 1. External Tools
| Tool / Service | Required For | Optional? | Notes |
| :--- | :--- | :--- | :--- |
| **`git`** | All local hooks, receipts, worktree pruning | Required | Needs `git` on `PATH`. |
| **`gh` (GitHub CLI)** | `post`, `verify`, `lint-issue` (`--issue` / `--issues` / `--all-ready`) | Required for GitHub features | Must be authenticated (`gh auth status`) with repo + `blocked_by` API access. Local-only commands (`verify-skills`, `audit-skills`, `discover-skills`, `lint-issue --file`) work without `gh`. |
| **`ruff`** | Automatic `ruff format --check .` pre-check in `issue-implement` for Python changes | **Optional** | Runs only when the target repository configures ruff and already passes the check. Uses the ruff in the worktree's `.venv`, or the one pinned in `uv.lock` through `uv run`, or else `ruff` on `PATH`; without any of them, the check is skipped. |
| **`infigraph`** | Blast-radius analysis (`index`, `file-deps`, `impact`) referenced in `AGENTS.md` | **Optional** | `antigravity-guard` **never shells out to `infigraph`**. `.infigraph/` is simply the directory convention used to store `reviews/issue_<N>_audit.json` ledgers and opt repos into `lint-issue`. Without `infigraph`, you still write blast-radius notes in issues and `.infigraph/reviews/issue_<N>_audit.json` when closing issues (`Closes #N`). |

### 2. Local Antigravity State & Skill Roots
- **Conversation DBs & Transcripts:** `post` reads token/cache telemetry from `~/.gemini/antigravity/conversations/*.db` and the matching `antigravity-ide` and `antigravity-cli` directories (while `verify` validates the posted PR receipt against commit trailers, so CI needs no local DBs). `verify-issue` checks `~/.gemini/antigravity/brain/<session-id>/.system_generated/logs/transcript.jsonl` to corroborate subagent reviews (pass `--no-verify-transcripts` in CI).
- **Plugin State:** `PostToolUse` writes receipts to `.github/hooks/state/skill-receipts.jsonl`, `$PLUGIN_DATA/skill-receipts.jsonl` (Claude Code: `$CLAUDE_PLUGIN_DATA`), and `SKILL_FOOTERS` inside the repository's git directory. In linked worktrees, receipts are checked across both the active worktree and primary checkout, and `SKILL_FOOTERS` are read from both the worktree and common git directories.
- **Installed Plugin Version Parity:** `validate-plugin`, `sync-plugin`, and the `PreToolUse`/`PostToolUse` hooks compare the `version` in `~/.gemini/config/plugins/antigravity-guard/plugin.json` with the running CLI. On a mismatch they print one stderr warning that names the fix (`antigravity-guard sync-plugin --clean-legacy` when the plugin is older, `uv tool install --force .` when the CLI is older) and carry on: the check reads one local file, makes no network call, never changes a hook decision, and stays silent when the versions match or no plugin is installed.
- **Skill Discovery Roots (`discover-skills`):** Scans `~/.gemini/config/skills/`, `~/.gemini/config/plugins/*/skills/`, `~/.gemini/antigravity/builtin/skills/`, `~/.agents/skills/`, `~/.claude/skills/`, `~/.claude/plugins/cache/*/*/*/skills/`, and repo-local `.github/skills/`, `.claude/skills/`, and `skills/`.

### 3. Repository & Git Workflow Conventions
- **Protected branches:** Direct pushes to `main` and `master` are blocked by `PreToolUse`.
- **Worktrees:** `git merge` and `gh pr merge` are blocked from inside any linked git worktree (`.worktrees/`, `.claude/worktrees/`, …), except `git merge --abort`.
- **Commit trailers:** Commits are expected to carry `Antigravity-Session-ID: <uuid>` (or `Claude-Session-ID:` / `External-Session-ID:` for external tools), plus `validated-by:` footers when skills were reviewed.
- **Issue closure & triage conventions:** `Closes|Fixes|Resolves #<N>` (and the `close[sd]`/`fix(e[sd])`/`resolve[sd]` forms, in a commit message or the PR body) triggers `.infigraph/reviews/issue_<N>_audit.json` validation. `lint-issue` and `AGENTS.md` are designed to pair with Matt Pocock's triage & engineering skills (configured per-repo via `/setup-matt-pocock-skills`): they assume the default triage label vocabulary (`ready-for-agent`, `ready-for-human`), GitHub Issues via `gh`, single-context domain docs (`GLOSSARY.md`, `docs/adr/`), and `## Blocked by` and `## Acceptance Criteria` headings (as produced by Pocock's `to-tickets`). `### Skill Review Criteria` is this repo's own convention, not a Pocock heading. Note that `lint-issue` currently checks the default `ready-for-agent` / `ready-for-human` label strings directly rather than reading custom label mappings from `docs/agents/triage-labels.md`, and `/setup-matt-pocock-skills` itself is optional if your repo already uses those default labels.

### 4. Always-On vs. Opt-In Boundaries
- **Always-on (with plugin/action):** `--no-verify` block, `main`/`master` push block, linked-worktree merge block, duplicate-PR block, session ID trailers, and PR telemetry.
- **Opt-in per repository:**
  - `verify-skills` & `audit-skills` activate only when `.github/required-skills.json` exists. With `--trusted-base-ref`, `verify-skills` also activates when only the base ref has the file.
  - The pending Pre-Merge Guard status for a missing Telemetry Report activates only with `--pending-when-missing-report` together with `--post-status`; without it, a missing report fails `verify`.
  - `lint-issue` activates only when `.github/required-skills.json` or `.infigraph/` exists.
  - `issue-implement` runs a worktree setup command only when the target repository has an `install` entry in `.agents/environment.json` (see [Bundled Workflows](#bundled-workflows-in-both-harnesses)).
  - `verify-issue` activates when a commit message or PR body closes an issue (`Closes #N` or another closing keyword) or when an active `.infigraph/reviews/issue_<N>_audit.json` ledger is present.

---

## Claude Code: install, scope, and recovery

> **Development milestone.** Baseline Safety for Claude Code is implemented and tested in-process and through the CLI as a subprocess. It is not yet certified across every Claude Code release; see the evidence record in [docs/analysis/claude-code-port.md](analysis/claude-code-port.md#plugin-path-evidence-issue-64).

**Install and enable**

1. Install the CLI so `antigravity-guard` is on the `PATH` of the shell Claude Code launches (`uv tool install .` or `pip install`), and check `command -v antigravity-guard`.
2. Install the plugin from this repository's Claude Code marketplace (`.claude-plugin/marketplace.json`):

   ```bash
   claude plugin marketplace add wryenmeek/antigravity-guard
   claude plugin install antigravity-guard@antigravity-guard
   ```

   To load it from a local checkout instead, run `claude --plugin-dir /path/to/antigravity-guard`. Claude Code reads `.claude-plugin/plugin.json` (manifest) and `hooks/hooks.json` (hooks); `validate-plugin` keeps the Claude and Antigravity versions in lockstep and checks the marketplace entry and `author`.
3. Expect Claude Code's plugin screen to say "Couldn't check what this hook does" for the merge-guard hook: it is a shell command (`antigravity-guard hook-pre-tool --harness claude`) that cannot be inspected statically.
4. Verify with `claude plugin validate .`, then run a governed command (for example `git commit --no-verify -m x`) and confirm it is denied.

**What is protected (`PreToolUse`, matcher `Bash` and `mcp__*merge_pull_request`)**

| Action | Result |
| :--- | :--- |
| `git commit --no-verify` / `-n` | Denied, with the reason |
| `git commit` | Allowed; a `Claude-Session-ID:` trailer is added through `updatedInput`, plus `validated-by:` footers when required skills have fresh receipts |
| Commit staged files covered by a `gate` rule without a fresh Skill Receipt | Denied until the skill is read or invoked |
| `gh pr merge` when the guard cannot tell which repository it acts on, for example after `cd` into a different repository or with `GH_REPO=` in the command | Denied; name the repository with `--repo <owner>/<repo>` in each merge (`GITHUB_REPOSITORY` is intentionally ignored, matching `gh`) |
| `gh pr merge` after `cd` or `env -C` into a linked worktree, or into a directory that the guard cannot read from the command, for example `cd "$DIR"` | Denied, also with `--repo`; run the merge from the primary repository root |
| Commands inside `eval` and `bash -c` | Checked like direct commands; denied when they are nested more than 4 levels deep |
| `git push` to `main` / `master`; `git merge` / `gh pr merge` in a linked worktree (except `git merge --abort`) | Denied |
| `gh pr create` whose `--body` or `--body-file` closes an issue that a commit on the base branch already closes | Denied; if work remains or the issue was reopened, write `Refs #<N>` or `Part of #<N>` instead. Reads only the local `origin/<base>` ref, so run `git fetch` first. A commit that only mentions the issue, or that was reverted, does not count. A body or directory that the guard cannot read is allowed |
| A merge whose checks take longer than 45 seconds in total, for example several `gh pr merge` commands in one line | Denied; run each merge as a separate command |
| Unparseable or unrecognised payload, or an internal error while evaluating | Denied (fail closed, exit code 0 with a deny decision) |
| A missing `antigravity-guard` binary | Denied (the manifest converts the failure to exit 2) |

**Known limits**

- Only supported operations are intercepted: Bash commands and merge-PR MCP tools. Other tools, shells, and languages are not intercepted.
- `PostToolUse` (Skill Receipt capture) and `Stop` (incomplete-audit guard) fail open with a non-blocking error when the binary is missing, or return `{}` for an unrecognised payload.
- Native Claude token spend is estimated from transcripts, never billed or fabricated; an unmeasured session is not reported as zero.
- Exercised live only on Claude Code 2.1.352 (macOS, `claude -p`). IDE sessions, other releases and other operating systems are not certified, and a release that ignores hook output is not detected beyond `validate-plugin`.

**Recovery**

- A denied command prints the violated requirement and the fix; follow it (for example read the required `SKILL.md`, drop `--no-verify`, or open a PR instead of pushing to `main`). Do not disable the hook.
- If every governed action is denied with "failed or is not installed", put the CLI on `PATH` and restart Claude Code.
- A plugin/CLI version mismatch prints a non-blocking stderr warning; run `antigravity-guard sync-plugin --clean-legacy` or `uv tool install --force .`.

---

## Bundled Workflows in both Harnesses

The four Bundled Workflows (`pr-triage`, `issue-readiness-audit`, `pre-commit-review`, `issue-implement`) run in Antigravity via `run_workflow` and in Claude Code via the `/antigravity-guard:<workflow>` commands (shared runner protocol in [workflow-runner.md](workflow-runner.md)). `pr-triage` drives `WorkflowSession` on both harnesses; migrating the remaining three Antigravity scripts onto `WorkflowSession` is tracked as a follow-up. Run `antigravity-guard workflow matrix` for the support matrix.

- **Fail closed:** a missing capability (for example `host.git_mutation` in Claude `noninteractive` mode, unless `--grant host.git_mutation` attests that your permission allowlist covers it) stops the run with a diagnostic; nothing falls back to a weaker check.
- **CI checks that did not start:** when a GitHub Actions job fails before its first step, `pr-triage` puts the message from its check-run annotations in the Blockers column, for example a budget limit.
- **Recovery:** active run state lives under the repository's shared Git directory (`antigravity-guard/workflow-runs/`), outside tracked files. Resume with `antigravity-guard workflow next <run_id>` from any linked worktree or either Harness. Commit, push, and PR steps are flagged `verify_prior_outcome` and are never repeated without verifying the prior effect.
- **Landed work (`issue-implement`):** before it creates a worktree or starts an agent, the workflow fetches the base branch and stops with status `already_landed` when a commit there closes the issue or GitHub confirms a merged PR in the target repository closes it on that base. A reopened issue continues. Reference-only PRs and PRs merged into another base do not count. Commit mentions are logged as possible prior work before the worktree starts; a mention alone is not proof of completion. If GitHub cannot verify PR closures, the workflow logs a warning and continues with local commit evidence.
- **Worktree setup (`issue-implement`):** the workflow runs the `install` shell command from the target repository's `.agents/environment.json` in the new worktree before any agent starts, for example `{"install": "uv sync --locked"}`. It is code from that repository, with your user permissions and a 10-minute limit; pass `bootstrap_env: false` to skip it. A failed install stops the run and keeps the worktree. Without the file, nothing runs.
- **Certification:** capability declarations are not host certification; certified Claude modes are tracked in issue #75.

## Common Questions

- **What if a repository hasn't opted into skill or issue audits?**  
  Repos without `.github/required-skills.json` or `.infigraph/` pass through `verify-skills` and `lint-issue` cleanly—you still get git safety and PR telemetry with zero friction.
- **What if our team uses Claude Code or other tools alongside Antigravity?**  
  Claude Code is a supported second harness (development milestone; see [Claude Code: install, scope, and recovery](#claude-code-install-scope-and-recovery)). Claude Code commits carry `Claude-Session-ID:` trailers; other tools use `External-Session-ID:`. Both are recognized toward 100% PR provenance and listed in a separate external-session table on the PR report. When a Claude Code session's local transcript is found, `post` also adds a Claude Estimated Spend table at list prices, which is never added to Billed Tokens.
- **Why do my hooks print an "installed plugin ... is older than the running CLI" warning?**  
  The Antigravity plugin bundle in `~/.gemini/config/plugins/antigravity-guard/` and the `antigravity-guard` CLI on your `PATH` come from different releases. Run `antigravity-guard sync-plugin --clean-legacy` to reinstall the plugin, or `uv tool install --force .` from an up-to-date checkout if the CLI is the stale side. The warning never blocks a tool call.
- **Where do I go next?**  
  See the [README](../README.md) for CLI commands, `.github/required-skills.json` schema, and GitHub Actions setup, or [CONTRIBUTING.md](../CONTRIBUTING.md) for contributor standards.
