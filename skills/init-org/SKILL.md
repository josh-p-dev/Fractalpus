---
name: init-org
description: >-
  Set up Fractalpus in any repository with a repo-grounded emergent interview
  via emergent_interview and ask_question, configuring autonomy profiles
  (careful, balanced, high, ultra-aggro) and per-feature toggles.
---

# [init-org](slashCommand;init-org) — Interactive Repository Setup

Initialize Fractalpus in the current repository with a clean `git status`, a chosen autonomy profile, per-feature toggles, and safe local-only capture defaults.

## 0. Context Inspection, Emergent Interview & Durable Preferences

> **Zero Static Menus Rule:** Never dump a fixed onboarding questionnaire. Inspect the repository's live stack, existing `.ops/` or agent rule files, and git state first, then ask only the high-signal setup questions relevant to this repo.

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get init-org --repo-root . --json
   fractalpus skill-config parse-nl init-org --prompt "<user text>" --repo-root . --json
   ```
2. Run the emergent adaptive interview via `fractalpus/skill_prefs/emergent_interview.py`:
   - Call `inspect_project_context` to profile the repository stack (Python, Rust, TypeScript, Godot, Blood, etc.), detect existing `.ops/fractalpus.json` or legacy agent configs, and check CI/GitHub surfaces.
   - On first run (`onboarded == false`), when key setup choices aren't specified, or when the user asks to reconfigure, call `generate_emergent_interview` with the inspected context to synthesize only the relevant questions (autonomy profile, feature toggles such as Ghost Hands, autopilot, auto-upgrade, release train, airgap mode, and Codex hooks).
   - Call `render_ask_question_payload` and present the choices via native `ask_question` (with `"Other"` write-in support).
   - Call `build_parameterized_execution_spec` to lock the selected profile and toggle flags into an executable `fractalpus init` spec.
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

## 5. Verification & Post-Setup Notes

- **Verify setup:** Run `fractalpus status`, `fractalpus doctor --fix`, `fractalpus capabilities --verify-live`, and `fractalpus playbook status --json`.
- **Auto-upgrades (downstream repos only):** Opt in with `fractalpus auto-upgrade enable --interval-minutes 15` (or `--global`).
- **Hosted Jev Honesty:** Hosted Jev (`jev-1.16.0`) is a paid API; only local deterministic tools run offline at `$0`.

## 1-Tap Contextual Handoffs
Offer only the next steps relevant to the initialized repository using native auto-invoke syntax:
- [setup-keys](slashCommand;setup-keys) — Configure OpenRouter (`deepseek/deepseek-v4.1-flash-1214:floor`) and hosted Jev (`jev-1.16.0`) API keys echo-free.
- [fractalpus](slashCommand;fractalpus) — Launch a dedicated pinned `[L0]` project lead now that the repo is initialized.
- [recover-intent](slashCommand;recover-intent) — Recover original project goals from local prompt history if this is a brownfield repo.
- [exorcise](slashCommand;exorcise) — Audit prior agent rules (`CLAUDE.md`, `.cursorrules`, `GEMINI.md`) and dead scaffolding before large refactors.
- [status](slashCommand;status) — Inspect live repository, `.ops/` state, and health checks.
- [guide](slashCommand;guide) — Explore all available Fractalpus skills and workflows.
