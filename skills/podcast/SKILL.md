---
name: podcast
description: Plan, compile CueSheetV1, render GPU-accelerated Kokoro-82M podcasts with EBU R128 loudness mastering, and enforce fail-closed duration verification.
---

# `/podcast` — Full Showrunner Pipeline & Fail-Closed Audio Delivery

Turn grounded repo investigations and briefings into zero-slop, loudness-mastered, fail-closed verified audio episodes via `fractalpus podcast` (`podcast-longform-portal`, `smartscript.v2`).

## Specialist Roles & Dyadic Showrunner Craft
Compose Fractalpus's handwritten specialist roles before writing a single word of script:
- **`pcp/roles/showrunner.md` (Maya & Leo — The 30,000-Foot Helicopter Duo):**
  - **Helicopter-Over-the-Forest Law:** Two sharp friends flying a helicopter over the forest — **NEVER** a tree simulator or spoken changelog. Ban spoken PR/issue numbers, CLI flags, env vars, folder paths, hex SHAs, and line-by-line bug postmortems.
  - **Dyadic Chemistry (`a_1` Maya -> `a_2` Leo `E+ A- C+ N- O+` Orion, Makino-Sakai `arXiv:2612.11008`):** Maya (`a_1`) frames bold forest-level theses and sticky mental models; Leo (`a_2`, **deliberately disagreeable `A-`**, rigorously conscientious `C+`, calm `N-`, curious `O+`) refuses to nod along with easy victory laps and lands sharper, unexpected syntheses.
  - **Zero Sycophancy & Zero Slop:** Ban `"Right!"`, `"Exactly!"`, `"Spot on!"`, `"Great question!"`, AI contrast clichés, and recycled metaphor families (`fractalpus humanizer audit-slop --strict-zero`).
- **`pcp/roles/taste_critic.md` (Vesper — Ruthless `E+ A- C+ N- O+` Founder-Time Guardian):**
  - Independent reviewer who enforces the lethal filter before signing `DeliverableQAReceiptV1`: *"Would the Founder respect this in five seconds, or am I offloading QA onto him?"*
- **Zero Silent Canned-Template Fallback:** NEVER silently degrade to generic `_CHAPTER_BLUEPRINTS` filler chapters or stub prose if OpenRouter S2 (`deepseek/deepseek-v4.1-flash-1214:floor`, `provider.sort="price"`, zero `max_tokens`/`effort="none"`/USD caps) fails — `DeliverableQAGate` rejects canned blueprint headings fail-closed (`CANNED_CHAPTER_BLUEPRINTS_DETECTED`).

## Full-Episode Chunked Hosted `jev-1.16.0` Source Grounding (Zero `[:3500]` Blinders!)
- **Closed-World Truth, Open-World Insight:** Ground every chapter against the complete `source_briefing.md` via **full-episode chunked hosted `jev-1.16.0` Noul grounding** (`contains_hallucinated_backstory`, `contradicts_or_distorts_source_facts`, `ready_for_human_without_embarrassment`).
- **NEVER truncate scripts to `[:3500]` characters** or skip late chapters during verification — late-chapter drift, fabricated timelines (`"worked fine for weeks/months"`), and distorted numbers/currencies must be caught across 100% of the episode.

## Cross-Platform Hardware-Accelerated Kokoro-82M Runtime
`fractalpus podcast probe-tts --json` performs **deep-import verification** (`deep_import=True`, zero hardcoded user paths) so GPU preference is never silently lost and CUDA/Metal status is never falsely reported:
- **Windows / Linux (NVIDIA CUDA RTX):** Ranks `kokoro` + PyTorch `cuda` highest (`rank 5`), falling back to `kokoro_onnx` / CPU only if no verified CUDA device exists.
- **macOS Apple Silicon:** Ranks `mlx_audio` Metal GPU (`mlx.core.metal`, `rank 4`, `FRACTALPUS_KOKORO_MLX_MODEL`) -> PyTorch `mps` (`PYTORCH_ENABLE_MPS_FALLBACK=1`, `rank 3`) -> `kokoro_onnx` (`FRACTALPUS_KOKORO_ONNX_MODEL` + `FRACTALPUS_KOKORO_ONNX_VOICES`), automatically discovering Homebrew/local binaries (`/opt/homebrew/bin`, `/usr/local/bin`) and `libespeak-ng.dylib`.
- **Overrides:** Honors `FRACTALPUS_KOKORO_PYTHON`, active virtualenvs, Conda/Miniforge/Mamba envs, `uv`/`pipx` tools, and `pyenv`. Govern `--workers` by real VRAM/RAM headroom, never arbitrary caps.

## End-to-End Autonomic Workflow (`fractalpus podcast` + `deliverable-qa` — Rev 82 Zero Babysitting)
`fractalpus podcast produce` wires the full autonomic showrunner loop — auto-discovering the strongest CUDA/Apple Silicon Kokoro runtime, auto-chunking cues & checkpoint-resuming chapters, auto-running `ProseSlopAuditor` targeted repair + full-episode chunked hosted `jev-1.16.0` grounding + EBU R128 mastering + fail-closed verification — so only verified, Founder-ready episodes surface with a signed `DeliverableQAReceiptV1`:

```bash
# 1. Deep-probe GPU / Apple Silicon Kokoro runtime + ffmpeg/ffprobe
fractalpus podcast probe-tts --json

# 2. Plan word & chapter budget
fractalpus podcast plan --min-minutes 45 --wpm 148 --chapters 9 --buffer-minutes 5 --json

# 3. Full 6-stage long-form production (investigates repo, writes Maya/Leo dialogue,
#    runs ProseSlopAuditor repair loop, hosted Jev 1.16 listenability, renders audio)
fractalpus podcast produce \
  --topic "Fractalpus Architecture & Live Reliability" \
  --source source_briefing.md --repo-root . --out-dir out/ep01 \
  --min-minutes 45 --chapters 9 --hosts Maya,Leo --voices af_heart,am_michael --workers 3 --json

# Or compile & render an existing audited script:
fractalpus humanizer audit-slop --input out/ep01/script.md --strict-zero --json
fractalpus podcast compile-cues --input out/ep01/script.md --voices af_heart,am_michael --output out/ep01/cue_sheet.json --json
fractalpus podcast render --script out/ep01/script.md --out-dir out/ep01 --min-minutes 45 --voices af_heart,am_michael --workers 3 --json

# 4. Fail-closed audio & duration verification (EBU R128: loudnorm=I=-16:TP=-1.5:LRA=11)
fractalpus podcast verify --input out/ep01/synth_manifest.json --min-minutes 45 --expected-voices 2 --json

# 5. Mandatory Fail-Closed DeliverableQAGate (DeliverableQAReceiptV1) + Signature Check
fractalpus deliverable-qa verify \
  --kind podcast_episode --artifact out/ep01 --source source_briefing.md \
  --audio out/ep01/podcast.mp3 --synth-manifest out/ep01/synth_manifest.json \
  --reviewer taste_critic --attested-sha256 <full_script_sha256> \
  --out out/ep01/deliverable_qa_receipt.json --json
fractalpus deliverable-qa verify-receipt --receipt out/ep01/deliverable_qa_receipt.json --json
```

## Mandatory Pre-Delivery Gate: `DeliverableQAReceiptV1` + Independent `taste_critic` Readback
An episode is **NOT ready for human delivery** until ALL FOUR gates pass:
1. **`podcast verify` PASS:** `actual_duration_seconds >= min_minutes * 60.0`, `missing_segments == 0`, `silent_chapters == 0`, `leaked_speaker_prefixes == 0`, both distinct voices verified, non-empty mastered `podcast.mp3`/`podcast.wav`.
2. **`audit-slop --strict-zero` PASS:** Zero sycophancy, zero contrast crutches, zero leaked paths/secrets/PR-minutiae.
3. **`DeliverableQAGate` PASS:** Signed `DeliverableQAReceiptV1` verified via `deliverable-qa verify-receipt` (full-episode chunked hosted `jev-1.16.0` grounding + zero canned blueprints + valid SHA-256 readback attestation).
4. **Independent `taste_critic` Readback:** Before presenting to the Founder, independent `taste_critic` reads the full `script.md`, verifies its SHA-256 matches `content_sha256`, confirms zero fabricated timelines/stats, and spot-checks the mastered audio. L0 checks only the signed `DeliverableQAReceiptV1`.
