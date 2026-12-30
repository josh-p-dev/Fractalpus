"""Real behavioral tests for Ghost Hands RAM-only temporal A/V ring buffer."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import shutil
import struct
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.temporal_ring import (
    TemporalAVRingBuffer,
    TemporalRingContainmentError,
    detect_audio_onsets,
    detect_visual_flash_onsets,
    measure_tone_isolation_db,
    validate_ops_capture_file,
    validate_ops_captures_dir,
)
from fractalpus.ghost_hands.visual_cells.capture_ring_buffer import (
    enforce_capture_ring_buffer,
    enforce_temporal_clip_ring_buffer,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPORAL_RING_PATH = REPO_ROOT / "fractalpus" / "ghost_hands" / "temporal_ring.py"


def _creationflags() -> int:
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def _has_ffmpeg_and_ffprobe() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _assert_no_bytes(value: Any, path: str = "$") -> None:
    assert not isinstance(value, (bytes, bytearray)), f"Found raw bytes at {path}"
    if isinstance(value, dict):
        for k, v in value.items():
            assert not isinstance(k, (bytes, bytearray)), f"Found raw bytes key at {path}.{k!r}"
            _assert_no_bytes(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_bytes(item, f"{path}[{idx}]")


def _make_bgra_frame(width: int, height: int, luma: int) -> bytes:
    pixel = bytes((luma, luma, luma, 255))
    return pixel * (width * height)


def _make_beat_audio_f32le(
    duration_s: float,
    sample_rate_hz: int,
    channels: int,
    beat_ms_list: list[float],
    *,
    burst_ms: float = 40.0,
    freq_hz: float = 1000.0,
    amplitude: float = 0.6,
) -> bytes:
    total_frames = round(duration_s * sample_rate_hz)
    samples: list[float] = [0.0] * (total_frames * channels)
    for beat_ms in beat_ms_list:
        start_idx = round(beat_ms * sample_rate_hz / 1000.0)
        end_idx = min(total_frames, start_idx + round(burst_ms * sample_rate_hz / 1000.0))
        for frame_i in range(start_idx, end_idx):
            t = (frame_i - start_idx) / sample_rate_hz
            val = amplitude * math.sin(2.0 * math.pi * freq_hz * t)
            base = frame_i * channels
            for ch in range(channels):
                samples[base + ch] = val
    return struct.pack(f"<{len(samples)}f", *samples)


def _iso_utc(offset_seconds: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return dt.isoformat().replace("+00:00", "Z")


def test_ram_ring_eviction_by_bytes_and_window_with_zero_disk_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    width, height = 16, 16  # 16 * 16 * 4 = 1024 bytes per BGRA frame
    frame = _make_bgra_frame(width, height, 32)
    chunk_bytes = struct.pack("<256f", *([0.1] * 256))  # 1024 bytes

    # Eviction by max_ram_bytes
    ram_limit = 4096
    ring_bytes = TemporalAVRingBuffer(max_ram_bytes=ram_limit, window_seconds=60.0)
    for i in range(10):
        ring_bytes.push_video_frame(frame, width, height, timestamp_us=i * 16_667, pixel_format="bgra")
        ring_bytes.push_audio_chunk(chunk_bytes, sample_rate_hz=48000, channels=2, timestamp_us=i * 16_667)

    stats_bytes = ring_bytes.stats()
    assert stats_bytes["ram_bytes_used"] <= ram_limit
    assert stats_bytes["video_frames"] < 10
    assert stats_bytes["audio_chunks"] < 10
    # Zero files written anywhere under tmp_path during ingestion
    assert list(tmp_path.rglob("*")) == []

    # Eviction by window_seconds
    ring_win = TemporalAVRingBuffer(max_ram_bytes=64 * 1024 * 1024, window_seconds=2.0)
    for sec in (0.0, 0.5, 1.0, 2.5, 3.0, 3.5):
        ts_us = int(sec * 1_000_000)
        ring_win.push_video_frame(frame, width, height, timestamp_us=ts_us, pixel_format="bgra")
        ring_win.push_audio_chunk(chunk_bytes, sample_rate_hz=48000, channels=2, timestamp_us=ts_us)

    stats_win = ring_win.stats()
    # Window is 2.0 s ending at 3.5 s => only [1.5, 3.5] survives => 3 entries (2.5, 3.0, 3.5)
    assert stats_win["video_frames"] == 3
    assert stats_win["audio_chunks"] == 3
    # Zero .png or temp files written during ingestion
    assert list(tmp_path.rglob("*")) == []


def test_path_containment_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    captures = repo / ".ops" / "captures"
    captures.mkdir(parents=True)

    # Valid paths inside <repo>/.ops/captures/
    assert validate_ops_captures_dir(captures, repo_root=repo) == captures.resolve(strict=False)
    valid_file = captures / "clip.mp4"
    assert validate_ops_capture_file(valid_file, repo_root=repo) == valid_file.resolve(strict=False)

    # Invalid directories
    bad_dirs: list[str | Path] = [
        repo,
        repo / ".ops",
        repo / "outside",
        tmp_path / "escape_dir",
        str(captures) + "/../other",
        ".ops/captures/../other",
        str(captures) + "\x00",
        r"\\?\C:\Windows\Temp",
        r"\\.\pipe\temporal_ring",
        r"\\server\share\captures",
        r"//server/share/captures",
    ]
    for bad in bad_dirs:
        with pytest.raises(TemporalRingContainmentError):
            validate_ops_captures_dir(bad, repo_root=repo)

    # Invalid files
    bad_files: list[str | Path] = [
        captures,  # directory itself is not a valid capture file
        repo / "escape.mp4",
        repo / ".ops" / "escape.mp4",
        repo.parent / "escape.mp4",
        "/tmp/foo.mp4",
        str(captures / ".." / "escape.mp4"),
        str(captures / "sub" / ".." / "clip.mp4"),
        str(captures / "clip\x00.mp4"),
        r"\\?\C:\temp\clip.mp4",
        r"\\.\pipe\clip.mp4",
        r"\\server\share\x.mp4",
        r"//server/share/x.mp4",
    ]
    for bad in bad_files:
        with pytest.raises(TemporalRingContainmentError):
            validate_ops_capture_file(bad, repo_root=repo)

    # capture_clip must fail closed before writing anything
    ring = TemporalAVRingBuffer(max_ram_bytes=1024 * 1024, window_seconds=5.0)
    with pytest.raises(TemporalRingContainmentError):
        ring.capture_clip(seconds=1.0, output_dir=repo / "outside", repo_root=repo)


def test_path_containment_rejects_symlink_escape(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    captures = repo / ".ops" / "captures"
    captures.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)
    outside_file = outside / "secret.mp4"
    outside_file.write_bytes(b"secret")

    link_file = captures / "escape_link.mp4"
    try:
        link_file.symlink_to(outside_file)
    except OSError as exc:
        pytest.skip(f"OS denied symlink creation: {exc}")

    with pytest.raises(TemporalRingContainmentError):
        validate_ops_capture_file(link_file, repo_root=repo)

    link_dir = captures / "escape_dir_link"
    try:
        link_dir.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"OS denied directory symlink creation: {exc}")

    with pytest.raises(TemporalRingContainmentError):
        validate_ops_captures_dir(link_dir, repo_root=repo)


@pytest.mark.skipif(not _has_ffmpeg_and_ffprobe(), reason="ffmpeg/ffprobe not on PATH")
def test_beat_locked_60fps_mp4_export_and_av_sync(tmp_path: Path) -> None:
    width, height = 64, 64
    fps = 60
    duration_s = 3.0
    total_frames = round(fps * duration_s)  # 180 frames
    sample_rate_hz = 48000
    channels = 2
    beats_ms = [500.0, 1500.0, 2500.0]

    ring = TemporalAVRingBuffer(max_ram_bytes=128 * 1024 * 1024, window_seconds=10.0)
    dark_frame = _make_bgra_frame(width, height, 16)
    bright_frame = _make_bgra_frame(width, height, 240)

    for idx in range(total_frames):
        ts_us = (idx * 1_000_000) // fps
        t_ms = ts_us / 1000.0
        is_flash = any(b <= t_ms < b + 80.0 for b in beats_ms)
        ring.push_video_frame(
            bright_frame if is_flash else dark_frame,
            width,
            height,
            timestamp_us=ts_us,
            pixel_format="bgra",
        )

    audio_f32le = _make_beat_audio_f32le(
        duration_s=duration_s,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        beat_ms_list=beats_ms,
        burst_ms=40.0,
        freq_hz=1000.0,
        amplitude=0.6,
    )
    ring.push_audio_chunk(
        audio_f32le,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        timestamp_us=0,
    )

    receipt = ring.capture_clip(seconds=duration_s, repo_root=tmp_path, include_audio=True)
    clip_path = Path(receipt.clip_path)
    assert clip_path.exists()
    assert clip_path.suffix == ".mp4"
    assert clip_path.parent.resolve(strict=False) == (tmp_path / ".ops" / "captures").resolve(strict=False)

    # Verify SHA-256 and size
    raw_mp4 = clip_path.read_bytes()
    assert receipt.clip_sha256 == hashlib.sha256(raw_mp4).hexdigest()
    assert receipt.size_bytes == len(raw_mp4)

    # Verify receipt.to_dict() has zero bytes/bytearray and is JSON-serializable
    receipt_dict = receipt.to_dict()
    _assert_no_bytes(receipt_dict)
    serialized = json.dumps(receipt_dict)
    assert json.loads(serialized)["clip_sha256"] == receipt.clip_sha256

    # Verify sidecar .meta.json
    meta_path = Path(str(clip_path) + ".meta.json")
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for key in (
        "created_utc",
        "expires_utc",
        "sha256",
        "size_bytes",
        "duration_s",
        "t_onset_ms",
        "t_motion_onset_ms",
    ):
        assert key in meta, f"Missing sidecar field: {key}"
    assert meta["sha256"] == receipt.clip_sha256
    assert meta["size_bytes"] == receipt.size_bytes

    # Verify streams via ffprobe
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name",
            "-of",
            "json",
            str(clip_path),
        ],
        capture_output=True,
        text=True,
        check=True,
        creationflags=_creationflags(),
    )
    streams = json.loads(probe.stdout)["streams"]
    codecs_by_type = {s["codec_type"]: s["codec_name"] for s in streams}
    assert codecs_by_type.get("video") == "h264"
    assert codecs_by_type.get("audio") == "aac"

    # Decode audio independently via ffmpeg (raw f32le)
    audio_proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(clip_path),
            "-f",
            "f32le",
            "-acodec",
            "pcm_f32le",
            "-ac",
            str(channels),
            "-ar",
            str(sample_rate_hz),
            "pipe:1",
        ],
        capture_output=True,
        check=True,
        creationflags=_creationflags(),
    )
    audio_stats = detect_audio_onsets(
        audio_proc.stdout,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
    )
    audio_onsets = audio_stats["t_onset_ms"]

    # Decode video independently via ffmpeg (raw gray8)
    video_proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(clip_path),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-s",
            f"{width}x{height}",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
        creationflags=_creationflags(),
    )
    frame_size = width * height
    n_decoded = len(video_proc.stdout) // frame_size
    assert n_decoded >= total_frames - 2
    decoded_frames = [
        (
            (i * 1_000_000) // fps,
            video_proc.stdout[i * frame_size : (i + 1) * frame_size],
            width,
            height,
        )
        for i in range(n_decoded)
    ]
    video_onsets = detect_visual_flash_onsets(decoded_frames, pixel_format="gray8")

    assert len(audio_onsets) == 3, f"Expected 3 audio onsets, got {audio_onsets}"
    assert len(video_onsets) == 3, f"Expected 3 video onsets, got {video_onsets}"

    for expected_ms, a_ms, v_ms in zip(beats_ms, audio_onsets, video_onsets):
        sync_delta = abs(a_ms - v_ms)
        assert sync_delta <= 17.0, (
            f"Beat {expected_ms}ms A/V sync delta {sync_delta:.2f}ms exceeds 17.0ms "
            f"(audio={a_ms:.2f}ms, video={v_ms:.2f}ms)"
        )


def test_measure_tone_isolation_db() -> None:
    sr = 48000
    channels = 2
    n_frames = sr // 2  # 0.5 s
    samples: list[float] = []
    for i in range(n_frames):
        t = i / sr
        val = 0.5 * math.sin(2.0 * math.pi * 440.0 * t) + 0.05 * math.sin(2.0 * math.pi * 1000.0 * t)
        samples.extend((val, val))

    result = measure_tone_isolation_db(
        samples,
        sample_rate_hz=sr,
        channels=channels,
        target_hz=440.0,
        interferer_hz=1000.0,
    )
    assert isinstance(result, dict)
    assert len(result) >= 1
    for key, value in result.items():
        assert isinstance(value, (int, float)), f"{key} should be numeric, got {type(value)}"
        assert math.isfinite(value), f"{key} should be finite, got {value}"
    # 0.5 vs 0.05 is ~20 dB separation; verify at least one isolation/SNR metric reflects strong separation
    assert any(float(v) >= 15.0 for v in result.values()), f"Unexpected tone isolation metrics: {result}"


def test_enforce_temporal_clip_ring_buffer_ttl_fifo_and_containment(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    captures = repo / ".ops" / "captures"
    captures.mkdir(parents=True)

    # Containment rejection outside .ops/captures/
    with pytest.raises(TemporalRingContainmentError):
        enforce_temporal_clip_ring_buffer(repo / "outside", repo_root=repo)

    # Missing directory returns empty summary
    missing_repo = tmp_path / "missing_repo"
    missing_res = enforce_temporal_clip_ring_buffer(
        missing_repo / ".ops" / "captures", repo_root=missing_repo
    )
    assert missing_res["evicted_expired"] == []
    assert missing_res["evicted_fifo"] == []
    assert missing_res["remaining_files"] == 0
    assert missing_res["remaining_bytes"] == 0

    now_ts = time.time()

    def _write_clip(name: str, payload_size: int, created_offset_s: float, expires_offset_s: float) -> tuple[Path, Path]:
        clip = captures / name
        meta = Path(str(clip) + ".meta.json")
        clip.write_bytes(b"0" * payload_size)
        meta.write_text(
            json.dumps(
                {
                    "created_utc": _iso_utc(created_offset_s),
                    "expires_utc": _iso_utc(expires_offset_s),
                }
            ),
            encoding="utf-8",
        )
        return clip, meta

    expired_clip, expired_meta = _write_clip("expired.mp4", 1000, -7200, -60)
    old_clip, old_meta = _write_clip("old.mp4", 1000, -300, 3600)
    mid_clip, mid_meta = _write_clip("mid.mp4", 1000, -200, 3600)
    new_clip, new_meta = _write_clip("new.mp4", 1000, -100, 3600)

    meta_overhead = len(old_meta.read_bytes())
    budget = 2 * (1000 + meta_overhead) + 10

    result = enforce_temporal_clip_ring_buffer(
        captures,
        repo_root=repo,
        max_bytes=budget,
        ttl_hours=1.0,
        now_ts=now_ts,
    )
    assert "expired.mp4" in result["evicted_expired"]
    assert not expired_clip.exists()
    assert not expired_meta.exists()

    assert "old.mp4" in result["evicted_fifo"]
    assert not old_clip.exists()
    assert not old_meta.exists()

    assert mid_clip.exists() and mid_meta.exists()
    assert new_clip.exists() and new_meta.exists()
    assert result["remaining_files"] == 2
    assert result["remaining_bytes"] <= budget


def test_enforce_capture_ring_buffer_backward_compatibility(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    captures = repo / ".ops" / "captures"
    captures.mkdir(parents=True)

    img = captures / "shot.png"
    vid = captures / "clip.mp4"
    img.write_bytes(b"i" * 500)
    vid.write_bytes(b"v" * 1000)

    # Default (include_video=False) must manage images only and ignore .mp4
    res_default = enforce_capture_ring_buffer(captures, max_bytes=10_000, ttl_hours=24.0)
    assert res_default["remaining_files"] == 1
    assert res_default["remaining_bytes"] == 500
    assert img.exists()
    assert vid.exists()

    # With include_video=True, .mp4 is included in accounting and eviction
    res_with_vid = enforce_capture_ring_buffer(
        captures, max_bytes=10_000, ttl_hours=24.0, include_video=True
    )
    assert res_with_vid["remaining_files"] == 2
    assert res_with_vid["remaining_bytes"] == 1500


def test_temporal_ring_source_uses_create_no_window_and_no_invented_caps() -> None:
    assert TEMPORAL_RING_PATH.exists(), f"Missing {TEMPORAL_RING_PATH}"
    source = TEMPORAL_RING_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(TEMPORAL_RING_PATH))

    # Confirm CREATE_NO_WINDOW usage
    assert "CREATE_NO_WINDOW" in source

    # Confirm zero invented cap constants or clamp_*_concurrency functions
    forbidden_exact = {"MAX_FPS", "MAX_WORKERS"}
    forbidden_patterns = (
        re.compile(r"\bMAX_FPS\b"),
        re.compile(r"\bMAX_WORKERS\b"),
        re.compile(r"\bHARD_CAP_[A-Z0-9_]*\b"),
        re.compile(r"\bclamp_[a-z0-9_]*_concurrency\b"),
    )

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in forbidden_exact:
            pytest.fail(f"Forbidden invented cap identifier found: {node.id}")
        if isinstance(node, ast.FunctionDef) and node.name.startswith("clamp_") and node.name.endswith("_concurrency"):
            pytest.fail(f"Forbidden clamp function found: {node.name}")

    for pat in forbidden_patterns:
        match = pat.search(source)
        assert match is None, f"Forbidden cap pattern {pat.pattern!r} matched: {match.group(0)!r}"
