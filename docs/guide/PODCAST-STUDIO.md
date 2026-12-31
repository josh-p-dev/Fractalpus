# Fractalpus Podcast Studio (`[podcast](slashCommand;podcast)`)

Turn any codebase, PR wave, or architecture review into a sharp, listenable audio briefing—complete with show notes and a grounded transcript—without wading through raw logs.

## How `[podcast](slashCommand;podcast)` Works

Every episode runs through a transparent, modular `smartscript.v2` pipeline (`podcast-studio.smartscript.json` / `podcast-longform-portal.smartscript.json`):

```text
Research Swarm (read-only repo evidence)
  -> Humanizer (plain-English dialogue + anti-slop gate)
    -> Modular SmartScript (smartscript.v2 stages)
      -> Local or Cloud TTS (Kokoro, Gemini, OpenAI, ElevenLabs, OS-Native, or Script-Only)
        -> Mastered Audio + Show Notes + Transcript
```

Every claim is anchored to real repository files and command receipts, so the hosts talk about what actually shipped—not generic filler.

---

## First-Run Interactive Mini-Onboarding

The first time you run `[podcast](slashCommand;podcast)`, Fractalpus opens a quick multiple-choice onboarding flow (`ask_question` UI with write-in support) to capture your defaults:

1. **Format & Cast:** Solo voice memo, 2-host banter duo, or 3-host engineering panel.
2. **Tone & Depth:** Commute executive summary, deep systems dive, or brutal-honesty roast.
3. **Voice Engine:** Local `$0` (Kokoro-82M or OS-Native), Cloud TTS (Gemini / OpenAI / ElevenLabs), or `$0` Script-Only.

Your choices are saved durably per-skill via `fractalpus skill-config`:

- **Repo-local preferences:** `.ops/skill_prefs.json`
- **Global user defaults:** `~/.config/fractalpus/skill_prefs.json`

Inspect or update them anytime:

```bash
fractalpus skill-config get podcast
fractalpus skill-config set podcast --key host_count --value 3
fractalpus skill-config set podcast --key tone --value sharp_banter
```

Or just tell `[podcast](slashCommand;podcast)` in plain English inside chat—e.g., *"Switch my default podcast format to a 5-minute solo commute memo."*

---

## Natural-Language Examples

You don't need to memorize flags. Prompt `[podcast](slashCommand;podcast)` the way you'd brief a producer:

- **Solo 5-min commute voice memo:**
  > `[podcast](slashCommand;podcast) Give me a 5-minute solo voice memo summarizing what changed on main this week and what's still risky.`
- **2-host sharp banter duo:**
  > `[podcast](slashCommand;podcast) Two-host banter episode walking through our new auth middleware—keep it punchy and call out any edge cases.`
- **3-host panel:**
  > `[podcast](slashCommand;podcast) 3-host panel (architect, skeptic, and ops lead) debating whether we should split the monolith's billing module.`
- **Brutal-honesty roast:**
  > `[podcast](slashCommand;podcast) Brutal-honesty roast of our test suite and CI pipeline—cite exact files and tell us what's theater.`
- **Deep systems dive:**
  > `[podcast](slashCommand;podcast) 20-minute deep systems dive into how our event bus handles backpressure and crash recovery.`
- **Changing defaults in plain English:**
  > `[podcast](slashCommand;podcast) Make 2-host sharp banter with local Kokoro TTS my default for this repo.`

---

## Local vs. Cloud TTS Comparison

Fractalpus is honest about cost: local engines and script-only mode cost `$0` on your machine; cloud TTS engines call paid third-party APIs using your own keys.

| Engine | Cost Model | Multi-Speaker | Setup | Best For |
| :--- | :--- | :--- | :--- | :--- |
| **Local Kokoro-82M (GPU / CPU)** | `$0` (local) | Yes (distinct local voices) | Local model weights | High-quality private episodes with zero API spend |
| **Cloud Gemini 3.8 Multi-Speaker TTS** | Paid API (`GEMINI_API_KEY`) | Native multi-speaker | `[setup-keys](slashCommand;setup-keys)` | Natural banter, expressive pacing, fast cloud render |
| **Cloud OpenAI TTS** | Paid API (`OPENAI_API_KEY`) | Per-turn voice routing | `[setup-keys](slashCommand;setup-keys)` | Clean, reliable narration and dual-host clarity |
| **Cloud ElevenLabs** | Paid API (`ELEVENLABS_API_KEY`) | Per-turn voice routing | `[setup-keys](slashCommand;setup-keys)` | Studio-grade custom or expressive voices |
| **Zero-Setup OS-Native Voice** | `$0` (local) | Single/basic OS voices | Built-in (`SAPI` / `say` / `espeak`) | Instant audio with zero downloads or API keys |
| **Script-Only Mode** | `$0` (local) | Full speaker labels | None | Reading, reviewing, or piping into your own TTS tool |

Check which TTS backends are ready on your machine right now:

```bash
fractalpus podcast probe-tts
```

---

## Studio v2 Upgrades (`v5.7.0`)

- **True 1..4-host casting:** Configure solo voice memos (`--host-count 1`), 2-host banter duos (`--host-count 2`), 3-host engineering panels (`--host-count 3`), or 4-host roundtables (`--host-count 4`). Defaults come from `fractalpus skill-config` and can be overridden per run.
- **Pronunciation glossary (`fractalpus/podcast/glossary.py`):** Single-pass word-boundary replacements normalize technical terms (`Fractalpus`, `SmartScripts`, `HDESK`, `UIA`, `ONNX`, `CUDA`, `EBU R128`, etc.) before TTS synthesis while preserving `original_text` in each cuesheet segment.
- **3-second voice preview & consent-gated voice-pack install (`fractalpus/podcast/voice_preview.py`):** Preview voices quickly with honest fallback labeling (`synthesis_mode: "synthetic_tone_preview"`, `is_real_speech: false` when no TTS provider is active). Kokoro ONNX downloads (`install_kokoro_voice_pack`) never run without explicit `consent=True`.
- **Honest accelerator preference reporting:** Set `preferred_accelerator` or `FRACTALPUS_KOKORO_ACCELERATOR` (`cuda`, `mlx`, `mps`, `onnx`, `cpu`). Discovery deep-probes candidates, refuses to claim `cuda_available=True` without a verified device count `> 0`, and records `preference_honored` plus `fallback_reason` whenever it falls back.
- **Self-contained interactive `episode_player.html`:** Every completed run writes a single zero-CDN HTML5 player with an inline `<canvas>` waveform scrubber, `<audio>` playback (or offline timeline clock for script-only mode), playback speeds (`1.0x`–`2.0x`), dark/light theme toggle (`data-theme`), searchable transcript, clickable chapter markers with extracted PR/commit/file refs, and strict XSS escaping.

---

## Modular SmartScript Stage Overrides

Because Podcast Studio is a declarative `smartscript.v2` pack (`smartscripts/packs/podcast-studio.smartscript.json`), it executes six explicit stages:

1. `stage_1_research_swarm` — Repo, git, PR, doc, and topic grounding with factual claim anchoring.
2. `stage_2_humanizer_showrunner` — Configurable 1..4-host cast, tone, technical level, length bounds, and metaphor pack.
3. `stage_3_anti_slop_gate` — Deterministic `ProseSlopAuditor`, spoken-audio hygiene, and targeted repair loop.
4. `stage_4_cuesheet_compile` — `CueSheetV1` compilation, speaker-to-voice mapping, and pronunciation glossary normalization.
5. `stage_5_tts_render` — Pluggable TTS provider router (`auto`, `kokoro_local`, `gemini_tts`, `openai_tts`, `elevenlabs_tts`, `os_native`, `script_only`).
6. `stage_6_master_and_qa` — EBU R128 mastering, show notes with chapter timestamps, audio gate, and fail-closed QA receipt.

You can inspect, dry-run, or resume individual stages without re-running the whole pipeline:

```bash
# Preview the stage plan and resolved TTS backend without spending tokens or rendering audio
fractalpus podcast produce --topic "Release wave recap" --out-dir .ops/podcasts/recap --host-count 3 --dry-run

# Stop after the anti-slop prose gate to review script.md before compiling cues or rendering audio
fractalpus podcast produce --topic "Release wave recap" --out-dir .ops/podcasts/recap --stop-after stage_3_anti_slop_gate

# Resume from cuesheet compilation after reviewing or editing script.md (reuses stages 1-3)
fractalpus podcast produce --topic "Release wave recap" --out-dir .ops/podcasts/recap --from-stage stage_4_cuesheet_compile

# Resume directly at TTS rendering using the cached cuesheet.json
fractalpus podcast produce --topic "Release wave recap" --out-dir .ops/podcasts/recap --from-stage stage_5_tts_render

# Probe local + cloud TTS availability
fractalpus podcast probe-tts
```
