"""Composable Blood-first podcast cue compiler & dynamic Kokoro GPU pipeline."""

from __future__ import annotations

from fractalpus.podcast.kokoro_driver import (
    KOKORO_SAMPLE_RATE,
    discover_kokoro_runtime,
    run_kokoro_batch,
)
from fractalpus.podcast.pipeline import (
    compile_cues,
    normalize_spoken_text,
    plan_episode,
    render_episode,
    verify_manifest,
)

__all__ = [
    "KOKORO_SAMPLE_RATE",
    "compile_cues",
    "discover_kokoro_runtime",
    "normalize_spoken_text",
    "plan_episode",
    "render_episode",
    "run_kokoro_batch",
    "verify_manifest",
]
