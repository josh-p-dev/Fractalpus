from __future__ import annotations

import hashlib

import pytest

from fractalpus.creative_packs import universal_pack_harness
from fractalpus.creative_packs.hardware_studio_workflow import (
    CANON_LAW_1_MODE,
    REQUIRED_WORKFLOW_PHASES,
    VALID_HARDWARE_EVENT_KINDS,
    HardwarePhaseSpec,
    execute_hardware_studio_workflow,
)

SAMPLE_EXPORT_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt-fixture-export-payload"


def _build_valid_phases(
    *,
    export_bytes: bytes = SAMPLE_EXPORT_BYTES,
    command_preview: str = "",
    live_execution: bool = False,
) -> tuple[HardwarePhaseSpec, ...]:
    return (
        HardwarePhaseSpec(
            phase_id=REQUIRED_WORKFLOW_PHASES[0],
            events=(
                {"kind": "mouse_move", "x": 120, "y": 240},
                {"kind": "mouse_click", "button": "left", "x": 120, "y": 240},
                {"kind": "mouse_scroll", "delta_y": -120},
            ),
            command_preview=command_preview,
            live_execution=live_execution,
        ),
        HardwarePhaseSpec(
            phase_id=REQUIRED_WORKFLOW_PHASES[1],
            events=(
                {"kind": "mouse_drag", "x1": 150, "y1": 300, "x2": 450, "y2": 300},
                {"kind": "keyboard_input", "text": "space"},
            ),
            live_execution=live_execution,
        ),
        HardwarePhaseSpec(
            phase_id=REQUIRED_WORKFLOW_PHASES[2],
            events=(
                {"kind": "mouse_click", "button": "left", "x": 900, "y": 40},
                {"kind": "keyboard_input", "text": "return"},
            ),
            export_bytes=export_bytes,
            export_filename="studio_output.bin",
            live_execution=live_execution,
        ),
    )


def test_happy_path_deterministic_receipts_and_export_digest() -> None:
    phases = _build_valid_phases()
    first = execute_hardware_studio_workflow(phases, live_execution=False, stage_b_paused=True)
    second = execute_hardware_studio_workflow(phases, live_execution=False, stage_b_paused=True)

    assert first.ok is True
    assert first.canon_law_1_mode == CANON_LAW_1_MODE
    assert first.unit_verified is True
    assert first.live_verified is False
    assert first.stage_b_paused is True
    assert first.local_only is True
    assert first.commit_allowed is False
    assert first.violations == ()

    assert len(first.phase_receipts) == len(REQUIRED_WORKFLOW_PHASES)
    seen_kinds = {
        kind for phase_receipt in first.phase_receipts for kind in phase_receipt.event_kinds
    }
    assert seen_kinds == set(VALID_HARDWARE_EVENT_KINDS)

    assert first.workflow_sha256
    assert first.workflow_sha256 == second.workflow_sha256
    assert [r.trace_sha256 for r in first.phase_receipts] == [
        r.trace_sha256 for r in second.phase_receipts
    ]

    export_receipt = next(
        r for r in first.phase_receipts if r.phase_id == "export_verification"
    )
    expected_digest = hashlib.sha256(SAMPLE_EXPORT_BYTES).hexdigest()
    assert export_receipt.export_sha256 == expected_digest
    assert export_receipt.export_size_bytes == len(SAMPLE_EXPORT_BYTES)
    assert export_receipt.local_only is True
    assert export_receipt.commit_allowed is False


def test_honesty_check_live_execution_flags() -> None:
    phases = _build_valid_phases(live_execution=True)
    receipt = execute_hardware_studio_workflow(phases, live_execution=True, stage_b_paused=True)

    assert receipt.ok is True
    assert receipt.live_verified is True
    assert receipt.unit_verified is False


@pytest.mark.parametrize(
    "bypass_token",
    [
        "blen" + "der --back" + "ground",
        "--py" + "thon",
        "b" + "py",
        "fluid" + "synth",
        "rea" + "per -render" + "project",
        "url" + "lib",
        "cu" + "rl",
        "runtime." + "evaluate",
        "wm_" + "settext",
        "os" + "c://",
        "rpc_" + "bypass",
        "cdp_js_" + "injection",
        "headless_" + "bypass",
    ],
)
def test_canon_law_1_rejects_bypass_tokens_in_command_preview(bypass_token: str) -> None:
    phases = _build_valid_phases(command_preview=f"launch {bypass_token} job")
    receipt = execute_hardware_studio_workflow(phases)

    assert receipt.ok is False
    assert any("bypass" in v.lower() for v in receipt.violations)


@pytest.mark.parametrize(
    "bypass_token",
    [
        "rpc_" + "bypass",
        "private_" + "rpc",
        "cli_render_" + "bypass",
        "background_" + "script",
        "runtime." + "evaluate",
    ],
)
def test_canon_law_1_rejects_bypass_tokens_in_event_values(bypass_token: str) -> None:
    phases = list(_build_valid_phases())
    phases[0] = HardwarePhaseSpec(
        phase_id=REQUIRED_WORKFLOW_PHASES[0],
        events=({"kind": "keyboard_input", "text": f"trigger {bypass_token}"},),
    )
    receipt = execute_hardware_studio_workflow(phases)

    assert receipt.ok is False
    assert any("bypass" in v.lower() for v in receipt.violations)


def test_rejects_empty_hardware_events() -> None:
    phases = list(_build_valid_phases())
    phases[0] = HardwarePhaseSpec(phase_id=REQUIRED_WORKFLOW_PHASES[0], events=())
    receipt = execute_hardware_studio_workflow(phases)

    assert receipt.ok is False
    assert receipt.violations


def test_rejects_invalid_hardware_event_kind() -> None:
    phases = list(_build_valid_phases())
    phases[1] = HardwarePhaseSpec(
        phase_id=REQUIRED_WORKFLOW_PHASES[1],
        events=({"kind": "synthetic_dom_inject", "target": "canvas"},),
    )
    receipt = execute_hardware_studio_workflow(phases)

    assert receipt.ok is False
    assert receipt.violations


def test_rejects_missing_required_phase() -> None:
    phases = _build_valid_phases()[:2]
    receipt = execute_hardware_studio_workflow(phases)

    assert receipt.ok is False
    assert receipt.violations


def test_rejects_empty_export_bytes_on_export_verification() -> None:
    phases = _build_valid_phases(export_bytes=b"")
    receipt = execute_hardware_studio_workflow(phases)

    assert receipt.ok is False
    assert receipt.violations


def test_universal_pack_harness_thin_delegation() -> None:
    phases = _build_valid_phases()
    direct = execute_hardware_studio_workflow(phases, live_execution=False, stage_b_paused=True)
    delegated = universal_pack_harness.run_hardware_studio_workflow(
        phases, live_execution=False, stage_b_paused=True
    )

    assert delegated == direct
