"""P56-4 (#5380) behavioral gate tests: Host Isolation Proof & Multimodal Critic.

Covers:
1. Human-Safe Host Isolation Proof (real_3seat_studio_choreographer + live_multiseat_crucible)
2. Real audio_forensics + frame_diff / Splash-Screen / File-View-Overlay gating
   (multimodal_critic + purity_auditor)
3. 3-Seat Studio Choreographer honesty & A/V muxing
4. End-to-End Live 3-Seat Green Capture Verification (verify_3seat_studio_capture_dir)
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
import threading
import wave
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands import live_multiseat_crucible as crucible_mod
from fractalpus.ghost_hands import real_3seat_studio_choreographer as studio_mod
from fractalpus.ghost_hands.live_multiseat_crucible import (
    run_live_multiseat_crucible,
    verify_3seat_studio_capture_dir,
)
from fractalpus.ghost_hands.multimodal_critic import (
    analyze_wav_audio,
    run_adversarial_anti_hollowing_critic,
    verify_mp4_or_frame_sequence,
)
from fractalpus.ghost_hands.purity_auditor import (
    audit_capture_bundle,
    seal_receipt_chain,
)
from fractalpus.ghost_hands.real_3seat_studio_choreographer import (
    SEAT_AUDIO,
    SEAT_BLENDER,
    SEAT_BROWSER,
    SeatRunResult,
    _collect_media_inputs,
    _default_seat_runner,
    run_real_3seat_studio_choreography,
)
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

# ---------------------------------------------------------------------------
# Pure-stdlib media generators (real WAV + real PNG bytes, zero external deps)
# ---------------------------------------------------------------------------


def _write_wav(
    path: Path,
    samples: list[int],
    sample_rate: int = 22050,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def _make_silent_wav(path: Path, duration_s: float = 1.0, sample_rate: int = 22050) -> Path:
    return _write_wav(path, [0] * int(duration_s * sample_rate), sample_rate=sample_rate)


def _make_flat_sine_wav(
    path: Path,
    freq_hz: float = 440.0,
    duration_s: float = 1.0,
    amplitude: float = 0.4,
    sample_rate: int = 22050,
) -> Path:
    n = int(duration_s * sample_rate)
    samples = [
        int(32767 * amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        for i in range(n)
    ]
    return _write_wav(path, samples, sample_rate=sample_rate)


def _make_rich_orchestral_wav(
    path: Path,
    duration_s: float = 1.5,
    sample_rate: int = 22050,
) -> Path:
    """Multi-band (150, 350, 750, 1500, 3200 Hz) with strong dynamic envelope."""
    freqs = (150.0, 350.0, 750.0, 1500.0, 3200.0)
    n = int(duration_s * sample_rate)
    samples: list[int] = []
    for i in range(n):
        t = i / sample_rate
        # Strong rhythmic/crescendo amplitude envelope for >= 6 dB dynamic range
        env = 0.08 + 0.82 * (0.5 * (1.0 - math.cos(2.0 * math.pi * 1.5 * t))) ** 2
        val = sum(math.sin(2.0 * math.pi * f * t) for f in freqs) / len(freqs)
        samples.append(max(-32767, min(32767, int(32767 * 0.75 * env * val))))
    return _write_wav(path, samples, sample_rate=sample_rate)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _write_rgb_png(path: Path, width: int, height: int, rows: list[bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = b"".join(b"\x00" + row for row in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw, level=6))
        + _png_chunk(b"IEND", b"")
    )
    path.write_bytes(png)
    return path


def _make_blank_grey_png(
    path: Path,
    width: int = 32,
    height: int = 24,
    grey: int = 60,
) -> Path:
    row = bytes([grey, grey, grey]) * width
    return _write_rgb_png(path, width, height, [row] * height)


def _make_textured_png(
    path: Path,
    seed: int = 0,
    width: int = 32,
    height: int = 24,
) -> Path:
    rows: list[bytes] = []
    for y in range(height):
        buf = bytearray()
        for x in range(width):
            r = (x * 19 + y * 7 + seed * 53) % 256
            g = (x * 11 + y * 23 + seed * 97) % 256
            b = (x * 29 + y * 13 + seed * 37) % 256
            buf.extend((r, g, b))
        rows.append(bytes(buf))
    return _write_rgb_png(path, width, height, rows)


# ---------------------------------------------------------------------------
# Fake crucible runtime for live_multiseat_crucible isolation tests
# ---------------------------------------------------------------------------


class _FakeCrucibleRuntime:
    image_tag = "fractalpus/multiseat-crucible:test"

    def __init__(self, tier_override: dict[str, Any] | None = None) -> None:
        self._override = dict(tier_override or {})

    def probe(self) -> dict[str, Any]:
        return {
            "docker_available": True,
            "image_tag": self.image_tag,
            "image_exists": True,
            "telemetry": {
                "docker_version": "27.0.0-test",
                "mem_total_bytes": 64 * 1024**3,
                "mem_available_bytes": 32 * 1024**3,
                "cpu_count": 16,
            },
            "host_cursor_pos": (100, 100),
        }

    def ensure_image(self, *, force_rebuild: bool = False) -> None:
        return None

    def run_tier(
        self,
        seat_count: int,
        *,
        broker: Any,
        base_display: int,
    ) -> dict[str, Any]:
        seats = [
            {
                "seat_id": f"seat-{idx}",
                "boot_latency_ms": 120.0 + idx * 5.0,
                "pixel_delta_verified": True,
                "pre_hash": f"pre-{idx}",
                "post_hash": f"post-{idx}",
            }
            for idx in range(seat_count)
        ]
        result: dict[str, Any] = {
            "ok": True,
            "isolation_mode": "docker_xvfb_isolated",
            "elapsed_s": 1.2,
            "per_seat_rss_mb_avg": 85.0,
            "container_output": {
                "seats": seats,
                "input_methods_used": list(crucible_mod.CANON_INPUT_METHODS),
            },
        }
        result.update(self._override)
        return result

    def cleanup_orphans(self) -> None:
        return None

    def list_orphan_containers(self) -> list[str]:
        return []


# ---------------------------------------------------------------------------
# 1. Human-Safe Host Isolation Proof
# ---------------------------------------------------------------------------


class TestHumanSafeHostIsolationProof:
    def test_studio_isolated_docker_allows_human_cursor_movement(self, tmp_path: Path) -> None:
        cursor_positions = iter([(100, 100), (950, 540)])

        def _seat_runner(seat_id: str, **_ctx: Any) -> dict[str, Any]:
            return {
                "passed": True,
                "wm_class": {"browser_seat": "chromium", "blender_seat": "blender", "audio_seat": "lmms"}[seat_id],
                "actions_executed": 2,
                "backend": "xdotool_xtest",
                "isolation_mode": "docker_xvfb_isolated",
                "artifacts": {},
            }

        manifest, _manifest_path = run_real_3seat_studio_choreography(
            output_dir=tmp_path / "studio_isolated",
            live=False,
            seat_runners={sid: _seat_runner for sid in (SEAT_BROWSER, SEAT_BLENDER, SEAT_AUDIO)},
            cursor_probe=lambda: next(cursor_positions),
            repo_root=tmp_path,
        )

        proof = manifest.host_cursor_proof
        assert proof["isolation_mode"] == "docker_xvfb_isolated"
        assert proof["zero_interference"] is True
        assert proof["human_cursor_moved_px"] == [850, 440]
        assert proof["agent_host_input_injected"] is False
        assert proof["host_focus_stolen"] is False
        assert manifest.passed is True

    @pytest.mark.parametrize(
        "steal_flag",
        [
            {"agent_host_input_injected": True},
            {"desktop_1_cursor_steal": True},
            {"host_focus_stolen": True},
            {"desktop_1_focus_steal": True},
        ],
    )
    def test_studio_rejects_actual_host_input_or_focus_steal(
        self,
        tmp_path: Path,
        steal_flag: dict[str, bool],
    ) -> None:
        def _seat_runner(seat_id: str, **_ctx: Any) -> dict[str, Any]:
            res: dict[str, Any] = {
                "passed": True,
                "wm_class": {"browser_seat": "chromium", "blender_seat": "blender", "audio_seat": "lmms"}[seat_id],
                "actions_executed": 2,
                "backend": "xdotool_xtest",
                "isolation_mode": "docker_xvfb_isolated",
                "artifacts": {},
            }
            if seat_id == SEAT_BLENDER:
                res.update(steal_flag)
            return res

        manifest, _manifest_path = run_real_3seat_studio_choreography(
            output_dir=tmp_path / "studio_steal",
            live=False,
            seat_runners={sid: _seat_runner for sid in (SEAT_BROWSER, SEAT_BLENDER, SEAT_AUDIO)},
            cursor_probe=lambda: (100, 100),
            repo_root=tmp_path,
        )

        assert manifest.host_cursor_proof["zero_interference"] is False
        assert manifest.passed is False

    def test_crucible_isolated_docker_allows_human_cursor_movement(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cursor_positions = iter([(100, 100), (950, 540)])
        monkeypatch.setattr(crucible_mod, "get_host_cursor_pos", lambda: next(cursor_positions))
        monkeypatch.setattr(crucible_mod, "get_host_foreground_window", lambda: 12345)

        receipt = run_live_multiseat_crucible(
            tiers=[2],
            output_path=None,
            runtime=_FakeCrucibleRuntime(),
        )

        assert receipt["desktop1_interference_count"] == 0
        assert receipt["tiers_completed"] == [2]
        tier = receipt["tier_results"][0]
        assert tier["ok"] is True
        assert tier["desktop1_interference_count"] == 0
        proof = tier["host_cursor_proof"]
        assert proof["isolation_mode"] == "docker_xvfb_isolated"
        assert proof["zero_interference"] is True
        assert proof["human_cursor_moved_px"] == [850, 440]

    @pytest.mark.parametrize(
        "steal_override",
        [
            {"agent_host_input_injected": True},
            {"desktop_1_cursor_steal": True},
            {"host_focus_stolen": True},
            {"desktop_1_focus_steal": True},
        ],
    )
    def test_crucible_reports_actual_host_interference(
        self,
        monkeypatch: pytest.MonkeyPatch,
        steal_override: dict[str, bool],
    ) -> None:
        monkeypatch.setattr(crucible_mod, "get_host_cursor_pos", lambda: (100, 100))
        monkeypatch.setattr(crucible_mod, "get_host_foreground_window", lambda: 12345)

        receipt = run_live_multiseat_crucible(
            tiers=[2],
            output_path=None,
            runtime=_FakeCrucibleRuntime(tier_override=steal_override),
        )

        assert receipt["desktop1_interference_count"] > 0
        tier = receipt["tier_results"][0]
        assert tier["desktop1_interference_count"] > 0
        assert tier["host_cursor_proof"]["zero_interference"] is False


# ---------------------------------------------------------------------------
# 2. Real audio_forensics + frame_diff / Splash / File-View Overlay Gating
# ---------------------------------------------------------------------------


class TestMultimodalCriticAndPurityAuditorGating:
    def test_analyze_wav_audio_distinguishes_silent_flat_and_rich(self, tmp_path: Path) -> None:
        silent_wav = _make_silent_wav(tmp_path / "silent.wav")
        flat_wav = _make_flat_sine_wav(tmp_path / "flat_440.wav", freq_hz=440.0)
        rich_wav = _make_rich_orchestral_wav(tmp_path / "rich_orch.wav")

        silent_m = analyze_wav_audio(silent_wav, enforce_privacy_rail=False)
        assert silent_m.is_silent is True
        assert silent_m.rms_linear <= 0.01
        assert silent_m.active_frequency_bands < 3

        flat_m = analyze_wav_audio(flat_wav, enforce_privacy_rail=False)
        assert flat_m.active_frequency_bands < 3
        assert flat_m.dynamic_range_db < 3.0

        rich_m = analyze_wav_audio(rich_wav, enforce_privacy_rail=False)
        assert rich_m.is_silent is False
        assert rich_m.rms_linear > 0.01
        assert rich_m.active_frequency_bands >= 3
        assert rich_m.dynamic_range_db >= 3.0

    def test_active_frequency_bands_handles_leading_silence_and_long_orchestral_wav(
        self, tmp_path: Path
    ) -> None:
        """Multi-band audio with 2s leading silence & 8s duration reports >= 3 bands;
        pure silence reports 0; single-tone sine reports 1."""
        import math
        import struct
        import wave

        sr = 44100

        def _write_wav(path: Path, samples: list[float]) -> Path:
            raw = struct.pack(
                f"<{len(samples)}h",
                *[max(-32767, min(32767, int(s * 32767.0))) for s in samples],
            )
            with wave.open(str(path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(raw)
            return path

        # 1. Pure silence -> 0 bands
        silent_wav = _write_wav(tmp_path / "pure_silence.wav", [0.0] * (sr * 2))
        silent_m = analyze_wav_audio(silent_wav, enforce_privacy_rail=False)
        assert silent_m.active_frequency_bands == 0

        # 2. Single-tone 440 Hz sine (8s) -> 1 band
        sine_samples = [0.25 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(sr * 8)]
        sine_wav = _write_wav(tmp_path / "single_sine_8s.wav", sine_samples)
        sine_m = analyze_wav_audio(sine_wav, enforce_privacy_rail=False)
        assert sine_m.active_frequency_bands == 1

        # 3. 2s leading silence + 6s multi-band orchestral chord (non-exact-center musical notes)
        lead_silence = [0.0] * (sr * 2)
        notes_hz = (130.81, 261.63, 523.25, 1318.51, 2637.02)  # C3, C4, C5, E6, E7
        chord = [
            sum(0.08 * math.sin(2.0 * math.pi * f * i / sr) for f in notes_hz)
            for i in range(sr * 6)
        ]
        orch_wav = _write_wav(tmp_path / "leading_silence_orch.wav", lead_silence + chord)
        orch_m = analyze_wav_audio(orch_wav, enforce_privacy_rail=False)
        assert orch_m.is_silent is False
        assert orch_m.active_frequency_bands >= 3

    def test_critic_and_sequence_verifier_reject_defects_and_pass_valid(self, tmp_path: Path) -> None:
        silent_wav = _make_silent_wav(tmp_path / "silent.wav")
        flat_wav = _make_flat_sine_wav(tmp_path / "flat.wav")
        rich_wav = _make_rich_orchestral_wav(tmp_path / "rich.wav")
        blank_png = _make_blank_grey_png(tmp_path / "blank.png")
        f1 = _make_textured_png(tmp_path / "f1.png", seed=1)
        f2 = _make_textured_png(tmp_path / "f2.png", seed=2)
        f3 = _make_textured_png(tmp_path / "f3.png", seed=3)

        # Silent WAV rejected
        v_silent = run_adversarial_anti_hollowing_critic(
            before_frame=f1,
            after_frame=f2,
            audio_clip=silent_wav,
            require_visual_mutation=True,
            require_audio=True,
            enforce_privacy_rail=False,
        )
        assert v_silent.ok is False
        assert v_silent.verdict != "pass"
        assert "SILENT_AUDIO_CLIP" in v_silent.defects

        # Flat single-tone WAV rejected
        v_flat = run_adversarial_anti_hollowing_critic(
            before_frame=f1,
            after_frame=f2,
            audio_clip=flat_wav,
            require_visual_mutation=True,
            require_audio=True,
            enforce_privacy_rail=False,
        )
        assert v_flat.ok is False
        assert v_flat.verdict != "pass"
        assert any(
            code in v_flat.defects
            for code in ("FLAT_SINGLE_TONE_AUDIO", "LOW_DYNAMIC_RANGE_AUDIO")
        )

        # Blank-grey frame rejected
        v_blank = verify_mp4_or_frame_sequence(
            frames=[blank_png, f2],
            audio_clip=rich_wav,
            require_audio=True,
            enforce_privacy_rail=False,
        )
        assert v_blank.ok is False
        assert v_blank.verdict != "pass"
        assert "BLANK_GREY_FRAME" in v_blank.defects

        # Single-frame sequence rejected
        v_single = verify_mp4_or_frame_sequence(
            frames=[f1],
            audio_clip=rich_wav,
            require_audio=True,
            enforce_privacy_rail=False,
        )
        assert v_single.ok is False
        assert v_single.verdict != "pass"
        assert "SINGLE_FRAME_SEQUENCE" in v_single.defects

        # Static sequence rejected
        v_static = verify_mp4_or_frame_sequence(
            frames=[f1, f1, f1],
            audio_clip=rich_wav,
            require_audio=True,
            enforce_privacy_rail=False,
        )
        assert v_static.ok is False
        assert v_static.verdict != "pass"
        assert "STATIC_FRAME_SEQUENCE" in v_static.defects

        # Splash-screen & File-View overlay occlusion rejected
        v_splash = run_adversarial_anti_hollowing_critic(
            before_frame=f1,
            after_frame=f2,
            audio_clip=rich_wav,
            window_meta={"title": "Blender Splash Screen", "overlay": "splash_screen"},
            require_visual_mutation=True,
            require_audio=True,
            enforce_privacy_rail=False,
        )
        assert v_splash.ok is False
        assert v_splash.verdict != "pass"
        assert "SPLASH_SCREEN_OCCLUSION" in v_splash.defects

        v_file_view = run_adversarial_anti_hollowing_critic(
            before_frame=f1,
            after_frame=f2,
            audio_clip=rich_wav,
            window_meta={"title": "Blender File View", "overlay": "file_view_overlay"},
            require_visual_mutation=True,
            require_audio=True,
            enforce_privacy_rail=False,
        )
        assert v_file_view.ok is False
        assert v_file_view.verdict != "pass"
        assert "FILE_VIEW_OVERLAY_OCCLUSION" in v_file_view.defects

        # Valid mutated multi-frame sequence + rich dynamic WAV passes
        v_pass = verify_mp4_or_frame_sequence(
            frames=[f1, f2, f3],
            audio_clip=rich_wav,
            require_audio=True,
            enforce_privacy_rail=False,
        )
        assert v_pass.ok is True
        assert v_pass.verdict == "pass"

    def test_purity_auditor_rejects_bad_av_and_passes_real_bundle(self, tmp_path: Path) -> None:
        f1 = _make_textured_png(tmp_path / "f1.png", seed=10)
        f2 = _make_textured_png(tmp_path / "f2.png", seed=20)
        blank = _make_blank_grey_png(tmp_path / "blank.png")
        silent_wav = _make_silent_wav(tmp_path / "silent.wav")
        flat_wav = _make_flat_sine_wav(tmp_path / "flat.wav")
        rich_wav = _make_rich_orchestral_wav(tmp_path / "rich.wav")

        def _write_bundle(name: str, entry: dict[str, Any]) -> Path:
            bundle_path = tmp_path / f"{name}.json"
            sealed = seal_receipt_chain([entry])
            bundle_path.write_text(json.dumps({"receipts": sealed}), encoding="utf-8")
            return bundle_path

        base_entry: dict[str, Any] = {
            "seat_id": "blender_seat",
            "input_backend": "xtest",
            "wm_class": "blender",
            "hardware_input_events": [
                {"backend": "xtest", "kind": "mouse_click", "x": 120, "y": 140, "t_ms": 32},
            ],
            "cursor_trajectory": [
                {"x": 100, "y": 100, "t_ms": 0},
                {"x": 120, "y": 140, "t_ms": 32},
            ],
            "pixel_delta": 128.5,
            "pre_capture_path": str(f1),
            "post_capture_path": str(f2),
            "pre_capture_sha256": hashlib.sha256(f1.read_bytes()).hexdigest(),
            "post_capture_sha256": hashlib.sha256(f2.read_bytes()).hexdigest(),
            "before_frame": str(f1),
            "after_frame": str(f2),
            "anim_frames": [str(f1), str(f2)],
            "audio_clip_path": str(rich_wav),
            "shortcut_bypass_detected": False,
        }

        # Valid bundle passes
        good_res = audit_capture_bundle(_write_bundle("good", dict(base_entry)), strict=True)
        assert good_res.ok is True

        # Silent WAV fails
        bad_silent = dict(base_entry, audio_clip_path=str(silent_wav))
        assert audit_capture_bundle(_write_bundle("silent", bad_silent), strict=True).ok is False

        # Flat single-tone WAV fails
        bad_flat = dict(base_entry, audio_clip_path=str(flat_wav))
        assert audit_capture_bundle(_write_bundle("flat", bad_flat), strict=True).ok is False

        # Static/blank-grey frames fail
        bad_blank = dict(
            base_entry,
            before_frame=str(blank),
            after_frame=str(blank),
            anim_frames=[str(blank), str(blank)],
        )
        assert audit_capture_bundle(_write_bundle("blank", bad_blank), strict=True).ok is False

        # File-View overlay occlusion fails
        bad_overlay = dict(
            base_entry,
            window_meta={"title": "Blender File View", "overlay": "file_view_overlay"},
        )
        assert audit_capture_bundle(_write_bundle("overlay", bad_overlay), strict=True).ok is False


# ---------------------------------------------------------------------------
# 3. 3-Seat Studio Choreographer Honesty & A/V Muxing
# ---------------------------------------------------------------------------


class TestStudioChoreographerHonestyAndMuxing:
    def test_collect_media_inputs_prefers_anim_frames_over_splash_frames(self, tmp_path: Path) -> None:
        browser_png = _make_textured_png(tmp_path / "browser_home.png", seed=1)
        lmms_png = _make_textured_png(tmp_path / "lmms_ui.png", seed=2)
        splash_png = _make_textured_png(tmp_path / "blender_before.png", seed=3)
        anim_frames = [
            _make_textured_png(tmp_path / f"anim_frame_{i:04d}.png", seed=10 + i)
            for i in range(1, 5)
        ]

        seats = [
            SeatRunResult(
                seat_id=SEAT_BROWSER,
                image="browser:test",
                passed=True,
                started_at_monotonic=0.0,
                ended_at_monotonic=1.0,
                duration_ms=1000.0,
                artifacts={"frames": [str(browser_png)]},
            ),
            SeatRunResult(
                seat_id=SEAT_BLENDER,
                image="blender:test",
                passed=True,
                started_at_monotonic=0.0,
                ended_at_monotonic=1.0,
                duration_ms=1000.0,
                artifacts={"frames": [str(splash_png), *(str(p) for p in anim_frames)]},
            ),
            SeatRunResult(
                seat_id=SEAT_AUDIO,
                image="audio:test",
                passed=True,
                started_at_monotonic=0.0,
                ended_at_monotonic=1.0,
                duration_ms=1000.0,
                artifacts={"frames": [str(lmms_png)]},
            ),
        ]

        collected_frames, _wav, _video, _fps = _collect_media_inputs(seats)
        names = [p.name for p in collected_frames]
        assert names == [f"anim_frame_{i:04d}.png" for i in range(1, 5)]

    @pytest.mark.parametrize(("frame_count", "expected_fps"), [(12, 3), (16, 4)])
    def test_mux_fps_ensures_at_least_4s_showcase(
        self,
        tmp_path: Path,
        frame_count: int,
        expected_fps: int,
    ) -> None:
        anim_frames = [
            _make_textured_png(tmp_path / f"anim_frame_{i:04d}.png", seed=i)
            for i in range(1, frame_count + 1)
        ]
        rich_wav = _make_rich_orchestral_wav(tmp_path / "score.wav")
        captured_mux: dict[str, Any] = {}

        def _fake_mux(
            *,
            audio_path: Path,
            output_dir: Path,
            frames_dir: Path | None = None,
            video_path: Path | None = None,
            fps: int = 1,
            repo_root: Path | None = None,
        ) -> dict[str, Any]:
            captured_mux["fps"] = fps
            captured_mux["frame_count"] = len(list(frames_dir.glob("*.png"))) if frames_dir else 0
            out_mp4 = output_dir / "final_3seat_showcase.mp4"
            out_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            return {
                "ok": True,
                "output_mp4": str(out_mp4),
                "fps": fps,
                "frame_count": captured_mux["frame_count"],
                "duration_s": captured_mux["frame_count"] / float(fps),
            }

        def _seat_runner(seat_id: str, **_ctx: Any) -> dict[str, Any]:
            art: dict[str, Any] = {}
            if seat_id == SEAT_BLENDER:
                art["frames"] = [str(p) for p in anim_frames]
            elif seat_id == SEAT_AUDIO:
                art["wav_path"] = str(rich_wav)
            return {
                "passed": True,
                "wm_class": {"browser_seat": "chromium", "blender_seat": "blender", "audio_seat": "lmms"}[seat_id],
                "actions_executed": 2,
                "backend": "xdotool_xtest",
                "isolation_mode": "docker_xvfb_isolated",
                "artifacts": art,
            }

        run_real_3seat_studio_choreography(
            output_dir=tmp_path / f"mux_{frame_count}",
            live=False,
            seat_runners={sid: _seat_runner for sid in (SEAT_BROWSER, SEAT_BLENDER, SEAT_AUDIO)},
            mux_fn=_fake_mux,
            cursor_probe=lambda: (100, 100),
            repo_root=tmp_path,
        )

        assert captured_mux["fps"] == expected_fps
        assert captured_mux["frame_count"] == frame_count
        assert captured_mux["frame_count"] / captured_mux["fps"] >= 4.0

    def test_default_seat_runner_live_rejects_failed_drivers_temp_downloads_and_bad_wav(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fabric = SharedWorldStateFabric()
        ready = threading.Event()
        ready.set()

        # 1) Browser seat: temp-only .crdownload file -> passed=False
        browser_dir = tmp_path / "browser_live"
        browser_seat_dir = browser_dir / SEAT_BROWSER
        browser_seat_dir.mkdir(parents=True)
        (browser_seat_dir / "texture.zip.crdownload").write_bytes(b"partial")

        monkeypatch.setattr(
            studio_mod,
            "run_chromium_polyhaven_cc0_download",
            lambda **_kwargs: {
                "passed": True,
                "downloaded_file": str(browser_seat_dir / "texture.zip.crdownload"),
            },
        )
        browser_res = _default_seat_runner(
            SEAT_BROWSER,
            output_dir=browser_dir,
            live=True,
            fabric=fabric,
            asset_ready_event=threading.Event(),
        )
        assert browser_res["passed"] is False

        # 2) Audio seat: driver passed=False OR orchestral_wav_verification.passed=False -> passed=False
        audio_dir = tmp_path / "audio_live"
        audio_seat_dir = audio_dir / SEAT_AUDIO
        audio_seat_dir.mkdir(parents=True)
        wav_file = _make_rich_orchestral_wav(audio_seat_dir / "out.wav")

        monkeypatch.setattr(
            studio_mod,
            "run_real_daw_docker_seat",
            lambda **_kwargs: {
                "passed": True,
                "wav_path": str(wav_file),
                "orchestral_wav_verification": {"passed": False},
            },
        )
        audio_res_bad_verif = _default_seat_runner(
            SEAT_AUDIO,
            output_dir=audio_dir,
            live=True,
            fabric=fabric,
            asset_ready_event=ready,
        )
        assert audio_res_bad_verif["passed"] is False

        monkeypatch.setattr(
            studio_mod,
            "run_real_daw_docker_seat",
            lambda **_kwargs: {
                "passed": False,
                "wav_path": str(wav_file),
                "orchestral_wav_verification": {"passed": True},
            },
        )
        audio_res_driver_fail = _default_seat_runner(
            SEAT_AUDIO,
            output_dir=audio_dir,
            live=True,
            fabric=fabric,
            asset_ready_event=ready,
        )
        assert audio_res_driver_fail["passed"] is False


# ---------------------------------------------------------------------------
# 4. End-to-End Live 3-Seat Green Capture Verification
# ---------------------------------------------------------------------------


def _build_green_capture_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    wav_path = _make_rich_orchestral_wav(root / "orchestral_score.wav")
    mp4_path = root / "showcase_final.mp4"
    mp4_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    (root / "polyhaven_brick_4k.zip").write_bytes(b"PK\x03\x04cc0-asset")

    manifest: dict[str, Any] = {
        "schema_version": studio_mod.SCHEMA_VERSION,
        "passed": True,
        "violations": [],
        "purity_audit": {"ok": True, "violations": []},
        "host_cursor_proof": {
            "isolation_mode": "docker_xvfb_isolated",
            "agent_host_input_injected": False,
            "host_focus_stolen": False,
            "human_cursor_moved_px": [420, -180],
            "zero_interference": True,
        },
        "seats": [
            {"seat_id": SEAT_BROWSER, "passed": True, "artifacts": {}},
            {"seat_id": SEAT_BLENDER, "passed": True, "artifacts": {}},
            {"seat_id": SEAT_AUDIO, "passed": True, "artifacts": {"wav_path": str(wav_path)}},
        ],
        "av_mux_proof": {
            "status": "ok",
            "path": str(mp4_path),
            "result": {
                "ok": True,
                "duration_s": 4.5,
                "frame_count": 18,
                "distinct_frame_count": 18,
                "fps": 4,
            },
        },
    }
    (root / "real_3seat_studio_manifest.json").write_text(
        json.dumps(manifest, indent=2),
        encoding="utf-8",
    )
    return root


class TestVerify3SeatStudioCaptureDir:
    def test_green_capture_dir_passes_with_receipt_sha256(self, tmp_path: Path) -> None:
        capture_dir = _build_green_capture_dir(tmp_path / "green_capture")
        result = verify_3seat_studio_capture_dir(capture_dir)

        assert result["ok"] is True
        assert result["defects"] == []
        assert all(result["checks"].values())
        assert isinstance(result.get("receipt_sha256"), str)
        assert len(result["receipt_sha256"]) == 64

    def test_fails_on_flat_single_tone_or_silent_wav(self, tmp_path: Path) -> None:
        # Flat single-tone WAV
        flat_dir = _build_green_capture_dir(tmp_path / "flat_wav_capture")
        _make_flat_sine_wav(flat_dir / "orchestral_score.wav", freq_hz=440.0)
        res_flat = verify_3seat_studio_capture_dir(flat_dir)
        assert res_flat["ok"] is False
        assert res_flat["checks"]["audio_forensics_ok"] is False
        assert any("AUDIO_FORENSICS_FAILED" in d for d in res_flat["defects"])

        # Silent WAV
        silent_dir = _build_green_capture_dir(tmp_path / "silent_wav_capture")
        _make_silent_wav(silent_dir / "orchestral_score.wav")
        res_silent = verify_3seat_studio_capture_dir(silent_dir)
        assert res_silent["ok"] is False
        assert res_silent["checks"]["audio_forensics_ok"] is False

    @pytest.mark.parametrize(
        "temp_name",
        ["polyhaven_brick.zip.crdownload", ".org.chromium.Chromium.aBcDeF"],
    )
    def test_fails_on_chromium_temp_leftover(self, tmp_path: Path, temp_name: str) -> None:
        capture_dir = _build_green_capture_dir(tmp_path / f"temp_{temp_name.replace('.', '_')}")
        (capture_dir / temp_name).write_bytes(b"partial-download")

        result = verify_3seat_studio_capture_dir(capture_dir)
        assert result["ok"] is False
        assert result["checks"]["polyhaven_asset_ok"] is False
        assert any("CHROMIUM_TEMP_LEFTOVERS" in d for d in result["defects"])

    def test_fails_on_short_showcase_mp4(self, tmp_path: Path) -> None:
        capture_dir = _build_green_capture_dir(tmp_path / "short_mp4")
        manifest_path = capture_dir / "real_3seat_studio_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["av_mux_proof"]["result"]["duration_s"] = 1.5
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        result = verify_3seat_studio_capture_dir(capture_dir)
        assert result["ok"] is False
        assert result["checks"]["showcase_mp4_ok"] is False

    def test_fails_on_host_isolation_false(self, tmp_path: Path) -> None:
        capture_dir = _build_green_capture_dir(tmp_path / "host_interference")
        manifest_path = capture_dir / "real_3seat_studio_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["host_cursor_proof"]["zero_interference"] = False
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        result = verify_3seat_studio_capture_dir(capture_dir)
        assert result["ok"] is False
        assert result["checks"]["host_isolation_ok"] is False
        assert any("HOST_ISOLATION_FAILED" in d for d in result["defects"])
