## Agent skills

### Issue tracker
Before issue operations, read `docs/agents/issue-tracker.md`.
Issues live in GitHub Issues.

### Triage labels
Before triage, read `docs/agents/triage-labels.md`.
Use the canonical category and state labels.

### Domain docs
Before codebase exploration, read `docs/agents/domain.md`.
This is a single-context repository.

### Tests
Run tests with `uv run --locked pytest tests -q`, not the system `python3` or `pytest`; run `uv sync --locked --dev` once first.
The full quality gate is in [CONTRIBUTING.md](CONTRIBUTING.md#3-local-development--release-workflow).
