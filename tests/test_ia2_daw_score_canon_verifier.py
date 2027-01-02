"""Tests for IA-2 (#9414) Ghost Hands DAW Orchestral Score Workflow Canon Law 1 Verifier."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.daw_orchestral_score_workflow import (
    BypassViolationError,
    HardwareActionStep,
    build_orchestral_score_plan,
    run_daw_orchestral_score_workflow,
    verify_orchestral_score_plan_canon,
)
from fractalpus.ghost_hands.daw_score_canon_verifier import (
    SHA384_HEX_LEN,
    VIOLATION_DIGEST_MISMATCH,
    VIOLATION_EMPTY_TRACE,
    VIOLATION_FLUIDSYNTH_CLI_BYPASS,
    VIOLATION_HEADLESS_BLENDER_BYPASS,
    VIOLATION_INVALID_ACTION_INDEX,
    VIOLATION_INVALID_ACTION_KIND,
    VIOLATION_INVALID_ACTION_TYPE,
    VIOLATION_INVALID_TIMESTAMP,
    VIOLATION_INVALID_TRANSPORT,
    VIOLATION_PRIVATE_OSC_RPC_BYPASS,
    VIOLATION_READ_ONLY_MUTATION_MISMATCH,
    VIOLATION_REAPER_RENDERPROJECT_BYPASS,
    DawScoreAction,
    compute_daw_score_trace_sha384,
    verify_daw_score_canon_compliance,
)

FIXED_TS = "2027-01-01T12:00:00+00:00"


def _valid_trace() -> list[DawScoreAction]:
    return [
        DawScoreAction(
            action_index=0,
            action_kind="focus_daw_window",
            transport="os_hardware",
            target="DAW Main Window",
            timestamp_utc=FIXED_TS,
            read_only=False,
        ),
        DawScoreAction(
            action_index=1,
            action_kind="read_uia",
            transport="uia",
            target="Track Control Panel",
            timestamp_utc=FIXED_TS,
            read_only=True,
        ),
        DawScoreAction(
            action_index=2,
            action_kind="hotkey",
            transport="sendinput",
            target="Track Control Panel",
            payload={"shortcut": "Ctrl+T"},
            timestamp_utc=FIXED_TS,
            read_only=False,
        ),
        DawScoreAction(
            action_index=3,
            action_kind="mouse_drag",
            transport="hardware_input",
            target="Route -> STRINGS_BUS",
            payload={"from": [100, 200], "to": [300, 200]},
            timestamp_utc=FIXED_TS,
            read_only=False,
        ),
        DawScoreAction(
            action_index=4,
            action_kind="capture_pixels",
            transport="wgc",
            target="Mixer Panel",
            timestamp_utc=FIXED_TS,
            read_only=True,
        ),
    ]


def test_valid_hardware_and_readonly_trace_passes() -> None:
    receipt = verify_daw_score_canon_compliance(_valid_trace(), require_non_empty=True)
    assert receipt.compliant is True
    assert receipt.violations == ()
    assert receipt.checked_count == 5
    assert len(receipt.sha384_digest) == SHA384_HEX_LEN
    serialized = receipt.to_dict()
    assert serialized["compliant"] is True
    assert serialized["checked_count"] == 5
    assert serialized["sha384_digest"] == receipt.sha384_digest


def test_fluidsynth_cli_bypass_rejected_with_exact_index() -> None:
    trace = _valid_trace()
    trace.append(
        DawScoreAction(
            action_index=5,
            action_kind="type_text",
            transport="os_hardware",
            target="terminal",
            payload={"cmd": "fluidsynth -ni soundfont.sf2 score.mid -F out.wav"},
            timestamp_utc=FIXED_TS,
            read_only=False,
        )
    )
    receipt = verify_daw_score_canon_compliance(trace)
    assert receipt.compliant is False
    hits = [v for v in receipt.violations if v.code == VIOLATION_FLUIDSYNTH_CLI_BYPASS]
    assert hits
    assert all(v.action_index == 5 for v in hits)


def test_reaper_renderproject_bypass_rejected_with_exact_index() -> None:
    trace = _valid_trace()
    trace.append(
        DawScoreAction(
            action_index=5,
            action_kind="type_text",
            transport="os_hardware",
            target="terminal",
            payload={"cmd": "reaper -renderproject cue.rpp"},
            timestamp_utc=FIXED_TS,
            read_only=False,
        )
    )
    receipt = verify_daw_score_canon_compliance(trace)
    assert receipt.compliant is False
    hits = [v for v in receipt.violations if v.code == VIOLATION_REAPER_RENDERPROJECT_BYPASS]
    assert hits
    assert all(v.action_index == 5 for v in hits)


@pytest.mark.parametrize(
    "payload",
    [
        {"cmd": "blender --background scene.blend --python build.py"},
        {"cmd": "render --background"},
        {"script": "import bpy; bpy.ops.wm.save_mainfile()"},
    ],
)
def test_headless_blender_bypass_rejected_with_exact_index(payload: dict[str, str]) -> None:
    trace = _valid_trace()
    trace.append(
        DawScoreAction(
            action_index=5,
            action_kind="type_text",
            transport="os_hardware",
            target="terminal",
            payload=payload,
            timestamp_utc=FIXED_TS,
            read_only=False,
        )
    )
    receipt = verify_daw_score_canon_compliance(trace)
    assert receipt.compliant is False
    hits = [v for v in receipt.violations if v.code == VIOLATION_HEADLESS_BLENDER_BYPASS]
    assert hits
    assert all(v.action_index == 5 for v in hits)


@pytest.mark.parametrize(
    "payload",
    [
        {"mode": "osc_bypass"},
        {"mode": "rpc_bypass"},
        {"script": "run headless reascript action"},
        {"mode": "headless_render"},
    ],
)
def test_private_osc_rpc_bypass_rejected_with_exact_index(payload: dict[str, str]) -> None:
    trace = _valid_trace()
    trace.append(
        DawScoreAction(
            action_index=5,
            action_kind="mouse_click",
            transport="os_hardware",
            target="mixer",
            payload=payload,
            timestamp_utc=FIXED_TS,
            read_only=False,
        )
    )
    receipt = verify_daw_score_canon_compliance(trace)
    assert receipt.compliant is False
    hits = [v for v in receipt.violations if v.code == VIOLATION_PRIVATE_OSC_RPC_BYPASS]
    assert hits
    assert all(v.action_index == 5 for v in hits)


def test_structural_violations() -> None:
    # Empty trace with require_non_empty=True
    empty_receipt = verify_daw_score_canon_compliance([], require_non_empty=True)
    assert empty_receipt.compliant is False
    assert any(v.code == VIOLATION_EMPTY_TRACE for v in empty_receipt.violations)

    # Non-contiguous / negative / duplicate indices
    bad_indices = [
        DawScoreAction(0, "mouse_click", "os_hardware", timestamp_utc=FIXED_TS),
        DawScoreAction(2, "mouse_click", "os_hardware", timestamp_utc=FIXED_TS),
        DawScoreAction(-1, "mouse_click", "os_hardware", timestamp_utc=FIXED_TS),
        DawScoreAction(0, "mouse_click", "os_hardware", timestamp_utc=FIXED_TS),
    ]
    idx_receipt = verify_daw_score_canon_compliance(bad_indices, require_contiguous_indices=True)
    assert idx_receipt.compliant is False
    assert sum(1 for v in idx_receipt.violations if v.code == VIOLATION_INVALID_ACTION_INDEX) >= 3

    # Invalid action type
    type_receipt = verify_daw_score_canon_compliance(["not_an_action"])  # type: ignore[list-item]
    assert type_receipt.compliant is False
    assert any(v.code == VIOLATION_INVALID_ACTION_TYPE for v in type_receipt.violations)

    # Invalid timestamp (naive / non-UTC / malformed)
    ts_receipt = verify_daw_score_canon_compliance(
        [
            DawScoreAction(0, "mouse_click", "os_hardware", timestamp_utc="2027-01-01T12:00:00"),
            DawScoreAction(1, "mouse_click", "os_hardware", timestamp_utc="not-a-timestamp"),
        ]
    )
    assert ts_receipt.compliant is False
    assert sum(1 for v in ts_receipt.violations if v.code == VIOLATION_INVALID_TIMESTAMP) == 2

    # Disallowed action kind and transport
    kind_transport_receipt = verify_daw_score_canon_compliance(
        [DawScoreAction(0, "eval_macro", "private_ipc", timestamp_utc=FIXED_TS)]
    )
    assert kind_transport_receipt.compliant is False
    assert any(v.code == VIOLATION_INVALID_ACTION_KIND for v in kind_transport_receipt.violations)
    assert any(v.code == VIOLATION_INVALID_TRANSPORT for v in kind_transport_receipt.violations)

    # Read-only / mutation mismatch (both directions)
    mismatch_receipt = verify_daw_score_canon_compliance(
        [
            DawScoreAction(0, "mouse_click", "read_only_perception", timestamp_utc=FIXED_TS, read_only=False),
            DawScoreAction(1, "mouse_click", "os_hardware", timestamp_utc=FIXED_TS, read_only=True),
            DawScoreAction(2, "read_uia", "os_hardware", timestamp_utc=FIXED_TS, read_only=False),
        ]
    )
    assert mismatch_receipt.compliant is False
    assert sum(1 for v in mismatch_receipt.violations if v.code == VIOLATION_READ_ONLY_MUTATION_MISMATCH) == 3


def test_deterministic_sha384_receipt_verification() -> None:
    trace_a = _valid_trace()
    trace_b = _valid_trace()
    digest_a = compute_daw_score_trace_sha384(trace_a)
    digest_b = compute_daw_score_trace_sha384(trace_b)
    assert digest_a == digest_b
    assert len(digest_a) == SHA384_HEX_LEN

    trace_c = [*_valid_trace()[:-1], DawScoreAction(4, "read_ax", "ax", "Mixer Panel", timestamp_utc=FIXED_TS, read_only=True)]
    digest_c = compute_daw_score_trace_sha384(trace_c)
    assert digest_c != digest_a

    # Exact match passes
    ok_receipt = verify_daw_score_canon_compliance(trace_a, expected_sha384=digest_a)
    assert ok_receipt.compliant is True

    # Mismatch fails closed
    bad_receipt = verify_daw_score_canon_compliance(trace_a, expected_sha384="0" * SHA384_HEX_LEN)
    assert bad_receipt.compliant is False
    assert any(v.code == VIOLATION_DIGEST_MISMATCH for v in bad_receipt.violations)

    # Malformed digest fails closed
    malformed_receipt = verify_daw_score_canon_compliance(trace_a, expected_sha384="not-hex")
    assert malformed_receipt.compliant is False
    assert any(v.code == VIOLATION_DIGEST_MISMATCH for v in malformed_receipt.violations)


def test_workflow_integration_plan_and_receipt() -> None:
    plan = build_orchestral_score_plan(score_title="Symphony Cue 1")
    plan_receipt = verify_orchestral_score_plan_canon(plan)
    assert plan_receipt.compliant is True
    assert len(plan_receipt.sha384_digest) == SHA384_HEX_LEN
    assert plan_receipt.checked_count == len(plan)

    # Verify deterministic digest across repeated calls
    plan_receipt_2 = verify_orchestral_score_plan_canon(plan, expected_sha384=plan_receipt.sha384_digest)
    assert plan_receipt_2.compliant is True

    # Workflow emits compliant canon_law_1_receipt alongside existing fields
    result = run_daw_orchestral_score_workflow(
        score_title="Symphony Cue 1",
        now_ms=1000,
        target_pids=[1234],
        meter_samples=[{"pid": 1234, "peak": 0.4, "rms": 0.2, "clip_count": 0, "timestamp_ms": 950}],
        force_python=True,
    )
    assert "canon_law_1_receipt" in result
    receipt_dict = result["canon_law_1_receipt"]
    assert receipt_dict["compliant"] is True
    assert receipt_dict["checked_count"] == len(plan)
    assert len(receipt_dict["sha384_digest"]) == SHA384_HEX_LEN
    assert result["hardware_actions_validated"] is True
    assert result["banned_bypass_detected"] is False

    # Direct verifier rejects unsafe HardwareActionStep even if caller skips build validation
    unsafe_step = HardwareActionStep(
        step_id="bad_render",
        phase="export",
        action_kind="type_text",
        description="Run CLI render",
        command_hint="reaper -renderproject cue.rpp",
    )
    unsafe_receipt = verify_orchestral_score_plan_canon([unsafe_step])
    assert unsafe_receipt.compliant is False
    assert any(v.code == VIOLATION_REAPER_RENDERPROJECT_BYPASS for v in unsafe_receipt.violations)

    # Banned overrides in build_orchestral_score_plan still fail closed
    with pytest.raises(BypassViolationError):
        build_orchestral_score_plan(command_overrides=["fluidsynth score.mid"])
