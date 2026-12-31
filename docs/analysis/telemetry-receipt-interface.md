# Telemetry Receipt interface: one pipeline or two?

Status: design note for [#52](https://github.com/wryenmeek/antigravity-guard/issues/52), non-normative. Parent spec: [#43](https://github.com/wryenmeek/antigravity-guard/issues/43). Code read at `main` 7fe0e35 on 2026-12-28.

**Recommendation: share the receipt math and the session table, and keep two posting functions.** Put **Billed Tokens**, cache efficiency, session merge, child rollup, and rendering in one pure module, `receipts.py`. Keep `generate_and_post_telemetry` for pull requests and add `sync_issue_telemetry` for issues (#59). Do not add one `ReceiptTarget` pipeline that does everything.

Words such as module, interface, depth, and seam follow the `codebase-design` vocabulary.

## What the code does today

All of this is in `src/antigravity_guard/telemetry.py`.

| Part | Function | Fact |
| :--- | :--- | :--- |
| Find sessions | `_collect_pr_sessions`, `_collect_external_sessions` | From commit trailers only |
| Read spend | `get_session_telemetry` | One conversation database gives one `dict` |
| Child rollup | `_discover_child_sessions` | Reads the transcripts of the sessions in the trailers |
| Total | `_aggregate_session_totals` | Sums the sessions, then computes cost, cache hit rate, and savings |
| Render | `_build_telemetry_markdown` | Report and JSON receipt in one function, with a PR number |
| Post | `generate_and_post_telemetry` | Does all of the above, then runs `gh pr comment`. Every run adds a new comment (#56 changes that) |

`antigravity_telemetry.cli` is an alias of `antigravity_guard.cli`, which re-exports the public names (ADR-0006).

## Do the three rules share one implementation?

#52 asks to verify this for cross-machine merge, subagent rollup, and the `1/N` share. The current code has no issue-receipt merge or share implementation. A synthetic check can test whether one `Spend` value is sufficient for the math, but it cannot prove that production paths share that implementation.

| Rule | Exists on `main`? | Evidence |
| :--- | :--- | :--- |
| Merge by `session_id` across machines | **No** | No code reads an old receipt when it posts. A post for two sessions with one local database stops with `Could not resolve telemetry DBs` |
| Subagent rollup | **Yes, for pull requests only, one level deep** | Parent and child of 2500 Billed Tokens each gave 5000. A child of the child was not counted |
| `1/N` share with `shared_with` | **No** | No `shared_with`, `IssueRef`, or `post --issue` in `src/` |

The existing math is already in more than one place:

- **Billed Tokens:** one formula, in `get_session_telemetry`. The total is a sum of session values. Good.
- **Cache hit rate:** two formulas, in `_aggregate_session_totals` and in `_format_single_session_row`. They agree today.
- **Sums over sessions:** two copies, in `_aggregate_session_totals` and in `_format_child_session_rows`.

Three facts control the design of a merge:

1. **The current receipt cannot be merged.** The JSON has session IDs and totals, but no numbers per session. An issue receipt needs one entry per session.
2. **Percentages cannot be merged.** Two sessions with cache hit rates of 90% and 10% gave a real total of 17.3%, not 50%. Store token counts and compute the rate from the sum.
3. **Rounding needs one rule.** `Billed Tokens` rounds per session. A second implementation that adds the tokens first and rounds once differed by up to 7 tokens in 5000 random receipts of 1 to 40 sessions. That is small, but the two numbers would not match on the page.

One more finding: `generate_and_post_telemetry` leaves out a child whose database is missing, with no message. When that database is corrupt, only standard error has a warning. The posted report shows neither case. A missing parent stops the post.

## Alternatives

### A. Two separate paths

Leave the PR path as it is. #59 writes its own merge, totals, and Markdown.

- For: no change to the PR path.
- Against: a third cache formula, a third sum, and a second rounding rule. This is the drift that #52 wants to prevent.

### B. One pipeline with a `ReceiptTarget`

`post_receipt(target, sessions, store)` handles pull requests and issues.

- For: one function to call.
- Against: the two flows differ in almost every step:

| Step | Pull request | Issue |
| :--- | :--- | :--- |
| Session source | Commit trailers | `--session`, hook state, stored receipt |
| Session database missing | Stop | Keep the stored entry. Stop only when it is in neither place |
| Old receipt | Not used | Merged |
| External attestation, Claude **Estimated Spend** | Yes | Not in the spec |
| `shared_with`, `1/N` | Rejected | Yes |
| Targets for each run | One | One and its siblings, with a result for each |
| Result used by a gate | Yes, `verify` | No, information only |

The target would need a flag or a method for each row. Then the interface is as complex as the two flows, so the module is shallow. A change for issues could also change the receipt that the merge gate reads.

### C. One pure core and two posting functions (recommended)

- For: the shared knowledge is the math, the table, and the receipt format. It has two real callers.
- For: the core has no `gh`, no SQLite, and no clock, so tests need no patches.
- For: the rules for a missing database stay visible in the function that owns them.
- Against: two functions both read sessions, build, and post. Each has only a few steps after #56.

## Proposed interface

```python
# receipts.py - pure
@dataclass(frozen=True)
class Spend:
    turns: int; uncached: int; cached: int; thoughts: int; candidates: int
    billed: int                                  # rounded once per session, then only summed
    @property
    def cache_hit_pct(self) -> float: ...        # the only formula
    @property
    def savings_pct(self) -> float: ...
    @classmethod
    def of_session(cls, turns, uncached, cached, thoughts, candidates) -> Spend: ...  # the only 25% rule
    @classmethod
    def total(cls, items: Iterable[Spend]) -> Spend: ...

@dataclass(frozen=True)
class SessionEntry:
    session_id: str
    model: str
    own: Spend
    children: tuple[SessionEntry, ...] = ()
    skills: tuple[str, ...] = ()
    shared_with: tuple[IssueRef, ...] = ()
    @property
    def full(self) -> Spend: ...                 # own + children

def calc_usd_cost(uncached: int, cached: int, output: int) -> float: ...  # moves here; telemetry re-exports it
def merge_entries(stored: Iterable[SessionEntry], local: Iterable[SessionEntry]) -> tuple[SessionEntry, ...]: ...
def render_pr_receipt(pr: int, repo: str, entries, external, claude_spend, *, verified_at: str) -> str: ...
def render_issue_receipt(issue: IssueRef, entries, *, verified_at: str) -> str: ...

# telemetry.py - reads, decides what a missing database means, posts
def generate_and_post_telemetry(pr_num, repo=None, timeout=..., cwd=None) -> bool: ...      # unchanged signature
def sync_issue_telemetry(targets, ..., store: CommentStore) -> list[IssueSyncResult]: ...   # #59
```

Rules that belong to the interface:

- A local entry replaces the stored entry with the same lowercase `session_id`.
- A stored child stays when the local machine cannot read that child. In a test with a simple replace, the refresh of a parent lost 2500 of 5000 tokens.
- A session that is a child of another entry is not also a top-level entry.
- `N = len({issue, *shared_with})`. The receipt stores `shared_with` and full spend. It does not store the share. The report shows the share as an estimate. Rounded shares do not always add up: three shares of 10,000 tokens show 9,999.
- The cache hit rate is the same for full spend and for the share.
- `covered_session_ids` stays a field of the PR receipt only, because `verify` reads it. An issue receipt uses `"kind": "issue"` and `sessions`.
- Claude Estimated Spend is never added to Billed Tokens (ADR-0010).

## Synthetic arithmetic check

I ran an inline Python experiment against the current SQLite extraction and PR total helpers, then used an isolated candidate `Spend` value to model merge, child rollup, and sharing. No production code or test file changed.

| Session | Uncached | Cached | Output | Billed Tokens |
| :--- | ---: | ---: | ---: | ---: |
| Parent, stored | 1,000 | 4,000 | 500 | 2,500 |
| Parent, refreshed locally | 1,200 | 3,200 | 500 | 2,500 |
| Child, stored remotely and also listed locally | 2,000 | 1,000 | 250 | 2,500 |
| Other session A | 1,500 | 2,000 | 500 | 2,500 |
| Other session B | 500 | 6,000 | 500 | 2,500 |

The experiment used the current per-session rule, `uncached + round(0.25 * cached) + output`, and summed each session's Billed Tokens. It created temporary SQLite databases with `tests.conftest.create_telemetry_db`, then compared the candidate `Spend.of_session` result with `get_session_telemetry`. All four sessions matched at 2,500 tokens; `_aggregate_session_totals` returned 10,000, and the formatted rows used the same cache-hit percentage as the candidate value. The refreshed parent replaced its stored metrics. The remote-only child stayed attached to the parent, and its duplicate top-level entry counted once: four unique sessions still totaled 10,000.

For three issues (the current issue plus two `shared_with` issues), 10,000 full Billed Tokens produces a rounded displayed share of 3,333 per issue (9,999 combined). Scaling both cached and uncached counts by three leaves cache hit rate unchanged: 70.1149% full and shared. A separate weighted example—(uncached 1, cached 9) and (uncached 90, cached 10)—produced 17.3% overall cache hit, not the unweighted mean of 50%.

This verifies arithmetic compatibility in the isolated candidate model and confirms that storing counts plus per-session Billed Tokens is enough for these calculations. It does **not** verify an actual cross-machine receipt merge, nested child behavior, or posting/rendering integration: those paths do not exist in `main`. The merge and child-preservation policy in this example is a model, not a tested implementation. The acceptance criterion is therefore supported as a design hypothesis, not proven end to end.

## Migration path

Each step is one PR and leaves the tests green.

1. Add `receipts.py` with `Spend`. Make `get_session_telemetry`, `_aggregate_session_totals`, and the row functions use it. `get_session_telemetry` keeps its `dict` result, because it is a public name. Add a test that compares the Markdown with a stored report.
2. Move the table, the PR renderer, and `calc_usd_cost` to `receipts.py`. The report prints the cost, so if that function stays in `telemetry.py`, the two modules import each other. Keep `RECEIPT_START`, `RECEIPT_END`, and the other public names in `telemetry` and `cli`.
3. Add an AST ratchet (ADR-0009): the 25% rule and the cache hit formula may only be in `receipts.py`. This keeps the rule true after the spike.
4. Land #56 (`CommentStore`), after #55.
5. Build #59 on `SessionEntry`, `merge_entries`, and `render_issue_receipt`.
6. Separate decision: store entries in the PR receipt too. Then a second machine could refresh a pull request. This changes what the merge gate reads, so it needs its own issue.

This path keeps ADR-0002 (local spend, receipt in a comment) and follows the scope of ADR-0007 (proposed).

Steps 1 to 3 have no user-visible change. They touch the same file as #55, but not the same functions, so they do not have to wait for it.

## What would make this recommendation wrong

- The PR flow also gets merge, entries, and more than one target (step 6). Then most rows of the table under B become equal, and one pipeline is better.
- Issue receipts are dropped from #43. Then only step 1 is worth its cost.
- Models get different cache discounts. Then `of_session` needs the model, and stored entries must keep the billed value of the day they were posted.
- A Harness reports spend that does not fit `Spend`. This is already true for Claude Code: its spend is an estimate in USD.

## Open questions for #59

- What does an issue receipt show for a Claude Code session? #43 speaks only of local conversation databases.
- Is one level of child rollup enough? The code stops there today.
- Must the report say that a child database was not readable?

## Not verified

- Real conversation databases with more than one row type. I used the test helper `create_telemetry_db`.
- The posted comment on GitHub. I replaced the `gh` call.
- No `infigraph` run. The callers come from text search and from reading the code.
