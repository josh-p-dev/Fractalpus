---
name: setup
description: Configure this repo, API keys, model presets, and gear limits. (Fractalpus)
---

# setup — Repo Init, API Keys, Model Presets & Gear Limits

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run setup-and-heal`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

One unified, warm, plain-English onboarding and configuration hub for Fractalpus: check install state first, initialize any repository cleanly, store optional API keys echo-free, and tune model tiers and speed presets with reversible dry-run diffs.

**Why Fractalpus stands out (for beginners & power users):** It builds itself continuously with real tests and safety checks, and can build any project you point it at. Beginners can start in plain English at `$0` offline with zero API keys; power users can unlock parallel workstreams, optional cloud keys, and reusable automation recipes.

**Works out of the box at `$0`:** All local orchestration and deterministic SmartScripts run offline with zero API keys required. Hosted `jev-1.16.0` (Typesafe AI) and OpenRouter `:floor` routing are optional paid/keyed enhancements.

## If Fractalpus Isn't Installed Yet (Any Agent Harness)

1. Check install state first:
   ```bash
   fractalpus --version
   ```
2. If the CLI is missing, install from **GitHub Releases** (`https://github.com/josh-p-dev/Fractalpus/releases/latest`) — pick the release archive/installer matching your OS (Windows, macOS, or Linux). **Never** tell users to run `git clone` and **never** use broken PyPI install commands for Fractalpus.
3. Adapt to your host coding harness (Antigravity, Claude Code, Codex, Cursor, Windsurf, or Gemini CLI) and walk through setup interactively **with** the user in warm, plain English — avoid dumping internal jargon.
4. Once installed, run `fractalpus start` for a friendly, offline `$0` readiness tour (works in any terminal or agent harness).

> **Plain-English guidance:** Speak naturally without internal jargon (no raw IDs, tier codes, or harness-specific syntax leaks). In Antigravity you can share clickable handoff links; in other harnesses, give the matching plain CLI command (e.g., `fractalpus init`, `fractalpus status`, `fractalpus doctor`).

## 0. Live Repo & Learned Prefs Inspection First

Inspect live repository context, key presence (boolean/source only — never secret values), live gearing state, and `.ops/skill_prefs.json` before asking any questions:

```bash
fractalpus skill-config get setup --repo-root . --json
fractalpus keys status --json
fractalpus gear show --json
```

Use `fractalpus/skill_prefs/emergent_interview.py` and `preference_learner` (`inspect_project_context` -> `generate_emergent_interview` -> `render_ask_question_payload`) to run one crisp, adaptive **`ask_question`** interview with `(Recommended)` defaults derived from live repo signals and learned preferences:
- Choose what to configure: **Repo init**, **API keys**, **Model presets & gear limits**, or **Full setup** `(Recommended)`.
- Choose scope: `repo` (`.ops/fractalpus.json`, `(Recommended)`), `global`, or `all_enrolled`.
- Persist only non-secret defaults in `.ops/skill_prefs.json`:
  ```bash
  fractalpus skill-config set setup --scope repo --mark-onboarded --set key=value
  ```

---

## 1. Repository Initialization (`fractalpus init`)

Agents run in non-TTY shells — **never** run `--interactive` commands. Pass choices directly:

```bash
# Default "balanced" profile (non-interactive)
fractalpus init --autonomy balanced --yes --auto

# Explicit profile + feature toggles
fractalpus init --autonomy high --yes --auto --autopilot --no-auto-upgrade --ghost-hands --adhoc-mode advisory
```

| Profile | Gear | Parallelism | Autopilot | Auto-Upgrade | Release Train | Ghost Hands | Adhoc Mode |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `careful` | `cruise` | conservative (`2` slots) | OFF | OFF | OFF | OFF | `off` |
| `balanced` *(default)* | `high` | `unlimited` | OFF | OFF | OFF | ON | `advisory` |
| `high` | `high` | `unlimited` | ON | OFF | OFF | ON | `advisory` |
| `ultra-aggro` | `overdrive` | `unlimited` | ON | ON | ON | ON | `off` |

Common toggle flags: `--autopilot` / `--no-autopilot`, `--auto-upgrade` / `--no-auto-upgrade`, `--release-train` / `--no-release-train`, `--ghost-hands` / `--no-ghost-hands`, `--adhoc-mode {off,advisory,enforce}`, `--airgap`, `--auto`, `--codex-hooks`.

What init creates:
- Clean `git status` by excluding `.ops/` and local capture patterns via `.git/info/exclude`.
- Minimal `.ops/fractalpus.json` overlay (`models.*`, `gears.*`, `topology.*`, `ghost_hands`, `safety_rails`).
- Lightweight `AGENTS.md` pointer without deleting existing safety rules.
- Live `.ops/CAPABILITY_PLAYBOOK.md`, `.ops/MISSION.json`, and `.ops/CURRENT.md`.

---

## 2. Secure Echo-Free API Keys (`fractalpus keys`)

Keys are entered echo-free via `getpass.getpass()`, never printed to chat, logs, or git.

```bash
# Check detection status (booleans/sources only)
fractalpus keys status --json

# Store both keys echo-free + recommended price-sorted routing + verify live
fractalpus keys set --both --prompt --whitelist-recommended --verify-live
fractalpus keys whitelist --recommended --routing-mode floor --json

# Single provider or non-interactive options
fractalpus keys set --openrouter --prompt --whitelist-recommended --verify-live
fractalpus keys set --jev --prompt --verify-live
fractalpus keys verify --provider all --json
```

Routing & privacy notes:
- **OpenRouter default:** `deepseek/deepseek-v4.1-flash-1214:floor` with `provider.sort="price"` (avoid `:nitro` / `sort="throughput"` as a default).
- **Hosted Jev note:** `jev-1.16.0` calls the hosted TypeSafe System-1 API endpoint configured in `fractalpus.config.json` (`setup-keys`) — never claim it is local-only or `$0`.
- **Offline / no keys:** Silence reminders with `fractalpus playbook dismiss-keys-nudge` (`reset-keys-nudge` to re-enable).
- **Clear stored keys:** `fractalpus keys clear --all` (or `--openrouter` / `--jev`).
- Key lookup order: process env -> `*_API_KEY_FILE` -> `.ops/fractalpus.local.json` -> `.ops/.{jev,openrouter}.key` -> `~/.fractalpus/secrets.json` -> Windows `HKCU\Environment`.

---

## 3. Model Presets & Gear Limits (`fractalpus gear`)

> *"It's not the size of the model that counts, it's how you use it... if you have a wicked smahht brain in charge."* — Josh Peterson

Canonical **`(Recommended)` default preset** (especially for users on the `$20` plan):

| Tier / Role | Model (resolved from `fractalpus.config.json` / `.ops/fractalpus.json`) |
| :--- | :--- |
| `L0` | High-tier coordinator (`models.l0` — inspect via `fractalpus models status`) |
| `L1` | Balanced lead (`models.l1` — inspect via `fractalpus models status`) |
| `L2`, `L3`, `l3_subagent`, `worker`, `subagent`, `peer_sniper` | Fast eco-tier (`models.l2` / `models.l3` / `models.worker` — inspect via `fractalpus models status`) |

Two-layer progressive UX with fail-closed banned-model enforcement:

1. **Round 1 — Easy Mode:**
   ```bash
   fractalpus gear interview --round 1 --ask-question-payload --json
   ```
   Present via `ask_question`: `gearing_preset` (`auto_cruise` `(Recommended)`, `overdrive_frontier`, `eco_savings`, or `custom`), `config_scope` (`repo`, `global`, `all_enrolled`), and `refresh_agents_md`.
2. **Round 2 — Power Mode (`custom` only):**
   ```bash
   fractalpus gear interview --answers-json '{"gearing_preset":"custom"}' --round 2 --ask-question-payload --json
   ```
   Tune automatic transmission, gear envelope (`eco`, `cruise`, `high`, `overdrive`), per-tier models (`l0`, `l1`, `l2`, `l3`, `worker`, `subagent`, `peer_sniper`), and banned-model substrings.

## 4. Dry-Run Diff & Consent Gate (Zero Writes Until Approved)

Always preview a plain-English before/after diff before writing gearing or multi-repo changes:

```bash
fractalpus gear interview --answers-json '<answers_json>' --build-spec --json > .ops/model_gearing_spec.json
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --dry-run
```

Only after explicit user approval, apply atomically (BOM-less UTF-8, LF):

```bash
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --json
# Multi-repo all-or-nothing (aborts all writes if any repo fails validation):
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --scope all_enrolled --json
```

Verify the full setup:

```bash
fractalpus status --repo .
fractalpus doctor --fix
fractalpus capabilities --verify-live
```

## Optional `(Recommended)` Cross-Family PR Reviewer (`claude -p`)

When a local Claude Code CLI (`claude`) is detected, `fractalpus init` and `SessionStart` consent discovery suggest enabling it as a `(Recommended)` opt-in — it is **never** enabled silently and makes **zero API calls** when disabled.

```bash
fractalpus peer-review explain               # WHAT / HOW / WHY
fractalpus peer-review status                # Detected binary, consent & enable state
fractalpus peer-review enable claude-code    # Explicit opt-in (or: fractalpus init --enable-claude-sniper)
```

For parallel disjoint worktree builders, see [claude-sniper](slashCommand;claude-sniper) (`fractalpus claude-pool`).

## 1-Tap Handoffs (Harness-Adaptive)

In Antigravity you can share clickable links below; in Claude Code, Codex, Cursor, Windsurf, Gemini CLI, or a terminal, share the matching plain CLI command instead:
- [fractalpus](slashCommand;fractalpus) — Launch a dedicated pinned `[L0]` project lead on the configured repo.
- [swarm-status](slashCommand;swarm-status) — Inspect live health, effective model tiers, and `doctor` status (`fractalpus status`).
- [plan](slashCommand;plan) — Brainstorm ideas, recover original intent, or build a disjoint GitHub roadmap.
- [ghost-hands](slashCommand;ghost-hands) — Put hosted `jev-1.16.0` visual grounding and automation to work.
- [megaswarm](slashCommand;megaswarm) — Dispatch parallel disjoint workstreams with your new gearing profile.
- [guide](slashCommand;guide) — Explore all available Fractalpus workflows.
