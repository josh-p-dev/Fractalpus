"""Behavioral and adversarial tests for Cross-OS Canon Law 1 Compliance Auditor."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from fractalpus.desktop_pool.canon_law1_compliance_auditor import (
    ActionStep,
    audit_canon_law1_trace,
    normalize_os_platform,
)
from fractalpus.desktop_pool.hardware_input_profiler import (
    HardwareInputEvent,
    HardwareInputProfiler,
    profile_hardware_input_events,
)


def test_genuine_hardware_input_trace_passes_with_full_determinism() -> None:
    steps = [
        ActionStep(
            step_id="s-move",
            action_type="mouse_move",
            channel="win32_sendinput",
            os_platform="windows",
            is_mutation=True,
        ),
        ActionStep(
            step_id="s-click",
            action_type="mouse_click",
            channel="win32_sendinput",
            os_platform="windows",
            is_mutation=True,
        ),
        ActionStep(
            step_id="s-key",
            action_type="key_press",
            channel="win32_sendinput",
            os_platform="windows",
            is_mutation=True,
        ),
    ]
    receipt = audit_canon_law1_trace(steps, os_platform="windows")
    assert receipt.compliant is True
    assert receipt.determinism_score == pytest.approx(1.0)
    assert receipt.total_steps == 3
    assert receipt.mutation_steps == 3
    assert receipt.perception_steps == 0
    assert receipt.hardware_mutation_steps == 3
    assert receipt.violations == ()

    parsed = json.loads(receipt.to_json())
    assert parsed["compliant"] is True
    ts = parsed["audited_at_utc"]
    assert ts.endswith(("+00:00", "Z"))
    datetime.fromisoformat(ts.replace("Z", "+00:00"))


def test_read_only_perception_alongside_hardware_mutations_passes() -> None:
    steps: list[dict[str, Any]] = [
        {
            "step_id": "p-uia",
            "action_type": "uia_read",
            "channel": "uia_read",
            "os_platform": "windows",
        },
        {
            "step_id": "p-pixel",
            "action_type": "pixel_capture",
            "channel": "wgc_capture",
            "os_platform": "windows",
        },
        {
            "step_id": "m-click",
            "action_type": "mouse_click",
            "channel": "win32_sendinput",
            "os_platform": "windows",
        },
    ]
    receipt = audit_canon_law1_trace(steps, os_platform="windows")
    assert receipt.compliant is True
    assert receipt.determinism_score == pytest.approx(1.0)
    assert receipt.perception_steps == 2
    assert receipt.mutation_steps == 1
    assert receipt.hardware_mutation_steps == 1


@pytest.mark.parametrize(
    ("expected_marker", "step_override"),
    [
        ("blender_background_python", {"command": "blender --background --python build.py"}),
        ("bpy_bypass", {"command": "python -c 'import bpy'"}),
        ("fluidsynth_cli", {"command": "fluidsynth soundfont.sf2 track.mid"}),
        ("reaper_renderproject", {"command": "reaper -renderproject mix.rpp"}),
        ("urllib_download", {"command": "python -c 'import urllib.request'"}),
        ("curl_download", {"command": "curl -s https://example.com/a.zip"}),
        ("wget_download", {"command": "wget -q https://example.com/a.zip"}),
        ("cdp_runtime_evaluate", {"method": "Runtime.evaluate"}),
        ("cdp_add_script", {"method": "Page.addScriptToEvaluateOnNewDocument"}),
        ("wm_settext", {"command": "SendMessage hwnd WM_SETTEXT 'hi'"}),
        ("postmessage_bypass", {"command": "PostMessage hwnd 0x0100 0x41 0"}),
        ("osc_bypass", {"driver": "osc_bypass"}),
        ("rpc_bypass", {"driver": "rpc_bypass"}),
        ("cli_bypass", {"driver": "cli_bypass"}),
        ("api_bypass", {"driver": "api_bypass"}),
    ],
)
def test_hollowing_markers_fail_closed_naming_exact_step(
    expected_marker: str,
    step_override: dict[str, Any],
) -> None:
    steps: list[dict[str, Any]] = [
        {
            "step_id": "clean-step",
            "action_type": "mouse_click",
            "channel": "win32_sendinput",
            "ok": True,
        },
        {
            "step_id": "bad-step-99",
            "action_type": "mouse_click",
            "channel": "win32_sendinput",
            "ok": True,
            **step_override,
        },
    ]
    receipt = audit_canon_law1_trace(steps, os_platform="windows")
    assert receipt.compliant is False
    assert receipt.determinism_score < 1.0
    assert len(receipt.violations) == 1
    violation = receipt.violations[0]
    assert violation.step_index == 1
    assert violation.step_id == "bad-step-99"
    assert violation.marker == expected_marker


def test_self_reported_ok_true_without_hardware_provenance_fails_closed() -> None:
    steps = [
        {"step_id": "ghost-click", "action_type": "mouse_click", "channel": "", "ok": True},
        {"step_id": "fake-driver", "action_type": "key_press", "channel": "synthetic_js", "ok": True},
    ]
    receipt = audit_canon_law1_trace(steps, os_platform="windows")
    assert receipt.compliant is False
    assert receipt.determinism_score == pytest.approx(0.0)
    assert len(receipt.violations) == 2
    assert receipt.violations[0].step_id == "ghost-click"
    assert receipt.violations[0].marker == "missing_hardware_provenance"
    assert receipt.violations[1].step_id == "fake-driver"
    assert receipt.violations[1].marker == "non_hardware_channel"


def test_cross_os_normalization_and_channel_matching() -> None:
    assert normalize_os_platform("win32") == "windows"
    assert normalize_os_platform("Darwin") == "macos"
    assert normalize_os_platform("ubuntu") == "linux"
    assert normalize_os_platform("solaris") == "unknown"

    mac_receipt = audit_canon_law1_trace(
        [{"step_id": "m1", "action_type": "mouse_click", "channel": "cgevent"}],
        os_platform="darwin",
    )
    assert mac_receipt.compliant is True
    assert mac_receipt.os_platform == "macos"

    linux_receipt = audit_canon_law1_trace(
        [{"step_id": "l1", "action_type": "key_press", "channel": "uinput"}],
        os_platform="ubuntu",
    )
    assert linux_receipt.compliant is True
    assert linux_receipt.os_platform == "linux"

    mismatch = audit_canon_law1_trace(
        [{"step_id": "x1", "action_type": "mouse_click", "channel": "win32_sendinput"}],
        os_platform="macos",
    )
    assert mismatch.compliant is False
    assert mismatch.violations[0].marker == "non_hardware_channel"


def test_malformed_inputs_fail_closed_with_value_error() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        audit_canon_law1_trace([])
    with pytest.raises(ValueError, match="sequence"):
        audit_canon_law1_trace("not-a-sequence")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="os_platform"):
        normalize_os_platform("   ")
    with pytest.raises(ValueError, match="step_id"):
        ActionStep(step_id="   ", action_type="mouse_click")
    with pytest.raises(ValueError, match="is_mutation"):
        ActionStep(step_id="s1", action_type="mouse_click", is_mutation="yes")  # type: ignore[arg-type]


def test_hardware_input_profiler_wiring_emits_compliance_receipt() -> None:
    profiler = HardwareInputProfiler(default_seat_id="seat-fq1")
    profiler.record(
        action_type="mouse_click",
        dispatched_ns=1_000_000,
        acknowledged_ns=3_000_000,
        expected_hwnd=100,
        actual_hwnd=100,
    )
    profile = profiler.build_profile(os_platform="win32")
    assert profile.compliance_receipt is not None
    assert profile.compliance_receipt.compliant is True
    assert profile.compliance_receipt.os_platform == "windows"
    assert profile.to_dict()["compliance_receipt"]["compliant"] is True

    direct_audit = profiler.audit_compliance(os_platform="linux")
    assert direct_audit.compliant is True
    assert direct_audit.os_platform == "linux"

    events = [
        HardwareInputEvent(
            action_type="uia_read",
            dispatched_ns=100,
            acknowledged_ns=200,
            expected_hwnd=10,
            actual_hwnd=10,
        )
    ]
    prof_read = profile_hardware_input_events(events, os_platform="macos")
    assert prof_read.compliance_receipt is not None
    assert prof_read.compliance_receipt.perception_steps == 1
    assert prof_read.compliance_receipt.compliant is True
