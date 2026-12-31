---
name: podcast
description: >-
  Turn any repo, git history, swarm run, or topic into a zero-slop multi-host
  podcast or voice memo via modular SmartScripts and local or cloud TTS — driven
  by an emergent context-grounded interview via emergent_interview and
  ask_question.
---

# [podcast](slashCommand;podcast) — Zero-Slop Multi-Host Podcast & Voice Memo Studio

Turn any repository, git history, active swarm wave, or custom topic into a crisp, zero-slop multi-host podcast or solo voice memo — powered by the modular 6-stage `podcast-studio` SmartScript and local (`$0` Kokoro-82M / OS voice) or cloud (Gemini 3.8 Multi-Speaker, OpenAI, ElevenLabs) TTS.

## 1. Context Inspection, Emergent Interview & Durable Preferences

> **Zero Static Menus Rule:** Never dump a fixed multi-round questionnaire. Inspect the live repository, recent commits, active `.ops/` waves, and available TTS engines first, then ask only the high-signal questions that matter for this episode.

1. **Check saved preferences & parse natural-language overrides:**
   ```bash
   fractalpus skill-config get podcast --repo-root . --json
   fractalpus skill-config parse-nl podcast --prompt "<user text>" --repo-root . --json
   ```
   *(If the CLI is older or uninitialized, fall back gracefully to the emergent interview.)*

2. **Run the Emergent Adaptive Interview (`ask_question`):**
   - Trigger when `onboarded == false`, when the user runs bare [podcast](slashCommand;podcast) with no durable config yet, when key episode choices are ambiguous, or when the user asks to `"configure"` / `"change settings"`.
   - Use `fractalpus/skill_prefs/emergent_interview.py`:
     1. Call `inspect_project_context` (alongside `fractalpus podcast probe-tts --json`) to ground options in actual recent commits, active swarm waves, repo topology, and live local/cloud TTS availability.
     2. Call `generate_emergent_interview` with the inspected context and any parsed natural-language overrides so already-specified knobs are skipped and remaining choices (host count/format, episode length, scope, tone, technical depth, TTS engine, and preference scope) are tailored to what is actually present.
     3. Call `render_ask_question_payload` and present the crisp choices via native `ask_question` (users can always pick `"Other"` for custom hosts, lengths, or topics).
     4. Call `build_parameterized_execution_spec` to lock the chosen episode parameters into an executable production spec.
   - Persist answers durably (unless "Use once" was chosen):
     ```bash
     fractalpus skill-config set podcast --scope repo --mark-onboarded --json-patch '<json>'
     ```
     *(Use `--scope global` when saving globally.)*

3. **Natural-language overrides & reconfiguration on repeat runs:**
   - Once onboarded, repeat runs use saved defaults immediately without nagging.
   - One-off natural-language requests (e.g. `"[podcast](slashCommand;podcast) 5-min solo voice memo on today's git log"` or `"[podcast](slashCommand;podcast) 3 hosts, brutal honesty, 15-25 min, Gemini cloud TTS, cover this week's commits"`) apply cleanly for that episode only.
   - Saying `"make my default 3 hosts and Gemini TTS"` updates durable config via `fractalpus skill-config set podcast --scope repo --json-patch '<json>'`.

## 2. Inspect Available TTS Engines & Modular SmartScript

Check local GPU/CPU and cloud TTS availability before rendering:

```bash
fractalpus podcast probe-tts --json
```

Inspect or dry-run the modular 6-stage `podcast-studio` SmartScript (`smartscripts/packs/podcast-studio.smartscript.json`):

```bash
fractalpus podcast smartscript --show --json
fractalpus podcast produce --topic "<topic>" --dry-run --repo-root . --json
```

## 3. Produce the Episode (6-Stage Modular SmartScript)

The `podcast-studio` pipeline runs 6 modular, resumable stages:
1. `stage_1_research_swarm` — Grounded repo, git log, PR, or topic research with real `file:line` / commit receipts.
2. `stage_2_humanizer_showrunner` — Multi-host showrunner script generation with distinct voices, pacing, and zero-jargon clarity.
3. `stage_3_anti_slop_gate` — Strips filler, AI cliches, and unverified claims before recording.
4. `stage_4_cuesheet_compile` — Compiles speaker-tagged cuesheet, timing budgets, and show notes.
5. `stage_5_tts_render` — Renders audio via the chosen local (`$0` Kokoro-82M / OS voice) or cloud (Gemini 3.8, OpenAI, ElevenLabs) TTS engine.
6. `stage_6_master_and_qa` — Loudness normalization, chapter mastering, and honest QA/provenance receipt.

Run the full pipeline:

```bash
fractalpus podcast produce --topic "<topic>" --out-dir .ops/podcasts/<slug> --repo-root . --json
```

### Common Production Flags

| Flag | Purpose |
| :--- | :--- |
| `--host-count <1-4>` | Number of hosts (`1` = solo voice memo, `2` = duo, `3` = panel, `4` = roundtable) |
| `--hosts "<names>"` | Custom host names/personas (comma-separated) |
| `--min-minutes <N>` / `--max-minutes <N>` | Target episode duration window |
| `--tone <tone>` | `banter`, `executive`, `skeptical`, `roast`, `calm` |
| `--technical-level <level>` | `staff`, `founder`, `deep_systems`, `mixed` |
| `--scope <scope>` | `recent_changes`, `whole_repo`, `swarm_recap`, `custom` |
| `--tts-provider <provider>` | `auto`, `kokoro`, `gemini`, `openai`, `elevenlabs`, `os`, `none` |
| `--from-stage <stage>` / `--stop-after <stage>` | Resume from or stop after any of the 6 modular stages |
| `--no-render` | Generate grounded script, cuesheet, and show notes only (skip TTS audio) |

## 4. Deliverable & Honest Provenance Receipt

When production completes, present:
- Direct clickable links to the rendered audio file (`.wav` / `.mp3`), `episode_script.md`, and `show_notes.md`.
- An honest **TTS & QA provenance receipt** stating clearly whether audio was rendered locally at `$0` (Kokoro-82M / OS voice), via a paid cloud API (Gemini / OpenAI / ElevenLabs), or skipped (`--no-render`). Never claim audio was rendered or verified without a real file and QA receipt.

## 1-Tap Contextual Handoffs
Offer only the next steps relevant to the episode outcome using native auto-invoke syntax:
- [smartscripts](slashCommand;smartscripts) — Inspect, customize, or compose reusable SmartScript stages like `podcast-studio`.
- [setup-keys](slashCommand;setup-keys) — Configure cloud TTS API keys (Gemini, OpenAI, ElevenLabs) echo-free if needed.
- [brainstorm](slashCommand;brainstorm) — Turn insights surfaced in the episode into a Box A+Z divergent ideation swarm.
- [ship](slashCommand;ship) — Ship the underlying repo changes covered in the episode through verify -> PR -> merge.
- [fractalpus-feedback](slashCommand;fractalpus-feedback) — Log local-only feedback on script quality, pacing, or TTS output.
