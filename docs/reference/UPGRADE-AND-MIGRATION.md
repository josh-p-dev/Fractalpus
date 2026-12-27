# Upgrade & Migration Guide (`v4.0.x -> v4.1.0` — "The Legible Net & Zero-Touch Sovereign Organism")

> **Single Source of Truth** for upgrading to **`v4.1.0`** ("The Legible Net & Zero-Touch Sovereign Organism") or rescuing downstream Fractalpus installations stuck on **`v3.5`–`v4.0.0`** while preserving your `.ops/` mission state, model tiers, and local overrides.

---

## Why Upgrade to `v4.1.0` & Heal Split-Brain Now

`v4.1.0` delivers six major upgrades alongside the universal `v3.5`–`v4.0.0` split-brain healer:

- **`20/20` Native Blood Crates (`fractalpus-native self-test --json`):** Prebuilt, SHA-256-verified 3-OS native binary covering all `20/20` Blood crates with default-ON hot-path cutover and fail-closed pure-Python fallback.
- **Yin-Yang 4-System Cognitive Stack (`setup-keys`):** Composes deterministic Blood S0 verification, calibrated Jev `1.16.0` S1 gates, embedded OpenRouter DeepSeek `V4.1-1214` S2 reasoning, and Agentic `L0–L4` orchestration via unified `fractalpus setup-keys`.
- **Auto-Composer `smartscript.v2`:** Recursively composes deterministic commands, Jev S1 gates, Blood verifiers, and `embedded_s2` nodes into graduated `smartscript.v2` DAGs with `6/6` self-healing fleet packs.
- **Zero-Touch Day-0 Habitation:** Cellular `session_start` split, `<10ms` SessionStart hydration, hereditary PCP, relocated plugin state, and hook liveness canary.
- **Universal `v3.5–v4.0.0` Split-Brain Healer & `--local-main` Self-Upgrade:** Eliminates multi-Python split-brain, stale MCP `[WinError 32]` locks, `[WinError 3]` debris staging crashes (whitelist-only local staging), and `-I -S -B` hook canary confusion.

Older `v3.5`–`v4.0.0` installations commonly hit four failure modes that this rescue healer eliminates:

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

Install the pinned `v4.1.0` wheel directly (zero external dependencies):
```bash
pip install --upgrade --force-reinstall https://github.com/josh-p-dev/Fractalpus/releases/download/v4.1.0/fractalpus-4.1.0-py3-none-any.whl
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
