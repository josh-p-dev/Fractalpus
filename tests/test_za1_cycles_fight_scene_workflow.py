"""Unit tests for ZA-1 Canon Law 1 Blender GPU Cycles fight-scene workflow."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.ghost_hands.cycles_fight_scene_workflow import (
    CyclesBypassError,
    HardwareActionStep,
    build_cycles_fight_scene_plan,
    stage_capture_to_mosaic,
    validate_hardware_action_step,
    validate_no_bypass_commands,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicConfig,
    MosaicRecorder,
    PrivacyRailError,
    SeatFrameInput,
)


def _solid_rgb(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    return bytes(rgb) * (width * height)


def test_build_plan_is_hardware_only_and_serializable(tmp_path: Path) -> None:
    out_png = tmp_path / "cycles_hero.png"
    plan = build_cycles_fight_scene_plan("duel_alpha", output_path=out_png)
    assert plan.scene_name == "duel_alpha"
    assert plan.honesty_level == "plan_ready"
    assert plan.privacy_zone_verified is True
    assert len(plan.stages) == 4

    payload = plan.to_dict()
    assert payload["workflow_id"] == plan.workflow_id
    assert len(payload["stages"]) == 4

    for stage in plan.stages:
        for step in stage.steps:
            validate_hardware_action_step(step)


@pytest.mark.parametrize(
    "bad_text",
    [
        "blender --background scene.blend",
        "blender -b scene.blend",
        "blender --python run_scene.py",
        "blender --python-expr 'print(1)'",
        "import bpy",
        "bpy.ops.render.render()",
        "WM_SETTEXT hwnd title",
        "CDP Runtime.evaluate('1+1')",
        "reaper -renderproject track.rpp",
        "fluidsynth soundfont.sf2",
    ],
)
def test_validate_no_bypass_commands_rejects_banned_patterns(bad_text: str) -> None:
    with pytest.raises(CyclesBypassError):
        validate_no_bypass_commands(bad_text)


def test_validate_hardware_action_step_enforces_read_only_semantics() -> None:
    bad_read = HardwareActionStep(
        step_id="s1",
        stage="stage_open_scene",
        action_kind="pixel_capture",
        target="viewport",
        read_only=False,
    )
    with pytest.raises(CyclesBypassError):
        validate_hardware_action_step(bad_read)

    bad_write = HardwareActionStep(
        step_id="s2",
        stage="stage_open_scene",
        action_kind="mouse_click",
        target="viewport",
        read_only=True,
    )
    with pytest.raises(CyclesBypassError):
        validate_hardware_action_step(bad_write)

    bad_kind = HardwareActionStep(
        step_id="s3",
        stage="stage_open_scene",
        action_kind="exec_shell",
        target="viewport",
    )
    with pytest.raises(CyclesBypassError):
        validate_hardware_action_step(bad_kind)


def test_build_plan_rejects_privacy_rail_violation() -> None:
    with pytest.raises(PrivacyRailError):
        build_cycles_fight_scene_plan(
            "duel_alpha",
            output_path="https://example.com/capture.png",
        )


def test_stage_capture_to_mosaic_records_png_and_tags_metadata(tmp_path: Path) -> None:
    out_png = tmp_path / "cycles_stage.png"
    plan = build_cycles_fight_scene_plan("duel_beta", output_path=out_png)
    recorder = MosaicRecorder(config=MosaicConfig(tile_width=32, tile_height=24, hud_height=4))
    frames = [
        SeatFrameInput(
            seat_id="hero_angle",
            rgb_bytes=_solid_rgb(16, 12, (200, 80, 40)),
            width=16,
            height=12,
            gear="G1",
        ),
        SeatFrameInput(
            seat_id="action_beat",
            rgb_bytes=_solid_rgb(16, 12, (40, 120, 220)),
            width=16,
            height=12,
            gear="G2",
        ),
    ]

    receipt = stage_capture_to_mosaic(
        plan,
        "stage_mosaic_capture",
        frames,
        recorder=recorder,
        honesty_level="unit_verified",
    )
    assert receipt.ok is True
    assert receipt.bypass_audit_passed is True
    assert receipt.privacy_zone_verified is True
    assert receipt.honesty_level == "unit_verified"
    assert receipt.frames_recorded == 1
    assert out_png.exists()
    assert len(receipt.sha256) == 64


def test_stage_capture_to_mosaic_rejects_unknown_stage(tmp_path: Path) -> None:
    plan = build_cycles_fight_scene_plan("duel_gamma", output_path=tmp_path / "x.png")
    with pytest.raises(ValueError, match="Unknown stage_id"):
        stage_capture_to_mosaic(plan, "nonexistent_stage", [])
