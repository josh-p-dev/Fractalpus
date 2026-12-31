---
name: smartscripts
description: >-
  Record, compile, shadow-verify, inspect, and run fast reusable workflows
  backed by SmartScripts v2 (smartscript.v2).
autonomic_hooks: ["post_tool_use", "pattern_graduation", "post_wave", "pattern_miner"]
triggers: ["smartscripts", "hunt-smartscripts", "compose-now", "auto-composer"]
cli_verb: "fractalpus smartscripts"
---

# `[smartscripts](slashCommand;smartscripts)` — Reusable Workflows (`smartscript.v2`)

Record, compile, shadow-verify, inspect, and run fast, SHA-256-sealed reusable workflows powered by **SmartScripts v2** (`fractalpus smartscripts`). Workflows combine deterministic local steps (`$0`, fast), optional hosted **`jev-1.16.0`** decision gates (`https://api.typesafe.ai/v1/systemone`, paid API — never local or `$0`), and optional OpenRouter `:floor` synthesis (`deepseek/deepseek-v4.1-flash-1214:floor`, `provider.sort="price"`).

## 0. First-Run Mini-Onboarding & Durable Preferences

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get smartscripts --repo-root . --json
   fractalpus skill-config parse-nl smartscripts --prompt "<user text>" --repo-root . --json
   ```
2. On first run (`onboarded == false`), when key choices aren't specified, or when the user asks to reconfigure, run **1–2 crisp rounds** of Antigravity's native **`ask_question`** multiple-choice UI (write-ins supported via Antigravity's built-in `"Other"` option):
   - **Workflow action:** `(Recommended) List, inspect & run existing SmartScripts` | `Record & compile a new live SmartScript` | `Run store health check (doctor)`
   - **Promotion tier default:** `(Recommended) Repo-local (.ops/smartscripts/)` | `Local cross-project (~/.smartscript-depot/packs/)` | `Preview graduation PR (dry-run)`
3. Persist choices durably:
   ```bash
   fractalpus skill-config set smartscripts --scope repo --mark-onboarded --json-patch '<json>'
   ```
   *(On repeat runs, apply saved defaults seamlessly and honor one-off natural-language overrides without nagging.)*

## 1. Live Recording & SHA-256-Sealed Compilation (`AG-RSI-1`)

Record a real multi-step execution (`>= 2` steps required by `AG-RSI-1`), compile with `--require-live`, and activate via `shadow-verify --auto-activate`:

```bash
# 1. Start a live recording session
fractalpus smartscripts record-start --workflow my-check --json

# 2. Record >= 2 real steps (in Windows PowerShell 5.1, quote '--' when separating command args!)
fractalpus smartscripts record-step --session <SESSION_ID> -- git status -sb
fractalpus smartscripts record-step --session <SESSION_ID> -- python -B -m pytest -q tests/test_human_slash_commands.py

# 3. Finish the recording session
fractalpus smartscripts record-finish --session <SESSION_ID> --json

# 4. Compile into a SHA-256-sealed SmartScript (requires live provenance)
fractalpus smartscripts compile --workflow my-check --require-live --json

# 5. Shadow-verify and auto-activate
fractalpus smartscripts shadow-verify <SKILL_ID> --auto-activate --json
```

> **Windows PowerShell 5.1 note:** PowerShell consumes bare `--` as its own end-of-parameters token. Quote `'--'` (e.g. `fractalpus smartscripts record-step --session <ID> '--' git status -sb`) when invoking from PowerShell 5.1.

## 2. Inspect, List, Run & Doctor

```bash
# List compiled SmartScripts in the store
fractalpus smartscripts list --json

# Inspect manifest & verify SHA-256 integrity
fractalpus smartscripts inspect <SKILL_ID> --json

# Run an active SmartScript (supports --dry-run, --input K=V, --auto-heal)
fractalpus smartscripts run <SKILL_ID> --json

# Run health and integrity diagnostics on the SmartScript store
fractalpus smartscripts doctor --json

# Roll back to a previous known-good version
fractalpus smartscripts rollback <SKILL_ID> --to-version <N> --json

# Preview or graduate a verified SmartScript
fractalpus smartscripts graduate <SKILL_ID> --dry-run --json
```

## 3. Flagship Showcase: `podcast-studio`

See **`smartscripts/packs/podcast-studio.smartscript.json`** — our flagship 6-stage modular SmartScript powering `[podcast](slashCommand;podcast)` (`stage_1_research_swarm` -> `stage_2_humanizer_showrunner` -> `stage_3_anti_slop_gate` -> `stage_4_cuesheet_compile` -> `stage_5_tts_render` -> `stage_6_master_and_qa`):

```bash
fractalpus podcast smartscript --show --json
```

## 4. Quality & Calibration Gates

```bash
fractalpus jev-craft lint --input pack.json --json
fractalpus perturbation audit --repo . --json
fractalpus deliverable-qa verify --kind <kind> --artifact <path> --out .ops/qa_receipt.json --json
```
