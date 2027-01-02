---
name: smartscripts
description: Record, compile, shadow-verify, inspect. And run fast reusable workflows backed by SmartScripts v2 (smartscript.v2). (Fractalpus)
autonomic_hooks: ["post_tool_use", "pattern_graduation", "post_wave", "pattern_miner"]
triggers: ["smartscripts", "hunt-smartscripts", "compose-now", "auto-composer"]
cli_verb: "fractalpus smartscripts"
disable-slash-command: true
---

# `smartscripts` — Reusable Workflows (`smartscript.v2`)

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [guide](slashCommand;guide) or [fractalpus](slashCommand;fractalpus) instead. Kept for hook and agent references.

> **Completion invariant:** Operational completion of a SmartScript (`exit_code == 0` / `operational_ok`) confirms only that its declared sub-steps ran, never that the user's end-to-end objective is complete. After a preflight or partial SmartScript passes, continue with direct domain tools or delegation until the real outcome is verified (`objective_status="complete"`).

Record, compile, shadow-verify, inspect, and run fast, SHA-256-sealed reusable workflows powered by **SmartScripts v2** (`fractalpus smartscripts`). Workflows combine deterministic local steps (`$0`, fast), optional hosted **`jev-1.16.0`** decision gates (`<JEV_API_BASE>/v1/systemone` from `fractalpus.config.json`, paid API — never local or `$0`), and optional OpenRouter `:floor` synthesis (`deepseek/deepseek-v4.1-flash-1214:floor`, `provider.sort="price"`).

## 0. Context Inspection, Emergent Interview & Durable Preferences

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get smartscripts --repo-root . --json
   fractalpus skill-config parse-nl smartscripts --prompt "<user text>" --repo-root . --json
   ```
2. Inspect live repository context and run an emergent adaptive interview (zero static menus) using `fractalpus/skill_prefs/emergent_interview.py`:
   - Call `inspect_project_context` to detect existing `.ops/smartscripts/` packs, active recording sessions, git status, and key/store health.
   - When `onboarded == false`, the target workflow action or promotion scope is ambiguous, or the user asks to reconfigure, call `generate_emergent_interview` to synthesize only the high-signal questions grounded in live store state (for example: record/compile vs. inspect/run vs. doctor, and repo-local vs. cross-project promotion tier).
   - Call `render_ask_question_payload` and present the adaptive choices via Antigravity's native **`ask_question`** tool.
   - Call `build_parameterized_execution_spec` to lock the selected workflow plan into an executable spec.
3. Persist durable defaults when onboarding or reconfiguring:
   ```bash
   fractalpus skill-config set smartscripts --scope repo --mark-onboarded --set key=value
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

See **`smartscripts/packs/podcast-studio.smartscript.json`** — our flagship 6-stage modular SmartScript powering [podcast](slashCommand;podcast) (`stage_1_research_swarm` -> `stage_2_humanizer_showrunner` -> `stage_3_anti_slop_gate` -> `stage_4_cuesheet_compile` -> `stage_5_tts_render` -> `stage_6_master_and_qa`):

```bash
fractalpus podcast smartscript --show --json
```

## 4. Quality & Calibration Gates

```bash
fractalpus jev-craft lint --input pack.json --json
fractalpus perturbation audit --repo . --json
fractalpus deliverable-qa verify --kind <kind> --artifact <path> --out .ops/qa_receipt.json --json
```

## 1-Tap Contextual Handoffs
Offer only the next steps relevant to the outcome using native auto-invoke syntax:
- [podcast](slashCommand;podcast) — Run the flagship 6-stage `podcast-studio` SmartScript end-to-end.
- [ghost-hands](slashCommand;ghost-hands) — Pair desktop or parallel browser automation with a compiled SmartScript workflow.
- [setup](slashCommand;setup) — Configure hosted `jev-1.16.0` or OpenRouter `:floor` keys for decision gates and synthesis steps.
- [anti-monkey-paw](slashCommand;anti-monkey-paw) — Audit compiled SmartScript receipts and shadow-verification results for silent fallbacks.
- [megaswarm](slashCommand;megaswarm) — Graduate a verified SmartScript pack via PR and stream-merge to `main`.
- [feedback](slashCommand;feedback) — Capture local-only SmartScripts friction or workflow improvement ideas.
