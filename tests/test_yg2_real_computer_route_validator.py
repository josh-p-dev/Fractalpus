"""Tests for YG-2 (#7575): real_computer_route_validator and graph_validator wiring."""

from __future__ import annotations

import json

from fractalpus.skills_mesh.graph_validator import validate_real_computer_route_mesh
from fractalpus.skills_mesh.real_computer_route_validator import (
    CANONICAL_GEARS,
    scan_text_for_hollowing_shortcuts,
    validate_real_computer_route,
    validate_real_computer_routes,
)


def _valid_four_gear_workflow() -> dict:
    return {
        "id": "creative-studio-flow",
        "steps": [
            {
                "id": "preflight",
                "gear": "S0",
                "action": "check_window_bounds",
                "next_step": "vision_locate",
            },
            {
                "id": "vision_locate",
                "gear": "S1",
                "action": "jev_locate_target",
                "next_step": "plan_action",
            },
            {
                "id": "plan_action",
                "gear": "S2",
                "action": "hardware_mouse_click",
                "next_step": "publish_step",
            },
            {
                "id": "publish_step",
                "gear": "S2.5",
                "action": "publish_release",
                "external": True,
                "tier_b_pause": True,
            },
        ],
    }


def test_valid_four_gear_route_passes_and_is_json_serializable() -> None:
    report = validate_real_computer_route(_valid_four_gear_workflow())
    assert report.valid is True
    assert report.gears_used == list(CANONICAL_GEARS)
    assert report.findings == []
    encoded = json.dumps(report.to_dict())
    decoded = json.loads(encoded)
    assert decoded["valid"] is True
    assert decoded["workflow_id"] == "creative-studio-flow"


def test_detects_canon_law_1_hollowing_shortcuts() -> None:
    workflow = {
        "id": "hollowed-flow",
        "steps": [
            {"id": "s1", "gear": "S0", "command": "blender --background --python render.py"},
            {"id": "s2", "gear": "S0", "command": "reaper -renderproject mix.rpp"},
            {"id": "s3", "gear": "S0", "command": "fluidsynth soundfont.sf2 song.mid"},
            {"id": "s4", "gear": "S1", "command": "curl https://example.com/file.zip"},
            {"id": "s5", "gear": "S2", "script": "CDP Runtime.evaluate('document.click()')"},
            {"id": "s6", "gear": "S2", "script": "SendMessage(hwnd, WM_SETTEXT, 0, text)"},
            {"id": "s7", "gear": "S2.5", "action": "private_rpc trigger"},
        ],
    }
    report = validate_real_computer_route(workflow)
    assert report.valid is False
    codes = {f.code for f in report.findings}
    assert "HOLLOWING_BLENDER_BPY" in codes
    assert "HOLLOWING_REAPER_RENDER" in codes
    assert "HOLLOWING_FLUIDSYNTH_CLI" in codes
    assert "HOLLOWING_HTTP_DOWNLOAD" in codes
    assert "HOLLOWING_CDP_EVAL" in codes
    assert "HOLLOWING_WM_SETTEXT" in codes
    assert "HOLLOWING_PRIVATE_RPC" in codes


def test_detects_missing_target_and_invalid_escalation_order() -> None:
    workflow = {
        "id": "broken-handoffs",
        "steps": [
            {"id": "start", "gear": "S2", "next_step": "back_to_s0"},
            {"id": "back_to_s0", "gear": "S0", "next_step": "ghost_step"},
            {"id": "bad_gear", "gear": "S99"},
        ],
    }
    report = validate_real_computer_route(workflow)
    assert report.valid is False
    codes = {f.code for f in report.findings}
    assert "INVALID_ESCALATION_ORDER" in codes
    assert "MISSING_TARGET_ROUTE" in codes
    assert "INVALID_GEAR" in codes


def test_allows_explicit_downshift_with_flag() -> None:
    workflow = {
        "id": "explicit-retry",
        "steps": [
            {"id": "plan", "gear": "S2", "next_step": "recheck", "allow_downshift": True},
            {"id": "recheck", "gear": "S0", "action": "verify_checksum"},
        ],
    }
    report = validate_real_computer_route(workflow)
    assert report.valid is True
    assert report.findings == []


def test_detects_missing_tier_b_pause_for_destructive_or_external_steps() -> None:
    workflow = {
        "id": "unsafe-external",
        "steps": [
            {"id": "pay", "gear": "S2", "action": "submit_payment"},
            {"id": "del", "gear": "S2.5", "action": "cleanup", "destructive": True},
        ],
    }
    report = validate_real_computer_route(workflow)
    assert report.valid is False
    pause_findings = [f for f in report.findings if f.code == "MISSING_TIER_B_PAUSE"]
    assert len(pause_findings) == 2


def test_graph_validator_wiring_and_batch_helper() -> None:
    valid_wf = _valid_four_gear_workflow()
    invalid_wf = {"id": "empty-wf", "steps": []}

    reports = validate_real_computer_routes([valid_wf, invalid_wf])
    assert len(reports) == 2
    assert reports[0].valid is True
    assert reports[1].valid is False

    mesh_result = validate_real_computer_route_mesh([valid_wf, invalid_wf])
    assert mesh_result["ok"] is False
    assert mesh_result["workflow_count"] == 2
    assert mesh_result["invalid_workflow_ids"] == ["empty-wf"]


def test_scan_text_for_hollowing_shortcuts_clean_text() -> None:
    assert scan_text_for_hollowing_shortcuts("click toolbar button via OS mouse") == []
