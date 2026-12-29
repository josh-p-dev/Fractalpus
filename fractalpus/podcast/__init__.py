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
    has_leaked_speaker_prefix,
    master_audio_ebu_r128,
    normalize_spoken_text,
    plan_episode,
    render_episode,
    strip_speaker_prefixes,
    verify_manifest,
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
    "build_ebu_r128_ffmpeg_cmd",
    "compile_cues",
    "discover_accelerator_runtime",
    "discover_espeak_ng_path",
    "discover_kokoro_runtime",
    "has_leaked_speaker_prefix",
    "master_audio_ebu_r128",
    "normalize_spoken_text",
    "plan_episode",
    "rank_backend_candidate",
    "render_episode",
    "run_kokoro_batch",
    "strip_speaker_prefixes",
    "verify_manifest",
]
