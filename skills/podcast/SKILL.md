---
name: podcast
description: >-
  Turn any repo, git history, swarm run, or topic into a zero-slop multi-host
  podcast or voice memo via modular SmartScripts and local or cloud TTS — with
  interactive first-run setup.
---

# `[podcast](slashCommand;podcast)` — Zero-Slop Multi-Host Podcast & Voice Memo Studio

Turn any repository, git history, active swarm wave, or custom topic into a crisp, zero-slop multi-host podcast or solo voice memo — powered by the modular 6-stage `podcast-studio` SmartScript and local (`$0` Kokoro-82M / OS voice) or cloud (Gemini 3.8 Multi-Speaker, OpenAI, ElevenLabs) TTS.

## 1. First-Run Mini-Onboarding & Durable Preferences

1. **Check saved preferences & parse natural-language overrides:**
   ```bash
   fractalpus skill-config get podcast --repo-root . --json
   fractalpus skill-config parse-nl podcast --prompt "<user text>" --repo-root . --json
   ```
   *(If the CLI is older or uninitialized, fall back gracefully to asking the user directly.)*

2. **Interactive mini-onboarding via native Antigravity `ask_question` UI:**
   - Trigger when `onboarded == false`, when the user runs bare `[podcast](slashCommand;podcast)` with no durable config yet, or when the user asks to `"configure"` / `"change settings"`.
   - Fetch the tailored onboarding plan (automatically skipping any knob the user already specified in their prompt):
     ```bash
     fractalpus skill-config onboard-plan podcast --prompt "<user text>" --repo-root . --json
     ```
   - Present **2–3 crisp rounds** using Antigravity's native **`ask_question`** multiple-choice UI (recommended option first; users can always pick Antigravity's built-in `"Other"` write-in option for custom hosts, lengths, or topics):
     - **Round 1 — Format, Scope & Length:**
       - **Host format & count:** `(Recommended) 2-host banter duo (Maya & Leo)` | `Solo voice memo (1 host)` | `3-host panel (strategist + skeptic + builder)` | `4-host deep roundtable`
       - **Episode length:** `(Recommended) Commute (10–15 min)` | `Quick voice memo (3–5 min)` | `Deep dive (25–45 min)` | `Full marathon (45–60 min)`
       - **Episode scope:** `(Recommended) Recent commits, PRs & what changed` | `Whole repo walkthrough & architecture` | `Latest swarm wave / active work recap` | `Specific files, issue, or custom topic`
     - **Round 2 — Tone, Depth & Audio Engine:**
       - **Tone & vibe:** `(Recommended) Sharp engineering banter` | `Crisp executive briefing` | `Skeptical deep-dive` | `Brutal honesty roast` | `Calm late-night walk`
       - **Technical depth:** `(Recommended) Staff engineer` | `Founder / high-level (zero code jargon)` | `Deep systems / internals` | `Mixed (plain intro -> deep dive)`
       - **Audio / TTS engine:** `(Recommended) Auto-detect best local or cloud TTS` | `Local Kokoro-82M GPU/CPU ($0 local)` | `Cloud Gemini 3.8 Multi-Speaker TTS` | `Cloud OpenAI or ElevenLabs TTS` | `Local OS voice ($0, zero setup)` | `Script & show notes only (no audio)`
     - **Round 3 — Save Durable Defaults:**
       - **Preference scope:** `(Recommended) Save as default for this repository (.ops/skill_prefs.json)` | `Save globally for all my repositories` | `Use once for this episode only`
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
