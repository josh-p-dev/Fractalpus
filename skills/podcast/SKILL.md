---
name: podcast
description: Plan, compile CueSheetV1, render GPU-accelerated Kokoro-82M podcasts with EBU R128 loudness mastering, and enforce fail-closed duration verification.
---

# Podcast Pipeline

Turn markdown scripts into loudness-mastered, fail-closed verified audio episodes using `fractalpus podcast`.

## Workflow

1. **Probe GPU runtime** (zero hardcoded paths; honors `FRACTALPUS_KOKORO_PYTHON` and conda envs):
   ```bash
   fractalpus podcast probe-tts --json
   ```
2. **Plan word & chapter budget**:
   ```bash
   fractalpus podcast plan --min-minutes 45 --wpm 148 --chapters 9 --buffer-minutes 5 --json
   ```
3. **Compile `CueSheetV1`** (sanitizes URLs/SHAs/markdown and chunks at `<= 420` chars on sentence boundaries so Kokoro never truncates):
   ```bash
   fractalpus podcast compile-cues --input script.md --voices af_heart,am_michael --output cue_sheet.json
   ```
4. **Render & loudness-master** (`loudnorm=I=-16:TP=-1.5:LRA=11`, checkpoint-resumable chapters, RMS silence check):
   ```bash
   fractalpus podcast render --script script.md --out-dir out/ep01 --min-minutes 45 --json
   ```
5. **Fail-closed verification** (exits non-zero if `actual_duration_seconds < min_minutes * 60.0`, `missing_segments > 0`, or any chapter is silent):
   ```bash
   fractalpus podcast verify --input out/ep01/synth_manifest.json --min-minutes 45 --json
   ```
