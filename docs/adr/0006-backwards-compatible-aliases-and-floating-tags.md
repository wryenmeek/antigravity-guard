---
status: accepted
---

# Backwards-Compatible Telemetry Shims and Floating Action Tags

`antigravity-guard` retains the deprecated `antigravity_telemetry` module shim and `antigravity-telemetry` console entrypoint, and `.github/workflows/release.yml` force-advances both the `@v1` and `@v2` floating major tags on every semver release after verifying `pyproject.toml == plugin/plugin.json == tag`.

Preserving these aliases prevents silent breakage across downstream repositories, scripts, and GitHub Actions workflows pinned to `@v1` or invoking `antigravity-telemetry` following the rename from `antigravity-telemetry-guard`.

## Consequences

- Any future breaking CLI or GitHub Action input change requires an explicit deprecation notice and transition window before removing the `antigravity-telemetry` shim or decoupling `@v1`.
