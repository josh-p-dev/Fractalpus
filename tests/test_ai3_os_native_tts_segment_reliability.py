"""Behavioral tests for AI-3 #7983: OS-native (windows_sapi) TTS segment retry & serialization."""

from __future__ import annotations

import threading
import time
import wave
from pathlib import Path
from typing import Any

from fractalpus.podcast.pipeline import (
    render_episode,
    synthesize_os_native_cues_reliable,
)


def _write_valid_wav(path: Path, *, duration_s: float = 0.05, sr: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    nframes = max(1, int(sr * duration_s))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x00\x00" * nframes)


def _make_cues(segment_count: int = 24) -> dict[str, Any]:
    return {
        "schema": "CueSheetV1",
        "chapters": [
            {
                "id": "ch_01",
                "title": "Chapter 1",
                "segments": [
                    {
                        "id": f"ch_01_seg_{i + 1:04d}",
                        "speaker": "Host",
                        "voice": "os_native",
                        "text": f"Segment number {i}.",
                    }
                    for i in range(segment_count)
                ],
            }
        ],
    }


def test_transient_sapi_failures_recover_within_bounded_retries(tmp_path: Path) -> None:
    cues = _make_cues(24)
    flaky_attempts: dict[str, int] = {
        "Segment number 2.": 1,  # raises COM error once, succeeds on attempt 2
        "Segment number 5.": 2,  # returns False twice, succeeds on attempt 3
        "Segment number 11.": 1,  # returns False once, succeeds on attempt 2
        "Segment number 17.": 1,  # raises RuntimeError once, succeeds on attempt 2
        "Segment number 23.": 2,  # raises once + False once, succeeds on attempt 3
    }
    seen_counts: dict[str, int] = {}
    sleeps: list[float] = []

    def fake_synth(text: str, out_wav: Path, *, speed: float = 1.0) -> bool:
        del speed
        attempt = seen_counts.get(text, 0) + 1
        seen_counts[text] = attempt
        fail_until = flaky_attempts.get(text, 0)
        if attempt <= fail_until:
            if attempt == 1 and text in ("Segment number 2.", "Segment number 17.", "Segment number 23."):
                raise RuntimeError("COM SAPI busy")
            return False
        _write_valid_wav(out_wav)
        return True

    manifest = synthesize_os_native_cues_reliable(
        cues,
        tmp_path,
        max_retries=2,
        backoff_seconds=0.05,
        segment_synth=fake_synth,
        sleep_fn=sleeps.append,
        backend="windows_sapi",
    )

    assert manifest["ok"] is True
    assert manifest["missing_segments"] == 0
    assert manifest["missing_segment_indices"] == []
    assert manifest["missing_segment_details"] == []
    assert manifest["recovered_segments"] >= 5
    assert manifest["voice_counts"]["os_native"] == 24
    assert len(sleeps) == sum(flaky_attempts.values())
    ch_wav = Path(manifest["chapters"][0]["wav_path"])
    assert ch_wav.is_file()
    assert ch_wav.stat().st_size > 44


def test_concurrent_os_native_calls_are_strictly_serialized(tmp_path: Path) -> None:
    guard = threading.Lock()
    active = 0
    max_overlap = 0
    errors: list[BaseException] = []

    def tracking_synth(text: str, out_wav: Path, *, speed: float = 1.0) -> bool:
        nonlocal active, max_overlap
        del text, speed
        with guard:
            active += 1
            max_overlap = max(max_overlap, active)
        try:
            time.sleep(0.02)
            _write_valid_wav(out_wav)
            return True
        finally:
            with guard:
                active -= 1

    def worker(idx: int) -> None:
        try:
            cues = _make_cues(1)
            res = synthesize_os_native_cues_reliable(
                cues,
                tmp_path / f"w_{idx}",
                max_retries=1,
                backoff_seconds=0.0,
                segment_synth=tracking_synth,
                backend="windows_sapi",
            )
            assert res["ok"] is True
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    assert max_overlap == 1


def test_permanent_segment_failure_fails_closed_in_helper_and_render_episode(
    tmp_path: Path,
) -> None:
    cues = _make_cues(3)

    def always_fail_seg_1(text: str, out_wav: Path, *, speed: float = 1.0) -> bool:
        del speed
        if "Segment number 1." in text:
            raise RuntimeError("SAPI fatal error")
        _write_valid_wav(out_wav)
        return True

    manifest = synthesize_os_native_cues_reliable(
        cues,
        tmp_path / "helper",
        max_retries=2,
        backoff_seconds=0.0,
        segment_synth=always_fail_seg_1,
        sleep_fn=lambda _s: None,
        backend="windows_sapi",
    )

    assert manifest["ok"] is False
    assert manifest["missing_segments"] == 1
    assert manifest["missing_segment_indices"] == [1]
    assert len(manifest["missing_segment_details"]) == 1
    detail = manifest["missing_segment_details"][0]
    assert detail["chapter_id"] == "ch_01"
    assert detail["segment_index"] == 1
    assert detail["attempts"] == 3
    assert "SAPI fatal error" in detail["error"]

    script_path = tmp_path / "script.md"
    script_text = (
        "## Chapter 1\n\n"
        "Maya: Hello world, welcome to the reliability check episode.\n"
        "Leo: Broken segment that triggers permanent failure.\n"
    )
    script_bytes = script_text.encode("utf-8")
    script_path.write_bytes(script_bytes)
    out_dir = tmp_path / "episode"

    import hashlib

    from fractalpus.quality.deliverable_qa_gate import verify_deliverable_qa

    script_sha = hashlib.sha256(script_bytes).hexdigest()
    pre_render_qa = verify_deliverable_qa(
        kind="podcast_episode",
        artifact_path=script_path,
        content_text=script_text,
        source_text=script_text,
        attested_sha256=script_sha,
        reviewer="test_pre_render",
        author="test_author",
        pre_render=True,
        deterministic_only=True,
    )

    def fail_broken_segment(text: str, out_wav: Path, *, speed: float = 1.0) -> bool:
        del speed
        if "Broken segment" in text:
            return False
        _write_valid_wav(out_wav)
        return True

    class _AvailableOSNativeBase:
        def probe(self) -> dict[str, Any]:
            return {
                "provider_id": "os_native",
                "kind": "local",
                "cost_tier": "local_free",
                "supports_multispeaker": False,
                "available": True,
                "backend": "windows_sapi",
                "reason": "ready",
            }

    from fractalpus.podcast.pipeline import _ReliableOSNativeTTSProvider

    receipt = render_episode(
        script_path,
        out_dir,
        min_minutes=1,
        voices=("os_native",),
        tts_provider="os_native",
        tts_providers={"os_native": _ReliableOSNativeTTSProvider(_AvailableOSNativeBase())},
        source_text=script_text,
        qa_receipt=pre_render_qa,
        tts_kwargs={
            "os_native_segment_synth": fail_broken_segment,
            "os_native_max_retries": 1,
            "os_native_backoff_seconds": 0.0,
            "os_native_sleep_fn": lambda _s: None,
        },
        prefer_cuda=False,
        apply_anti_slop_gate=False,
    )

    assert receipt["ok"] is False
    assert receipt["error"] == "missing_segments"
    assert receipt["missing_segments"] == 1
    assert receipt["missing_segment_indices"] == [1]
    assert len(receipt["missing_segment_details"]) == 1
    assert receipt["podcast_wav"] is None
    assert receipt["podcast_mp3"] is None
    assert not (out_dir / "podcast.wav").exists()
    assert not (out_dir / "podcast.mp3").exists()
    assert receipt["verification"]["ok"] is False
    reasons_text = " ".join(receipt["verification"]["reasons"])
    assert "missing_segments" in reasons_text
    assert "ch_01[1]" in reasons_text
