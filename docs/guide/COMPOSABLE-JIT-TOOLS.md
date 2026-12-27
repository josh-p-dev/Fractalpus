# Composable JIT Tools & Snoop's Dedicated Joint-Roller Culture

Fractalpus treats repeatable engineering workflows as **composable, Unix-pipeable primitives** rather than one-off scripts.

## Snoop's Dedicated Joint-Roller Mantra

> If you roll the same workflow twice (`>= 2x`), stop doing it by hand: build a small, modular, pipeable tool (prefer Blood with a clean Python fallback) and autonomically distill + enforce a `$0` SmartScript. Carry that discipline into every downstream repository.

## Composable Blood-First Piping

Tools expose `--input -` (stdin) and `--json` so they compose cleanly across stages:

```bash
fractalpus status --json \
  | fractalpus humanizer dialogue --metaphor kitchen --hosts Maya,Leo \
  | fractalpus podcast compile-cues --input - --min-minutes 45 --output cue_sheet.json
```

### Key Building Blocks

- **`fractalpus humanizer`** (`score`, `translate`, `metaphor`, `dialogue`): Blood-first jargon scoring and metaphor translation (`kitchen`, `pit_crew`, `organism`) with automatic stdlib fallback.
- **`fractalpus podcast`** (`probe-tts`, `plan`, `compile-cues`, `render`, `verify`): Dynamic Kokoro-82M GPU interpreter discovery (zero hardcoded user paths), checkpoint-resumable chapter synthesis, EBU R128 loudness mastering, and fail-closed duration/silence verification.
- **`$0` Ops SmartScripts** (`humanize-briefing`, `podcast-compile` in `fractalpus/smartscripts/ops_pack.py`): Declarative, downstream-portable recipes that require zero LLM spend.
- **Rev 65 4-System Yin-Yang Triad:** Deterministic Blood S0 + Jev S1 + embedded OpenRouter `deepseek/deepseek-v4.1-flash-1214` + Agentic L0–L4 work together—never deterministic-only when intelligence helps, and always fail-open with `--deterministic`.
