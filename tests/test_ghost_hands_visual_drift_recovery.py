"""Behavioral tests for the live Windows visual drift recovery crucible."""

from __future__ import annotations

import math
import struct
import sys
import threading
import time
import wave
import zlib
from pathlib import Path

import pytest

from fractalpus.ghost_hands.crucibles.visual_drift_recovery import (
    Rect,
    SharedFreshStateCache,
    compute_interior_pixel_delta,
    detect_window_drift,
    discover_ghost_hands_cli,
    reground_target_point,
    resolve_captures_dir,
    run_visual_drift_recovery_crucible,
    validate_capture_artifact_path,
    verify_audio_signal_quality,
)


def _encode_rgb_png(
    width: int,
    height: int,
    pixel_fn,
) -> bytes:
    """Build a valid 8-bit RGB PNG using only stdlib zlib/struct."""
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type 0 (None)
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            rows.extend((r & 0xFF, g & 0xFF, b & 0xFF))

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def test_detect_window_drift_zero_within_tolerance() -> None:
    pre = Rect(100, 100, 500, 400)
    post = Rect(101, 99, 501, 400)
    drifted, dx, dy, scale_x, scale_y = detect_window_drift(pre, post, tolerance_px=1)
    assert drifted is False
    assert (dx, dy) == (1, -1)
    assert scale_x == pytest.approx(1.0)
    assert scale_y == pytest.approx(301 / 300)


def test_detect_window_drift_pure_translation() -> None:
    pre = Rect(100, 200, 500, 500)
    post = Rect(180, 240, 580, 540)
    drifted, dx, dy, scale_x, scale_y = detect_window_drift(pre, post)
    assert drifted is True
    assert (dx, dy) == (80, 40)
    assert scale_x == pytest.approx(1.0)
    assert scale_y == pytest.approx(1.0)


def test_detect_window_drift_pure_resize() -> None:
    pre = Rect(100, 100, 500, 300)
    post = Rect(100, 100, 700, 400)
    drifted, dx, dy, scale_x, scale_y = detect_window_drift(pre, post)
    assert drifted is True
    assert (dx, dy) == (0, 0)
    assert scale_x == pytest.approx(1.5)
    assert scale_y == pytest.approx(1.5)


def test_detect_window_drift_combined_move_and_resize() -> None:
    pre = Rect(50, 60, 450, 360)
    post = Rect(110, 140, 610, 590)
    drifted, dx, dy, scale_x, scale_y = detect_window_drift(pre, post)
    assert drifted is True
    assert (dx, dy) == (60, 80)
    assert scale_x == pytest.approx(1.25)
    assert scale_y == pytest.approx(1.5)


def test_reground_target_point_translation_only() -> None:
    pre = Rect(100, 100, 500, 400)
    post = Rect(250, 175, 650, 475)
    pre_target = (300, 250)
    expected = (450, 325)

    result = reground_target_point(
        pre,
        post,
        pre_target,
        expected_post_target_px=expected,
        detection_latency_ms=2.5,
    )
    assert result.regrounded_target_px == expected
    assert result.reground_accuracy_px == 0.0
    assert result.dx_px == 150
    assert result.dy_px == 75
    assert result.scale_x == pytest.approx(1.0)
    assert result.scale_y == pytest.approx(1.0)
    assert result.detection_latency_ms == pytest.approx(2.5)


def test_reground_target_point_combined_move_and_resize() -> None:
    pre = Rect(0, 0, 400, 200)
    post = Rect(100, 50, 900, 550)  # dx=100, dy=50, scale_x=2.0, scale_y=2.5
    pre_target = (100, 80)  # rel_x=0.25, rel_y=0.4
    expected = (300, 250)  # 100 + 0.25*800, 50 + 0.4*500

    result = reground_target_point(
        pre,
        post,
        pre_target,
        expected_post_target_px=expected,
    )
    assert result.rel_x == pytest.approx(0.25)
    assert result.rel_y == pytest.approx(0.4)
    assert result.regrounded_target_px == expected
    assert result.reground_accuracy_px == 0.0


def test_reground_target_point_nonzero_accuracy_error() -> None:
    pre = Rect(0, 0, 200, 200)
    post = Rect(100, 100, 300, 300)
    pre_target = (50, 50)
    actual_expected = (153, 154)  # offset (3, 4) -> distance 5.0

    result = reground_target_point(
        pre,
        post,
        pre_target,
        expected_post_target_px=actual_expected,
    )
    assert result.regrounded_target_px == (150, 150)
    assert result.reground_accuracy_px == pytest.approx(math.hypot(3, 4))


def test_captures_dir_and_privacy_rail_containment(tmp_path: Path) -> None:
    captures_dir = resolve_captures_dir(tmp_path)
    assert captures_dir == tmp_path.resolve() / ".ops" / "captures" / "visual_drift_recovery"

    valid_path = captures_dir / "before.png"
    assert validate_capture_artifact_path(valid_path, tmp_path) == valid_path.resolve()

    # Rejects repo-root file
    with pytest.raises(ValueError, match="escapes allowed captures root"):
        validate_capture_artifact_path(tmp_path / "leak.png", tmp_path)

    # Rejects sibling outside .ops/captures/
    with pytest.raises(ValueError, match="escapes allowed captures root"):
        validate_capture_artifact_path(tmp_path / ".ops" / "other.png", tmp_path)

    # Rejects path traversal via '..'
    traversal = captures_dir / ".." / ".." / "outside.png"
    with pytest.raises(ValueError, match="must not contain"):
        validate_capture_artifact_path(traversal, tmp_path)


def test_compute_interior_pixel_delta_ignores_chrome_only_changes() -> None:
    w, h = 40, 40
    insets = (4, 8, 4, 4)

    before_png = _encode_rgb_png(
        w,
        h,
        lambda x, y: (20, 20, 20) if x < 4 or x >= w - 4 or y < 8 or y >= h - 4 else (200, 200, 200),
    )
    after_chrome_only = _encode_rgb_png(
        w,
        h,
        lambda x, y: (255, 0, 0) if x < 4 or x >= w - 4 or y < 8 or y >= h - 4 else (200, 200, 200),
    )

    proof = compute_interior_pixel_delta(
        before_png,
        after_chrome_only,
        chrome_insets=insets,
        channel_threshold=12,
    )
    assert proof.changed_pixels == 0
    assert proof.passed is False


def test_compute_interior_pixel_delta_detects_interior_mutation(tmp_path: Path) -> None:
    w, h = 40, 40
    insets = (4, 8, 4, 4)

    before_path = tmp_path / "before.png"
    after_path = tmp_path / "after.png"

    before_path.write_bytes(_encode_rgb_png(w, h, lambda x, y: (30, 30, 30)))
    # Non-blank interior with a bright green banner inside the interior bounds
    after_path.write_bytes(
        _encode_rgb_png(
            w,
            h,
            lambda x, y: (0, 220, 80) if 10 <= x < 30 and 14 <= y < 28 else (30, 30, 30),
        )
    )

    proof = compute_interior_pixel_delta(
        before_path,
        after_path,
        chrome_insets=insets,
        channel_threshold=12,
    )
    assert proof.changed_pixels > 0
    assert proof.non_blank_interior is True
    assert proof.passed is True


def test_discover_ghost_hands_cli_respects_explicit_and_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    explicit_bin = tmp_path / "explicit-cli.exe"
    explicit_bin.write_bytes(b"stub")

    env_bin = tmp_path / "env-cli.exe"
    env_bin.write_bytes(b"stub")

    monkeypatch.setenv("GHOST_HANDS_CLI_PATH", str(env_bin))
    assert discover_ghost_hands_cli(explicit_path=explicit_bin) == explicit_bin.resolve()
    assert discover_ghost_hands_cli() == env_bin.resolve()


def _write_pcm16_wav(
    path: Path,
    *,
    sample_rate_hz: int = 16000,
    duration_s: float = 0.25,
    freq_hz: float = 440.0,
    amplitude: float = 0.5,
) -> Path:
    """Write a mono 16-bit PCM WAV using only stdlib wave/struct."""
    n_frames = int(sample_rate_hz * duration_s)
    samples = bytearray()
    for i in range(n_frames):
        val = amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate_hz)
        samples.extend(struct.pack("<h", int(max(-1.0, min(1.0, val)) * 32767)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(bytes(samples))
    return path


def test_verify_audio_signal_quality_rejects_silent_wav(tmp_path: Path) -> None:
    wav_path = _write_pcm16_wav(tmp_path / "silent.wav", amplitude=0.0)
    proof = verify_audio_signal_quality(wav_path)
    assert proof.non_silent is False
    assert proof.rms_normalized == 0.0
    assert proof.peak_normalized == 0.0
    assert proof.passed is False


def test_verify_audio_signal_quality_accepts_sine_wave_wav(tmp_path: Path) -> None:
    wav_path = _write_pcm16_wav(tmp_path / "tone.wav", freq_hz=440.0, amplitude=0.5)
    proof = verify_audio_signal_quality(wav_path)
    assert proof.sample_rate_hz == 16000
    assert proof.channels == 1
    assert proof.sample_width_bytes == 2
    assert proof.duration_s == pytest.approx(0.25, abs=0.01)
    assert proof.rms_normalized > 0.0
    assert proof.peak_normalized > 0.0
    assert proof.non_silent is True
    assert proof.passed is True


def test_shared_fresh_state_cache_ttl_and_keying(tmp_path: Path) -> None:
    cache_file = tmp_path / "fresh_state_cache.json"
    cache = SharedFreshStateCache(ttl_s=0.15, persist_path=cache_file)

    k1 = cache.make_key(hwnd=101, rect_hash="rect-a", frame_hash="frame-1")
    k2 = cache.make_key(hwnd=101, rect_hash="rect-b", frame_hash="frame-1")
    k3 = cache.make_key(hwnd=101, rect_hash="rect-a", frame_hash="frame-2")
    assert k1 != k2
    assert k1 != k3
    assert k2 != k3

    cache.put(k1, {"passed": True, "delta": 42})
    assert cache.get(k1) == {"passed": True, "delta": 42}
    assert cache.get(k2) is None
    assert cache_file.exists()

    time.sleep(0.2)
    assert cache.get(k1) is None


def test_shared_fresh_state_cache_thread_safety() -> None:
    cache = SharedFreshStateCache(ttl_s=5.0)
    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            key = cache.make_key(hwnd=idx, rect_hash=f"r-{idx}", frame_hash=f"f-{idx}")
            for step in range(25):
                cache.put(key, {"idx": idx, "step": step})
                val = cache.get(key)
                assert val is not None and val["idx"] == idx
        except (AssertionError, KeyError, RuntimeError, ValueError) as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows live Win32 crucible")
def test_run_visual_drift_recovery_crucible_live() -> None:
    receipt = run_visual_drift_recovery_crucible(
        run_jev_verify=False,
        run_hdesk_probe=False,
    )
    assert receipt.ok is True
    assert receipt.drift_detected is True
    assert receipt.foreground_stolen is False
    assert receipt.cleanup_ok is True
    assert receipt.before_to_after_delta is not None
    assert receipt.before_to_after_delta.passed is True
    assert receipt.drift_to_after_delta is not None
    assert receipt.drift_to_after_delta.passed is True
    assert receipt.audio_verification is not None
    assert receipt.audio_verification["passed"] is True
    assert receipt.audio_verification["non_silent"] is True

    captures_dir = resolve_captures_dir().resolve()
    for raw in (receipt.before_png, receipt.drift_png, receipt.after_png):
        assert raw is not None
        path = Path(raw).resolve()
        assert path.exists()
        path.relative_to(captures_dir)
