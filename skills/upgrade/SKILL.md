---
name: upgrade
description: >-
  Check Fractalpus version/health, rescue split-brain v3.5-v4.0.0 installs
  (multi-Python, stale MCP, WinError 3/32, native binary), and upgrade cleanly.
---

# `/upgrade` — `<3m` Canary-Shielded Self-Upgrade & Split-Brain Rescue

**Organism Freshness Law (Rev 82 Autonomic Brain — Zero Babysitting):** Fractalpus must **NEVER** run generations behind its own `main` source code or suffer multi-Python / stale-MCP split-brain (`broken installations shadowing working interpreters`). Self-upgrade defaults are autonomic and self-healing — monotonic anti-downgrade protection, automatic A/B `python -I -S -B` 5/5 canary rollback on fault, automatic shadow-plugin eviction, multi-Python sync, stale MCP PID recycling, SmartScript canary healing, and `verify-live-release` gating keep every organ in verified lockstep without manual babysitting.

## 1. Check Current State & Preview (Read-Only)

```bash
fractalpus status --repo .
python -B -m fractalpus.doctor --check parity.split_brain --json
fractalpus verify-live-release --no-recycle-mcp --no-evict-shadows --json
fractalpus upgrade --from-github --latest --auto-upgrade --dry-run --json
```

## 2. `<3m` Canary-Shielded Self-Upgrade Modes

### A. Self-Hosting / Local `main` Checkout (`--local-main`)
Upgrades the entire machine directly from a verified local `main` checkout in `<3m`:
```bash
fractalpus upgrade --local-main --verify-live-release --json
# Force native Blood binary rebuild & staging:
fractalpus upgrade --local-main --rebuild-native --verify-live-release --json
```
What `--local-main` atomically executes:
1. **Multi-Interpreter Wheel Sync:** Builds the wheel once and installs it across **ALL** detected local Python interpreters (`where.exe python` on Windows / `which -a python3` on macOS/Linux, automatically skipping broken `WindowsApps` stubs) and probes out-of-CWD `site-packages` to prove parity.
2. **Resilient Shadow-Plugin Eviction:** Evicts shadow/stale plugin copies under `~/.gemini/config/plugins/` (`evict_shadow_plugin_dirs_resilient`).
3. **Atomic A/B Plugin Swap + 5/5 Isolation Canary:** Stages the new plugin copy, runs `python -I -S -B <resolved_hook_isolation_canary.py> --strict` (5/5 strict isolation canary — never `-m`, because `-S` disables `site-packages`), and **automatically rolls back** on any failure.
4. **SHA-256 `fractalpus-native` Binary Refresh:** Stages the unified 20-crate Blood binary into `~/.local/bin/fractalpus-native(.exe)` with verified `SHA256SUMS.txt` (blocking checksum mismatches fail-closed).
5. **Stale MCP PID Recycling & Dual Activation Receipts:** Recycles **only** proven-older `fractalpus mcp serve` PIDs by exact numeric PID, writes dual activation receipts, runs Day-0 Awakening / `.ops/CAPABILITY_PLAYBOOK.md` sync, and passes the fail-closed `fractalpus verify-live-release --json` gate.

### B. Downstream GitHub Release / Fleet Upgrade (`--from-github`)
Protected by the **monotonic anti-downgrade guard** (refuses silent downgrades unless `--exact-tag` or `--allow-downgrade` is explicitly passed):
```bash
fractalpus upgrade --from-github --latest --auto-upgrade --migrate-legacy --verify-live-release --json
# Track main instead of pinned release: --ref main
# Windows without symlinks: --mode copy
# Upgrade every repo registered in the fleet:
fractalpus fleet list
fractalpus upgrade --all-repos --dry-run --json
fractalpus upgrade --all-repos --verify-live-release
```

### C. Opt-In Downstream Auto-Upgrade (`auto-upgrade`, default `enabled: false`)
Downstream repos can opt into automatic background release upgrades (`v5.3.0 -> v5.3.1 -> ...`) with ETag caching, semver major-version guard (`allow_major: false`), cross-process `auto_upgrade.lock`, self-repo skip, 5/5 isolation canary, rollback receipts, and a `<20ms` non-blocking `SessionStart` trigger:
```bash
fractalpus auto-upgrade enable                       # repo-scoped (.ops/fractalpus.json)
fractalpus auto-upgrade enable --global --interval-minutes 15
fractalpus auto-upgrade status --json
fractalpus auto-upgrade run --dry-run --json
fractalpus auto-upgrade disable
```

## 3. 1-Command Split-Brain Rescue (Multi-Python / Stale MCP / WinError 3/32)

When an older or broken environment shadows working interpreters (`miniconda3` vs `Python311` vs `Python310` split-brain or locked Windows files):

**Windows (PowerShell):**
```powershell
& .\install.ps1 -Targets native -Rescue
```

**macOS / Linux:**
```bash
bash ./install.sh --targets native --rescue
```

Both rescue runners:
1. Auto-detect `fractalpus-native-SHA256SUMS.txt` (falling back to `SHA256SUMS.txt`), SHA-256 verify, and stage unified `fractalpus-native`.
2. Recycle **only** proven-older `fractalpus mcp serve` PIDs by exact numeric PID (never killing by process name).
3. Upgrade **all** detected Python interpreters on `PATH` (skipping `WindowsApps` stubs) to eliminate split-brain.
4. Run `python -I -S -B <resolved_hook_isolation_canary.py> --strict` (5/5 isolation canary).
5. Migrate legacy `.ops/ORG_CONFIG.json`, heal/verify SmartScripts, and emit an honest Full Parity Receipt.

## 4. Mandatory Immediate Post-Upgrade Live Verification (Full Parity Receipt)

Never claim an upgrade succeeded until every organ is verified live in lockstep:

```bash
fractalpus verify-live-release --json
fractalpus doctor --repo . --fix
python -B -m fractalpus.doctor --check parity.split_brain --json
fractalpus-native self-test --json
fractalpus capabilities --verify-live
fractalpus playbook sync --json
python -B -c "import json, pathlib; from fractalpus.smartscripts.fleet_starter_pack import run_smartscript_canary; print(json.dumps(run_smartscript_canary(pathlib.Path('.'), heal=True), indent=2))"
python -I -S -B <resolved_hook_isolation_canary.py> --plugin-root <resolved_plugin_dir> --strict
```

Confirm all detected Python interpreters, `plugin.json`, SHA-256 `fractalpus-native`, live MCP tool count & `repo_root`, `.ops/CAPABILITY_PLAYBOOK.md`, and SmartScripts agree on the exact target version & commit SHA. If `fractalpus` is not on `PATH`, invoke `python -B -m fractalpus.cli <command>`.

## Immutable Bucket-A Safety Rails
- **Fail-Closed Checksums:** Reject and block any `fractalpus-native` or release asset with a SHA-256 mismatch (`blocked_checksum_mismatch`).
- **Exact Numeric PID Recycling Only:** Recycle only proven-stale `fractalpus mcp serve` numeric PIDs; never issue wildcard process kills.
- **Monotonic Guard & Atomic Rollback:** Never silently downgrade an activated install; always verify the `python -I -S -B` 5/5 isolation canary before committing the A/B swap.
