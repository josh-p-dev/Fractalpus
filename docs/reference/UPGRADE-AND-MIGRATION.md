# Upgrade & Migration Guide (`v3.5.x` -> `v3.6.0`)

> **Single Source of Truth** for upgrading existing downstream Fractalpus installations to **`v3.6.0`** while preserving your `.ops/` mission state and preferences.

---

## What It Does & Why It's Powerful

Upgrading to **`v3.6.0`** brings the latest wheel, plugin/skills (**18 bundled skills**, **62 top-level CLI commands**, **5×9 PCP matrix**), and git hooks — including:
- **Auto-Transmission Gearing (Default-ON):** `gear_state.auto_transmission: true`, `default: "cruise"`, `min_gear: "eco"`, `max_gear: "overdrive"`, and `fanout_cap: null` across all 4 gears.
- **`#unlimited` Parallelism Default:** `topology.max_parallel_*: null` with zero arbitrary slot caps (bounded only by disjoint file ownership and physical backpressure).
- **Zero-Rust Ghost Hands Binary Auto-Download:** `fractalpus upgrade --from-github` automatically downloads the prebuilt Ghost Hands (`cul_cli`) binary with no local Rust toolchain required (`cul.enabled: true`).
- **Rev-32 Shift Budgets:** `yellow_steps: 75`, `red_steps: 100`, `yellow_turns: 15`, `red_turns: 20` (L1/L2/L3), `by_level.L0`: `50`/`60`, `pcp_rotation_compactions: 1`, `red_compactions: 2`.
- **Hosted-Jev System-1 API:** `jev-1.16.0` is an optional **hosted HTTPS API** (`https://api.typesafe.ai`) with deterministic offline parity.

All upgrades run **without overwriting** your project's `.ops/` mission state, model tiers, or local overrides.

**Just Tell Your Agent...**
> *"Upgrade Fractalpus to `v3.6.0`, preserve our `.ops/` config, and verify with `fractalpus doctor --json` and `fractalpus capabilities --json`."*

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

### Option A: Upgrade Directly from GitHub (`main` or `v3.6.0`)
```bash
fractalpus upgrade --from-github --ref main --auto-upgrade
```

### Option B: Upgrade from a Pinned `v3.6.0` Release Wheel
```bash
pip install --upgrade https://github.com/josh-p-dev/Fractalpus/releases/download/v3.6.0/fractalpus-3.6.0-py3-none-any.whl
fractalpus init --sync
```

This updates:
1. The `fractalpus` Python package/CLI and prebuilt zero-Rust Ghost Hands binary
2. Bundled plugin tree (18 skills, 5×9 PCP matrix) and harness manifests
3. Managed sections of `AGENTS.md` and git hooks

---

## Step 3: Verify the Upgrade

Run both verification commands:
```bash
fractalpus doctor --json
fractalpus capabilities --json
```

- `fractalpus doctor --json` confirms CLI, hooks, `.ops/` schema, Rev-32 shift budgets, and optional Hosted-Jev (`jev-1.16.0`) readiness.
- `fractalpus capabilities --json` confirms all capabilities are discovered and healthy.
