---
name: humanizer
description: Translate dense engineering jargon into plain human language, extensible metaphors (kitchen, pit_crew, organism), and two-host dialogue via Blood-first composable CLI.
---

# Humanizer

Translate technical logs, status reports, and architecture docs into clear human-speak using `fractalpus humanizer` (Blood-first via `fractalpus-native humanizer`, with automatic stdlib fallback).

## Commands

```bash
# Score jargon density
fractalpus humanizer score --text "The orchestrator uses stigmergic backpressure." --json

# Translate via stdin pipe
fractalpus status --json | fractalpus humanizer translate --metaphor kitchen --style warm_banter

# Inspect metaphor pack glossary
fractalpus humanizer metaphor --metaphor pit_crew --json

# Generate two-host dialogue ready for podcast compilation
fractalpus humanizer dialogue --input briefing.md --hosts Maya,Leo --metaphor organism
```

## Composable Flywheel

Pipe `humanizer dialogue` directly into `fractalpus podcast compile-cues --input -` to turn any technical update into a ready-to-render podcast cue sheet.

## Rev 65 4-System Yin-Yang Triad
Blood S0 always runs first (jargon scoring & scrubbing), then optionally enriches via embedded OpenRouter `deepseek/deepseek-v4.1-flash-1214` (alongside Jev S1 & Agentic L0–L4), failing open to deterministic S0 whenever `--deterministic` is passed or no `OPENROUTER_API_KEY` is configured.
