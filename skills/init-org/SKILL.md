---
name: init-org
description: >-
  Set up Fractalpus in any repository with an interactive autonomy profile
  (careful, balanced, high, ultra-aggro) and per-feature toggles.
---

# `[init-org](slashCommand;init-org)` — Interactive Repository Setup

Initialize Fractalpus in the current repository with a clean `git status`, a chosen autonomy profile, per-feature toggles, and safe local-only capture defaults.

## 0. First-Run Mini-Onboarding & Durable Preferences

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get init-org --repo-root . --json
   fractalpus skill-config parse-nl init-org --prompt "<user text>" --repo-root . --json
   ```
2. On first run (`onboarded == false`), when key choices aren't specified, or when the user asks to reconfigure, run **1–2 crisp rounds** of Antigravity's native **`ask_question`** multiple-choice UI (write-ins supported via Antigravity's built-in `"Other"` option):
   - **Autonomy profile:** `(Recommended) balanced (unlimited parallelism, Ghost Hands ON, autopilot OFF)` | `careful (conservative 2 slots, all background automation OFF)` | `high (unlimited parallelism, autopilot ON, Ghost Hands ON)` | `ultra-aggro (overdrive, autopilot + auto-upgrade + release-train ON)`
   - **Feature toggles (multi-select):** `(Recommended) Ghost Hands browser/desktop automation` | `Background autopilot rescue & merge` | `Background auto-upgrade (downstream repos)` | `Continuous release train` | `Airgap privacy mode`
3. Persist choices durably:
   ```bash
   fractalpus skill-config set init-org --scope repo --mark-onboarded --json-patch '<json>'
   ```
   *(On repeat runs, apply saved defaults seamlessly and honor one-off natural-language overrides without nagging.)*

## 1. Pick an Autonomy Profile & Feature Toggles (`v5.5+`)

Run the interactive setup wizard — or pass flags directly in CI or scripts:

```bash
# Interactive setup (autonomy profile + optional toggle overrides)
fractalpus init --interactive

# Fast non-interactive setup using the default "balanced" profile
fractalpus init --yes

# Explicit profile + per-feature toggles
fractalpus init --autonomy balanced --autopilot --no-auto-upgrade --ghost-hands --adhoc-mode advisory
```

### Autonomy Profiles (`--autonomy`)

| Profile | Gear | Parallelism | Autopilot | Auto-Upgrade | Release Train | Ghost Hands | Adhoc Mode |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `careful` | `cruise` | conservative (`2` slots) | OFF | OFF | OFF | OFF | `off` |
| `balanced` *(default)* | `high` | `unlimited` | OFF | OFF | OFF | ON | `advisory` |
| `high` | `high` | `unlimited` | ON | OFF | OFF | ON | `advisory` |
| `ultra-aggro` | `overdrive` | `unlimited` | ON | ON | ON | ON | `off` |

### Individual Toggle Flags

- `--autopilot` / `--no-autopilot` — Background rescue, merge, and CI automation.
- `--auto-upgrade` / `--no-auto-upgrade` — Background Fractalpus release upgrades (off by default on downstream repos; major versions stay blocked unless explicitly allowed).
- `--release-train` / `--no-release-train` — Continuous micro-releases.
- `--ghost-hands` / `--no-ghost-hands` — Browser and desktop automation (syncs `ghost_hands.enabled`).
- `--adhoc-mode {off,advisory,enforce}` — Controls SmartScript adhoc interception.
- `--airgap` — Configures airgap privacy mode and repo-isolated `.ops/` paths.
- `--auto` — Profiles your project stack (Python, Rust, TypeScript, Godot, Blood) and tailors project defaults.
- `--codex-hooks` — Also installs `.codex/hooks.json` and `.codex/run_hook.py`.

## 2. What Setup Creates

1. **Clean `git status`:** Excludes `.ops/` and local capture patterns via `.git/info/exclude` so downstream repos stay spotless even without touching `.gitignore`.
2. **Project Overlay (`.ops/fractalpus.json`):** Stores only your repo overrides on top of `fractalpus.config.json` (`models.*`, `gears.*`, `topology.*`, `shift_budgets.*`, `banned_models`, `ghost_hands`, and `safety_rails`).
3. **Minimal `AGENTS.md`:** Points agents to the shared plugin rules and `.ops/fractalpus.json` without duplicating rule text. Existing safety rules in `AGENTS.md` are never silently deleted.
4. **Live Playbook & State:** Generates `.ops/CAPABILITY_PLAYBOOK.md` (`fractalpus playbook sync --json`), `.ops/MISSION.json`, and `.ops/CURRENT.md`.

Inspect or update settings anytime:

```bash
fractalpus config
fractalpus playbook sync --json
fractalpus preset balanced
fractalpus models set --l0 <model> --l1 <model> --l2 <model> --l3 <model> --l3-subagent <model> --worker <model>
```

## 3. Parallelism & Hardware Budgets

By default (`balanced`, `high`, `ultra-aggro`), concurrency is set to `unlimited` (`null`) — parallel work is bounded only by disjoint file ownership and real RAM/CPU/rate-limit backpressure. Choosing `careful` switches to conservative slots (default `2`), or you can configure limits explicitly:

```bash
python -B -m fractalpus.polyglot_onboard --repo . --interactive
```

| Config Key | Default | CLI Flag |
| :--- | :--- | :--- |
| `topology.max_parallel_l1` | `null` (`unlimited`) | `--max-parallel-l1` |
| `topology.max_parallel_l2_per_l1` | `null` (`unlimited`) | `--max-parallel-l2-per-l1` |
| `topology.max_workers_per_l2` | `null` (`unlimited`) | `--max-workers-per-l2` |
| `topology.max_parallel_l3_per_l2` | `null` (`unlimited`) | `--max-parallel-l3-per-l2` |
| `topology.max_subagents_per_l3` | `null` (`unlimited`) | `--max-subagents-per-l3` |
| `planning.default_max_l2_per_l1` | `null` (`unlimited`) | `--default-max-l2-per-l1` |

## 4. Ghost Hands Privacy Defaults

When `ghost_hands` is enabled (`balanced`, `high`, `ultra-aggro`), browser and desktop automation run autonomously for safe observation and testing, while pausing automatically for logins, MFA, CAPTCHAs, payments, or destructive actions. Screenshots and recordings stay local and excluded from git (`.ops/`, `.ops/captures/`, `*.ghost-hands-capture.png`, `*.ghost-hands-capture.mp4`).

## 5. Optional Next Steps

- **API keys (`[setup-keys](slashCommand;setup-keys)`):** Configure OpenRouter (`deepseek/deepseek-v4.1-flash-1214:floor`) and hosted Jev (`jev-1.16.0`, `https://api.typesafe.ai`) echo-free. Hosted Jev is a paid API; only local deterministic tools run offline at `$0`.
- **Existing repos (`[recover-intent](slashCommand;recover-intent)` and `[exorcise](slashCommand;exorcise)`):** If this repo has prior agent rules or history (`CLAUDE.md`, `.cursorrules`, `GEMINI.md`), recover original goals and audit for cruft before starting large refactors.
- **Auto-upgrades (downstream repos only):** Opt in with `fractalpus auto-upgrade enable --interval-minutes 15` (or `--global`).
- **Verify setup:** Run `fractalpus status`, `fractalpus doctor --fix`, `fractalpus capabilities --verify-live`, and `fractalpus playbook status --json`.
