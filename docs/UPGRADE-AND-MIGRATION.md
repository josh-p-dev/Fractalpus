# Upgrade & Migration Guide (v2.14.0 -> v2.15.0)

> **Single Source of Truth** for upgrading existing downstream Fractalpus v2.14.0 installations to **v2.15.0** while preserving your `.ops/` mission state and preferences.

---

## What It Does & Why It's Powerful

Upgrading to **v2.15.0** brings the latest wheel, ChatGPT Desktop plugin/skills, and git hooks—including 8-state capability discovery, durable `org_bus` inbox semantics, Jev System-1 reflex gates, and cross-family peer review—**without overwriting** your project's `.ops/` mission state, model tiers, or local overrides.

**Just Tell Your Agent...**
> *"Upgrade Fractalpus from v2.14.0 to v2.15.0, preserve our `.ops/` config, and verify with `fractalpus doctor --json` and `fractalpus capabilities --json`."*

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

### Option A: Upgrade Directly from GitHub (`main`)
```bash
fractalpus upgrade --from-github --ref main --auto-upgrade
```

### Option B: Upgrade from a Pinned Release Wheel
```bash
pip install --upgrade <path-or-url-to-fractalpus-2.15.0-wheel.whl>
fractalpus init --sync
```

This updates:
1. The `fractalpus` Python package/CLI
2. `.agents/skills/` and ChatGPT Desktop plugin manifests
3. Managed sections of `AGENTS.md` and git hooks

---

## Step 3: Verify the Upgrade

Run both verification commands:
```bash
fractalpus doctor --json
fractalpus capabilities --json
```

- `fractalpus doctor --json` confirms CLI, hooks, `.ops/` schema, and optional Jev System-1 readiness.
- `fractalpus capabilities --json` confirms all 8-state capabilities are discovered and healthy.
