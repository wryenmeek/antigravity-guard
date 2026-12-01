# Research Report: Nested Progressive-Disclosure Skill Validation (`#44`)

- **Issue:** `wryenmeek/antigravity-guard#44` (Parent map: `#38`)
- **Tooling / Source Versions Observed:** `agy` CLI `1.5.21`, `antigravity-guard` `2.1.0` (`ec2af46`)
- **Safety Constraint:** All `agy plugin validate`, `sync_plugin_local`, `discover_skills`, and `audit_skills` experiments were executed in isolated `tempfile.TemporaryDirectory` sandboxes; `~/.gemini/` and `~/.agents/` were never mutated.

---

## Source Facts

### 1. `agy plugin validate --strict` Behavior on Nested Skill Subdirectories

Empirical execution of `agy plugin validate --strict --json <temp_plugin_dir>` (`agy` `1.5.21`) against copies of `plugin/` yielded:

| Test Case | Temp Bundle Structure | Exit Code | `components.skills` | `findings` |
|---|---|---|---|---|
| Baseline | Unmodified copy of `plugin/` (`antigravity-guard`, `antigravity-telemetry`) | `0` | `2` | `[]` |
| Nested progressive disclosure | Added `skills/sample-nested/{SKILL.md,phases/01-test.md,references/ref.md}` (`SKILL.md` with `name` + `description` frontmatter and links to `phases/01-test.md` and `references/ref.md`; plain Markdown in `phases/` and `references/`) | `0` | `3` | `[]` |
| Additional subdirs + broken link | Added `scripts/run.sh`, `assets/tpl.json`, `unknown_dir/extra.md`, and broken link `[Missing](phases/does-not-exist.md)` in `SKILL.md` | `0` | `3` | `[]` |
| Deeper `SKILL.md` | Added `skills/sample-nested/phases/subskill/SKILL.md` | `0` | `3` | `[]` |
| Dir without `SKILL.md` | Added `skills/orphan-nested/phases/01-test.md` without `skills/orphan-nested/SKILL.md` | `0` | `2` | `[]` |
| Missing frontmatter | `skills/sample-nested/SKILL.md` without `---` frontmatter block | `1` | `2` | `[{"severity":"error","file":"skills/sample-nested/SKILL.md","message":"no frontmatter: the file must start with a --- block holding name and description. The loader skips this skill"}]` |
| Mismatched `name` | `skills/sample-nested/SKILL.md` with `name: other-name` | `1` | `3` | `[{"severity":"warning","file":"skills/sample-nested/SKILL.md","message":"name \"other-name\" doesn't match its folder \"sample-nested\""}]` |
| Missing `description` | `skills/sample-nested/SKILL.md` without `description:` | `1` | `3` | `[{"severity":"warning","file":"skills/sample-nested/SKILL.md","message":"no description: the model uses it to decide when to load the skill"}]` |

Summary of observed `agy plugin validate --strict` facts:
1. It accepts arbitrary subdirectories under `plugin/skills/<name>/` (including `phases/*.md`, `references/*.md`, `scripts/*`, `assets/*`, and custom folders) with zero warnings or errors.
2. Files inside `phases/` and `references/` do not require YAML frontmatter.
3. Frontmatter (`name` matching folder name, non-empty `description`) is enforced strictly on `plugin/skills/<name>/SKILL.md` only.
4. Neither `agy plugin validate --strict` nor `validate_plugin_bundle` resolves or verifies relative Markdown links inside `SKILL.md`, nor flags an orphan subdirectory under `plugin/skills/` that lacks a `SKILL.md`.

---

### 2. `sync_plugin_local` Mirroring and `discover_skills` Behavior

Primary source citations:
- `src/antigravity_guard/plugin_sync.py:25-45` (`_check_required_plugin_assets`): checks `manifest["logo"]` file existence, `plugin/hooks.json` JSON validity, `any((plugin_dir / "skills").glob("*/SKILL.md"))`, and `(plugin_dir / "rules" / "AGENTS.md").is_file()`.
- `src/antigravity_guard/plugin_sync.py:66-92` (`validate_plugin_bundle`): validates `manifest["name"]`, version parity with `__version__` and `pyproject.toml`, `displayName`, `suggestedPrompts`, `_check_required_plugin_assets`, and invokes `_run_agy_strict_cli(plugin_dir)` (`plugin_sync.py:48-63`, which returns `[]` if `agy` is not found on disk).
- `src/antigravity_guard/plugin_sync.py:105-143` (`sync_plugin_local`): calls `validate_plugin_bundle(..., strict=True)`, deletes existing `dest_dir` via `shutil.rmtree(dest_dir)` (`plugin_sync.py:123-124`), copies the entire `root / "plugin"` tree via `shutil.copytree(root / "plugin", dest_dir)` (`plugin_sync.py:125`), writes `installed_version.json` (`plugin_sync.py:126-129`), and optionally deletes legacy `antigravity-telemetry-guard/` (`plugin_sync.py:131-135`).
- `src/antigravity_guard/skill_discovery.py:34-43` (`_skill_roots`): scans `<home>/.gemini/config/plugins/*/skills` (source `"plugin"`), config/builtin/agents roots, and repo `.github/skills`, `skills`.
- `src/antigravity_guard/skill_discovery.py:115-132` (`_scan_root_entries`): iterates immediate children of each skill root (`sorted(root.iterdir())`) and registers a skill only when `child / "SKILL.md"` is a file (`lines 128-131`).
- `src/antigravity_guard/skill_discovery.py:149-164` (`_merge_skill_file`) & `98-112` (`_extract_body_dependencies`): reads only `SKILL.md` to populate `description`, `frontmatter_deps`, and `body`-derived `direct_dependencies`.
- `src/antigravity_guard/skill_receipts.py:19` (`_SKILL_PATH_RE`): matches `(?:^|/)(?:(?:\.github|\.agent|\.agents)/skills|skills)/([^/]+)/SKILL\.md$`.

Observed sandbox results:
1. Running `sync_plugin_local(repo_root=tmp_repo, target_config_dir=decoy_target, clean_legacy=True)` against a pre-seeded decoy target containing `skills/sample-nested/phases/stale.md`, `skills/obsolete-skill/SKILL.md`, and `antigravity-telemetry-guard/old.txt` mirrored all 10 files cleanly (`skills/sample-nested/SKILL.md`, `skills/sample-nested/phases/01-test.md`, `skills/sample-nested/references/ref.md`, plus existing bundle files and `installed_version.json`) and removed `stale.md`, `obsolete-skill/`, and `antigravity-telemetry-guard/`.
2. Running `discover_skills(cwd=tmp_repo, home=fake_home)` returned `total: 3` (`['antigravity-guard', 'antigravity-telemetry', 'sample-nested']`), with `sample-nested` having `sources: ["plugin"]` and `status: "installed"`. Subdirectories `phases/` and `references/` did not create spurious skill entries or errors.
3. Because `_merge_skill_file` reads only `SKILL.md`, a skill mention placed solely inside `phases/01-test.md` (``Use `antigravity-guard` here.``) produced `direct_dependencies: []` on `sample-nested`. Similarly, `_SKILL_PATH_RE` in `skill_receipts.py:19` only records skill receipts when `SKILL.md` itself is read (not on standalone reads of `phases/*.md` or `references/*.md`).

---

### 3. `_pattern_matches`, `validate_required_skills_config`, and `audit_skills --strict` Behavior

Primary source citations:
- `.github/required-skills.json:29-32`: current rule is `"pattern": "plugin/{plugin.json,hooks.json,rules/**,skills/**/SKILL.md}"` with `required_skills: ["agy-customizations", "plugin", "write-a-skill"]`, `enforcement: "advisory"`.
- `src/antigravity_guard/skill_receipts.py:298-324`:
  - `_expand_braces` (`lines 298-308`) recursively expands `{a,b}` alternatives.
  - `_match_single_pattern` (`lines 311-319`) checks `PurePosixPath(rel_path).match(pattern) or fnmatch(rel_path, pattern)`, and recursively retries `pattern.replace("**/", "", 1)` when `"**/" in pattern` (`line 315`) so depth-1 matches are not missed.
- `src/antigravity_guard/skill_receipts.py:371-419` (`validate_required_skills_config`): validates non-empty pattern, balanced non-empty `{...}` braces, non-empty `required_skills`, and `enforcement in {"gate", "advisory"}`.
- `src/antigravity_guard/skill_audit.py:22, 65, 136-148, 172-182, 225-230`:
  - `_UNBOUNDED_GLOBS = frozenset({"*", "**", "**/*", "./**/*"})` (`line 22`).
  - `audit_skills(..., strict=True)` fails on `missing_skills`, `unlinked_skills`, `missing_transitive_deps`, and `dead_globs` (`lines 225-229`). `uncovered_groups` (`lines 172-182`) is reported in `drift["uncovered_groups"]` and `format_audit_report` (`lines 103-107`) for uncovered `.py`, `.ts`, `.tsx`, `.js`, `.go`, `.rs`, `.md` files.
- `src/antigravity_guard/skill_audit.py:252` (`_AUTO_STACK_RULES`): `init-skills --auto` already emits `"plugin/**"`.
- `src/antigravity_guard/issue_lint.py:85`: `_matching_required_skills` also calls `_pattern_matches`, so `lint-issue` uses the same rule matching.

Observed `_pattern_matches` matrix:

| Pattern | `plugin/plugin.json` | `plugin/rules/AGENTS.md` | `plugin/skills/foo.md` (depth 1) | `plugin/skills/antigravity-guard/SKILL.md` (depth 2) | `plugin/skills/antigravity-guard-retro/phases/01-gather.md` (depth 3) | `plugin/skills/antigravity-guard-retro/references/a/b.md` (depth 4) | `plugin/skills/antigravity-guard-retro/scripts/helper.py` |
|---|---|---|---|---|---|---|---|
| `plugin/{plugin.json,hooks.json,rules/**,skills/**/SKILL.md}` (current) | `True` | `True` | `False` | `True` | `False` | `False` | `False` |
| `plugin/skills/**` | `False` | `False` | `True` | `True` | `True` | `True` | `True` |
| `plugin/{plugin.json,hooks.json,rules/**,skills/**}` | `True` | `True` | `True` | `True` | `True` | `True` | `True` |
| `{plugin/plugin.json,plugin/hooks.json,plugin/rules/**,plugin/skills/**}` | `True` | `True` | `True` | `True` | `True` | `True` | `True` |
| `plugin/**` | `True` | `True` | `True` | `True` | `True` | `True` | `True` |

Observed `validate_required_skills_config` and `audit_skills(..., strict=True)` in a temp git repo containing `plugin/{plugin.json,hooks.json,rules/AGENTS.md,skills/antigravity-guard/SKILL.md,skills/antigravity-guard-retro/{SKILL.md,phases/01-gather.md}}`:
- All three candidate patterns (`plugin/skills/**`, `plugin/{plugin.json,hooks.json,rules/**,skills/**}`, `{plugin/plugin.json,plugin/hooks.json,plugin/rules/**,plugin/skills/**}`) passed `validate_required_skills_config` (`[]`), had `tight_glob: True`, `dead_globs: []`, and `audit_skills(..., strict=True)` returned `ok=True`.
- **Coverage difference:** Replacing the current `plugin/{...}` rule with *only* `plugin/skills/**` left `plugin/rules/AGENTS.md` unmatched, producing `drift["uncovered_groups"]: ["*.md"]`. Both `plugin/{plugin.json,hooks.json,rules/**,skills/**}` and `{plugin/plugin.json,plugin/hooks.json,plugin/rules/**,plugin/skills/**}` yielded `drift["uncovered_groups"]: []`.

---

### 4. Gap Check on `validate_plugin_bundle`

In `src/antigravity_guard/plugin_sync.py:25-45`:
- `_check_required_plugin_assets` only checks `any((plugin_dir / "skills").glob("*/SKILL.md"))`.
- Empirically verified: a broken Markdown relative link inside `plugin/skills/sample-nested/SKILL.md` (`[Missing](phases/missing.md)`) passed both `validate_plugin_bundle(repo_root=..., strict=True)` (`(True, [])`) and `agy plugin validate --strict --json` (`returncode: 0`, `findings: []`).
- Likewise, an orphan folder `plugin/skills/orphan-nested/phases/01-test.md` without a `SKILL.md` passed both validators whenever at least one sibling `*/SKILL.md` existed.

---

## Recommendations (Not Yet Approved)

1. **`.github/required-skills.json` pattern update:** Update `.github/required-skills.json:29` from `plugin/{plugin.json,hooks.json,rules/**,skills/**/SKILL.md}` to `plugin/{plugin.json,hooks.json,rules/**,skills/**}` (rather than bare `plugin/skills/**` alone) so `plugin.json`, `hooks.json`, `rules/**`, and all nested progressive-disclosure files under `plugin/skills/**` (phases, references, scripts, assets) stay covered with `uncovered_groups: []`. Add unit tests covering depth-1 (`plugin/skills/foo.md`), depth-2 (`SKILL.md`), and depth-3+ (`phases/*.md`, `references/*.md`) paths.
2. **Optional `validate_plugin_bundle` hardening:** Because neither `agy plugin validate --strict` nor `_check_required_plugin_assets` validates progressive-disclosure links or orphan skill folders, consider adding two lightweight checks in `_check_required_plugin_assets` (`src/antigravity_guard/plugin_sync.py:25-45`) when `strict=True`:
   - Verify every non-hidden directory directly under `plugin/skills/` contains a `SKILL.md` (catching misplaced or incomplete skill folders).
   - Verify relative local Markdown links (`[label](relative/path.md)`) in `plugin/skills/*/SKILL.md` (and optionally `phases/*.md` / `references/*.md`, excluding external `http(s)://` / `#anchor` targets) resolve to existing files inside that skill directory (catching broken progressive-disclosure references in CI even where `agy` is unavailable).
3. **Keep `SKILL.md` as the dependency & receipt entrypoint:** Continue documenting any inter-skill `depends_on`/invocation references in `SKILL.md` (not solely inside `phases/*.md`), since `skill_discovery.py` and `skill_receipts.py` treat `SKILL.md` as the skill manifest and receipt anchor.
