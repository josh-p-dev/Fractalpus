"""Behavioral tests for Canon Law 1 hardware-action verification gate."""

from __future__ import annotations

import json

import pytest

from fractalpus.quality import deliverable_qa_gate
from fractalpus.quality.hardware_action_gate import (
    API_CLI_DOWNLOAD_BYPASS,
    BLENDER_HEADLESS_BYPASS,
    CDP_JS_INJECTION_BYPASS,
    FLUIDSYNTH_CLI_BYPASS,
    NO_HARDWARE_ACTIONS,
    REAPER_RENDERPROJECT_BYPASS,
    WM_SETTEXT_BYPASS,
    HardwareActionGateReceiptV1,
    HardwareActionViolation,
    evaluate_hardware_action_gate,
)


def test_clean_hardware_actuated_run_passes() -> None:
    entries = [
        {"type": "mouse_move", "x": 120, "y": 240},
        {"type": "mouse_click", "button": "left", "x": 120, "y": 240},
        {"type": "mouse_drag", "from": [120, 240], "to": [360, 480]},
        {"type": "mouse_scroll", "delta_y": -120},
        {"type": "keyboard_type", "text": "hello world"},
        {"type": "keyboard_press", "key": "Enter"},
    ]

    receipt = evaluate_hardware_action_gate(entries, require_hardware_actions=True)

    assert isinstance(receipt, HardwareActionGateReceiptV1)
    assert receipt.ok is True
    assert receipt.status == "pass"
    assert receipt.violations == []
    assert receipt.violation_codes == []
    assert receipt.inspected_entries == len(entries)
    assert receipt.allowed_entries == len(entries)


def test_read_only_perception_and_capture_passes() -> None:
    entries = [
        {"type": "uia_tree_read", "window": "Inspector"},
        {"type": "ax_query", "role": "button", "name": "Export"},
        {"type": "window_bounds", "rect": [0, 0, 1920, 1080]},
        {"type": "screenshot_capture", "backend": "wgc"},
        {"type": "dxgi_frame_grab", "display": 0},
    ]

    receipt = evaluate_hardware_action_gate(entries)

    assert receipt.ok is True
    assert receipt.status == "pass"
    assert receipt.violations == []
    assert receipt.allowed_entries == len(entries)


@pytest.mark.parametrize(
    ("trace", "expected_code"),
    [
        ("blender --background --python script.py", BLENDER_HEADLESS_BYPASS),
        ("import bpy", BLENDER_HEADLESS_BYPASS),
        ("fluidsynth -ni soundfont.sf2 song.mid -F out.wav", FLUIDSYNTH_CLI_BYPASS),
        ("reaper -renderproject session.rpp", REAPER_RENDERPROJECT_BYPASS),
        ("Runtime.evaluate", CDP_JS_INJECTION_BYPASS),
        ("Page.addScriptToEvaluateOnNewDocument", CDP_JS_INJECTION_BYPASS),
        ('SendMessageW(hwnd, WM_SETTEXT, 0, "hello")', WM_SETTEXT_BYPASS),
        ("curl -O https://example.com/asset.zip", API_CLI_DOWNLOAD_BYPASS),
        ("wget https://example.com/asset.zip", API_CLI_DOWNLOAD_BYPASS),
        ("urllib.request.urlretrieve('https://example.com/a', 'a')", API_CLI_DOWNLOAD_BYPASS),
    ],
)
def test_banned_hollowing_shortcuts_rejected_fail_closed(
    trace: str,
    expected_code: str,
) -> None:
    receipt = evaluate_hardware_action_gate(trace)

    assert receipt.ok is False
    assert receipt.status == "fail"
    assert expected_code in receipt.violation_codes
    assert len(receipt.violations) >= 1
    assert isinstance(receipt.violations[0], HardwareActionViolation)
    assert receipt.violations[0].code == expected_code
    assert receipt.violations[0].severity == "error"
    assert receipt.violations[0].evidence


def test_nested_studio_run_receipt_reports_source_index_and_field() -> None:
    studio_receipt = {
        "actions": [
            {"type": "mouse_click", "x": 10, "y": 20},
            {"type": "script", "command": "blender -b scene.blend -P export.py"},
        ],
        "commands": [
            "echo ok",
            "reaper --renderproject session.rpp",
        ],
    }

    receipt = evaluate_hardware_action_gate(studio_receipt)

    assert receipt.ok is False
    assert receipt.status == "fail"
    codes = set(receipt.violation_codes)
    assert BLENDER_HEADLESS_BYPASS in codes
    assert REAPER_RENDERPROJECT_BYPASS in codes
    for violation in receipt.violations:
        assert isinstance(violation.source_index, int)
        assert violation.source_index >= 0
        assert isinstance(violation.field, str)
        assert violation.field


@pytest.mark.parametrize("empty_input", [None, [], "", {}])
def test_require_hardware_actions_fails_closed_on_empty(
    empty_input: None | list[object] | str | dict[str, object],
) -> None:
    receipt = evaluate_hardware_action_gate(empty_input, require_hardware_actions=True)

    assert receipt.ok is False
    assert receipt.status == "fail"
    assert NO_HARDWARE_ACTIONS in receipt.violation_codes


def test_receipt_serialization_includes_schema_and_timestamp() -> None:
    receipt = evaluate_hardware_action_gate([{"type": "mouse_click", "x": 5, "y": 5}])

    as_dict = receipt.to_dict()
    assert as_dict["schema_version"] == "HardwareActionGateReceiptV1"
    assert isinstance(as_dict["timestamp_utc"], str)
    assert as_dict["timestamp_utc"]
    assert as_dict["ok"] is True
    assert as_dict["status"] == "pass"

    parsed = json.loads(receipt.to_json(indent=2))
    assert parsed["schema_version"] == "HardwareActionGateReceiptV1"
    assert parsed["timestamp_utc"] == as_dict["timestamp_utc"]
    assert parsed["violations"] == []


def test_deliverable_qa_gate_delegation_clean_and_banned() -> None:
    clean = deliverable_qa_gate.evaluate_hardware_action_gate(
        [{"type": "keyboard_press", "key": "Space"}],
        require_hardware_actions=True,
    )
    assert clean.ok is True
    assert clean.status == "pass"

    banned = deliverable_qa_gate.evaluate_hardware_action_gate(
        ["curl -O https://example.com/model.glb"],
    )
    assert banned.ok is False
    assert banned.status == "fail"
    assert API_CLI_DOWNLOAD_BYPASS in banned.violation_codes
