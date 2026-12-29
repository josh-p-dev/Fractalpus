---
name: upgrade
description: >-
  Check your installed Fractalpus version, upgrade cleanly to the latest
  release, fix broken multi-Python or stale MCP installs, and verify doctor passes.
---

# `/upgrade` — Check, Upgrade & Verify Fractalpus

Keep Fractalpus up to date with automatic rollback protection, checksum verification, multi-Python sync, and post-upgrade health checks.

## 1. Check Current Version & Preview

```bash
fractalpus status --repo .
python -B -m fractalpus.doctor --check parity.split_brain --json
fractalpus upgrade --from-github --latest --auto-upgrade --dry-run --json
```

## 2. Upgrade

### From the Latest GitHub Release (recommended for most repos)

Includes a downgrade guard (refuses silent downgrades unless `--exact-tag` or `--allow-downgrade` is passed):

```bash
fractalpus upgrade --from-github --latest --auto-upgrade --migrate-legacy --verify-live-release --json
```

Useful options:
- `--ref main` — Track the `main` branch instead of a tagged release.
- `--mode copy` — Copy plugin files instead of symlinking (useful on Windows without symlink permissions).
- `--all-repos` — Upgrade all repos listed in `fractalpus fleet list`.

### From a Local `main` Checkout

```bash
fractalpus upgrade --local-main --verify-live-release --json
# Optional: rebuild and stage the native Blood binary too
fractalpus upgrade --local-main --rebuild-native --verify-live-release --json
```

What local upgrade does atomically:
1. Builds the wheel once and installs it across every detected Python interpreter (skipping broken `WindowsApps` stubs).
2. Removes stale shadow plugin copies under `~/.gemini/config/plugins/`.
3. Runs an A/B swap guarded by `python -I -S -B <hook_isolation_canary.py> --strict` (auto-rolls back on failure; never use `-m` with `-S`).
4. Verifies `SHA256SUMS.txt` and refreshes `fractalpus-native` when present.
5. Recycles only proven-older `fractalpus mcp serve` PIDs by exact numeric PID and runs `fractalpus verify-live-release --json`.

### Optional Background Auto-Upgrade (downstream repos only)

```bash
fractalpus auto-upgrade enable --interval-minutes 15
fractalpus auto-upgrade status --json
fractalpus auto-upgrade disable
```

Major version bumps stay blocked unless explicitly allowed.

## 3. Rescue a Broken Multi-Python or Stale MCP Install

If an older installation shadows your active Python environment or locks files on Windows:

- **Windows (PowerShell):**
  ```powershell
  & .\install.ps1 -Targets native -Rescue
  ```
- **macOS / Linux:**
  ```bash
  bash ./install.sh --targets native --rescue
  ```

## 4. Verify Everything Passes

Confirm the upgrade is healthy before moving on:

```bash
fractalpus doctor --repo . --fix
fractalpus verify-live-release --json
python -B -m fractalpus.doctor --check parity.split_brain --json
fractalpus capabilities --verify-live
fractalpus playbook sync --json
```

If `fractalpus` is not on `PATH`, run `python -B -m fractalpus.cli <command>`.

## Safety Rules

- Any release asset or native binary failing SHA-256 verification is blocked (`blocked_checksum_mismatch`).
- Stale MCP processes are recycled strictly by exact numeric PID — never wildcard process kills.
- Always run `fractalpus doctor` after upgrading to confirm all Python interpreters and plugin files match the target version.
