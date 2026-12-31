"""Behavioral tests for offline voice preview metadata and wave-wrap summaries."""

from __future__ import annotations

import json
import wave
from pathlib import Path

from fractalpus.podcast.voice_preview import (
    build_offline_voice_preview_metadata,
    generate_voice_preview,
)
from fractalpus.podcast.wave_wrap import (
    WaveReceiptSnapshot,
    render_wave_wrap_json,
    render_wave_wrap_markdown,
)


def test_offline_voice_preview_metadata_deterministic_and_no_gpu_claim() -> None:
    first = build_offline_voice_preview_metadata(
        "af_heart",
        text="Quick offline check.",
        duration_s=2.5,
        cuda_available=False,
    )
    second = build_offline_voice_preview_metadata(
        "af_heart",
        text="Quick offline check.",
        duration_s=2.5,
        cuda_available=False,
    )

    assert first == second
    assert first["voice_known"] is True
    assert first["catalog_entry"]["id"] == "af_heart"
    assert first["requires_network"] is False
    assert first["requires_gpu"] is False
    assert first["is_real_speech"] is False
    assert first["cuda_available"] is False
    assert first["compute_device"] == "cpu"
    assert first["fallback_reason"] == "cpu_fallback_no_gpu"
    assert "CPU" in first["fallback_message"]


def test_offline_voice_preview_metadata_unknown_voice_and_cuda_flag() -> None:
    meta = build_offline_voice_preview_metadata(
        "custom_test_voice",
        duration_s=0.1,
        cuda_available=True,
    )

    assert meta["voice_known"] is False
    assert meta["catalog_entry"] is None
    assert meta["duration_seconds"] == 0.5
    assert meta["cuda_available"] is True
    assert meta["compute_device"] == "cuda"
    assert meta["fallback_reason"] is None
    assert meta["fallback_message"] is None


def test_generate_voice_preview_script_only_tone_fallback_deterministic(tmp_path: Path) -> None:
    wav_a = tmp_path / "a.wav"
    wav_b = tmp_path / "b.wav"

    res_a = generate_voice_preview(
        "am_michael",
        text="Deterministic tone test.",
        duration_s=0.5,
        out_path=wav_a,
        tts_provider="script_only",
        allow_tone_fallback=True,
    )
    res_b = generate_voice_preview(
        "am_michael",
        text="Deterministic tone test.",
        duration_s=0.5,
        out_path=wav_b,
        tts_provider="script_only",
        allow_tone_fallback=True,
    )

    assert res_a["ok"] is True
    assert res_b["ok"] is True
    assert res_a["synthesis_mode"] == "synthetic_tone_preview"
    assert res_a["is_real_speech"] is False
    assert wav_a.read_bytes() == wav_b.read_bytes()

    with wave.open(str(wav_a), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == 24000
        assert wf.getnframes() == 12000


def test_render_wave_wrap_markdown_and_json_empty_snapshot() -> None:
    snap = WaveReceiptSnapshot(
        wave_id="wave-empty",
        generated_at="2026-12-31T00:00:00+00:00",
    )

    md = render_wave_wrap_markdown(snap)
    assert "# Wave Wrap: wave-empty" in md
    assert md.count("- None recorded.") == 5

    raw_json = render_wave_wrap_json(snap)
    parsed = json.loads(raw_json)
    assert parsed["wave_id"] == "wave-empty"
    assert parsed["merged_prs"] == []
    assert parsed["open_blockers"] == []
    assert raw_json == render_wave_wrap_json(snap)


def test_render_wave_wrap_markdown_and_json_populated_receipt() -> None:
    receipt = {
        "mode": "offline_dry_run",
        "snapshot": {
            "wave_id": "wave-5836",
            "generated_at": "2026-12-31T01:00:00+00:00",
            "merged_prs": [
                {"pr": 5852, "sha": "3611b4d5", "title": "feat(reopen-radar): dedup"}
            ],
            "closed_epics": ["#5829"],
            "wiring_deltas": {"cli_shelfware": 0},
            "cost_arbitrage_savings": {"usd_saved": 0.42},
            "open_blockers": ["Waiting on CI"],
        },
    }

    md = render_wave_wrap_markdown(receipt)
    assert "# Wave Wrap: wave-5836" in md
    assert "Mode: `offline_dry_run`" in md
    assert "PR #5852: feat(reopen-radar): dedup" in md
    assert "- #5829" in md
    assert "- `cli_shelfware`: 0" in md
    assert "- `usd_saved`: 0.42" in md
    assert "- Waiting on CI" in md

    parsed = json.loads(render_wave_wrap_json(receipt))
    assert parsed["mode"] == "offline_dry_run"
    assert parsed["wave_id"] == "wave-5836"
    assert parsed["wiring_deltas"] == {"cli_shelfware": 0}
