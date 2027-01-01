---
name: model-gearing
description: Interactively configure Fractalpus model tiers, automatic gear shifting. Gear envelopes, and banned-model safety rules with easy 1-tap presets or custom per-tier tuning and reversible dry-run diffs. (Fractalpus)
disable-slash-command: true
---

# `model-gearing` — Easy Model Tiers & Gear Shifting

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [setup](slashCommand;setup) instead. Kept for hook and agent references.

Tune which models power each Fractalpus tier, turn automatic gear shifting on or off, set your allowed gear envelope (`eco`, `cruise`, `high`, `overdrive`), and review every change as a plain-English before/after diff before anything is written.

- **Progressive 2-Layer UX:**
  - **Layer 1 — Easy Mode (10-second default):** Pick a 1-tap preset (`auto_cruise`, `overdrive_frontier`, `eco_savings`) and choose your scope (`repo`, `global`, or `all_enrolled`).
  - **Layer 2 — Power Mode (expandable on `custom`):** Fine-tune individual model tiers, gear envelope bounds, automatic transmission, and banned-model safety rules.
- **3-Way Multi-Repo Scope:** Apply to this `repo` only, your `global` default, or `all_enrolled` workspaces at once with a per-repo Before -> After summary table and all-or-nothing fail-closed validation.
- **Always safe and reversible:** Preview a dry-run diff or multi-repo table first, reject banned models fail-closed, and keep repo-local changes isolated from global defaults.

## 1. Inspect Live Context & Run Round 1 — Easy Mode (10s)

Read the live gearing state and generate Round 1 choices without forcing any TTY prompts:

```bash
fractalpus gear show --json
fractalpus gear interview --round 1 --ask-question-payload --json
```

Present the returned questions using Antigravity's native **`ask_question`** tool:
- `gearing_preset` — `auto_cruise` (recommended), `overdrive_frontier`, `eco_savings`, or `custom` (opens Round 2 Power Mode)
- `config_scope` — 3-way scope selector:
  - `repo` (`.ops/fractalpus.json`, recommended) — this repo only
  - `global` (`~/.config/fractalpus/config.json`) — global user default
  - `all_enrolled` — all enrolled repos discovered from the multi-repo hub, with a per-repo Before -> After summary table
- `refresh_agents_md` — keep `AGENTS.md` unchanged (recommended) or refresh its managed model-tier summary

## 2. Optional Round 2 — Expandable Power Mode (`custom`)

If the user picks `custom`, generate Round 2 with dynamically derived allowed models from effective config (never static hardcoded menus):

```bash
fractalpus gear interview --answers-json '{"gearing_preset":"custom"}' --round 2 --ask-question-payload --json
```

Present the follow-up choices via **`ask_question`**:
- Automatic transmission (`enabled` / `disabled`)
- Allowed gear envelope (`min_gear..max_gear`)
- Per-tier models (`l0`, `l1`, `l2`, `l3`, `worker`, `subagent`, `peer_sniper`)
- Banned-model safety policy (keep current bans or add extra substrings)

## 3. Build Spec & Preview Dry-Run Diff (Zero Writes)

Compile the selected answers into a deterministic JSON execution spec, then preview the exact plain-English before/after diff:

```bash
fractalpus gear interview --answers-json '<answers_json>' --build-spec --json > .ops/model_gearing_spec.json
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --dry-run
```

Show the user the before/after diff and confirm before applying. Banned models and invalid gear envelopes (such as `min_gear > max_gear`) are rejected automatically in both `--dry-run` and apply modes without modifying any file.

## 4. Apply Atomically

Apply the approved spec with atomic UTF-8 (no BOM, LF) writes:

```bash
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --json
```

Optional overrides on `apply-spec`:
- `--scope repo`, `--scope global`, or `--scope all_enrolled` to override where the spec is saved
- `--hub-dir <path>` to point `all_enrolled` discovery at a specific multi-repo hub directory
- `--target-repo <path>` (repeatable) to include explicit target repositories in `all_enrolled` mode
- `--config <path>` to target an explicit config JSON file
- `--refresh-agents-md` to update only the managed model-tier lines inside `AGENTS.md` (preserving all custom project rules)

### Multi-Repo (`all_enrolled`) Per-Repo Before -> After Table & Fail-Closed Atomicity

When `all_enrolled` is selected, Fractalpus validates every target repository **before** writing a single file. If any repo fails a banned-model, envelope, or path-safety check, the entire run aborts with zero writes across all repos. In `--dry-run` and apply modes, it prints a crisp per-repo Before -> After summary table:

```bash
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --scope all_enrolled --dry-run
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --scope all_enrolled --json
```

## Safety & UX Rules

- **Plain English by Default:** Summarize gear and model changes clearly without dumping raw internal JSON or jargon unless asked.
- **No TTY Traps:** Always use `fractalpus gear interview` and `fractalpus gear apply-spec` with `--json` / `--ask-question-payload` instead of interactive shell prompts.
- **Fail-Closed Bans:** Never bypass banned-model rules or write invalid gear envelopes. Universal and environment bans (`FRACTALPUS_BANNED_MODELS`) always win.

## 1-Tap Contextual Handoffs
- [swarm-status](slashCommand;swarm-status) — Verify effective model tiers and overall org health after applying changes.
- [megaswarm](slashCommand;megaswarm) — Put your new gearing profile to work across parallel disjoint workstreams.
- [setup](slashCommand;setup) — Configure or verify optional OpenRouter and Jev API keys.
- [ambitionmaxx](slashCommand;ambitionmaxx) — Push hard architectural work with your updated gearing envelope.
- [guide](slashCommand;guide) — Discover the next best Fractalpus workflow for this repository.
