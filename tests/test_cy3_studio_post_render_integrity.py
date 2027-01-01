"""Pure stdlib pytest suite for podcast post-render integrity & pre-redacted receipts."""

from __future__ import annotations

import json
import wave
from pathlib import Path

import pytest

from fractalpus.podcast.post_render_integrity import (
    PostRenderIntegrityReport,
    export_preredacted_capture_receipt,
    verify_podcast_render_integrity,
)
from fractalpus.security.github_airlock_gate import AirlockBlockedError


def _write_wav(path: Path, *, duration_s: float = 1.0, framerate: int = 8000) -> None:
    """Create a valid minimal mono 16-bit PCM WAV file using stdlib ``wave``."""
    nframes = max(1, round(duration_s * framerate))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(framerate)
        wf.writeframes(b"\x00\x00" * nframes)


def _segment_ids(count: int = 24) -> list[str]:
    return [f"seg_{i:02d}" for i in range(1, count + 1)]


def test_24_segment_render_missing_5_tts_files_fails_closed(tmp_path: Path) -> None:
    segments = _segment_ids(24)
    missing = {"seg_03", "seg_08", "seg_12", "seg_19", "seg_24"}
    for seg_id in segments:
        if seg_id not in missing:
            _write_wav(tmp_path / f"{seg_id}.wav", duration_s=0.5)

    report = verify_podcast_render_integrity(segments, tmp_path)

    assert report.ok is False
    assert report.expected_count == 24
    assert report.present_count == 19
    assert report.missing_count == 5
    assert report.missing_segment_ids == ("seg_03", "seg_08", "seg_12", "seg_19", "seg_24")
    assert "missing_segment" in report.reason_codes


def test_zero_byte_placeholder_segment_7_reports_corrupt_zero_byte(tmp_path: Path) -> None:
    segments = _segment_ids(24)
    for seg_id in segments:
        target = tmp_path / f"{seg_id}.wav"
        if seg_id == "seg_07":
            target.write_bytes(b"")
        else:
            _write_wav(target, duration_s=0.5)

    report = verify_podcast_render_integrity(segments, tmp_path)

    assert report.ok is False
    assert report.missing_count == 0
    assert report.corrupt_segments == ("seg_07",)
    assert "corrupt_zero_byte_segment" in report.reason_codes


def test_duration_sanity_bound_violation_fails_closed(tmp_path: Path) -> None:
    segments = _segment_ids(4)
    _write_wav(tmp_path / "seg_01.wav", duration_s=0.05)  # too short
    _write_wav(tmp_path / "seg_02.wav", duration_s=1.0)
    _write_wav(tmp_path / "seg_03.wav", duration_s=5.0)  # too long for bound
    _write_wav(tmp_path / "seg_04.wav", duration_s=1.0)

    report = verify_podcast_render_integrity(
        segments,
        tmp_path,
        min_duration_s=0.2,
        max_duration_s=3.0,
    )

    assert report.ok is False
    assert report.missing_count == 0
    assert report.corrupt_segments == ()
    assert "duration_below_min" in report.reason_codes
    assert "duration_above_max" in report.reason_codes
    assert len(report.duration_issues) == 2
    assert any(issue.startswith("seg_01:") for issue in report.duration_issues)
    assert any(issue.startswith("seg_03:") for issue in report.duration_issues)


def test_clean_24_segment_render_passes(tmp_path: Path) -> None:
    segments = _segment_ids(24)
    for seg_id in segments:
        _write_wav(tmp_path / f"{seg_id}.wav", duration_s=0.5)

    report = verify_podcast_render_integrity(segments, tmp_path)

    assert report.ok is True
    assert report.expected_count == 24
    assert report.present_count == 24
    assert report.missing_count == 0
    assert report.missing_segment_ids == ()
    assert report.corrupt_segments == ()
    assert report.duration_issues == ()
    assert report.reason_codes == ()
    assert report.total_duration_s == pytest.approx(12.0, abs=0.05)


def test_export_preredacted_capture_receipt_writes_clean_json(tmp_path: Path) -> None:
    render_dir = tmp_path / "private_captures"
    render_dir.mkdir()
    segments = _segment_ids(3)
    for seg_id in segments:
        _write_wav(render_dir / f"{seg_id}.wav", duration_s=0.5)

    report = verify_podcast_render_integrity(segments, render_dir)
    out_path = tmp_path / "receipts" / "summary.json"
    result = export_preredacted_capture_receipt(report, out_path)

    assert result["airlock_clean"] is True
    assert result["ok"] is True
    assert result["missing_count"] == 0
    assert out_path.is_file()

    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["kind"] == "podcast_post_render_integrity_receipt"
    assert data["report"]["ok"] is True
    assert data["airlock_receipt"]["clean"] is True


def test_export_preredacted_capture_receipt_blocks_secret_and_skips_write(tmp_path: Path) -> None:
    synthetic_secret = "sk-" + "a" * 32
    report = PostRenderIntegrityReport(
        ok=False,
        expected_count=1,
        present_count=0,
        missing_count=1,
        missing_segment_ids=(synthetic_secret,),
        corrupt_segments=(),
        duration_issues=(),
        reason_codes=("missing_segment",),
    )
    out_path = tmp_path / "blocked_receipt.json"

    with pytest.raises(AirlockBlockedError):
        export_preredacted_capture_receipt(report, out_path, fail_closed=True)

    assert not out_path.exists()


def test_pipeline_render_episode_fails_closed_on_corrupt_chapter_wav(
    tmp_path: Path,
) -> None:
    from fractalpus.podcast.pipeline import render_episode

    script = tmp_path / "episode.md"
    script.write_text(
        "## Chapter 1\n\n"
        "Maya: Hello everyone, welcome to the episode.\n\n"
        "Leo: Glad to be here to discuss post-render integrity.\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"

    class _CorruptChapterProvider:
        provider_id = "stub_corrupt"
        kind = "local"
        supports_multispeaker = True

        def probe(self) -> dict[str, object]:
            return {"available": True, "backend": "stub"}

        def synthesize_cues(
            self,
            cues: dict[str, object],
            out_dir: Path | str,
            voice_map: dict[str, str],
            speed: float = 1.0,
            **kwargs: object,
        ) -> dict[str, object]:
            del cues, voice_map, speed, kwargs
            ch_wav = Path(out_dir) / "ch_01.wav"
            ch_wav.write_bytes(b"")  # zero-byte corrupt placeholder
            return {
                "ok": True,
                "provider_id": self.provider_id,
                "provider_kind": self.kind,
                "chapters": [
                    {
                        "id": "ch_01",
                        "title": "Chapter 1",
                        "wav_path": str(ch_wav),
                        "duration_seconds": 0.0,
                        "segment_count": 2,
                        "missing_segments": 0,
                    }
                ],
                "missing_segments": 0,
                "voice_counts": {"af_heart": 1, "am_michael": 1},
                "actual_duration_seconds": 0.0,
            }

    receipt = render_episode(
        script,
        out_dir,
        min_minutes=1,
        tts_provider="stub_corrupt",
        tts_providers={"stub_corrupt": _CorruptChapterProvider()},
        deterministic_qa=True,
    )

    assert receipt["ok"] is False
    assert receipt["post_render_integrity"]["ok"] is False
    assert "corrupt_zero_byte_segment" in receipt["post_render_integrity"]["reason_codes"]
    assert "corrupt_zero_byte_segment" in receipt["verification"]["reasons"]
    assert receipt["deliverable_qa_receipt_path"] is None
