"""Tests for IA-1 (#9413): Parallel Chrome CC0 Installer Canon Law 1 Verifier."""

from __future__ import annotations

from dataclasses import replace

import pytest

from fractalpus.ghost_hands.parallel_chrome_canon_verifier import (
    SCHEMA_VERSION,
    SHA384_HEX_LEN,
    VIOLATION_CDP_JS_INJECTION,
    VIOLATION_DIGEST_MISMATCH,
    VIOLATION_EMPTY_TRACE,
    VIOLATION_INVALID_ACTION_INDEX,
    VIOLATION_INVALID_TIMESTAMP,
    VIOLATION_NETWORK_DOWNLOAD_BYPASS,
    VIOLATION_READ_ONLY_MUTATION_MISMATCH,
    ParallelChromeAction,
    compute_parallel_chrome_trace_sha384,
    verify_parallel_chrome_canon_compliance,
)
from fractalpus.ghost_hands.parallel_chrome_cc0_installer import (
    CC0AssetSpec,
    HardwareActionStep,
    build_parallel_chrome_cc0_plan,
    verify_plan_canon_law1,
)

_TS = "2027-01-01T12:00:00+00:00"


def _valid_mixed_trace() -> list[ParallelChromeAction]:
    return [
        ParallelChromeAction(
            action_index=0,
            action_kind="hardware_hotkey",
            transport="os_hardware",
            target="Open private Chrome window",
            timestamp_utc=_TS,
            read_only=False,
        ),
        ParallelChromeAction(
            action_index=1,
            action_kind="ui_read_only_inspect",
            transport="read_only_perception",
            target="Inspect CC0 license badge",
            timestamp_utc=_TS,
            read_only=True,
        ),
        ParallelChromeAction(
            action_index=2,
            action_kind="hardware_click",
            transport="os_hardware",
            target="Click Download button",
            timestamp_utc=_TS,
            read_only=False,
        ),
        ParallelChromeAction(
            action_index=3,
            action_kind="pixel_verify",
            transport="pixels",
            target="Verify download indicator pixels",
            timestamp_utc=_TS,
            read_only=True,
        ),
    ]


def test_valid_mixed_trace_passes_with_deterministic_sha384() -> None:
    assert SCHEMA_VERSION == "fractalpus.parallel_chrome_cc0.canon_law1.v1"
    trace = _valid_mixed_trace()
    r1 = verify_parallel_chrome_canon_compliance(trace, require_non_empty=True)
    r2 = verify_parallel_chrome_canon_compliance(trace, require_non_empty=True)

    assert r1.compliant is True
    assert r1.violations == ()
    assert r1.checked_count == 4
    assert len(r1.sha384_digest) == SHA384_HEX_LEN
    assert r1.sha384_digest == r2.sha384_digest
    assert r1.sha384_digest == compute_parallel_chrome_trace_sha384(trace)


@pytest.mark.parametrize("marker", ["curl", "urllib", "requests", "api_download"])
def test_network_download_bypass_fails_closed(marker: str) -> None:
    trace = _valid_mixed_trace()
    trace[2] = ParallelChromeAction(
        action_index=2,
        action_kind="hardware_click",
        transport="os_hardware",
        target=f"Bypass via {marker}",
        timestamp_utc=_TS,
        read_only=False,
    )
    receipt = verify_parallel_chrome_canon_compliance(trace)
    assert receipt.compliant is False
    matching = [v for v in receipt.violations if v.code == VIOLATION_NETWORK_DOWNLOAD_BYPASS]
    assert matching
    assert all(v.action_index == 2 for v in matching)


@pytest.mark.parametrize("marker", ["Runtime.evaluate", "cdp.evaluate", "--remote-debugging-port"])
def test_cdp_js_injection_fails_closed(marker: str) -> None:
    trace = _valid_mixed_trace()
    trace[1] = ParallelChromeAction(
        action_index=1,
        action_kind="ui_read_only_inspect",
        transport="read_only_perception",
        target=f"Inject with {marker}",
        timestamp_utc=_TS,
        read_only=True,
    )
    receipt = verify_parallel_chrome_canon_compliance(trace)
    assert receipt.compliant is False
    matching = [v for v in receipt.violations if v.code == VIOLATION_CDP_JS_INJECTION]
    assert matching
    assert all(v.action_index == 1 for v in matching)


def test_read_only_mutation_mismatch_fails_closed() -> None:
    hw_with_ro = ParallelChromeAction(
        action_index=0,
        action_kind="hardware_click",
        transport="read_only_perception",
        target="Download button",
        timestamp_utc=_TS,
        read_only=True,
    )
    ro_with_hw = ParallelChromeAction(
        action_index=1,
        action_kind="pixel_verify",
        transport="os_hardware",
        target="Download indicator",
        timestamp_utc=_TS,
        read_only=False,
    )
    receipt = verify_parallel_chrome_canon_compliance([hw_with_ro, ro_with_hw])
    assert receipt.compliant is False
    mismatches = [v for v in receipt.violations if v.code == VIOLATION_READ_ONLY_MUTATION_MISMATCH]
    assert {v.action_index for v in mismatches} == {0, 1}


def test_sha384_round_trip_and_mismatch_detection() -> None:
    trace = _valid_mixed_trace()
    digest = compute_parallel_chrome_trace_sha384(trace)

    ok_receipt = verify_parallel_chrome_canon_compliance(trace, expected_sha384=digest)
    assert ok_receipt.compliant is True

    wrong_digest = "0" * SHA384_HEX_LEN
    bad_receipt = verify_parallel_chrome_canon_compliance(trace, expected_sha384=wrong_digest)
    assert bad_receipt.compliant is False
    assert any(v.code == VIOLATION_DIGEST_MISMATCH for v in bad_receipt.violations)

    malformed_receipt = verify_parallel_chrome_canon_compliance(trace, expected_sha384="not-hex")
    assert malformed_receipt.compliant is False
    assert any(v.code == VIOLATION_DIGEST_MISMATCH for v in malformed_receipt.violations)


def test_invalid_indices_timestamps_and_empty_trace() -> None:
    empty_receipt = verify_parallel_chrome_canon_compliance([], require_non_empty=True)
    assert empty_receipt.compliant is False
    assert any(v.code == VIOLATION_EMPTY_TRACE for v in empty_receipt.violations)

    bad_trace = [
        ParallelChromeAction(
            action_index=0,
            action_kind="hardware_click",
            transport="os_hardware",
            target="First",
            timestamp_utc="2027-01-01T12:00:00+02:00",
        ),
        ParallelChromeAction(
            action_index=0,
            action_kind="hardware_click",
            transport="os_hardware",
            target="Duplicate",
            timestamp_utc=_TS,
        ),
        ParallelChromeAction(
            action_index=5,
            action_kind="hardware_click",
            transport="os_hardware",
            target="Gap",
            timestamp_utc=_TS,
        ),
    ]
    receipt = verify_parallel_chrome_canon_compliance(bad_trace)
    assert receipt.compliant is False
    assert any(v.code == VIOLATION_INVALID_TIMESTAMP and v.action_index == 0 for v in receipt.violations)
    assert any(v.code == VIOLATION_INVALID_ACTION_INDEX and v.action_index == 0 for v in receipt.violations)
    assert any(v.code == VIOLATION_INVALID_ACTION_INDEX and v.action_index == 5 for v in receipt.violations)


def test_installer_plan_integration_and_tamper_detection() -> None:
    assets = [
        CC0AssetSpec(
            asset_id="tex-1",
            title="Stone Texture",
            source_url="https://example.org/cc0/stone",
            tab_group_name="textures",
        ),
        CC0AssetSpec(
            asset_id="snd-1",
            title="Rain Loop",
            source_url="https://example.org/cc0/rain",
            tab_group_name="audio",
        ),
    ]
    plan = build_parallel_chrome_cc0_plan(assets)
    r1 = verify_plan_canon_law1(plan, require_non_empty=True)
    r2 = verify_plan_canon_law1(plan, require_non_empty=True, expected_sha384=r1.sha384_digest)

    assert r1.compliant is True
    assert r1.violations == ()
    assert len(r1.sha384_digest) == SHA384_HEX_LEN
    assert r2.compliant is True
    assert r2.sha384_digest == r1.sha384_digest

    bad_digest_receipt = verify_plan_canon_law1(plan, expected_sha384="a" * SHA384_HEX_LEN)
    assert bad_digest_receipt.compliant is False
    assert any(v.code == VIOLATION_DIGEST_MISMATCH for v in bad_digest_receipt.violations)

    for bypass in ("curl", "urllib", "Runtime.evaluate"):
        tampered_step = HardwareActionStep(
            step_id="tampered-step",
            action_kind="hardware_click",
            target_description=f"Download via {bypass}",
            tab_group_name="textures",
        )
        first_lane = plan.lanes[0]
        tampered_lane = replace(first_lane, steps=(*first_lane.steps, tampered_step))
        tampered_plan = replace(plan, lanes=(tampered_lane, *plan.lanes[1:]))
        tampered_receipt = verify_plan_canon_law1(tampered_plan)
        assert tampered_receipt.compliant is False
        assert tampered_receipt.violations
