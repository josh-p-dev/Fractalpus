"""Unit tests for HW-2 (#9383) Cycles fight-scene workflow Canon Law 1 verifier."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.cycles_fight_scene_workflow import (
    CyclesBypassError,
    build_cycles_fight_scene_plan,
    stage_capture_to_mosaic,
)
from fractalpus.ghost_hands.cycles_workflow_canon_verifier import (
    SCHEMA_VERSION,
    detect_cycles_bypass_violations,
    verify_cycles_command_text,
    verify_cycles_workflow_plan,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicConfig,
    MosaicRecorder,
    SeatFrameInput,
)


def _solid_rgb(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    return bytes(rgb) * (width * height)


def _valid_plan_dict() -> dict[str, Any]:
    return {
        "workflow_id": "hw2-test-001",
        "scene_name": "arena_duel",
        "output_path": "captures/arena_duel.png",
        "stages": [
            {
                "stage_id": "stage_open",
                "title": "Open viewport",
                "description": "Focus viewport with hardware input.",
                "expected_visual_cue": "Viewport focused.",
                "steps": [
                    {
                        "step_id": "s1",
                        "action_kind": "uia_read",
                        "target": "dcc_main_window",
                        "params": {"property": "Name"},
                        "description": "Read window title.",
                        "read_only": True,
                    },
                    {
                        "step_id": "s2",
                        "action_kind": "mouse_click",
                        "target": "viewport_center",
                        "params": {"button": "left", "nx": 0.5, "ny": 0.5},
                        "description": "Click viewport center.",
                        "read_only": False,
                    },
                    {
                        "step_id": "s3",
                        "action_kind": "pixel_capture",
                        "target": "viewport_center",
                        "params": {"region": "viewport_3d"},
                        "description": "Capture read-only frame.",
                        "read_only": True,
                    },
                ],
            }
        ],
    }


def test_valid_plan_emits_deterministic_sha384_receipt(tmp_path: Path) -> None:
    plan = build_cycles_fight_scene_plan("duel_alpha", output_path=tmp_path / "out.png")
    receipt_a = verify_cycles_workflow_plan(plan)
    receipt_b = verify_cycles_workflow_plan(plan.to_dict())

    assert receipt_a.ok is True
    assert receipt_a.schema_version == SCHEMA_VERSION
    assert receipt_a.workflow_id == plan.workflow_id
    assert receipt_a.scene_name == "duel_alpha"
    assert receipt_a.stage_count == 4
    assert receipt_a.hardware_input_steps > 0
    assert receipt_a.read_only_steps > 0
    assert receipt_a.total_steps == receipt_a.hardware_input_steps + receipt_a.read_only_steps
    assert receipt_a.violations == ()
    assert len(receipt_a.receipt_sha384) == 96
    assert receipt_a.receipt_sha384 == receipt_b.receipt_sha384
    assert receipt_a.to_dict()["receipt_sha384"] == receipt_a.receipt_sha384


@pytest.mark.parametrize(
    ("bad_text", "expected_pattern"),
    [
        ("blender --background scene.blend", "blender_background"),
        ("blender -b scene.blend", "blender_background"),
        ("blender -b -P script.py", "blender_background"),
        ("blender --python run_scene.py", "blender_python_flag"),
        ("blender --python-expr 'print(1)'", "blender_python_flag"),
        ("import bpy", "bpy_module_usage"),
        ("from bpy.ops import render", "bpy_module_usage"),
        ("bpy.ops.render.render()", "bpy_module_usage"),
        ("bpy.data.scenes", "bpy_module_usage"),
        ("WM_SETTEXT hwnd title", "wm_settext_bypass"),
        ("CDP Runtime.evaluate('1+1')", "cdp_runtime_evaluate"),
        ("reaper -renderproject track.rpp", "reaper_renderproject"),
        ("fluidsynth soundfont.sf2", "fluidsynth_cli"),
        ("private osc bypass inject", "private_osc_rpc_bypass"),
        ("raw_rpc_call(scene)", "private_osc_rpc_bypass"),
    ],
)
def test_command_text_detects_banned_bypasses(
    bad_text: str, expected_pattern: str
) -> None:
    violations = verify_cycles_command_text(bad_text, location="cli.cmd")
    assert len(violations) >= 1
    assert any(v.pattern == expected_pattern for v in violations)
    assert all(v.code == "BANNED_BYPASS_PATTERN" for v in violations)
    assert all(v.location == "cli.cmd" for v in violations)


def test_detect_cycles_bypass_violations_scans_nested_structures() -> None:
    nested = {"stage": {"args": ["ok", {"cmd": "blender -b arena.blend"}]}}
    violations = detect_cycles_bypass_violations(nested, location="root")
    assert len(violations) == 1
    assert violations[0].pattern == "blender_background"
    assert "root.stage.args[1].cmd" == violations[0].location


def test_structural_checks_flag_invalid_kinds_and_read_only_mismatches() -> None:
    bad_plan = _valid_plan_dict()
    bad_plan["stages"][0]["steps"][0]["read_only"] = False  # uia_read must be read_only
    bad_plan["stages"][0]["steps"][1]["read_only"] = True  # mouse_click must not be read_only
    bad_plan["stages"][0]["steps"][2]["action_kind"] = "exec_shell"

    receipt = verify_cycles_workflow_plan(bad_plan)
    assert receipt.ok is False
    codes = [v.code for v in receipt.violations]
    assert codes.count("READ_ONLY_FLAG_MISMATCH") == 2
    assert "INVALID_ACTION_KIND" in codes
    assert len(receipt.receipt_sha384) == 96

    with pytest.raises(ValueError, match="Canon Law 1 verification failed"):
        verify_cycles_workflow_plan(bad_plan, fail_closed=True)


def test_structural_checks_flag_empty_stages_and_empty_steps() -> None:
    empty_stages = {"workflow_id": "w1", "scene_name": "arena", "stages": []}
    receipt_a = verify_cycles_workflow_plan(empty_stages)
    assert receipt_a.ok is False
    assert any(v.code == "EMPTY_STAGES" for v in receipt_a.violations)

    empty_steps = copy.deepcopy(_valid_plan_dict())
    empty_steps["stages"][0]["steps"] = []
    receipt_b = verify_cycles_workflow_plan(empty_steps)
    assert receipt_b.ok is False
    assert any(v.code == "EMPTY_STAGE_STEPS" for v in receipt_b.violations)


def test_stage_capture_to_mosaic_integration_and_tamper_rejection(
    tmp_path: Path,
) -> None:
    out_png = tmp_path / "cycles_stage.png"
    plan = build_cycles_fight_scene_plan("duel_beta", output_path=out_png)
    recorder = MosaicRecorder(
        config=MosaicConfig(tile_width=32, tile_height=24, hud_height=4)
    )
    frames = [
        SeatFrameInput(
            seat_id="hero_angle",
            rgb_bytes=_solid_rgb(16, 12, (200, 80, 40)),
            width=16,
            height=12,
            gear="G1",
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
    assert out_png.exists()

    # Tampering with scene_name to include a banned bypass fails closed.
    tampered_plan = copy.deepcopy(plan)
    object.__setattr__(tampered_plan, "scene_name", "duel_beta import bpy")
    with pytest.raises(CyclesBypassError):
        stage_capture_to_mosaic(
            tampered_plan,
            "stage_mosaic_capture",
            frames,
            recorder=recorder,
            honesty_level="unit_verified",
        )
