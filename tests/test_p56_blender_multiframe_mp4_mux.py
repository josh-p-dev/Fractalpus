"""Behavioral tests for P56-2: Blender File-View overlay suppression, distinct frame
selection, >= 4.0s animated MP4 muxing, isolated Desktop-1 cursor delta handling,
and NTFS-safe Chromium container download handoff.
"""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
import wave
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.ghost_hands.blender_fight_choreography import (
    build_fight_choreography_plan,
    build_file_view_dismissal_steps,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import _encode_rgb_png
from fractalpus.ghost_hands.crucibles.live_av_showcase_bundle import (
    mux_av_showcase,
    select_distinct_animation_frames,
)
from fractalpus.ghost_hands.real_blender_chromium_driver import (
    _dismiss_blender_file_view_overlays,
    build_chromium_download_container_args,
    run_chromium_polyhaven_cc0_download,
    run_real_blender_chromium_driver,
)
from fractalpus.ghost_hands.studio_hardware_workflow import build_studio_workflow_plan

BANNED_FILE_VIEW_KEYS = {
    "Ctrl+S",
    "Ctrl+O",
    "F2",
    "Shift+F1",
    "Ctrl+Shift+S",
    "Control_L+s",
    "Control_L+o",
    "Shift_L+F1",
    "Control_L+Shift_L+S",
}


def _make_textured_rgb_png(width: int, height: int, seed: int) -> bytes:
    """Create a deterministic non-flat RGB PNG that varies visibly with ``seed``."""
    rgb = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            rgb[idx] = (x * 11 + seed * 37) % 256
            rgb[idx + 1] = (y * 13 + seed * 53) % 256
            rgb[idx + 2] = ((x ^ y) * 7 + seed * 19) % 256
    return _encode_rgb_png(width, height, bytes(rgb))


def _make_flat_rgb_png(width: int, height: int, value: int = 128) -> bytes:
    """Create a solid flat-grey RGB PNG with zero luminance variance."""
    rgb = bytes([value]) * (width * height * 3)
    return _encode_rgb_png(width, height, rgb)


def _write_test_wav(path: Path, duration_s: float = 5.0, sample_rate: int = 22050) -> None:
    """Write a simple mono sine-wave WAV file."""
    n_samples = int(duration_s * sample_rate)
    samples = bytearray()
    for i in range(n_samples):
        val = int(12000 * math.sin(2.0 * math.pi * 440.0 * (i / sample_rate)))
        samples.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(samples))


# ---------------------------------------------------------------------------
# 1. Blender File-View Overlay Suppression
# ---------------------------------------------------------------------------


def test_file_view_dismissal_steps_and_choreography_plan() -> None:
    dismiss_steps = build_file_view_dismissal_steps()
    assert len(dismiss_steps) == 2
    assert dismiss_steps[0]["action"] == "key_press"
    assert dismiss_steps[0]["key"] == "Escape"
    assert dismiss_steps[0]["backend"] == "xdotool_xtest"
    assert dismiss_steps[1]["action"] == "mouse_click"
    assert (dismiss_steps[1]["x"], dismiss_steps[1]["y"]) == (640, 360)
    assert dismiss_steps[1]["backend"] == "xdotool_xtest"

    plan = build_fight_choreography_plan()
    assert plan.all_steps[0]["action"] == "key_press"
    assert plan.all_steps[0]["key"] == "Escape"
    assert plan.all_steps[1]["action"] == "mouse_click"
    assert (plan.all_steps[1]["x"], plan.all_steps[1]["y"]) == (640, 360)

    for step in plan.all_steps:
        key = str(step.get("key") or "")
        assert key not in BANNED_FILE_VIEW_KEYS, f"Banned File-View shortcut emitted: {key}"


def test_studio_workflow_plan_dismisses_blender_modal_before_orbit() -> None:
    plan = build_studio_workflow_plan(apps=("blender",))
    step_ids = [s.step_id for s in plan.steps]
    assert "blender_dismiss_modal_focus_viewport" in step_ids
    dismiss_idx = step_ids.index("blender_dismiss_modal_focus_viewport")
    orbit_idx = step_ids.index("blender_viewport_orbit")
    assert dismiss_idx < orbit_idx

    dismiss_step = plan.steps[dismiss_idx]
    assert dismiss_step.keystroke_label == "Escape"
    assert dismiss_step.start_xy == (640, 360)
    for step in plan.steps:
        if step.app_id == "blender":
            assert str(step.keystroke_label or "") not in BANNED_FILE_VIEW_KEYS


def test_dismiss_blender_file_view_overlays_targets_only_visible_popups() -> None:
    recorded_cmds: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(argv))
        if "search" in argv and "Blender Render" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="111111\n", stderr="")
        if "search" in argv and "Blender File View" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout="123456\n789012\n", stderr=""
            )
        if "search" in argv and "--class" in argv and "blender" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout="123456\n999999\n", stderr=""
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with patch(
        "fractalpus.ghost_hands.real_blender_chromium_driver._run_subprocess_checked",
        side_effect=fake_run,
    ):
        dismissed = _dismiss_blender_file_view_overlays("docker", "blender-seat-0", 99)

    assert dismissed == 3
    assert any("search" in cmd and "--onlyvisible" in cmd and "Blender Render" in cmd for cmd in recorded_cmds)
    assert any("search" in cmd and "--onlyvisible" in cmd and "Blender File View" in cmd for cmd in recorded_cmds)
    escape_cmds = [cmd for cmd in recorded_cmds if "windowactivate" in cmd and "Escape" in cmd]
    ctrl_w_cmds = [cmd for cmd in recorded_cmds if "windowactivate" in cmd and "Control_L+w" in cmd]
    assert len(escape_cmds) == 3
    assert len(ctrl_w_cmds) == 3
    for wid in ("111111", "123456", "789012"):
        assert any(wid in cmd for cmd in escape_cmds)
        assert any(wid in cmd for cmd in ctrl_w_cmds)
    # Main Blender window (999999) must be activated after dismissing popups
    assert any("windowactivate" in cmd and "999999" in cmd and "key" not in cmd for cmd in recorded_cmds)
    # Must end with a viewport center click at (640, 360)
    assert any("640" in cmd and "360" in cmd and "click" in cmd for cmd in recorded_cmds)


def test_live_driver_emits_xtest_rz_18_animation_steps(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    recorded_cmds: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(argv))
        joined = " ".join(argv)
        if "search" in joined and "wmclass" not in joined and (
            "Blender File View" in joined or "Blender Render" in joined
        ):
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "search" in joined:
            return subprocess.CompletedProcess(argv, 0, stdout="1001\n", stderr="")
        if "getwindowclassname" in joined or "xprop" in joined or "WM_CLASS" in joined:
            return subprocess.CompletedProcess(
                argv, 0, stdout='WM_CLASS(STRING) = "blender", "Blender"\n', stderr=""
            )
        if "import" in joined or "ffmpeg" in joined:
            for token in reversed(argv):
                if token.endswith(".png") and "/workspace/out/" in token:
                    name = Path(token).name
                    (out_dir / name).write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
                    break
        return subprocess.CompletedProcess(argv, 0, stdout="1001\n", stderr="")

    with (
        patch(
            "fractalpus.ghost_hands.real_blender_chromium_driver._run_subprocess_checked",
            side_effect=fake_run,
        ),
        patch(
            "fractalpus.ghost_hands.real_blender_chromium_driver.get_host_cursor_pos",
            return_value=(100, 100),
        ),
        patch(
            "fractalpus.ghost_hands.real_blender_chromium_driver._query_container_wm_class",
            side_effect=lambda _d, name, _disp: (
                "chromium" if "browser" in name else "blender"
            ),
        ),
        patch("fractalpus.ghost_hands.real_blender_chromium_driver.time.sleep", return_value=None),
        patch("fractalpus.ghost_hands.real_blender_chromium_driver.shutil.which", return_value="docker"),
    ):
        run_real_blender_chromium_driver(output_dir=out_dir, live=True)

    r_cmds = [c for c in recorded_cmds if "xdotool" in c and "r" == c[-1]]
    z_cmds = [c for c in recorded_cmds if "xdotool" in c and "z" == c[-1]]
    deg18_cmds = [c for c in recorded_cmds if "xdotool" in c and "type" in c and "18" in c]
    ret_cmds = [c for c in recorded_cmds if "xdotool" in c and "Return" == c[-1]]
    assert len(r_cmds) >= 16
    assert len(z_cmds) >= 16
    assert len(deg18_cmds) >= 16
    assert len(ret_cmds) >= 16


# ---------------------------------------------------------------------------
# 2. Distinct Shaded Animation Frame Filtering
# ---------------------------------------------------------------------------


def test_select_distinct_animation_frames_prefers_anim_and_rejects_bad(tmp_path: Path) -> None:
    # Distractor non-anim frame should be ignored when anim_frame_*.png exist
    (tmp_path / "blender_before.png").write_bytes(_make_textured_rgb_png(32, 32, seed=999))

    # Flat/blank frame
    (tmp_path / "anim_frame_0001.png").write_bytes(_make_flat_rgb_png(32, 32, value=128))
    # 16 distinct animated frames
    for idx in range(2, 18):
        (tmp_path / f"anim_frame_{idx:04d}.png").write_bytes(
            _make_textured_rgb_png(32, 32, seed=idx)
        )
    # Exact duplicate of anim_frame_0017.png
    (tmp_path / "anim_frame_0018.png").write_bytes(_make_textured_rgb_png(32, 32, seed=17))

    result = select_distinct_animation_frames(tmp_path)
    assert result["total_candidates"] == 18
    assert result["distinct_frame_count"] == 16
    selected_names = [Path(p).name for p in result["selected_frames"]]
    assert "blender_before.png" not in selected_names
    assert "anim_frame_0001.png" not in selected_names
    assert "anim_frame_0018.png" not in selected_names
    assert len(result["rejected_frames"]) == 2


def test_mux_av_showcase_fails_closed_below_min_distinct_frames(tmp_path: Path) -> None:
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    wav_path = tmp_path / "audio.wav"
    _write_test_wav(wav_path, duration_s=1.0)

    # Only 5 distinct frames (< 12 required)
    for idx in range(1, 6):
        (frames_dir / f"anim_frame_{idx:04d}.png").write_bytes(
            _make_textured_rgb_png(32, 32, seed=idx)
        )

    with patch(
        "fractalpus.ghost_hands.crucibles.live_av_showcase_bundle.shutil.which",
        return_value="ffmpeg",
    ):
        res = mux_av_showcase(
            output_dir=out_dir,
            frames_dir=frames_dir,
            audio_path=wav_path,
            min_distinct_frames=12,
        )
    assert res["ok"] is False
    assert res["distinct_frame_count"] == 5
    assert "insufficient distinct frames" in str(res["error"])


# ---------------------------------------------------------------------------
# 3. Animated >= 4.0s showcase_final.mp4 Muxing
# ---------------------------------------------------------------------------


def test_mux_av_showcase_scales_effective_fps_for_min_duration(tmp_path: Path) -> None:
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    wav_path = tmp_path / "audio.wav"
    _write_test_wav(wav_path, duration_s=5.0)

    for idx in range(1, 17):
        (frames_dir / f"anim_frame_{idx:04d}.png").write_bytes(
            _make_textured_rgb_png(64, 64, seed=idx)
        )

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42FAKE_MP4_DATA")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch(
            "fractalpus.ghost_hands.crucibles.live_av_showcase_bundle.shutil.which",
            return_value="ffmpeg",
        ),
        patch(
            "fractalpus.ghost_hands.crucibles.live_av_showcase_bundle.subprocess.run",
            side_effect=fake_run,
        ),
        patch(
            "fractalpus.ghost_hands.crucibles.live_av_showcase_bundle._probe_media_duration_s",
            return_value=None,
        ),
    ):
        res = mux_av_showcase(
            output_dir=out_dir,
            frames_dir=frames_dir,
            audio_path=wav_path,
            fps=24,
            min_duration_s=4.0,
        )

    assert res["ok"] is True
    assert res["frame_count"] == 16
    assert res["distinct_frame_count"] == 16
    assert res["effective_fps"] <= 4.0
    assert res["duration_s"] >= 4.0


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed on host")
def test_mux_av_showcase_real_ffmpeg_produces_4s_mp4(tmp_path: Path) -> None:
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    wav_path = tmp_path / "audio.wav"
    _write_test_wav(wav_path, duration_s=5.0)

    for idx in range(1, 17):
        (frames_dir / f"anim_frame_{idx:04d}.png").write_bytes(
            _make_textured_rgb_png(128, 72, seed=idx * 3)
        )

    res = mux_av_showcase(
        output_dir=out_dir,
        frames_dir=frames_dir,
        audio_path=wav_path,
        fps=24,
        min_duration_s=4.0,
        min_distinct_frames=12,
    )
    assert res["ok"] is True, res.get("error")
    out_mp4 = Path(res["output_path"])
    assert out_mp4.is_file()
    assert out_mp4.stat().st_size > 0
    assert res["distinct_frame_count"] >= 12
    assert res["effective_fps"] <= 4.0
    assert res["duration_s"] >= 4.0


# ---------------------------------------------------------------------------
# 4. No False-Positive Desktop-1 Cursor Crash
# ---------------------------------------------------------------------------


def test_live_driver_does_not_crash_on_human_desktop1_cursor_movement(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    cursor_calls = iter([(100, 100), (450, 320)])

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(argv)
        if "search" in joined and "wmclass" not in joined and "Blender File View" in joined:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "search" in joined:
            return subprocess.CompletedProcess(argv, 0, stdout="1001\n", stderr="")
        if "getwindowclassname" in joined or "xprop" in joined or "WM_CLASS" in joined:
            return subprocess.CompletedProcess(
                argv, 0, stdout='WM_CLASS(STRING) = "blender", "Blender"\n', stderr=""
            )
        if "import" in joined or "ffmpeg" in joined:
            for token in reversed(argv):
                if token.endswith(".png") and "/workspace/out/" in token:
                    name = Path(token).name
                    (out_dir / name).write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
                    break
        return subprocess.CompletedProcess(argv, 0, stdout="1001\n", stderr="")

    with (
        patch(
            "fractalpus.ghost_hands.real_blender_chromium_driver._run_subprocess_checked",
            side_effect=fake_run,
        ),
        patch(
            "fractalpus.ghost_hands.real_blender_chromium_driver.get_host_cursor_pos",
            side_effect=lambda: next(cursor_calls),
        ),
        patch(
            "fractalpus.ghost_hands.real_blender_chromium_driver._query_container_wm_class",
            side_effect=lambda _d, name, _disp: (
                "chromium" if "browser" in name else "blender"
            ),
        ),
        patch("fractalpus.ghost_hands.real_blender_chromium_driver.time.sleep", return_value=None),
        patch("fractalpus.ghost_hands.real_blender_chromium_driver.shutil.which", return_value="docker"),
    ):
        receipt = run_real_blender_chromium_driver(
            output_dir=out_dir,
            live=True,
        )

    assert receipt["desktop1_cursor_delta_px"] > 0
    assert receipt["isolation_mode"] == "docker_xvfb_isolated"
    assert receipt["agent_host_input_injected"] is False


# ---------------------------------------------------------------------------
# 5. Chromium Container /tmp/gh_downloads -> /downloads Handoff
# ---------------------------------------------------------------------------


def test_build_chromium_download_container_args_avoids_root_downloads_mount(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    args = build_chromium_download_container_args(
        "docker",
        "chromium-seat-0",
        ":99",
        out_dir,
        ["--gpus", "all"],
        "fractalpus/chromium:latest",
    )
    assert f"{out_dir}:/workspace/out" in args
    assert f"{out_dir}:/downloads" in args
    assert not any(a.endswith(":/root/Downloads") for a in args)


def test_run_chromium_polyhaven_cc0_download_stages_tmp_gh_downloads(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    recorded_cmds: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(argv))
        joined = " ".join(argv)
        if "search" in joined:
            return subprocess.CompletedProcess(argv, 0, stdout="2002\n", stderr="")
        if "WM_CLASS" in joined or "xprop" in joined or "getwindowclassname" in joined:
            return subprocess.CompletedProcess(
                argv, 0, stdout='WM_CLASS(STRING) = "chromium", "Chromium"\n', stderr=""
            )
        if "/tmp/gh_downloads" in joined and "cp -f" in joined:
            (out_dir / "polyhaven_asset.hdr").write_bytes(b"RADIANCE\nFORMAT=32-bit_rle_rgbe\n")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with (
        patch(
            "fractalpus.ghost_hands.real_blender_chromium_driver._run_subprocess_checked",
            side_effect=fake_run,
        ),
        patch(
            "fractalpus.ghost_hands.real_blender_chromium_driver._query_container_wm_class",
            return_value="chromium",
        ),
        patch("fractalpus.ghost_hands.real_blender_chromium_driver.time.sleep", return_value=None),
        patch("fractalpus.ghost_hands.real_blender_chromium_driver.shutil.which", return_value="docker"),
    ):
        receipt = run_chromium_polyhaven_cc0_download(
            output_dir=out_dir,
            live=True,
            download_wait_s=2.0,
        )

    assert receipt.get("status") or receipt.get("downloaded_files") is not None
    assert any("ln -s /tmp/gh_downloads /root/Downloads" in " ".join(c) for c in recorded_cmds)
    assert any('cp -f "$f" "/downloads/$base"' in " ".join(c) for c in recorded_cmds)
    # Canon Law 1: no curl, urllib, or CDP JS evaluation in container commands
    for cmd in recorded_cmds:
        joined = " ".join(cmd).lower()
        assert "curl " not in joined
        assert "urllib" not in joined
        assert "runtime.evaluate" not in joined


# ---------------------------------------------------------------------------
# 6. verify_3seat_studio_capture_dir distinct_frame_count gate
# ---------------------------------------------------------------------------


def test_verify_3seat_studio_capture_dir_distinct_frame_count_gate(tmp_path: Path) -> None:
    import json

    from fractalpus.ghost_hands.live_multiseat_crucible import (
        verify_3seat_studio_capture_dir,
    )

    wav_path = tmp_path / "audio.wav"
    _write_test_wav(wav_path, duration_s=5.0)
    mp4_path = tmp_path / "showcase_final.mp4"
    mp4_path.write_bytes(b"\x00\x00\x00\x18ftypmp42FAKE_MP4_DATA")

    def _write_manifest(distinct_count: int) -> None:
        manifest = {
            "passed": True,
            "purity_audit": {"ok": True, "violations": []},
            "violations": [],
            "seats": [
                {"seat_id": f"seat-{i}", "passed": True, "artifacts": {"wav_path": str(wav_path)}}
                for i in range(3)
            ],
            "host_cursor_proof": {"zero_interference": True},
            "av_mux_proof": {
                "path": str(mp4_path),
                "result": {
                    "duration_s": 5.0,
                    "distinct_frame_count": distinct_count,
                },
            },
        }
        (tmp_path / "real_3seat_studio_manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )

    _write_manifest(2)
    fail_res = verify_3seat_studio_capture_dir(tmp_path)
    assert fail_res["checks"]["showcase_mp4_ok"] is False
    assert fail_res["metrics"]["showcase_distinct_frame_count"] == 2
    assert any(
        "SHOWCASE_MP4_INSUFFICIENT_DISTINCT_FRAMES" in d for d in fail_res["defects"]
    )

    _write_manifest(16)
    pass_res = verify_3seat_studio_capture_dir(tmp_path)
    assert pass_res["checks"]["showcase_mp4_ok"] is True
    assert pass_res["metrics"]["showcase_distinct_frame_count"] == 16
    assert not any(
        "SHOWCASE_MP4_INSUFFICIENT_DISTINCT_FRAMES" in d for d in pass_res["defects"]
    )
