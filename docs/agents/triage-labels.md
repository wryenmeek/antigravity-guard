# Triage labels

Canonical roles map directly to these GitHub labels:

| Role | Label |
|---|---|
| Needs evaluation | needs-triage |
| Waiting on reporter | needs-info |
| Ready for agent implementation | ready-for-agent |
| Actively being worked on | in-progress |
| Requires human implementation | ready-for-human |
| Will not be actioned | wontfix |

Categories: bug or enhancement.

Each triaged issue carries exactly one category and one state.
If states conflict, ask the maintainer before changing anything.

## Priority bands

Each triaged issue carries one product priority label (`priority:1`–`priority:5`). Priority bands express product sequencing—not bug severity or implementation readiness—and remain orthogonal to category and state labels:

| Label | Product Band |
|---|---|
| `priority:1` | Baseline Safety and evidence integrity. |
| `priority:2` | Approved native host-parity delivery; preserve dependencies. |
| `priority:3` | Adoption reliability, targeted safety tests, and documentation. |
| `priority:4` | Bounded diagnostics and architectural discovery, not mandated unification. |
| `priority:5` | Separately prioritized roadmap expansion, not current-defect remediation. |

Other labels (e.g. `wayfinder:map`) remain independent.

## Labels set by automation

These labels come from workflows in `.github/workflows/`. They are not triage states.

| Label | Set by | Meaning |
|---|---|---|
| `needs-priority` | `issue-triage.yml` | Open issue has no priority label. The workflow removes it once a priority label is added. |
| `possible-duplicate` | `issue-triage.yml` | Issue title closely matches another open issue. Remove the label if it is not a duplicate. |
| `no-auto-update` | A person | `update-pr-branches.yml` leaves this PR's branch alone. |
