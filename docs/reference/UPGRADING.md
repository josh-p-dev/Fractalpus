# Upgrading Fractalpus (`v3.6.0`)

This guide covers upgrading Fractalpus in single repositories, across multi-repo fleets, and via the automatic `SessionStart` hook. In `v3.6.0`, `--from-github` automatically downloads the prebuilt **zero-Rust Ghost Hands** (`ghost-hands-cli`) binary (no local Rust toolchain required), enables **Auto-Transmission** (`gear_state.auto_transmission: true`, default `"cruise"`) and **`#unlimited` parallelism** (`max_parallel_*: null`), and aligns `shift_budgets` to **Rev-32** (`yellow_steps: 75`, `red_steps: 100`, `pcp_rotation_compactions: 1`).

---

## 1. One-Command Upgrade (Recommended)

Pull the latest release from GitHub, refresh the plugin install, update `.ops/fractalpus.lock.json`, and run `fractalpus doctor`:

```bash
# Preview changes without modifying files (recommended for agents)
fractalpus upgrade --from-github --ref main --auto-upgrade --dry-run --json

# Apply upgrade to the current repository
fractalpus upgrade --from-github --ref main --auto-upgrade
```

Useful flags:

| Flag | Purpose |
| :--- | :--- |
| `--from-github` | Fetch and install the latest wheel/source from GitHub, refresh plugin install, write lockfile, and run `doctor` |
| `--auto-upgrade` | Non-interactive downstream pull alias for `--from-github` |
| `--ref <ref>` | Git branch, tag, or commit SHA to install with `--from-github` (default: `main`) |
| `--repo <dir>` | Repository directory to upgrade (defaults to current working directory) |
| `--mode {link,junction,symlink,copy}` | Plugin install mode (use `--mode copy` on Windows without symlink permissions) |
| `--force` | Force `pip` reinstall (`--force-reinstall --no-deps`) during `--from-github` even if commit SHA is unchanged |
| `--dry-run` | Preview changed config keys and files before mutating `.ops/fractalpus.json`, `AGENTS.md`, or the plugin install |
| `--json` | Emit machine-readable JSON output |

If you run from an editable local clone instead of `--from-github`:

```bash
git pull --ff-only
pip install -e .
fractalpus upgrade --repo /path/to/your-repo
```

---

## 2. Fleet Migration (`--all-repos`)

Register repositories in the fleet registry and upgrade them in one batch:

```bash
# Register / inspect fleet repositories
fractalpus fleet add /path/to/repo-a
fractalpus fleet add /path/to/repo-b
fractalpus fleet list

# Preview, then apply fleet-wide upgrade
fractalpus upgrade --all-repos --dry-run --json
fractalpus upgrade --all-repos
```

If a repository still uses a legacy `.ops/ORG_CONFIG.json`, pass `--migrate-legacy` to merge missing keys into `.ops/fractalpus.json` and archive the legacy file:

```bash
fractalpus upgrade --repo /path/to/your-repo --migrate-legacy
```

---

## 3. `SessionStart` Hook Auto-Sync

When an installed `fractalpus` Python wheel is newer than the active plugin directory (compared via SemVer 2.0.0), `hooks/session_start.py` automatically syncs the plugin install on session startup without overwriting user or workspace `.ops/` overrides.

When an auto-sync occurs, `SessionStart` injects:

```text
[AUTO-UPGRADED PLUGIN: X -> Y]
```

where `X` is the previous plugin version and `Y` is the newly synced wheel version.

---

## 4. Verification & Troubleshooting

After upgrading, verify plugin state, lockfile sync, and repo health:

```bash
fractalpus status --repo /path/to/your-repo
fractalpus doctor --repo /path/to/your-repo
```

- **`fractalpus` not on `PATH`:** Invoke the module directly with `python -m fractalpus.cli upgrade --from-github --ref main --auto-upgrade`.
- **Windows symlink permission errors:** Pass `--mode copy` (or `junction`) to `fractalpus upgrade`. On Windows, plugin refreshes swap atomically and clean up stale `~-*` temporary directories.
- **Unchanged commit SHA:** Add `--force` with `--from-github` to force a `pip` reinstall (`--force-reinstall --no-deps`).
- **Custom plugins directory:** Pass `--plugins-dir <dir>` (defaults to `~/.gemini/config/plugins`).
