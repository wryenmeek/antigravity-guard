# Antigravity Guard

[![CI](https://github.com/wryenmeek/antigravity-guard/actions/workflows/ci.yml/badge.svg)](https://github.com/wryenmeek/antigravity-guard/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

> **Global Antigravity commit receipts, unforgeable skill provenance, adversarial issue completion audits, prompt-cache telemetry reports, and pre-merge guards.**

*(Formerly `antigravity-telemetry-guard`; `antigravity-telemetry` CLI and `@v1` GitHub Action aliases remain backwards-compatible.)*

> **New to Antigravity Guard?** Read the plain-language **[User Guide](docs/USER_GUIDE.md)** for what you get, why it's valuable, [assumptions & what's optional](docs/USER_GUIDE.md#assumptions-prerequisites--whats-optional), and how to adopt it gradually.
>
> **Reference Docs:** Consult [GLOSSARY.md](GLOSSARY.md) before naming domain concepts, [Architecture Decision Records](docs/adr/README.md) before altering architecture or compatibility contracts, and [CONTRIBUTING.md](CONTRIBUTING.md) before modifying hooks, CLI commands, or release workflows.

---

## Key Capabilities

1. **Deterministic Commit Receipts**: Blocks `--no-verify` (`-n`), safely resolves `-F <msg-file>` inside the hook's working directory (a path that escapes it is denied), and injects `Antigravity-Session-ID: <uuid>` + `validated-by:` footers.
2. **Unforgeable Skill Receipts & Discovery (`PostToolUse` + `verify-skills` + `discover-skills`)**: Captures `SKILL.md` reads, repo-provided `scripts/invoke-skill.sh` (not shipped with this plugin) invocations, and `invoke_subagent`, Claude `Agent`/`Task`, or `run_workflow` child delegations to `.github/hooks/state/skill-receipts.jsonl` + `$PLUGIN_DATA/skill-receipts.jsonl`; inventories multi-root skills, resolves transitive dependencies, and symlinks missing clusters.
3. **Adversarial Issue Completion Audits & Triage Linting (`verify-issue` + `lint-issue` + `Stop`)**: Validates `.infigraph/reviews/issue_<N>_audit.json` (`VERIFIED_COMPLETE`, strict UUIDv4 (Antigravity) or harness-tagged `review_evidence` (`harness: "claude"` + 17-hex agent ID) + parent `transcriptPath` subagent link, 100% findings adjudicated `VERIFIED`/`REJECTED` with `VERIFIED` findings `REMEDIATED`, 100% Acceptance Criteria `IMPLEMENTED` (SHA-256 hash and AST symbol checks apply to criteria that name an `artifact`); `Stop` scopes session commit checks to current-branch changes) and enforces pre-`ready-for-agent` readiness (DAG `blocked_by` consistency, HITL-vs-AFK checks, skill-AC parity, and bounded parallel batch linting).
4. **Ground-Truth & Mixed-Tool Telemetry (`post` + `verify`)**: Reads protobuf varint turn records from `~/.gemini/antigravity/conversations/*.db` factoring Antigravity's 75% cached prompt discount ($\text{Uncached} + 0.25 \times \text{Cached} + \text{Output}$), and attests `Claude-Session-ID:` / `External-Session-ID:` commits in mixed-tool PRs.
5. **Fail-Closed Pre-Merge & Push Guards**: Blocks direct pushes to `main`/`master`, blocks `git merge` / `gh pr merge` run from inside any linked git worktree (including `.worktrees/` and Claude Code's `.claude/worktrees/`; `git merge --abort` is exempt), and verifies 100% session provenance + resolved review threads via GraphQL pagination.
6. **Bundled Workflows (`plugin/workflows/`)**: Ships `run_workflow` orchestration scripts (`pr-triage`, `pre-commit-review`, `issue-readiness-audit`, `issue-implement`) backed by stdlib Python helpers (`antigravity_guard.workflows`) to isolate heavy fan-out, multi-skill reviews, and ready-for-agent issue implementation from parent conversation context and prompt caches.

---

## End-to-End Governance Lifecycle

```mermaid
flowchart LR
    A["1. Triage & Lint<br/>lint-issue --all-ready"] --> B["2. Code & Review<br/>PostToolUse skill receipts"]
    B --> C["3. Audit & Commit<br/>issue_N_audit.json + Session ID"]
    C --> D["4. PR Telemetry & CI<br/>post + verify --pr N"]
    D --> E["5. Merge & Prune<br/>gh pr merge + prune"]
```

1. **Before `ready-for-agent`:** Run `infigraph` blast-radius checks and `antigravity-guard lint-issue` (single or batch `--issues` / `--all-ready`) so every issue carries `blocked_by` parity, AFK/HITL clarity, and explicit skill/doc ACs.
2. **During implementation:** Formatters and code edits finish *before* the final multi-skill `invoke_subagent` (or Claude `Agent`/`Task`) review, which records fresh Skill Receipts and corroborates `.infigraph/reviews/issue_<N>_audit.json`.
3. **At commit & push:** `PreToolUse` / `.githooks` (or `.husky/commit-msg` in [Husky v9 repos](#husky-v9-repositories)) require `Antigravity-Session-ID:` (or `Claude-Session-ID:` / `External-Session-ID:`) and fresh Skill Receipts for `.github/required-skills.json` Enforcement Gates.
4. **On PRs & merge:** `antigravity-guard post` publishes token spend + External Session Attestations; `antigravity-guard verify --verify-skill-receipts --verify-issue-audits` gates merge until review threads, Skill Receipts, and Issue Audit Ledgers pass; it also scans closing keywords (`Closes|Fixes|Resolves #<N>` and their `close[sd]`/`fix(e[sd])`/`resolve[sd]` forms) in the PR body and every commit message, failing closed when a referenced ledger is missing or not `VERIFIED_COMPLETE`. Clean historical `VERIFIED_COMPLETE` ledgers from prior closed issues are skipped automatically.

---

## Installation & Local Sync

```bash
pip install git+https://github.com/wryenmeek/antigravity-guard.git
antigravity-guard sync-plugin --clean-legacy
```

Re-run `sync-plugin --clean-legacy` after every CLI upgrade. `validate-plugin`, `sync-plugin`, and the `PreToolUse`/`PostToolUse` hooks print a non-blocking stderr warning when the installed plugin's `plugin.json` version differs from the running CLI, naming the fix: `sync-plugin --clean-legacy` when the plugin is older, `uv tool install --force .` when the CLI is older. The check reads one local file, makes no network call, and stays silent when the versions match or no plugin is installed.

### Claude Code

The Claude Code harness reads `.claude-plugin/plugin.json` and `hooks/hooks.json`. Its hooks run the bare `antigravity-guard` command, so the CLI **must be on `PATH` for the shell Claude Code launches** (`pip install` into a venv that is not active, or an unexported `~/.local/bin`, is not enough). Verify with `command -v antigravity-guard`. If the binary is missing or fails, `PreToolUse` fails closed (the manifest converts the failure to exit 2, so governed Bash and merge actions are blocked), but `PostToolUse` and `Stop` fail with a non-blocking exit 127, so Skill Receipt capture and Stop checks silently do not run.

Install from the repository's Claude Code marketplace:

```bash
claude plugin marketplace add wryenmeek/antigravity-guard
claude plugin install antigravity-guard@antigravity-guard
```

Claude Code shows "Couldn't check what this hook does" for the merge-guard hook because it is a shell command that cannot be inspected statically. The hook runs `antigravity-guard hook-pre-tool --harness claude`.

Claude Code sessions are attested with `Claude-Session-ID:` trailers (see Mixed-Tool PRs below), and `Agent`/`Task` subagent calls are recorded as skill receipts.

For local development with `uv`:

```bash
git clone https://github.com/wryenmeek/antigravity-guard.git
cd antigravity-guard
git config core.hooksPath .githooks   # Husky v9 repos: see "Husky v9 Repositories" below
uv sync --locked --dev
uv run --locked antigravity-guard sync-plugin --clean-legacy
```

### Husky v9 Repositories

In a Husky v9 repository, keep `core.hooksPath` pointing at `.husky/` and add the Commit Receipt check to `.husky/commit-msg`: reject a commit message that has no `Antigravity-Session-ID:`, `Claude-Session-ID:`, or `External-Session-ID:` trailer, as this repository's `.githooks/commit-msg` does. Do not run `git config core.hooksPath .githooks` there, because `npm install` resets `core.hooksPath` to `.husky/` and the hook would silently stop running.

---

## GitHub Actions Usage

Both `@v2` and backwards-compatible `@v1` tags are maintained automatically:

```yaml
- name: Verify Antigravity Guard
  uses: wryenmeek/antigravity-guard@v2
  with:
    pr-number: ${{ github.event.pull_request.number || github.event.issue.number }}
    post-status: 'true'
    verify-issue-audits: 'true'
    verify-skill-receipts: 'true'
    github-token: ${{ secrets.GITHUB_TOKEN }}
```

### Pending Status for a Missing Telemetry Report (opt-in)

A new PR has no Telemetry Report when CI first runs, because `post` can only compute it where the PR was authored. Set `pending-when-missing-report` (requires `post-status: 'true'`) to post a **pending** Pre-Merge Guard status and pass the job when the only failure is a missing report. Run the workflow on `issue_comment` too, so posting the report re-runs `verify` and turns the status green. An incomplete or invalid report, unresolved threads, a failed audit gate, or a pending status that cannot be posted still fail:

```yaml
- name: Verify Antigravity Guard
  uses: wryenmeek/antigravity-guard@v2
  with:
    pr-number: ${{ github.event.pull_request.number || github.event.issue.number }}
    post-status: 'true'
    pending-when-missing-report: 'true'
    github-token: ${{ secrets.GITHUB_TOKEN }}
```

### Trusted-Base Enforcement Gates (opt-in)

By default `verify-skill-receipts` reads `.github/required-skills.json` from the checked-out PR, so a PR could downgrade a `"gate"` rule to `"advisory"` (or delete the rule or the whole file) and change the files it governs in the same PR. Set `trusted-base-ref` to also apply the base branch's Enforcement Gates:

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0   # the base ref and the merge base must be present
- name: Verify Antigravity Guard
  uses: wryenmeek/antigravity-guard@v2
  with:
    pr-number: ${{ github.event.pull_request.number }}
    verify-skill-receipts: 'true'
    trusted-base-ref: origin/${{ github.base_ref }}
```

- **What it checks:** every `(pattern, skill)` pair from a base `"gate"` rule that the PR's config no longer gates with the same pattern (downgraded, removed, re-scoped, or the file deleted) still applies to files the PR adds, modifies, copies, or renames since its merge base with the ref. Kept and tightened rules, base `"advisory"` rules, and unchanged files add nothing.
- **Evidence:** the same Skill Receipts and `validated-by:` Commit Receipt trailers as `verify-skill-receipts`, with the same freshness rules.
- **Fails closed:** when the ref cannot be resolved, has no merge base with `HEAD` (for example a shallow clone), or holds an invalid `.github/required-skills.json`.
- **Recovery:** record fresh Skill Receipts (or `validated-by:` trailers) for the listed skills, or keep the base rule unchanged. A rule change takes effect for later PRs once it is on the base branch.
- Leaving `trusted-base-ref` empty keeps the existing `@v1`/`@v2` behavior.

---

## CLI Reference

```bash
antigravity-guard post --pr <PR_NUMBER> [--repo owner/repo] [--timeout 60]
antigravity-guard verify --pr <PR_NUMBER> [--post-status] [--pending-when-missing-report] [--ignore-unresolved-comments] [--verify-issue-audits] [--verify-skill-receipts [--trusted-base-ref REF]] [--repo owner/repo] [--timeout 60]
antigravity-guard verify-skills [--cwd PATH] [--staged-only] [--session-id UUID] [--trusted-base-ref REF]
antigravity-guard discover-skills [--cwd PATH] [--link-missing] [--json]
antigravity-guard audit-skills [--cwd PATH] [--limit 30] [--check-promotion] [--strict] [--json]
antigravity-guard eval-models [--cwd PATH] [--skill NAME] [--min-quality 0.95] [--compare BASELINE CANDIDATE] [--routes PATH] [--strict] [--json]
antigravity-guard init-skills [--cwd PATH] [--force] [--auto]
antigravity-guard verify-issue [--cwd PATH] [--issue N] [--mode commit|strict] [--commit-msg MSG] [--transcript-path PATH] [--no-verify-transcripts]
antigravity-guard lint-issue [--cwd PATH] (--issue N | --issues SPEC | --all-ready | --file PATH) [--repo owner/repo] [--strict] [--json]
antigravity-guard prune [--cwd /path/to/repo] [--quiet]
antigravity-guard validate-plugin [--repo-root PATH] [--strict] [--skip-agy]
antigravity-guard sync-plugin [--repo-root PATH] [--clean-legacy]
antigravity-guard workflow {matrix,start,request,submit,next,advance}  # drive a Bundled Workflow via the shared engine
antigravity-guard version
```

---

## Setting Up `.github/required-skills.json` & Skill Discovery

Opt a repository into skill receipt verification and `audit-skills` governance by generating `.github/required-skills.json` from tracked files (`git ls-files`) and your local skill catalog, or from the starter template:

```bash
antigravity-guard discover-skills --link-missing   # Inventory 5 local roots & symlink ~/.agents/skills clusters
antigravity-guard init-skills --auto --cwd /path/to/repo
```

Schema:

```json
{
  "rules": [
    {
      "pattern": "src/**/*.py",
      "required_skills": ["ce-code-review", "ce-simplify-code"],
      "enforcement": "gate"
    },
    {
      "pattern": "*.md",
      "required_skills": ["ce-doc-review"],
      "enforcement": "advisory"
    }
  ]
}
```

- `enforcement: "gate"` (`Enforcement Gate`) blocks `git commit` / CI if any matched file lacks a fresh Skill Receipt.
- `enforcement: "advisory"` (`Advisory Obligation`) records a mandatory review obligation without blocking commits; promote to `"gate"` once `antigravity-guard audit-skills --check-promotion` reports `PROMOTION_READY` ($\ge 80\%$ adoption across $\ge 3$ commits, `0` overrides, tight globs).
- **Drift & Availability (`audit-skills`):** Always fails on malformed rules and `missing_skills`. `--check-promotion` also fails on unhealthy `"gate"` rules (unbounded globs or `< 80%` adoption). Every other drift key is a warning by default, and `--strict` fails on all of them except `uncovered_groups`, which stays informational:
  - `unlinked_skills`, `missing_transitive_deps`: configured skills that are not linked locally or are missing dependencies.
  - `dead_globs`: patterns that match no tracked file.
  - `broad_wildcards`: root-level catch-alls (`*`, `**`, `**/*`, `**/*.*`), or a pattern matching `>= 80%` of tracked files in a repository with `>= 10` tracked files.
  - `overlapping_rules`: two rules that require the same skill on an identical pattern or on at least one common tracked file. Separate `"gate"` and `"advisory"` rules on one glob with disjoint skill lists are fine.
  - `uncovered_groups`: file types that no rule covers.

---

## Model & Effort Scorecard (`eval-models`)

`eval-models` compares the `(model, effort)` tiers that your sessions already used for each skill and agent, and suggests a cheaper tier when the records show that quality holds. It reads local files only, runs no model, and gives the same output for the same files.

```bash
antigravity-guard eval-models --json
antigravity-guard eval-models --skill ce-code-review --min-quality 0.9
antigravity-guard eval-models --compare gemini-4-carbon:high gemini-4-hydrogen:medium   # two tiers
antigravity-guard eval-models --compare ..2026-12-01 2026-12-01..                       # before and after an update
```

**Sources, joined by session ID**

| Source | Gives | When missing |
| :--- | :--- | :--- |
| Skill Receipts (`skill-receipts.jsonl`) | Which session used which skill, or delegated to which agent | Nothing to score |
| Antigravity conversation databases | Model, turns, Billed Tokens, cache hit % | The session is not scored |
| Issue Audit Ledgers (`issue_<N>_audit.json`) | First-pass result | First-pass rate is `unknown` |
| Router request log (`--routes PATH`, `$CODEX_GATEWAY_REQUEST_LOG_PATH`, or `~/.claude/model-gateway/logs/request-routes.jsonl`, optional) | Effort, profile, router cache and reasoning tokens | Effort is `unknown` |

**What the numbers mean**

- **Run:** for a skill, one session that recorded a receipt for it. The tokens and turns are those of the whole session, because receipts do not split a session by skill. For an agent (`subagent:<type>` or `workflow:<name>`), one child session. Receipts do not name the child, so children are scored only when their parent session delegated to one kind of agent; the others are counted in `unattributed_delegations`.
- **First-pass success:** a completed ledger in which every acceptance criterion is `IMPLEMENTED` and no finding was `VERIFIED`, so the audit found nothing to fix. A ledger belongs to the auditor session that it names and to the session whose transcript shows that it launched that auditor. When both are runs of the same tier, it counts once. Open ledgers do not count. The ledger does not record fixes made before the audit. For a skill that performs the audit, a low rate can also mean a strict reviewer.
- **Retry:** each further receipt of the same skill in the same session, for example a second read of `SKILL.md` after more edits. A `SKILL.md` that is read in several parts also counts more than once. Agents have no retry count, because parallel children look the same as retries.
- **Billed tokens:** `Uncached + 0.25 * Cached + Output`, averaged per run, so the cost of every retry in a session is included. Claude Code and other external sessions have no Billed Tokens. They are counted in `external_sessions` and never scored or mixed in. Router token counts are shown under `routes` and never added.
- **`unknown` and `mixed`:** the records hold no value, or hold several values for one session. An `unknown` or `mixed` model and a `mixed` effort are never ranked. A tier with an `unknown` effort is ranked, but the recommendation can then only be a change of model. Check the effort yourself before you change it.

**Tier-down recommendation:** the baseline is the tier with the highest first-pass rate (the most expensive one on a tie). The recommendation is the cheapest tier that keeps at least `--min-quality` (default `0.95`) of that rate with fewer billed tokens and no more turns. Fewer retries decide a tie. There is no recommendation when the baseline never passed an audit at once. `pareto_optimal` marks tiers that no other tier beats on first-pass rate, billed tokens and turns together. Look at `outcomes` first: a rate from one or two audits proves little.

**`--compare`** takes two `MODEL[:EFFORT]` tiers or two `START..END` windows (ISO dates in UTC, end not included). A metric is a regression when it is worse than the baseline by more than the quality tolerance.

**Exit codes:** `0` when the evaluation runs, also when it finds a regression (read `compare.regressed`). With `--strict`, `1` when a required input is missing or invalid: no receipts, no measured session, no linked completed ledger, an unreadable ledger or named route log, or a `--compare` side that matches no run. Without `--strict` these are warnings and are listed in `problems`. `2` for an invalid option.

`antigravity-guard prune` removes untracked completed ledgers and the receipt log keeps its newest entries only, so old results can disappear from the scorecard.

---

## Pre-`ready-for-agent` Issue Linting (`lint-issue`)

In repositories with `.github/required-skills.json` or `.infigraph/`, validate issue readiness singly or in bounded parallel batches (`ThreadPoolExecutor(max_workers=5)`):

```bash
antigravity-guard lint-issue --issue 23
antigravity-guard lint-issue --issues 23..25 --strict --json
antigravity-guard lint-issue --all-ready
```

What `lint-issue` enforces beyond raw file-glob matching:
- **`blocked_by` DAG consistency & cycle detection:** Cross-checks `## Blocked by` markdown links against GitHub native `blocked_by` edges, running a bounded BFS (`depth <= 10`) for single issues and a subgraph 3-color DFS in batch mode.
- **HITL-vs-`ready-for-agent` guard:** Warns (or fails with `--strict`) when a `ready-for-agent` issue contains human-only prerequisites (manual curation, private Google Drive uploads, live paid approvals) unless relabeled `ready-for-human` or explicitly annotated with `<!-- lint-issue: allow-hitl -->`.
- **`### Skill Review Criteria` parity:** Ensures every skill listed under `### Skill Review Criteria` also appears as an actionable check in `## Acceptance Criteria`, alongside `infigraph` blast-radius and documentation criteria.
- **Strict structural completeness (`--strict`):** Fails closed when `## Acceptance Criteria` is missing or has no `- [ ]` checklist items, or when no required skills match concrete repo paths and no `### Skill Review Criteria` section is present (preventing unsliced PRDs/specs from passing vacuously).

---

## Mixed-Tool Telemetry & Operational Gotchas

- **Mixed-Tool PRs:** Commits authored by external tools carrying `Claude-Session-ID: <id>` or `External-Session-ID: <id>` are counted toward 100% PR session provenance and summarized in an External Session Attestation table alongside Antigravity's SQLite token breakdown.
- **Husky v9 Repositories:** `npm install` resets `core.hooksPath` to `.husky/`, so a `.githooks` setup silently stops running. See [Husky v9 Repositories](#husky-v9-repositories).
- **CI vs. Local Skill Verification:** In staged mode (`--staged-only`), `verify-skills` requires fresh JSONL **Skill Receipts** in `.github/hooks/state/skill-receipts.jsonl` or `$PLUGIN_DATA` newer than staged file `st_mtime` (honoring JSONL **Skill Receipts** across both the active linked worktree and its primary common repository root in both staged and non-staged JSONL checks, while `PreToolUse` reads `<common-git-dir>/SKILL_FOOTERS` alongside `<worktree-git-dir>/SKILL_FOOTERS` when injecting `validated-by:` **Commit Receipt** trailers). In non-staged / CI mode (`verify --verify-skill-receipts`), `verify-skills` honors `validated-by:` **Commit Receipt** trailers on the newest commit touching matched files first, falling back to pre-commit `(prev_ts, newest_ts]` or post-commit JSONL **Skill Receipts** (failing closed on root commits or shallow clones without trailers or post-commit receipts).

---

## Quality Gates

See [CONTRIBUTING.md](CONTRIBUTING.md#3-local-development--release-workflow) for the full local development and release workflow:

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked ty check
uv run --locked actionlint
uv run --locked pytest -q --cov=antigravity_guard --cov-fail-under=90
uv run --locked antigravity-guard validate-plugin --strict   # add --skip-agy if the agy CLI is not installed
```

## License

[MIT](LICENSE) © 2026 Wryen Meek
