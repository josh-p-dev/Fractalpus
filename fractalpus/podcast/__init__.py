"""Composable Blood-first podcast cue compiler & dynamic Kokoro GPU pipeline."""

from __future__ import annotations

from fractalpus.podcast.accelerator_discovery import (
    BACKEND_RANK_CPU,
    BACKEND_RANK_CUDA,
    BACKEND_RANK_MLX,
    BACKEND_RANK_MPS,
    BACKEND_RANK_ONNX,
    discover_accelerator_runtime,
    discover_espeak_ng_path,
    rank_backend_candidate,
)
from fractalpus.podcast.kokoro_driver import (
    KOKORO_SAMPLE_RATE,
    discover_kokoro_runtime,
    run_kokoro_batch,
)
from fractalpus.podcast.pipeline import (
    EBU_R128_LOUDNORM_FILTER,
    EBU_R128_TARGET_I_LUFS,
    EBU_R128_TARGET_LRA_LU,
    EBU_R128_TARGET_TP_DBTP,
    build_ebu_r128_ffmpeg_cmd,
    compile_cues,
    generate_show_notes,
    has_leaked_speaker_prefix,
    master_audio_ebu_r128,
    normalize_spoken_text,
    plan_episode,
    render_episode,
    strip_speaker_prefixes,
    verify_manifest,
)
from fractalpus.podcast.smartscript_runner import run_podcast_studio
from fractalpus.podcast.tts_providers.router import (
    probe_all_providers,
    select_tts_provider,
    synthesize_with_router,
)
from fractalpus.podcast.wave_wrap import (
    WaveReceiptSnapshot,
    build_wave_wrap_script,
    collect_wave_receipts,
    generate_wave_wrap_briefing,
)

__all__ = [
    "BACKEND_RANK_CPU",
    "BACKEND_RANK_CUDA",
    "BACKEND_RANK_MLX",
    "BACKEND_RANK_MPS",
    "BACKEND_RANK_ONNX",
    "EBU_R128_LOUDNORM_FILTER",
    "EBU_R128_TARGET_I_LUFS",
    "EBU_R128_TARGET_LRA_LU",
    "EBU_R128_TARGET_TP_DBTP",
    "KOKORO_SAMPLE_RATE",
    "WaveReceiptSnapshot",
    "build_ebu_r128_ffmpeg_cmd",
    "build_wave_wrap_script",
    "collect_wave_receipts",
    "compile_cues",
    "discover_accelerator_runtime",
    "discover_espeak_ng_path",
    "discover_kokoro_runtime",
    "generate_show_notes",
    "generate_wave_wrap_briefing",
    "has_leaked_speaker_prefix",
    "master_audio_ebu_r128",
    "normalize_spoken_text",
    "plan_episode",
    "probe_all_providers",
    "rank_backend_candidate",
    "render_episode",
    "run_kokoro_batch",
    "run_podcast_studio",
    "select_tts_provider",
    "strip_speaker_prefixes",
    "synthesize_with_router",
    "verify_manifest",
]
