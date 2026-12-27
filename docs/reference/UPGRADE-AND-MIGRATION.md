# Upgrade & Migration Guide (`v4.1.0 -> v5.0.0` — "Sovereign Yin-Yang Native-First")

> **Single Source of Truth** for upgrading to **`v5.0.0`** ("Sovereign Yin-Yang Native-First") or rescuing downstream Fractalpus installations stuck on **`v3.5`–`v4.0.0`** while preserving your `.ops/` mission state, model tiers, and local overrides.

---

## Why Upgrade to `v5.0.0` ("Sovereign Yin-Yang Native-First")

`v5.0.0` ships the native-first Sovereign Yin-Yang organism while preserving full backwards-compatible `.ops/` state and universal `v3.5`–`v4.0.0` split-brain healing:

- **`<5ms` Direct Native Blood Hooks & Zero-Import CLI Hot-Path:** `hooks.json` cuts over directly to native Blood (`<5ms` execution, linked-worktree CWD parity, 3-Layer Anti-Brick Shield) and core CLI hot paths route through `cli_native_portal.py`.
- **`20/20` 3-OS Static `fractalpus-native` Binary + `-NativeOnly` Zero-Python Install Option:** Prebuilt, SHA-256-verified static binaries across Windows, Linux, and macOS covering all `20/20` Blood crates (`fractalpus-native self-test --json`), with `-NativeOnly` (`install.ps1`) / `--native-only` (`install.sh`) zero-Python install support.
- **Sovereign Yin-Yang C-ABI/JSON Portal (`Blood S0` + `Jev 1.16 S1` + `DeepSeek V4.1-1214 S2` + `Agentic L0–L4`):** Unites deterministic Blood S0 (`sovereign_portal.blood`), calibrated Jev `1.16.0` S1 gates, default-ON OpenRouter DeepSeek `V4.1-1214` S2 reasoning, and `SovereignKernelABI v1` Mojo/ctypes bridge.
- **Quick `v5.0.0` Upgrade Commands:**
  ```powershell
  # Option A — Native-First Zero-Python Installer (Windows PowerShell; supports -NativeOnly)
  & .\install.ps1 -NativeOnly
  ```
  ```bash
  # Option B — Native-First Zero-Python Installer (macOS / Linux; supports --native-only)
  bash ./install.sh --native-only

  # Option C — Pinned v5.0.0 Python Wheel (zero external dependencies)
  pip install --upgrade --force-reinstall https://github.com/josh-p-dev/Fractalpus/releases/download/v5.0.0/fractalpus-5.0.0-py3-none-any.whl

  # Option D — CLI upgrade from GitHub Releases
  fractalpus upgrade --from-github
  ```
- **Verify `v5.0.0` (including Windows multi-interpreter setups):**
  ```bash
  # Windows: where.exe python   |   POSIX: which -a python3 python
  fractalpus --version
  fractalpus-native self-test --json
  python -I -S -B fractalpus/hook_isolation_canary.py --strict
  ```

---

## Rescuing `v3.5`–`v4.0.0` Split-Brain Installations

Older `v3.5`–`v4.0.0` installations commonly hit four failure modes that the universal rescue healer eliminates:

1. **Multi-Python Split-Brain:** `miniconda3`, `Python311`, and `Python310` on `PATH` resolve different `fractalpus` versions between CLI, hooks, and MCP.
2. **Stale MCP / `[WinError 32]` Locks:** An older `fractalpus mcp serve` process keeps a live plugin directory or file locked during upgrade.
3. **`[WinError 3]` Debris Staging Crashes:** Copying an unfiltered repo root tripped over untracked temp directories containing spaces or Unicode PUA colons. Local self-upgrade now copies **only** canonical plugin whitelist entries (`pyproject.toml`, `plugin.json`, `fractalpus.config.json`, `fractalpus.config.schema.json`, `fractalpus/`, `hooks/`, `scripts/`, `pcp/`, `skills/`, `mcp_server/`, `assets/`, `rules/`, `schemas/`, `templates/`, `examples/`, `README.md`, `LICENSE`).
4. **Native Checksum & `-I -S -B` Canary Confusion:** Unified `fractalpus-native` manifests may ship as `fractalpus-native-SHA256SUMS.txt` or `SHA256SUMS.txt`, and `python -I -S -B` disables `site-packages` (so always pass the **resolved file path** to `hook_isolation_canary.py`, never `-m`).

All upgrades preserve `.ops/MISSION.json`, `.ops/fractalpus.json`, and `.ops/fractalpus.local.json`.

**Just Tell Your Agent...**
> *"Run the Fractalpus v3.5–v4.0.0 split-brain rescue (`install.ps1 -Targets native -Rescue` or `install.sh --targets native --rescue`), verify `python -m fractalpus.doctor --check parity.split_brain --json`, and confirm all Pythons, plugin, native binary, MCP tools, and SmartScripts agree."*

---

## Step 1: 1-Command Downstream Split-Brain Rescue

### Windows (PowerShell)
```powershell
& .\install.ps1 -Targets native -Rescue
```
*(Preview first with `-DryRun`.)*

### macOS / Linux
```bash
bash ./install.sh --targets native --rescue
```
*(Preview first with `--dry-run`.)*

### What the Rescue Runner Performs
1. **Unified Native Binary (`--targets native`):** Auto-detects `fractalpus-native-SHA256SUMS.txt`, falls back to `SHA256SUMS.txt`, verifies SHA-256 strictly (fails closed on mismatch or corrupt manifest), and runs pre-activation + post-swap `self-test --json`.
2. **Surgical Stale MCP Recycling:** Terminates **only** proven-older `fractalpus mcp serve` PIDs (exact command-line + explicit semver `< target`); unrelated, unversioned, and newer processes are untouched.
3. **All-Python Alignment:** Discovers every runnable Python `>= 3.10` on `PATH` (skipping `WindowsApps` stubs) and upgrades `fractalpus` across all of them so hooks, CLI, and MCP resolve the same version.
4. **Isolated Hook Canary:** Runs `python -I -S -B <resolved hook_isolation_canary.py> --strict` (never `-m`).
5. **Legacy Config & SmartScripts:** Migrates `.ops/ORG_CONFIG.json` when present (`fractalpus upgrade --migrate-legacy`) and runs SmartScript heal/verify (`run_smartscript_canary(path, heal=True)`).
6. **Full Parity Receipt:** Prints a structured JSON receipt covering every Python interpreter, plugin version, native binary SHA-256, MCP tool count & `repo_root`, and SmartScripts health.

---

## Step 2: Standard GitHub / Wheel Upgrade

Install the pinned `v5.0.0` wheel directly (zero external dependencies):
```bash
pip install --upgrade --force-reinstall https://github.com/josh-p-dev/Fractalpus/releases/download/v5.0.0/fractalpus-5.0.0-py3-none-any.whl
```

Or use the CLI directly (including fleet upgrades and `--local-main` self-upgrade):
```bash
fractalpus upgrade --from-github --latest --auto-upgrade --migrate-legacy
# Local repo self-upgrade (whitelist-only staging):
fractalpus upgrade --local-main
# Track main instead of a release tag:
fractalpus upgrade --from-github --ref main --auto-upgrade
# Windows without symlink permissions:
fractalpus upgrade --from-github --latest --mode copy --force
# Registered fleet:
fractalpus upgrade --all-repos --dry-run --json
fractalpus upgrade --all-repos
```

---

## Step 3: Manual Verification Checklist (All Organs Awake)

```bash
# 1. Confirm zero multi-Python split-brain (Windows: where.exe python; POSIX: which -a python3 python)
where.exe python
python -B -c "import fractalpus; print(fractalpus.__version__)"

# 2. Confirm unified native binary & hook isolation canary (resolved script path, NEVER -m)
fractalpus-native self-test --json
python -I -S -B fractalpus/hook_isolation_canary.py --plugin-root <resolved_plugin_dir> --strict

# 3. Confirm full parity receipt, SmartScripts, and capabilities
fractalpus doctor --fix
python -m fractalpus.doctor --check parity.split_brain --json
python -B -c "import json, pathlib; from fractalpus.smartscripts.fleet_starter_pack import run_smartscript_canary; print(json.dumps(run_smartscript_canary(pathlib.Path('.'), heal=True), indent=2))"
fractalpus capabilities --verify-live
```

### Troubleshooting `[WinError 3]` / `[WinError 32]` on Windows
- **`[WinError 3]` during local staging:** Ensure you are on the whitelist-staging `local_self_upgrade.py` (`fractalpus upgrade --local-main`); untracked debris directories at repo root are ignored completely.
- **`[WinError 32]` sharing violation:** Close stale IDE/MCP sessions or let `install.ps1 -Rescue` / `local_self_upgrade.py` recycle proven-older `fractalpus mcp serve` PIDs before swapping; identical locked files are skipped safely and modified files fall back to atomic in-place sync + rollback.
- **Stale MCP tool count or wrong `repo_root`:** Confirm `parity.split_brain` reports `mcp.tool_count >= 20` and `mcp.repo_root` equals your project root (never the global plugin directory).
