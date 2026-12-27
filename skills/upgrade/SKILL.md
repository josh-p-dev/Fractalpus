---
name: upgrade
description: >-
  Check Fractalpus version/health, rescue split-brain v3.5-v4.0.0 installs
  (multi-Python, stale MCP, WinError 3/32, native binary), and upgrade cleanly.
---

# `/upgrade` — Check, Rescue & Upgrade Fractalpus

Use this skill to inspect Fractalpus, heal split-brain installs from `v3.5`–`v4.0.0`, and upgrade a repo or fleet cleanly.

## 1. Check Current State & Preview

```bash
fractalpus status --repo .
python -m fractalpus.doctor --check parity.split_brain --json
fractalpus upgrade --from-github --latest --auto-upgrade --dry-run --json
```

## 2. 1-Command Split-Brain Rescue (`v3.5`–`v4.0.0`)

**Windows (PowerShell):**
```powershell
& .\install.ps1 -Targets native -Rescue
```

**macOS / Linux:**
```bash
bash ./install.sh --targets native --rescue
```

Both rescue runners:
1. Auto-detect `fractalpus-native-SHA256SUMS.txt` (falling back to `SHA256SUMS.txt`), SHA-256 verify, and install unified `fractalpus-native`.
2. Recycle **only** proven-older `fractalpus mcp serve` PIDs (never killing unrelated processes).
3. Upgrade **all** detected Python interpreters on `PATH` (skipping `WindowsApps` stubs) to eliminate `miniconda3` vs `Python311` vs `Python310` split-brain.
4. Run `python -I -S -B <resolved hook_isolation_canary.py> --strict` (never `-m`, because `-S` disables `site-packages`).
5. Migrate legacy `.ops/ORG_CONFIG.json`, heal/verify SmartScripts, and emit an honest Full Parity Receipt.

## 3. Standard CLI Upgrade (Single Repo or Fleet)

```bash
fractalpus upgrade --from-github --latest --auto-upgrade --migrate-legacy
# Track main instead of the pinned release: --ref main
# Windows without symlinks: --mode copy
# All registered repos:
fractalpus fleet list
fractalpus upgrade --all-repos --dry-run --json
fractalpus upgrade --all-repos
```

## 4. Verify Every Organ Awakened

```bash
fractalpus doctor --repo . --fix
python -m fractalpus.doctor --check parity.split_brain --json
python -B -c "import json, pathlib; from fractalpus.smartscripts.fleet_starter_pack import run_smartscript_canary; print(json.dumps(run_smartscript_canary(pathlib.Path('.'), heal=True), indent=2))"
fractalpus capabilities --verify-live
fractalpus-native self-test --json
python -I -S -B <resolved_hook_isolation_canary.py> --plugin-root <resolved_plugin_dir> --strict
```

Confirm all detected Pythons, `plugin.json`, `fractalpus-native`, live MCP tool count & `repo_root`, and SmartScripts agree. If `fractalpus` is not on `PATH`, run `python -m fractalpus.cli <command>`.
