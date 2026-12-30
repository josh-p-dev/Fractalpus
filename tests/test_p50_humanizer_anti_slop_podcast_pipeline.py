"""Live-runtime tests for P50 humanizer anti-slop gate, receipts, and backend fallback."""

from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path
from typing import Any

from fractalpus.humanizer.anti_slop_prose_gate import enforce_anti_slop_gate
from fractalpus.podcast.pipeline import (
    build_chapter_and_transcript_receipts,
    compile_cues,
    probe_execution_backend,
    render_episode,
)

_SLOP_MULTI_HOST_SCRIPT = """# P50 Episode: Engineering Reality

## Chapter 1: Ground Truth
Maya: Right, it's not just a tool, it's a paradigm for shipping code faster.
Leo: We inspected fractalpus/podcast/pipeline.py and ran with --strict-mode on PR #5328.
Maya: Exactly, and it's not just a pipeline, it's a revolution in audio quality.

## Chapter 2: Production Receipts
Leo: Every chapter should emit verifiable timing metadata and speaker attribution.
Maya: Agreed, and deterministic receipts make regressions obvious right away.
"""


def _write_sine_wav(path: Path, *, duration_s: float = 0.25, sample_rate: int = 24000) -> Path:
    """Write a valid 16-bit mono PCM sine-wave WAV file using only stdlib."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(duration_s * sample_rate))
    freq = 440.0
    amp = 0.25 * 32767.0
    frames = bytearray()
    for i in range(n_frames):
        sample = int(amp * math.sin(2.0 * math.pi * freq * (i / sample_rate)))
        frames.extend(struct.pack("<h", sample))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


class _LocalWavTTSProvider:
    """Minimal real WAV-writing TTS provider for render_episode tests."""

    provider_id = "local_wav"
    kind = "local"
    cost_tier = "local_free"

    def probe(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": self.cost_tier,
            "available": True,
        }

    def synthesize(
        self,
        cue_sheet: dict[str, Any],
        out_dir: Path | str,
        *,
        voice_map: dict[str, str] | None = None,
        speed: float = 1.0,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        del voice_map, speed
        out_path = Path(out_dir)
        chapters_out: list[dict[str, Any]] = []
        ch_dir = out_path / "chapters"
        ch_dir.mkdir(parents=True, exist_ok=True)
        for idx, ch in enumerate(cue_sheet.get("chapters") or [], start=1):
            wav_path = ch_dir / f"chapter_{idx:02d}.wav"
            _write_sine_wav(wav_path, duration_s=0.3)
            chapters_out.append(
                {
                    "id": ch.get("id", f"ch_{idx:02d}"),
                    "title": ch.get("title", f"Chapter {idx}"),
                    "wav_path": str(wav_path),
                    "duration_seconds": 0.3,
                    "segments": list(ch.get("segments") or []),
                }
            )
        return {
            "provider": self.provider_id,
            "chapters": chapters_out,
            "total_duration_seconds": round(0.3 * len(chapters_out), 3),
        }


def _make_local_wav_provider() -> _LocalWavTTSProvider:
    """Build a minimal real WAV-writing TTS provider instance for render_episode."""
    return _LocalWavTTSProvider()


def test_anti_slop_gate_flags_and_repairs_jargon_and_slop() -> None:
    gate = enforce_anti_slop_gate(_SLOP_MULTI_HOST_SCRIPT, auto_repair=True, strict_zero=False)
    assert gate["flagged_jargon_slop_count"] > 0
    assert gate["rewrite_provenance"]["rewritten"] is True
    assert gate["rewrite_provenance"]["before_sha256"] != gate["rewrite_provenance"]["after_sha256"]
    assert gate["rewrite_provenance"]["resolved_finding_count"] > 0
    assert gate["status"] == "passed"

    cue_sheet = compile_cues(
        _SLOP_MULTI_HOST_SCRIPT,
        min_minutes=1,
        prefer_native=False,
        apply_anti_slop_gate=True,
        auto_repair_slop=True,
        strict_anti_slop=False,
    )
    assert cue_sheet["anti_slop_gate_receipt"]["status"] == "passed"
    assert cue_sheet["anti_slop_gate_receipt"]["flagged_jargon_slop_count"] > 0
    spoken_texts = [
        str(seg.get("text") or "")
        for ch in cue_sheet.get("chapters") or []
        for seg in ch.get("segments") or []
    ]
    assert spoken_texts
    for text in spoken_texts:
        assert "fractalpus/podcast/pipeline.py" not in text
        assert "--strict-mode" not in text
        assert "PR #5328" not in text


def test_anti_slop_gate_fails_closed_when_auto_repair_disabled() -> None:
    gate = enforce_anti_slop_gate(_SLOP_MULTI_HOST_SCRIPT, auto_repair=False, strict_zero=True)
    assert gate["ok"] is False
    assert gate["status"] == "failed"
    assert gate["flagged_jargon_slop_count"] > 0
    assert gate["rewrite_provenance"]["rewritten"] is False
    assert gate["reasons"]


def test_deterministic_chapter_and_transcript_receipts() -> None:
    script = """## Chapter 1: Opening
Maya: Let's look at how the system behaves under real load.
Leo: First we measure latency before changing a single line.

## Chapter 2: Verification
Maya: Receipts make every decision auditable after the fact.
Leo: That keeps the team honest about what actually ran.
"""
    cue_sheet = compile_cues(script, min_minutes=1, prefer_native=False)
    ch1, tr1 = build_chapter_and_transcript_receipts(cue_sheet, manifest=None, wpm=148)
    ch2, tr2 = build_chapter_and_transcript_receipts(cue_sheet, manifest=None, wpm=148)

    assert json.dumps(ch1, sort_keys=True) == json.dumps(ch2, sort_keys=True)
    assert json.dumps(tr1, sort_keys=True) == json.dumps(tr2, sort_keys=True)

    chapters = ch1["chapters"]
    assert len(chapters) >= 2
    assert [c["chapter_index"] for c in chapters] == list(range(1, len(chapters) + 1))

    entries = tr1["entries"]
    assert len(entries) >= 4
    prev_start = 0.0
    for entry in entries:
        assert entry["speaker"] in {"Maya", "Leo"}
        assert entry["start_seconds"] >= prev_start
        assert entry["start_seconds"] <= entry["end_seconds"]
        prev_start = entry["start_seconds"]


def test_execution_backend_probe_graceful_cpu_fallback_and_cuda_selection() -> None:
    cpu_receipt = probe_execution_backend(
        prefer_cuda=True,
        probe_fn=lambda: {"backend": "kokoro_torch_cpu", "cuda_available": False},
    )
    assert cpu_receipt["selected_backend"] == "cpu"
    assert cpu_receipt["cuda_available"] is False
    assert cpu_receipt["fallback_used"] is True
    assert cpu_receipt["honest_cuda_claim"] is False
    assert cpu_receipt["fallback_reason"] == "cuda_unavailable_fallback_cpu"

    cuda_receipt = probe_execution_backend(
        prefer_cuda=True,
        probe_fn=lambda: {
            "backend": "kokoro_torch_cuda",
            "cuda_available": True,
            "device": "cuda:0",
            "device_name": "RTX 4090",
        },
    )
    assert cuda_receipt["selected_backend"] == "cuda"
    assert cuda_receipt["cuda_available"] is True
    assert cuda_receipt["fallback_used"] is False
    assert cuda_receipt["honest_cuda_claim"] is True


def test_render_episode_end_to_end_with_anti_slop_receipts_and_cpu_fallback(
    tmp_path: Path,
) -> None:
    script_path = tmp_path / "episode.md"
    source_path = tmp_path / "source_briefing.md"
    out_dir = tmp_path / "out"

    script_path.write_text(_SLOP_MULTI_HOST_SCRIPT, encoding="utf-8")
    source_path.write_text(
        "# Source Briefing\nNotes on audio pipeline receipts and backend fallback.\n",
        encoding="utf-8",
    )

    receipt = render_episode(
        script_path,
        out_dir,
        min_minutes=0,
        output_format="wav",
        tts_provider="local_wav",
        tts_providers={"local_wav": _make_local_wav_provider()},
        source_path=source_path,
        deterministic_qa=False,
        prefer_cuda=True,
        accelerator_probe_fn=lambda: {"backend": "kokoro_torch_cpu", "cuda_available": False},
    )

    assert (out_dir / "podcast_receipt.json").is_file()
    assert (out_dir / "chapter_receipt.json").is_file()
    assert (out_dir / "transcript_receipt.json").is_file()

    assert receipt["anti_slop_gate_receipt"]["flagged_jargon_slop_count"] > 0
    assert receipt["anti_slop_gate_receipt"]["status"] == "passed"

    assert receipt["execution_backend_receipt"]["selected_backend"] == "cpu"
    assert receipt["execution_backend_receipt"]["fallback_used"] is True
    assert receipt["execution_backend_receipt"]["honest_cuda_claim"] is False

    chapters = receipt["chapter_receipt"]["chapters"]
    entries = receipt["transcript_receipt"]["entries"]
    assert chapters
    assert entries
    for ch in chapters:
        assert ch["start_seconds"] <= ch["end_seconds"]
        assert ch["speakers"]
    for entry in entries:
        assert entry["speaker"] in {"Maya", "Leo"}
        assert entry["start_seconds"] <= entry["end_seconds"]
