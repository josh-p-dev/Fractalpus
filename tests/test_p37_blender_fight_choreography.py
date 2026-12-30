"""Behavioral tests for Phase 37-1: Blender fight choreography & Phase 31 defect cures.

Covers:
1. ``fractalpus.ghost_hands.blender_fight_choreography``:
   - Multi-shot camera-cut timelines, camera setup (``Shift_L+a`` / ``Control_L+Alt_L+KP_0``),
     PBR lighting rig, combat keyframes (``i``), animation render (``Control_L+F12``),
     ``jev_model_slug == MODEL_SLUG_JEV_1_16_0``, Hard Privacy Rail rejection, and
     Canon Law 1 / anti-Tkinter rejection.
2. ``fractalpus.ghost_hands.studio_hardware_workflow`` wiring:
   - ``build_studio_workflow_plan(apps=("blender",), plane="docker_seat", isolated=True)``
     and ``run_studio_hardware_workflow(...)`` attach ``fight_choreography_plan``.
3. ``fractalpus.ghost_hands.real_blender_chromium_driver`` Defects #1, #2, #3:
   - Camera & lighting steps, multi-frame animation steps, ``Control_L+F12`` render,
     ``plan_real_blender_chromium_run``, ``is_temp_download_file``, and
     ``wait_for_finalized_downloads``.
4. ``fractalpus.ghost_hands.real_3seat_studio_choreographer`` Defects #2, #4:
   - Hard non-bypassable ``purity_audit.ok == True`` gate, complete 3-seat telemetry
     with valid ``prev_hash`` chain links, ``verify_3seat_studio_manifest`` rejection
     when ``purity_audit.ok`` is False, and multi-frame (>=12 frames) mux ``fps=24`` /
     ``video_path`` handling.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.blender_fight_choreography import (
    FightChoreographyPlan,
    build_fight_choreography_plan,
    enforce_fight_choreography_purity,
)
from fractalpus.ghost_hands.heavy_app_discovery import DiscoveredAppBinary
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.real_3seat_studio_choreographer import (
    POLYHAVEN_ATLAS_KEY,
    SEAT_AUDIO,
    SEAT_BLENDER,
    SEAT_BROWSER,
    SHARED_GROUNDING_KEY,
    STUDIO_SEATS,
    _select_before_after_frames,
    run_real_3seat_studio_choreography,
    verify_3seat_studio_manifest,
)
from fractalpus.ghost_hands.real_blender_chromium_driver import (
    AntiTkinterViolationError,
    _capture_browser_container_frame,
    _discover_downloaded_files,
    build_blender_camera_and_lighting_steps,
    build_blender_splash_dismiss_steps,
    build_blender_workflow_steps,
    is_temp_download_file,
    plan_real_blender_chromium_run,
    wait_for_finalized_downloads,
)
from fractalpus.ghost_hands.studio_hardware_workflow import (
    build_studio_workflow_plan,
    run_studio_hardware_workflow,
)

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except (ImportError, ModuleNotFoundError):  # pragma: no cover
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"


# ---------------------------------------------------------------------------
# 1. blender_fight_choreography
# ---------------------------------------------------------------------------


def test_build_fight_choreography_plan_full_pipeline(tmp_path: Path) -> None:
    plan = build_fight_choreography_plan(
        output_dir=tmp_path / "fight_out",
        render_engine="EEVEE",
        fps=24,
        duration_seconds=2.0,
        backend="xdotool_xtest",
    )

    assert isinstance(plan, FightChoreographyPlan)
    assert plan.render_engine == "EEVEE"
    assert plan.fps == 24
    assert plan.total_frames == 48
    assert plan.backend == "xdotool_xtest"
    assert plan.jev_model_slug == MODEL_SLUG_JEV_1_16_0

    # Multi-shot camera-cut timeline
    assert len(plan.shots) == 4
    framings = [s.framing for s in plan.shots]
    assert "wide_establishing" in framings
    assert "hero_clash_closeup" in framings
    assert "dynamic_orbit" in framings
    assert "victory_slow_mo" in framings
    assert len(plan.keyframes) == len(plan.shots)

    # Lighting rig
    assert plan.lighting_rig.key_light_type == "AREA"
    assert plan.lighting_rig.rim_light_type == "SUN"

    # Steps cover camera setup, lighting, keyframes, and animation render
    step_keys = [step.get("key") for step in plan.all_steps if step.get("action") == "key_press"]
    step_texts = [step.get("text") for step in plan.all_steps if step.get("action") == "key_type"]

    assert any(k in {"Shift_L+a", "Shift+a"} for k in step_keys)
    assert "Control_L+Alt_L+KP_0" in step_keys
    assert "i" in step_keys
    assert "Control_L+F12" in step_keys
    assert "Camera" in step_texts
    assert "Area" in step_texts
    assert "Sun" in step_texts

    payload = plan.to_dict()
    assert payload["jev_model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert payload["total_frames"] == 48
    assert len(payload["all_steps"]) == len(plan.all_steps)


def test_build_fight_choreography_plan_rejects_tracked_repo_path() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    tracked_dir = repo_root / "fractalpus" / "ghost_hands"
    with pytest.raises(PrivatePathViolationError):
        build_fight_choreography_plan(output_dir=tracked_dir, repo_root=repo_root)


@pytest.mark.parametrize(
    "bad_step",
    [
        {"action": "key_type", "backend": "xdotool_xtest", "text": "import bpy"},
        {"action": "key_type", "backend": "xdotool_xtest", "text": "blender --background"},
    ],
)
def test_enforce_fight_choreography_purity_rejects_canon_violations(
    bad_step: dict[str, Any],
) -> None:
    with pytest.raises(InputPurityViolation):
        enforce_fight_choreography_purity([bad_step])


def test_enforce_fight_choreography_purity_rejects_tkinter_wm_class() -> None:
    clean_step = {"action": "key_press", "backend": "xdotool_xtest", "key": "Return"}
    with pytest.raises(AntiTkinterViolationError):
        enforce_fight_choreography_purity([clean_step], wm_class="tkinter")


# ---------------------------------------------------------------------------
# 2. studio_hardware_workflow wiring
# ---------------------------------------------------------------------------


def test_studio_workflow_plan_attaches_fight_choreography() -> None:
    plan = build_studio_workflow_plan(
        apps=("blender",),
        plane="docker_seat",
        isolated=True,
    )
    assert plan.fight_choreography_plan is not None
    assert plan.fight_choreography_plan.jev_model_slug == MODEL_SLUG_JEV_1_16_0
    plan_dict = plan.to_dict()
    assert "fight_choreography_plan" in plan_dict
    assert plan_dict["fight_choreography_plan"]["render_engine"] == "EEVEE"


def test_run_studio_hardware_workflow_with_fight_choreography(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / ".git").mkdir(parents=True)
    output_dir = repo_root / ".ops" / "captures" / "p37_studio_hw"

    def _detector(apps: Any) -> dict[str, DiscoveredAppBinary]:
        return {
            app_id: DiscoveredAppBinary(
                app_id=app_id,
                installed=True,
                binary_path="/usr/bin/blender",
                version="4.2.0",
                discovery_source="mock",
                searched_roots_count=1,
                status="installed",
            )
            for app_id in apps
        }

    result = run_studio_hardware_workflow(
        apps=("blender",),
        plane="docker_seat",
        isolated=True,
        live=False,
        repo_root=repo_root,
        output_dir=output_dir,
        binary_detector=_detector,
    )

    assert result["ok"] is True
    assert result["fight_choreography_plan"]["jev_model_slug"] == MODEL_SLUG_JEV_1_16_0


# ---------------------------------------------------------------------------
# 3. real_blender_chromium_driver Defects #1, #2, #3
# ---------------------------------------------------------------------------


def test_driver_camera_lighting_and_animation_steps(tmp_path: Path) -> None:
    cam_light_steps = build_blender_camera_and_lighting_steps(backend="xdotool_xtest")
    cam_keys = [s.get("key") for s in cam_light_steps if s.get("action") == "key_press"]
    assert "Shift+a" in cam_keys
    assert "Control_L+Alt_L+KP_0" in cam_keys

    workflow_steps = build_blender_workflow_steps(
        frames=48,
        render_engine="EEVEE",
        backend="xdotool_xtest",
    )
    wf_keys = [s.get("key") for s in workflow_steps if s.get("action") == "key_press"]
    assert "Control_L+Alt_L+KP_0" in wf_keys
    assert "i" in wf_keys
    assert "Control_L+F12" in wf_keys

    plan = plan_real_blender_chromium_run(
        output_dir=tmp_path / "driver_out",
        render_engine="EEVEE",
        frames=48,
    )
    blender_cmds = plan.get("xdotool_commands") or []
    assert blender_cmds
    assert all(cmd[0] == "xdotool" for cmd in blender_cmds)
    joined = " ".join(" ".join(cmd) for cmd in blender_cmds)
    assert "Control_L+Alt_L+KP_0" in joined
    assert "Control_L+F12" in joined


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        (".org.chromium.Chromium.abc123", True),
        ("texture.jpg.crdownload", True),
        ("file.part", True),
        ("file.tmp", True),
        ("rusty_metal_02_diff_1k.jpg", False),
    ],
)
def test_is_temp_download_file(filename: str, expected: bool) -> None:
    assert is_temp_download_file(Path(filename)) is expected


def test_wait_for_finalized_downloads_waits_for_atomic_rename(tmp_path: Path) -> None:
    temp_file = tmp_path / ".org.chromium.Chromium.abc123"
    final_file = tmp_path / "rusty_metal_02_diff_1k.jpg"
    temp_file.write_bytes(b"partial-image-bytes")

    def _rename_later() -> None:
        time.sleep(0.15)
        temp_file.rename(final_file)

    worker = threading.Thread(target=_rename_later, daemon=True)
    worker.start()

    finalized = wait_for_finalized_downloads(
        tmp_path,
        baseline_names=set(),
        timeout_s=5.0,
        poll_interval_s=0.05,
    )
    worker.join(timeout=2.0)

    assert final_file in finalized
    assert temp_file not in finalized


# ---------------------------------------------------------------------------
# 4. real_3seat_studio_choreographer Defects #2 & #4
# ---------------------------------------------------------------------------


def _make_p37_runners(
    *,
    blender_frames: list[Path] | None = None,
    wav_file: Path | None = None,
    video_path: Path | None = None,
) -> dict[str, Any]:
    def browser_runner(
        *,
        seat_id: str,
        output_dir: Path,
        fabric: Any,
        polyhaven_ready: Any,
        **_: Any,
    ) -> dict[str, Any]:
        fabric.put_atlas(
            POLYHAVEN_ATLAS_KEY,
            "texture_asset",
            json.dumps({"asset_id": "rusty_metal_02", "format": "jpg"}),
            "hash-p37-1",
            SEAT_BROWSER,
            60_000,
        )
        fabric.put_grounding(
            SHARED_GROUNDING_KEY,
            "grounding-p37-1",
            json.dumps({"target": "download_btn"}),
            SEAT_BROWSER,
            60_000,
            model_slug=MODEL_SLUG_JEV_1_16_0,
        )
        polyhaven_ready.set()
        return {
            "passed": True,
            "wm_class": "Chromium",
            "actions_executed": [{"action": "mouse_click", "x": 100, "y": 80}],
            "artifacts": {"download": "rusty_metal_02_diff_1k.jpg"},
        }

    def blender_runner(
        *,
        seat_id: str,
        output_dir: Path,
        fabric: Any,
        polyhaven_ready: Any,
        **_: Any,
    ) -> dict[str, Any]:
        polyhaven_ready.wait(timeout=2.0)
        atlas = fabric.get_atlas(POLYHAVEN_ATLAS_KEY)
        grounding = fabric.get_grounding(SHARED_GROUNDING_KEY)
        artifacts: dict[str, Any] = {"atlas_loaded": bool(atlas)}
        if blender_frames:
            artifacts["frames"] = [str(p) for p in blender_frames]
        if video_path is not None:
            artifacts["video_path"] = str(video_path)
        return {
            "passed": atlas is not None and grounding is not None,
            "wm_class": "Blender",
            "actions_executed": [{"action": "key_press", "key": "Control_L+F12"}],
            "artifacts": artifacts,
        }

    def audio_runner(
        *,
        seat_id: str,
        output_dir: Path,
        fabric: Any,
        polyhaven_ready: Any,
        **_: Any,
    ) -> dict[str, Any]:
        artifacts: dict[str, Any] = {}
        if wav_file is not None:
            artifacts["wav_path"] = str(wav_file)
        return {
            "passed": True,
            "wm_class": "Lmms",
            "actions_executed": [{"action": "mouse_move", "x": 120, "y": 90}],
            "artifacts": artifacts,
        }

    return {
        SEAT_BROWSER: browser_runner,
        SEAT_BLENDER: blender_runner,
        SEAT_AUDIO: audio_runner,
    }


def test_3seat_purity_audit_gate_is_non_bypassable(tmp_path: Path) -> None:
    manifest, _ = run_real_3seat_studio_choreography(
        output_dir=tmp_path / "tampered_audit",
        live=False,
        seat_runners=_make_p37_runners(),
        cursor_probe=lambda: (300, 300),
        audit_fn=lambda _: {"ok": False, "reason": "tampered"},
    )

    assert manifest.passed is False
    assert manifest.exit_code == INPUT_PURITY_EXIT_CODE
    assert any("PURITY_AUDIT_FAILED" in v for v in manifest.violations)


def test_3seat_complete_telemetry_and_receipt_chain(tmp_path: Path) -> None:
    out_dir = tmp_path / "telemetry_out"
    manifest, _ = run_real_3seat_studio_choreography(
        output_dir=out_dir,
        live=False,
        seat_runners=_make_p37_runners(),
        cursor_probe=lambda: (300, 300),
        audit_fn=lambda _: {"ok": True},
    )

    assert manifest.passed is True
    assert manifest.exit_code == 0
    assert {s.seat_id for s in manifest.seats} == set(STUDIO_SEATS)

    receipts_file = out_dir / "purity_receipts.json"
    assert receipts_file.is_file()
    receipts_data = json.loads(receipts_file.read_text(encoding="utf-8"))
    receipts = receipts_data["receipts"]
    assert len(receipts) == 3

    for idx, entry in enumerate(receipts):
        assert entry["before_sha256"] != entry["after_sha256"]
        assert entry["pixel_delta"] > 0
        assert isinstance(entry["hardware_telemetry"], dict)
        assert "prev_hash" in entry
        if idx > 0:
            assert entry["prev_hash"] == receipts[idx - 1]["chain_hash"]


def test_verify_3seat_manifest_rejects_passed_true_with_audit_false(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "verify_reject"
    manifest, manifest_path = run_real_3seat_studio_choreography(
        output_dir=out_dir,
        live=False,
        seat_runners=_make_p37_runners(),
        cursor_probe=lambda: (300, 300),
        audit_fn=lambda _: {"ok": True},
    )
    assert manifest.passed is True

    # Forge passed=True with purity_audit.ok=False
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["passed"] = True
    data["purity_audit"] = {"ok": False, "reason": "forged"}
    manifest_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")

    ok, code, violations, _ = verify_3seat_studio_manifest(manifest_path)
    assert ok is False
    assert code == INPUT_PURITY_EXIT_CODE
    assert "PURITY_AUDIT_NOT_OK" in violations


def test_3seat_multiframe_mux_uses_fps_24(tmp_path: Path) -> None:
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    frames = []
    for i in range(12):
        p = frames_dir / f"frame_{i:04d}.png"
        p.write_bytes(f"png-frame-{i}".encode())
        frames.append(p)
    wav_file = tmp_path / "score.wav"
    wav_file.write_bytes(b"RIFF-fake-wav")

    captured_mux_kwargs: dict[str, Any] = {}

    def _fake_mux(
        *,
        audio_path: Any,
        output_dir: Any,
        frames_dir: Any = None,
        fps: int = 1,
        video_path: Any = None,
        repo_root: Any = None,
    ) -> dict[str, Any]:
        captured_mux_kwargs["audio_path"] = audio_path
        captured_mux_kwargs["frames_dir"] = frames_dir
        captured_mux_kwargs["fps"] = fps
        captured_mux_kwargs["video_path"] = video_path
        out_mp4 = Path(output_dir) / "final_3seat_showcase.mp4"
        out_mp4.write_bytes(b"mp4-bytes")
        return {"ok": True, "output_path": str(out_mp4)}

    manifest, _ = run_real_3seat_studio_choreography(
        output_dir=tmp_path / "mux_24fps",
        live=False,
        seat_runners=_make_p37_runners(blender_frames=frames, wav_file=wav_file),
        cursor_probe=lambda: (300, 300),
        mux_fn=_fake_mux,
        audit_fn=lambda _: {"ok": True},
    )

    assert manifest.passed is True
    assert captured_mux_kwargs["fps"] == 24
    assert captured_mux_kwargs["frames_dir"] is not None
    assert captured_mux_kwargs["video_path"] is None


# ---------------------------------------------------------------------------
# 5. Phase 37 live studio proof polish regressions (Bugs #1-#4)
# ---------------------------------------------------------------------------


def test_3seat_audit_fn_receives_purity_receipts_json_path(tmp_path: Path) -> None:
    seen_paths: list[Path] = []

    def _recording_audit(path: Path) -> dict[str, Any]:
        seen_paths.append(Path(path))
        return {"ok": True}

    out_dir = tmp_path / "audit_path_check"
    manifest, _ = run_real_3seat_studio_choreography(
        output_dir=out_dir,
        live=False,
        seat_runners=_make_p37_runners(),
        cursor_probe=lambda: (300, 300),
        audit_fn=_recording_audit,
    )

    assert manifest.passed is True
    assert seen_paths == [out_dir / "purity_receipts.json"]


def test_discover_downloaded_files_skips_hidden_dotfiles_and_screenshots(
    tmp_path: Path,
) -> None:
    hidden_dot = tmp_path / ".org.chromium.Chromium.deadbeef"
    hidden_img = tmp_path / ".hidden_preview.png"
    before_shot = tmp_path / "browser_before.png"
    after_shot = tmp_path / "browser_after.png"
    real_asset = tmp_path / "rusty_metal_02_diff_1k.jpg"

    for p in (hidden_dot, hidden_img, before_shot, after_shot, real_asset):
        p.write_bytes(b"data")

    found = _discover_downloaded_files(
        tmp_path,
        baseline_names={"browser_before.png", "browser_after.png"},
    )
    assert found == [real_asset]


def test_blender_splash_dismiss_steps_are_pure_and_wired_first() -> None:
    steps = build_blender_splash_dismiss_steps(backend="xdotool_xtest")
    assert steps
    keys = [s.get("key") for s in steps if s.get("action") == "key_press"]
    assert "Escape" in keys
    assert "Return" in keys
    assert any(s.get("action") == "mouse_click" for s in steps)

    # Wired at the start of the full Blender workflow
    workflow_steps = build_blender_workflow_steps(
        frames=16,
        render_engine="EEVEE",
        backend="xdotool_xtest",
    )
    assert workflow_steps[0].get("key") == "Escape"
    assert workflow_steps[1].get("key") == "Return"
    assert workflow_steps[2].get("key") == "Escape"


# ---------------------------------------------------------------------------
# 6. Phase 37 2-bug cure regressions (Fixes A, B, C)
# ---------------------------------------------------------------------------


def test_fix_a_preserves_default_camera_and_light_and_removes_bogus_lattice() -> None:
    cam_steps = build_blender_camera_and_lighting_steps(backend="xdotool_xtest")
    # No bogus Shift+a -> l (Lattice) step
    for idx in range(len(cam_steps) - 1):
        if cam_steps[idx].get("key") == "Shift+a":
            assert cam_steps[idx + 1].get("text") != "l"

    workflow_steps = build_blender_workflow_steps(
        frames=16,
        render_engine="EEVEE",
        backend="xdotool_xtest",
    )
    # No 'a' (Select All) immediately before 'x -> Return'
    for idx in range(len(workflow_steps) - 2):
        assert not (
            workflow_steps[idx].get("action") == "key_press"
            and str(workflow_steps[idx].get("key") or "").lower() == "a"
            and workflow_steps[idx + 1].get("action") == "key_press"
            and str(workflow_steps[idx + 1].get("key") or "").lower() == "x"
            and workflow_steps[idx + 2].get("action") == "key_press"
            and workflow_steps[idx + 2].get("key") == "Return"
        )


def test_fix_b_orbit_loop_uses_hardware_keys_not_mousedown_2() -> None:
    driver_src = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "ghost_hands"
        / "real_blender_chromium_driver.py"
    ).read_text(encoding="utf-8")
    loop_marker = "for frame_idx in range(1, 17):"
    assert loop_marker in driver_src
    loop_block = driver_src.split(loop_marker, 1)[1].split("finally:", 1)[0]
    assert "KP_6" in loop_block
    assert "Right" in loop_block
    assert '"button": "middle"' not in loop_block
    assert "mousedown 2" not in loop_block


def test_fix_c_lmms_setup_dialog_dismissed_after_before_png_and_before_xtest() -> None:
    daw_src = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "ghost_hands"
        / "real_daw_showcase_driver.py"
    ).read_text(encoding="utf-8")
    assert "Setup LMMS" in daw_src
    assert "xdotool mousemove --sync 718 577 click 1" in daw_src
    assert "sleep 2" in daw_src
    assert "xdotool key Return" in daw_src
    script_marker = "container_script = ("
    assert script_marker in daw_src
    script_block = daw_src.split(script_marker, 1)[1].split("validate_real_daw_command", 1)[0]
    before_idx = script_block.index("{daw_name}_before.png")
    dismiss_idx = script_block.index("{lmms_dismiss_dialog_cmd}")
    xtest_idx = script_block.index("xtest_actions.sh")
    assert before_idx < dismiss_idx < xtest_idx


# ---------------------------------------------------------------------------
# 7. Phase 37 live-green-lock regressions (frame selection & browser capture)
# ---------------------------------------------------------------------------


def test_select_before_after_frames_prefers_distinct_before_and_after(
    tmp_path: Path,
) -> None:
    anim_frame = tmp_path / "anim_frame_0001.png"
    blender_before = tmp_path / "blender_before.png"
    blender_after = tmp_path / "blender_after.png"
    blender_final = tmp_path / "blender_final.png"

    identical_bytes = b"identical-final-and-anim-bytes"
    anim_frame.write_bytes(identical_bytes)
    blender_final.write_bytes(identical_bytes)
    blender_before.write_bytes(b"blender-before-unique-bytes")
    blender_after.write_bytes(b"blender-after-unique-bytes")

    before, after, before_sha, after_sha = _select_before_after_frames(
        [anim_frame, blender_after, blender_before, blender_final]
    )

    assert before == blender_before
    assert after == blender_after
    assert before_sha != after_sha


def test_select_before_after_frames_prefers_largest_distinct_anim_frame_without_after(
    tmp_path: Path,
) -> None:
    blender_before = tmp_path / "blender_before.png"
    anim_same = tmp_path / "anim_frame_0001.png"
    anim_small = tmp_path / "anim_frame_0002.png"
    anim_large = tmp_path / "anim_frame_0003.png"

    blender_before.write_bytes(b"before-frame-bytes")
    anim_same.write_bytes(b"before-frame-bytes")
    anim_small.write_bytes(b"small-diff")
    anim_large.write_bytes(b"much-larger-distinct-anim-frame-bytes")

    before, after, before_sha, after_sha = _select_before_after_frames(
        [anim_same, anim_small, anim_large, blender_before]
    )

    assert before == blender_before
    assert after == anim_large
    assert before_sha != after_sha


def test_capture_browser_container_frame_fallback_order_and_graceful_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_cmds: list[list[str]] = []

    def _failing_subprocess(cmd: list[str], *, timeout_s: float = 30.0) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(args=cmd, returncode=127, stdout="", stderr="command not found")

    monkeypatch.setattr(
        "fractalpus.ghost_hands.real_blender_chromium_driver._run_subprocess_checked",
        _failing_subprocess,
    )

    result = _capture_browser_container_frame("docker", "browser-seat-1", 99, "browser_before.png")

    assert result["status"] == "capture_skipped"
    assert result["frame"] == "browser_before.png"
    assert len(recorded_cmds) == 3

    joined = [" ".join(cmd) for cmd in recorded_cmds]
    assert "import -window root" in joined[0]
    assert "scrot" in joined[1]
    assert "ffmpeg -y -f x11grab" in joined[2]


