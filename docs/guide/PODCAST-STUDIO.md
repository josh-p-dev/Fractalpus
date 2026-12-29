# Fractalpus Podcast Studio (`/podcast`)

Turn any codebase, PR wave, or architecture review into a sharp, listenable audio briefing—complete with show notes and a grounded transcript—without wading through raw logs.

## How `/podcast` Works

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

The first time you run `/podcast`, Fractalpus opens a quick multiple-choice onboarding flow (`ask_question` UI with write-in support) to capture your defaults:

1. **Format & Cast:** Solo voice memo, 2-host banter duo, or 3-host engineering panel.
2. **Tone & Depth:** Commute executive summary, deep systems dive, or brutal-honesty roast.
3. **Voice Engine:** Local `$0` (Kokoro-82M or OS-Native), Cloud TTS (Gemini / OpenAI / ElevenLabs), or `$0` Script-Only.

Your choices are saved durably per-skill via `fractalpus skill-config`:

- **Repo-local preferences:** `.ops/skill_prefs.json`
- **Global user defaults:** `~/.config/fractalpus/skill_prefs.json`

Inspect or update them anytime:

```bash
fractalpus skill-config get podcast
fractalpus skill-config set podcast --key format --value duo
```

Or just tell `/podcast` in plain English inside chat—e.g., *"Switch my default podcast format to a 5-minute solo commute memo."*

---

## Natural-Language Examples

You don't need to memorize flags. Prompt `/podcast` the way you'd brief a producer:

- **Solo 5-min commute voice memo:**
  > `/podcast Give me a 5-minute solo voice memo summarizing what changed on main this week and what's still risky.`
- **2-host sharp banter duo:**
  > `/podcast Two-host banter episode walking through our new auth middleware—keep it punchy and call out any edge cases.`
- **3-host panel:**
  > `/podcast 3-host panel (architect, skeptic, and ops lead) debating whether we should split the monolith's billing module.`
- **Brutal-honesty roast:**
  > `/podcast Brutal-honesty roast of our test suite and CI pipeline—cite exact files and tell us what's theater.`
- **Deep systems dive:**
  > `/podcast 20-minute deep systems dive into how our event bus handles backpressure and crash recovery.`
- **Changing defaults in plain English:**
  > `/podcast Make 2-host sharp banter with local Kokoro TTS my default for this repo.`

---

## Local vs. Cloud TTS Comparison

Fractalpus is honest about cost: local engines and script-only mode cost `$0` on your machine; cloud TTS engines call paid third-party APIs using your own keys.

| Engine | Cost Model | Multi-Speaker | Setup | Best For |
| :--- | :--- | :--- | :--- | :--- |
| **Local Kokoro-82M (GPU / CPU)** | `$0` (local) | Yes (distinct local voices) | Local model weights | High-quality private episodes with zero API spend |
| **Cloud Gemini 3.8 Multi-Speaker TTS** | Paid API (`GEMINI_API_KEY`) | Native multi-speaker | `/setup-keys` | Natural banter, expressive pacing, fast cloud render |
| **Cloud OpenAI TTS** | Paid API (`OPENAI_API_KEY`) | Per-turn voice routing | `/setup-keys` | Clean, reliable narration and dual-host clarity |
| **Cloud ElevenLabs** | Paid API (`ELEVENLABS_API_KEY`) | Per-turn voice routing | `/setup-keys` | Studio-grade custom or expressive voices |
| **Zero-Setup OS-Native Voice** | `$0` (local) | Single/basic OS voices | Built-in (`SAPI` / `say` / `espeak`) | Instant audio with zero downloads or API keys |
| **Script-Only Mode** | `$0` (local) | Full speaker labels | None | Reading, reviewing, or piping into your own TTS tool |

Check which TTS backends are ready on your machine right now:

```bash
fractalpus podcast probe-tts
```

---

## Modular SmartScript Stage Overrides

Because Podcast Studio is a declarative `smartscript.v2` pack, you can inspect, dry-run, or resume individual stages without re-running the whole pipeline:

```bash
# Preview the stage plan and resolved TTS backend without spending tokens or rendering audio
fractalpus podcast --dry-run

# Stop after the anti-slop prose gate to review the script before rendering audio
fractalpus podcast --stop-after stage_4_anti_slop_gate

# Resume directly at audio rendering after hand-editing the script
fractalpus podcast --from-stage stage_6_render_and_verify

# Probe local + cloud TTS availability
fractalpus podcast probe-tts
```
