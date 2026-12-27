# Upgrade & Migration Guide (`v3.9.x` -> `v4.0.0` "FOOM")

> **Single Source of Truth** for upgrading existing downstream Fractalpus installations from **`v3.9.x`** to **`v4.0.0` — "FOOM"** (Zero Pop-ups Edition) while preserving your `.ops/` mission state, model tiers, and local overrides.

---

## Why Upgrade to `v4.0.0`

Upgrading to **`v4.0.0` ("FOOM")** delivers the latest wheel, plugin/skills (**19 bundled skills**, **88 top-level CLI commands**, **5×10 PCP matrix**), `16`-crate native Blood acceleration, and critical downstream reliability fixes:

- **Clean `<3s` Day-0 Install & Workspace-Targeted Living MCP:** Zero-config `fractalpus init --auto` stack profiling, Day-0 polyglot AST cartography (`<=4KB` C5 Arrival Tablets in Blood), and a zero-dependency local Living MCP server (`roots/list` workspace auto-resolution, unified Octopus tool surface).
- **Zero Windows Console Pop-ups (Epic `#2564`):** `CREATE_NO_WINDOW` (plus `SW_HIDE`) is now enforced across all 22 hook subprocesses (`PR #2577`) as well as autopilot, canary, bus, comms, and Astra runners (`PR #2578`) — eliminating disruptive console flashes on Windows / Miniconda setups.
- **3-Layer Anti-Brick Shield (`python -I -S -B` Canary):** Pure-stdlib Bucket-A hook law, isolated `python -I -S -B` hook isolation canary (`fractalpus/hook_isolation_canary.py` verifying `5/5` probes outside site-packages and checkout), and atomic A/B plugin staging with auto-rollback and watchdog supervision.
- **Prebuilt SHA-256 `16`-Crate `fractalpus-native` Binary (Zero Compiler Setup):** Automatic SHA-256-verified 3-OS native Blood (`v0.0.23`) binary install across `16` crates (including `lifecycle` native installer/doctor and `sys_ffi`) with zero local compiler required and fail-closed pure-Python fallback if unavailable.
- **Downstream Field-Report Fixes (`#2588` / `PR #2599`):** Scoped public hygiene checks cleanly for downstream consumer repositories (`is_fractalpus_self: false`), deferred Day-0 native downloads (`PR #2554`), and hardened `pre-pr-verify` isolated-venv execution.
- **Hosted-Jev System-1 API (Optional):** `jev-1.16.0` runs via the hosted HTTPS API (`https://api.typesafe.ai`) with deterministic offline parity; only local deterministic tiers (`UIA` / `DXGI` / `DOM` / `SmartScripts`) execute at `$0` local.

All upgrades run **without overwriting** your project's `.ops/` mission state, model tiers, or local overrides.

**Just Tell Your Agent...**
> *"Upgrade Fractalpus to `v4.0.0`, preserve our `.ops/` config, and verify with `fractalpus doctor --json`, `fractalpus capabilities --json`, and the `python -I -S -B` hook isolation canary."*

---

## Step 1: Preserve Your `.ops/` State & Preferences

Before upgrading, confirm your project-specific files in `.ops/` are intact (they are preserved automatically during upgrade):
- `.ops/MISSION.json` — Active mission & milestone state
- `.ops/fractalpus.json` — Project model tiers and org routing
- `.ops/fractalpus.local.json` — Machine-local overrides (gitignored)

*(Optional safety check)*:
```bash
git status -s
```

---

## Step 2: Upgrade Wheel, Plugin & Hooks

### Option A: Upgrade Directly from GitHub (Recommended)
```bash
fractalpus upgrade --from-github --latest --auto-upgrade
```
*(To track the latest commit on `main` instead of the pinned `v4.0.0` release wheel, pass `--ref main`.)*

### Option B: Upgrade from the Pinned `v4.0.0` Release Wheel
```bash
pip install --upgrade https://github.com/josh-p-dev/Fractalpus/releases/download/v4.0.0/fractalpus-4.0.0-py3-none-any.whl
fractalpus install --mode copy --force
fractalpus init --sync
```

> **Windows Multi-Interpreter Tip:** If you have multiple Python installations on `PATH` (for example, Miniconda + python.org + virtualenv), upgrade and verify using the exact interpreter your harness launches (`python -m pip install --upgrade ...` or `py -3 -m pip install --upgrade ...`, and verify `where python` / `python -c "import fractalpus; print(fractalpus.__version__)"`) so hooks and CLI resolve the same `4.0.0` wheel.

This updates:
1. The `fractalpus` Python package/CLI and prebuilt SHA-256 `16`-crate `fractalpus-native` binary (with fail-closed Python fallback)
2. Bundled plugin tree (19 skills, 5×10 PCP matrix, 22 silent Windows-safe hook subprocess calls) and harness manifests
3. Managed sections of `AGENTS.md` and git hooks

---

## Step 3: Verify the Upgrade

Run the verification suite after upgrading:
```bash
fractalpus doctor --json
fractalpus capabilities --json
python -I -S -B fractalpus/hook_isolation_canary.py --strict
```

- `fractalpus doctor --json` confirms CLI, hooks, `.ops/` schema, lockfile sync, and optional Hosted-Jev (`jev-1.16.0`) readiness.
- `fractalpus capabilities --json` confirms all capabilities are discovered and healthy.
- `hook_isolation_canary --strict` confirms `5/5` isolated hook probes pass with zero eager non-stdlib imports.
