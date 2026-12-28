## Agent skills

### Issue tracker
Before issue operations, read `docs/agents/issue-tracker.md`.
Issues live in GitHub Issues.

### Triage labels
Before triage, read `docs/agents/triage-labels.md`.
Use the canonical category and state labels.

### Domain docs
Before codebase exploration, and before you propose or make a workflow or architecture change, read `docs/agents/domain.md` and the ADRs it points to.
This is a single-context repository.

### Tests
Run tests with `uv run --locked pytest tests -q`, not the system `python3` or `pytest`; run `uv sync --locked --dev` once first.
In a linked worktree, `cd` into it first, or pass `uv run --project <worktree>` and the worktree's own test paths. Otherwise the tests import the main checkout's `src/`.
The full quality gate is in [CONTRIBUTING.md](CONTRIBUTING.md#3-local-development--release-workflow).
