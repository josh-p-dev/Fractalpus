---
name: podcast
description: Turn any repo, git history, or topic into a multi-host podcast. (Fractalpus)
---

# [podcast](slashCommand;podcast) — Zero-Slop Multi-Host Podcast & Voice Memo Studio

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Turn any repository, git history, active swarm wave, or custom topic into a crisp, zero-slop multi-host podcast or solo voice memo — powered by the modular 6-stage `podcast-studio` SmartScript and local (`$0` Kokoro-82M / OS voice) or cloud (Gemini 3.8 Multi-Speaker, OpenAI, ElevenLabs) TTS.

## 1. Live Repo & Learned Preferences Inspection First + Adaptive Interview

> **Zero Static Menus Rule:** Inspect the live repository, recent commits, active `.ops/` waves, `.ops/skill_prefs.json`, and available TTS engines first, then ask only the high-signal questions that matter for this episode.

1. **Check saved preferences & parse natural-language overrides:**
   ```bash
   fractalpus skill-config get podcast --repo-root . --json
   fractalpus skill-config parse-nl podcast --prompt "<user text>" --repo-root . --json
   ```
2. **Run the Emergent Adaptive Interview (`ask_question`):**
   - Use `fractalpus.skill_prefs.emergent_interview` and `fractalpus.skill_prefs.preference_learner`:
     1. Call `inspect_project_context` (alongside `fractalpus podcast probe-tts --json`) to ground options in actual recent commits, active swarm waves, and live local/cloud TTS availability.
     2. Call `generate_emergent_interview` with the inspected context and any parsed natural-language overrides so already-specified knobs are skipped.
     3. Call `render_ask_question_payload` and present crisp choices via native `ask_question` with `(Recommended)` defaults derived from live repo signals and learned preferences.
     4. Call `build_parameterized_execution_spec` to lock episode parameters into an executable spec.
   - Persist answers durably (unless "Use once" was chosen):
     ```bash
     fractalpus skill-config set podcast --scope repo --mark-onboarded --set key=value
     ```

## 2. Explicit Dry-Run & Consent Gate

Before rendering audio (especially if using a paid cloud TTS engine), inspect TTS engines and run a dry-run preview of the `podcast-studio` SmartScript (`smartscripts/packs/podcast-studio.smartscript.json`):

```bash
fractalpus podcast probe-tts --json
fractalpus podcast smartscript --show --json
fractalpus podcast produce --topic "<topic>" --dry-run --repo-root . --json
```

Confirm provider, estimated cost/local `$0` status, target duration, and output directory before launching full production.

## 3. Produce the Episode (6-Stage Modular SmartScript)

The `podcast-studio` pipeline runs 6 modular, resumable stages:
1. `stage_1_research_swarm` — Grounded repo, git log, PR, or topic research with real `file:line` / commit receipts.
2. `stage_2_humanizer_showrunner` — Multi-host showrunner script generation with distinct voices and pacing.
3. `stage_3_anti_slop_gate` — Strips filler, AI cliches, and unverified claims before recording.
4. `stage_4_cuesheet_compile` — Compiles speaker-tagged cuesheet, timing budgets, and show notes.
5. `stage_5_tts_render` — Renders audio via local (`$0` Kokoro-82M / OS voice) or cloud (Gemini 3.8, OpenAI, ElevenLabs) TTS.
6. `stage_6_master_and_qa` — Loudness normalization, chapter mastering, and honest QA/provenance receipt.

```bash
fractalpus podcast produce --topic "<topic>" --out-dir .ops/podcasts/<slug> --repo-root . --json
```

Key flags: `--host-count <1-4>`, `--hosts "<names>"`, `--min-minutes <N>` / `--max-minutes <N>`, `--tone <banter|executive|skeptical|roast|calm>`, `--technical-level <staff|founder|deep_systems|mixed>`, `--scope <recent_changes|whole_repo|swarm_recap|custom>`, `--tts-provider <auto|kokoro|gemini|openai|elevenlabs|os|none>`, `--from-stage <stage>`, `--stop-after <stage>`, `--no-render`.

## 4. Deliverable & Honest Provenance Receipt

Present direct clickable links to the rendered audio file (`.wav` / `.mp3`), `episode_script.md`, and `show_notes.md`, plus an honest **TTS & QA provenance receipt** stating whether audio was rendered locally at `$0`, via a paid cloud API, or skipped (`--no-render`).

## 1-Tap Contextual Handoffs
- [prompts](slashCommand;prompts) — Inspect, customize, or compose reusable SmartScripts like `podcast-studio`.
- [setup](slashCommand;setup) — Configure cloud TTS API keys (Gemini, OpenAI, ElevenLabs) echo-free if needed.
- [plan](slashCommand;plan) — Turn insights surfaced in the episode into a structured roadmap.
- [swarm-status](slashCommand;swarm-status) — Inspect the underlying repo changes covered in the episode.
- [feedback](slashCommand;feedback) — Log local-only feedback on script quality, pacing, or TTS output.
