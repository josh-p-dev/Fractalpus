# Consumer Auto-Upgrade & Zero-Memory Compounding (`v1.9.0`)

Documentation for Fractalpus's consumer out-of-the-box upgrade and compounding contract (Epic `#496` / Sub-Issue `#501`, Parent Mega-Epic D `#317`, Refs `#313` `#318`).

- **Wheel → plugin self-upgrade (`hooks/session_start.py`):** Automatically keeps an installed copy-mode plugin aligned with the installed `fractalpus` wheel on `SessionStart` without manual copy commands.
- **Zero-memory `[COMPOUNDING ACTIVE]` heartbeat:** Surfaces active org compounding primitives at session boot in a compact, fixed-budget reflex line so agents do not have to remember to invoke them.
- **Anti-shelfware vitals (`scripts/org_vitals.py`):** Mechanically detects plugin version drift and unwired hooks before dormant shelfware accumulates.

---

## 1. Why Programs > Memory

Prompt instructions that ask operators or agents to *"remember to re-run `fractalpus install` after upgrading the wheel"* or *"remember to invoke `symbol_guard`, `BudgetLedger`, and telemetry hooks"* silently decay under session turnover, context compaction, and multi-repo scaling. Moving those guarantees into deterministic hooks and vitals checks turns upgrade hygiene and compounding visibility into **programs** rather than **memory**.

> [!NOTE]
> **Status & Grounding Note (`v1.9.0`, Epic `#496` / Sub-Issue `#501`):**
> - **Implemented and verified in this PR:**
>   - `hooks/session_start.py` (pure-stdlib `SessionStart` hook: validates `.ops/MISSION.json` via `pcp_engine.validate_mission_authority`, resolves the board path with `MAX_CURRENT_CHARS = 4096`, runs `org_vitals.run_vitals(repo_root=ws_root, fast_local_only=True)`, reads `.ops/fractalpus.lock.json` offline via `read_cached_update_banner`, runs `auto_sync_plugin_if_needed` with `FRACTALPUS_NO_AUTO_PLUGIN_SYNC=1` opt-out, git-checkout skip, pre-lock source manifest validation, `<resolved_plugin>/.auto_sync.lock` serialization (`_AUTO_SYNC_LOCK_STALE_SEC = 30.0`), `_atomic_copy2` staging, two-boot self-healing (`plugin.json` advanced only when `failed_count == 0`), and `[AUTO-UPGRADED PLUGIN: X -> Y]` boot notice, and injects mandates, strategic portfolio digest from `.ops/mega_epics_cache.json` with `MAX_PORTFOLIO_DIGEST_CHARS = 1200`, `_AUTONOMIC_REFLEX`, and `build_compounding_heartbeat()` / `_COMPOUNDING_HEARTBEAT`).
>   - `scripts/org_vitals.py` (emits `PLUGIN_VERSION_DRIFT` via `check_plugin_version_drift` and `COMPOUNDING_HOOKS_UNWIRED` via `check_compounding_hooks_unwired` inside `run_vitals`, alongside `CONFIG_KEY_TYPO`, `SUBSYSTEM_DORMANT` via `_check_jev_live` and `_check_astra_coverage`, `SHOWCASE_STALE`, `BACKLOG_STARVED`, `ASTRA_COVERAGE_ADVISORY`, `CUL_ALL_ABSTAINED` / `CUL_NO_LIVE_SUCCESS`, `OBSERVER_MISSED_EVENT`, `TELEMETRY_UNKNOWN`, `_check_topology_parallelism`, and `_check_compiled_code_guards`).
>   - `tests/test_w18_consumer_oob_parity.py` (acceptance test suite covering auto-sync, `[COMPOUNDING ACTIVE]` heartbeat, anti-shelfware vitals, cold consumer CLI walkthrough, and wheel `_plugin_root` bundle parity).
>   - `hooks.json` (6 of 9 scripts in `hooks/` wired).
>   - `pyproject.toml`, `plugin.json` (`1.9.0`), `fractalpus/_build_backend.py` (`_BUNDLE_PREFIX = "fractalpus/_plugin_root/"`), `scripts/fractalpus_cli.py`, and `scripts/check_public_hygiene.py`.

---

## 2. Automatic Wheel → Plugin Self-Upgrade (`hooks/session_start.py`)

In-tree build backend `fractalpus/_build_backend.py` bundles the full plugin payload inside every built wheel under `_BUNDLE_PREFIX = "fractalpus/_plugin_root/"` (regenerating PEP 376 `RECORD` entries; no `_plugin_root/` directory exists in a raw repository checkout). When a consumer upgrades the `fractalpus` Python package (for example via `pip install --upgrade <wheel>`), the copy-mode plugin directory can lag behind the newly installed wheel until someone manually re-runs `fractalpus install`.

`auto_sync_plugin_if_needed()` in `hooks/session_start.py` closes that drift automatically:

- **Git-checkout skip:** If `(resolved_plugin / ".git").exists()`, `auto_sync_plugin_if_needed()` returns `""` immediately so it never overwrites a git checkout (covering both a `.git` directory and a worktree `.git` file).
- **Fast-path version check (`<50ms` no-op):** Compares the installed plugin's `plugin.json` SemVer 2.0.0 version (parsed via `_parse_semver`) against the installed `fractalpus` wheel version (`fractalpus.__version__` or `importlib.metadata.version("fractalpus")`). When `_compare_semver(wheel_parsed, plugin_parsed) <= 0`, startup returns `""` with zero file copies.
- **Pre-lock source manifest validation:** Before walking, locking, or copying anything, validates that `src_manifest = resolved_wheel_root / "plugin.json"` is a valid JSON object with a SemVer `version` satisfying `_compare_semver(src_parsed, plugin_parsed) > 0` and `_compare_semver(src_parsed, wheel_parsed) == 0`.
- **Lockfile serialization & stale-lock recovery:** Serializes concurrent auto-syncs with `<resolved_plugin>/.auto_sync.lock` created via `os.open(..., os.O_CREAT | os.O_EXCL | os.O_WRONLY)` containing `pid timestamp`. If the lock already exists and is older than `_AUTO_SYNC_LOCK_STALE_SEC = 30.0` seconds, it is unlinked and re-acquired. Under the lock, destination `plugin.json` is re-read and re-validated before any file writes, and the lockfile is always released in a `finally:` block.
- **Atomic staging (`_atomic_copy2`) & two-boot self-healing:** Walks the bundle skipping `__pycache__` directories and `.pyc` files. Every file is written via `_atomic_copy2(src, dst)` using a closed sibling temp file (`prefix=f".{dst.name}."`, `suffix=".tmp"`), `shutil.copy2`, and `os.replace`, with `os.unlink` cleanup in `finally:` on failure. Non-manifest files are copied first while counting `OSError` failures in `failed_count`. If `failed_count > 0`, `auto_sync_plugin_if_needed()` returns `""` **without** advancing `plugin.json` or emitting `[AUTO-UPGRADED PLUGIN: X -> Y]`, so the next unlocked boot retries and completes the upgrade. `plugin.json` is copied last via `_atomic_copy2` only when all other files succeeded.
- **Failure & manifest gating:** If `plugin.json` is missing, corrupt JSON, lacks a valid SemVer `version`, or fails to copy due to an `OSError` (for example a Windows file lock), `auto_sync_plugin_if_needed()` returns `""` and does not raise or emit the upgrade banner.
- **Config & override preservation:** Never reads, modifies, or deletes global user configuration (`~/.config/fractalpus/config.json`) or repository-local `.ops/` overrides.
- **Explicit opt-out:** Set `FRACTALPUS_NO_AUTO_PLUGIN_SYNC=1` in the environment to skip automatic wheel-to-plugin syncing (for pinned/offline environments or manual upgrade workflows).
- **Concise 1-line boot notice:** Emits a single notice line only when all non-manifest files and `plugin.json` are updated successfully:
  ```text
  [AUTO-UPGRADED PLUGIN: X -> Y]
  ```

```mermaid
flowchart LR
    A["SessionStart (hooks/session_start.py)"] --> B{"FRACTALPUS_NO_AUTO_PLUGIN_SYNC=1 or .git exists?"}
    B -- "yes" --> C["Skip auto-sync"]
    B -- "no" --> D{"Valid plugin.json & wheel SemVer?"}
    D -- "no" --> C
    D -- "yes" --> E{"wheel > plugin.json?"}
    E -- "no (<50ms)" --> F["No-op; continue boot"]
    E -- "yes" --> G{"src plugin.json valid & == wheel?"}
    G -- "no" --> C
    G -- "yes" --> H{"Acquire .auto_sync.lock (stale > 30.0s)"}
    H -- "no" --> C
    H -- "yes" --> I["Re-validate dst plugin.json; walk _plugin_root/ (skip __pycache__/*.pyc)"]
    I --> J["Copy non-manifest files via _atomic_copy2; count failed_count"]
    J --> K{"failed_count == 0?"}
    K -- "no (retry next boot)" --> L["Release lock in finally; return ''"]
    K -- "yes" --> M{"Copy plugin.json last via _atomic_copy2 ok?"}
    M -- "no" --> L
    M -- "yes" --> N["Release lock; emit [AUTO-UPGRADED PLUGIN: X -> Y]"]
    C --> O["Continue boot context & heartbeat"]
    F --> O
    L --> O
    N --> O
```

> [!IMPORTANT]
> **Two distinct update banners:** The existing offline `.ops/fractalpus.lock.json` check (`read_cached_update_banner` in `hooks/session_start.py`) emits `[FRACTALPUS UPDATE AVAILABLE: X -> Y]` when a newer upstream release is cached in the lockfile. That banner is **separate** from the W18 wheel-to-plugin self-upgrade contract (`[AUTO-UPGRADED PLUGIN: X -> Y]`), which reconciles an already-installed wheel against the local plugin copy.

---

## 3. Zero-Memory `[COMPOUNDING ACTIVE]` Boot Heartbeat

Every `SessionStart` appends `build_compounding_heartbeat()` (`_COMPOUNDING_HEARTBEAT`, a single fixed-budget line `<= 220` characters) on both active and fail-closed `MISSION.json` paths, outside `CURRENT.md` truncation:

```text
[COMPOUNDING ACTIVE] symbol_guard | dogfood_telemetry/graveyard scars | BudgetLedger | Ghost Hands visual-qa
```

| Heartbeat Capability | Codebase Component | Role Surfaced at Boot |
| :--- | :--- | :--- |
| `symbol_guard` | `scripts/symbol_guard.py` | Repo graph & symbol safety guardrails |
| `dogfood_telemetry` / graveyard scars | `hooks/dogfood_telemetry_hook.py` | Fail-open tool telemetry & repeat-mistake scar advisories |
| `BudgetLedger` | `fractalpus.budget` | Atomic SQLite-backed spend reservation & window accounting |
| `Ghost Hands visual-qa` | `Ghost Hands` | Isolated visual verification capability (`visual-qa` is a W18 heartbeat label) |

Keeping the heartbeat under `220` characters keeps `SessionStart` injection compact while making active org capabilities immediately visible after session start or compaction.

---

## 4. Mechanical Anti-Shelfware Vitals (`scripts/org_vitals.py`)

`scripts/org_vitals.py` runs during `SessionStart` (`fast_local_only=True`) and via `fractalpus vitals`. Two mechanical advisory checks (`run_vitals` keys `plugin_version_drift` and `compounding_hooks_unwired`) prevent silent drift and unwired hook accumulation:

| Alarm | Detection Rule | Remediation |
| :--- | :--- | :--- |
| `PLUGIN_VERSION_DRIFT` | `check_plugin_version_drift()` compares installed plugin `plugin.json` SemVer against the higher of the active `fractalpus` wheel version (`_resolve_wheel_version`) and the repository version (`_resolve_repo_version`, which only reads `[project].version` from `pyproject.toml` when `[project].name == "fractalpus"`, case-insensitive). | Allow `hooks/session_start.py` auto-sync on next session, or run `fractalpus install --mode copy --force`. |
| `COMPOUNDING_HOOKS_UNWIRED` | `check_compounding_hooks_unwired()` scans the active Fractalpus repo (`<repo_root>/hooks/` + `<repo_root>/hooks.json` when both exist) or falls back to the installed consumer plugin directory (`~/.gemini/config/plugins/fractalpus/hooks/` + `hooks.json`). It discovers `*_hook.py` and `*_guard.py` (excluding `_*` internal helpers) and flags any script not referenced in enabled `hooks.json` commands (`_collect_enabled_hook_commands`). | Wire the hook into `hooks.json` with an explicit event/matcher and timeout, or remove/retire obsolete shelfware. |

### Current `hooks/` vs. `hooks.json` Inventory (Verified on Disk)

| Script in `hooks/` | Wired in `hooks.json` | Event(s) |
| :--- | :---: | :--- |
| `session_start.py` | Yes | `SessionStart` |
| `guard_universal_safety.py` | Yes | `PreToolUse` (`run_command`) |
| `pcp_recovery_hook.py` | Yes | `PreInvocation` |
| `shift_staleness_guard.py` | Yes | `PreInvocation` |
| `fractal_topology_guard.py` | Yes | `PreInvocation`, `PreToolUse` |
| `post_tool_use.py` | Yes | `PostToolUse` |
| `dogfood_telemetry_hook.py` | No | *(unwired on disk)* |
| `tool_output_spooled_filter.py` | No | *(unwired on disk)* |
| `wire_lexicon_guard.py` | No | *(unwired on disk)* |

*Note:* `dogfood_telemetry_hook.py` and `wire_lexicon_guard.py` are matched by the `*_hook.py` / `*_guard.py` scan pattern in `check_compounding_hooks_unwired()` and flagged as unwired. `tool_output_spooled_filter.py` is **not** matched by the `*_hook.py` / `*_guard.py` pattern, so `COMPOUNDING_HOOKS_UNWIRED` does not flag `*_filter.py` files.

---

## 5. Out-of-the-Box Consumer Guarantees (`tests/test_w18_consumer_oob_parity.py`)

When a new consumer installs Fractalpus from a built wheel into a cold repository, the end-to-end onboarding path uses existing `scripts/fractalpus_cli.py` subcommands:

```text
pip install <wheel>
fractalpus init --auto
fractalpus doctor
fractalpus status
fractalpus hands status
```

### Bundled Wheel Payload (`fractalpus/_plugin_root/`)

`fractalpus/_build_backend.py` copies the following repository entries into every built wheel under `fractalpus/_plugin_root/<rel_posix>` with regenerated PEP 376 `RECORD` entries:

| Category | Entries Bundled |
| :--- | :--- |
| `ROOT_FILES` | `LICENSE`, `plugin.json`, `fractalpus.config.json`, `fractalpus.config.schema.json`, `hooks.json` |
| `ROOT_DIRS` | `hooks`, `scripts`, `skills`, `rules`, `pcp`, `templates`, `examples`, `assets` |

`tests/test_w18_consumer_oob_parity.py` verifies that:
- `auto_sync_plugin_if_needed()` upgrades stale copy-mode plugins in place, skips `__pycache__` / `.pyc`, preserves user config, returns `""` on synced no-ops (`<50ms`), honors `FRACTALPUS_NO_AUTO_PLUGIN_SYNC=1`, handles `PermissionError` on locked non-manifest files and locked `plugin.json`, and returns `""` on missing/corrupt `plugin.json`.
- `build_compounding_heartbeat()` returns the single-line `[COMPOUNDING ACTIVE]` heartbeat (`<= 220` chars) naming all 5 engines, and `build_session_injection()` injects it outside `CURRENT.md` truncation and on fail-closed missing/corrupt `MISSION.json` paths.
- `check_plugin_version_drift()` detects lag and clears when synced, `check_compounding_hooks_unwired()` flags unwired `*_hook.py` / `*_guard.py` while excluding `_*` internal helpers, and `run_vitals()` surfaces both checks.
- An isolated cold consumer CLI walkthrough (`fractalpus init --auto`, `doctor`, `status`, `hands status`) succeeds without relying on a raw source checkout, and wheel `_plugin_root` bundle parity includes `hooks.json`, `hooks/`, `scripts/`, `skills/`, and `assets/`.

### Existing CLI Subcommands Referenced

| Command | Key Flags (Verified in `scripts/fractalpus_cli.py`) |
| :--- | :--- |
| `fractalpus install` | `--target`, `--mode {link,junction,symlink,copy}`, `--force` |
| `fractalpus init` | `--auto`, `--interactive`, `--preset`, `--codex-hooks`, `--force`, `--github-repo`, `--worktree-root`, `--ops-runtime-dir` |
| `fractalpus status` | `--repo`, `--plugins-dir`, `--json` |
| `fractalpus upgrade` | `--from-github`, `--auto-upgrade`, `--ref`, `--mode`, `--force`, `--all-repos`, `--dry-run`, `--migrate-legacy` |
| `fractalpus doctor` | `--repo`, `--plugins-dir`, `--json` |
| `fractalpus hands status` | Read-only backend + kill-switch query (exit `0`/`1`/`2`) |

---

## 6. Clean-Room Public Hygiene & Verification

`scripts/check_public_hygiene.py` (`python -B scripts/check_public_hygiene.py [--repo PATH] [--json]`, exit `0`/`1`/`2`) enforces three repository-wide gates:

1. **Hygiene scan:** Blocks machine-local user paths, secrets/tokens/private keys, and RFC1918 IP addresses.
2. **Parity checks:** Verifies `plugin.json` ↔ `pyproject.toml` SemVer parity, `schema_version`, and JSON Schema validation across config/presets.
3. **Doc-sync:** Checks AST-extracted CLI subcommands, `pcp/roles/*.md`, `pcp/levels/*.md`, `skills/*/SKILL.md`, and live SemVer in `README.md`, `llms.txt`, `docs/AGENT-SETUP.md`, and `CHANGELOG.md`.

### Operator Verification Checklist

- [ ] Run `python -B scripts/check_public_hygiene.py` and confirm exit code `0`.
- [ ] Verify manual copy-mode refresh works cleanly with `fractalpus install --mode copy --force` while leaving `~/.config/fractalpus/config.json` and repo `.ops/` intact.
- [ ] Verify `FRACTALPUS_NO_AUTO_PLUGIN_SYNC=1` disables automatic wheel-to-plugin syncing when pinned/manual control is required.
- [ ] Run `fractalpus doctor`, `fractalpus status`, `fractalpus hands status`, and `pytest tests/test_w18_consumer_oob_parity.py` to close the loop from *Intended* to *Tested* and *Verified Live*.
