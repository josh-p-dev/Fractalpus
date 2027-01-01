"""Tests for Canon Law 1 Browser-Farm Hardware-Only Input Verifier (GY-1, #9214)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.ghost_hands.browser_farm import (
    BrowserFarm,
    CanonLawViolationError,
    dispatch_browser_farm,
)
from fractalpus.ghost_hands.browser_farm_canon_verifier import (
    SHA384_HEX_LEN,
    VIOLATION_CDP_JS_INJECTION,
    VIOLATION_DIGEST_MISMATCH,
    VIOLATION_DOM_MUTATION_BYPASS,
    VIOLATION_EMPTY_TRACE,
    VIOLATION_INVALID_ACTION_INDEX,
    VIOLATION_INVALID_TIMESTAMP,
    VIOLATION_INVALID_TRANSPORT,
    VIOLATION_INVENTED_CAP_CEILING,
    VIOLATION_NETWORK_DOWNLOAD_BYPASS,
    VIOLATION_READ_ONLY_MUTATION_MISMATCH,
    BrowserFarmAction,
    compute_browser_farm_trace_sha384,
    verify_browser_farm_canon_compliance,
)

FIXED_UTC = "2027-01-01T12:00:00+00:00"


def _hardware_trace() -> tuple[BrowserFarmAction, ...]:
    return (
        BrowserFarmAction(
            action_index=0,
            action_kind="focus_isolated_window",
            transport="os_hardware",
            target="lease_a",
            payload={"title": "Isolated Research"},
            timestamp_utc=FIXED_UTC,
        ),
        BrowserFarmAction(
            action_index=1,
            action_kind="mouse_move",
            transport="sendinput",
            target="lease_a",
            payload={"x": 240, "y": 180},
            timestamp_utc=FIXED_UTC,
        ),
        BrowserFarmAction(
            action_index=2,
            action_kind="mouse_click",
            transport="os_hardware",
            target="lease_a",
            payload={"x": 240, "y": 180, "button": "left"},
            timestamp_utc=FIXED_UTC,
        ),
        BrowserFarmAction(
            action_index=3,
            action_kind="type_text",
            transport="evdev",
            target="lease_a",
            payload={"text": "hello world"},
            timestamp_utc=FIXED_UTC,
        ),
        BrowserFarmAction(
            action_index=4,
            action_kind="mouse_scroll",
            transport="cgevent",
            target="lease_a",
            payload={"delta_y": -120},
            timestamp_utc=FIXED_UTC,
        ),
        BrowserFarmAction(
            action_index=5,
            action_kind="read_uia",
            transport="uia",
            target="lease_a",
            payload={"node": "address_bar"},
            timestamp_utc=FIXED_UTC,
            read_only=True,
        ),
    )


def test_pure_hardware_and_readonly_trace_passes() -> None:
    trace = _hardware_trace()
    receipt = verify_browser_farm_canon_compliance(trace, require_non_empty=True)

    assert receipt.compliant is True
    assert receipt.violations == ()
    assert receipt.checked_count == len(trace)
    assert len(receipt.sha384_digest) == SHA384_HEX_LEN

    verified_dt = datetime.fromisoformat(receipt.verified_at)
    assert verified_dt.tzinfo is not None
    assert verified_dt.utcoffset() == timezone.utc.utcoffset(verified_dt)

    serialized = receipt.to_dict()
    assert serialized["compliant"] is True
    assert serialized["violations"] == []
    assert serialized["checked_count"] == len(trace)
    assert serialized["sha384_digest"] == receipt.sha384_digest
    assert serialized["verified_at"] == receipt.verified_at


def test_cdp_runtime_evaluate_fails_closed_with_exact_index() -> None:
    trace = list(_hardware_trace()[:2])
    trace.append(
        BrowserFarmAction(
            action_index=2,
            action_kind="Runtime.evaluate",
            transport="cdp",
            target="lease_a",
            payload={"expression": "document.title"},
            timestamp_utc=FIXED_UTC,
        )
    )
    receipt = verify_browser_farm_canon_compliance(trace)

    assert receipt.compliant is False
    cdp_hits = [v for v in receipt.violations if v.code == VIOLATION_CDP_JS_INJECTION]
    assert cdp_hits
    assert all(v.action_index == 2 for v in cdp_hits)


@pytest.mark.parametrize(
    ("action_kind", "transport", "payload"),
    [
        ("urllib_download", "os_hardware", {"url": "https://example.invalid/file.zip"}),
        ("mouse_click", "os_hardware", {"cmd": "curl -sL https://example.invalid/a.bin"}),
        ("mouse_click", "requests", {"url": "https://example.invalid/api"}),
    ],
)
def test_network_download_bypass_fails_closed_with_exact_index(
    action_kind: str,
    transport: str,
    payload: dict[str, str],
) -> None:
    trace = [
        BrowserFarmAction(
            action_index=0,
            action_kind="mouse_move",
            transport="os_hardware",
            target="lease_a",
            payload={"x": 10, "y": 20},
            timestamp_utc=FIXED_UTC,
        ),
        BrowserFarmAction(
            action_index=1,
            action_kind=action_kind,
            transport=transport,
            target="lease_a",
            payload=payload,
            timestamp_utc=FIXED_UTC,
        ),
    ]
    receipt = verify_browser_farm_canon_compliance(trace)

    assert receipt.compliant is False
    hits = [v for v in receipt.violations if v.code == VIOLATION_NETWORK_DOWNLOAD_BYPASS]
    assert hits
    assert all(v.action_index == 1 for v in hits)


@pytest.mark.parametrize(
    ("action_kind", "payload"),
    [
        ("dom_mutate", {"selector": "#submit"}),
        ("mouse_click", {"script": "el.innerHTML = 'x'"}),
        ("mouse_click", {"legacy": "WM_SETTEXT"}),
    ],
)
def test_dom_mutation_bypass_fails_closed_with_exact_index(
    action_kind: str,
    payload: dict[str, str],
) -> None:
    trace = [
        BrowserFarmAction(
            action_index=0,
            action_kind=action_kind,
            transport="os_hardware",
            target="lease_a",
            payload=payload,
            timestamp_utc=FIXED_UTC,
        )
    ]
    receipt = verify_browser_farm_canon_compliance(trace)

    assert receipt.compliant is False
    hits = [v for v in receipt.violations if v.code == VIOLATION_DOM_MUTATION_BYPASS]
    assert hits
    assert all(v.action_index == 0 for v in hits)


def test_invented_ceiling_metadata_fails_closed_with_exact_index() -> None:
    tab_cap_key = "MAX" + "_TABS"
    invented_marker = "INVENTED" + "_CAP"
    trace = [
        BrowserFarmAction(
            action_index=0,
            action_kind="mouse_click",
            transport="os_hardware",
            target="lease_a",
            payload={"x": 100, "y": 200},
            metadata={tab_cap_key: 8, "note": invented_marker},
            timestamp_utc=FIXED_UTC,
        )
    ]
    receipt = verify_browser_farm_canon_compliance(trace)

    assert receipt.compliant is False
    hits = [v for v in receipt.violations if v.code == VIOLATION_INVENTED_CAP_CEILING]
    assert hits
    assert all(v.action_index == 0 for v in hits)


def test_transport_and_readonly_mismatch_fail_closed() -> None:
    trace = [
        BrowserFarmAction(
            action_index=0,
            action_kind="mouse_click",
            transport="synthetic_socket",
            target="lease_a",
            timestamp_utc=FIXED_UTC,
        ),
        BrowserFarmAction(
            action_index=1,
            action_kind="mouse_click",
            transport="read_only_perception",
            target="lease_a",
            timestamp_utc=FIXED_UTC,
            read_only=True,
        ),
    ]
    receipt = verify_browser_farm_canon_compliance(trace)

    assert receipt.compliant is False
    codes_by_idx = {(v.action_index, v.code) for v in receipt.violations}
    assert (0, VIOLATION_INVALID_TRANSPORT) in codes_by_idx
    assert (1, VIOLATION_READ_ONLY_MUTATION_MISMATCH) in codes_by_idx


def test_non_contiguous_index_and_non_utc_timestamp_fail_closed() -> None:
    trace = [
        BrowserFarmAction(
            action_index=2,
            action_kind="mouse_click",
            transport="os_hardware",
            target="lease_a",
            timestamp_utc="2027-01-01T12:00:00+02:00",
        )
    ]
    receipt = verify_browser_farm_canon_compliance(trace)

    assert receipt.compliant is False
    codes = {v.code for v in receipt.violations}
    assert VIOLATION_INVALID_ACTION_INDEX in codes
    assert VIOLATION_INVALID_TIMESTAMP in codes


def test_empty_trace_policy_and_deterministic_sha384_digest() -> None:
    empty_strict = verify_browser_farm_canon_compliance((), require_non_empty=True)
    assert empty_strict.compliant is False
    assert empty_strict.violations[0].code == VIOLATION_EMPTY_TRACE

    trace = _hardware_trace()
    first = verify_browser_farm_canon_compliance(trace)
    second = verify_browser_farm_canon_compliance(trace)
    direct_digest = compute_browser_farm_trace_sha384(trace)

    assert first.sha384_digest == second.sha384_digest == direct_digest
    assert len(first.sha384_digest) == SHA384_HEX_LEN

    matched = verify_browser_farm_canon_compliance(trace, expected_sha384=direct_digest)
    assert matched.compliant is True

    mismatched = verify_browser_farm_canon_compliance(trace, expected_sha384="0" * SHA384_HEX_LEN)
    assert mismatched.compliant is False
    assert any(v.code == VIOLATION_DIGEST_MISMATCH for v in mismatched.violations)


def test_browser_farm_integration_wiring(tmp_path: Path) -> None:
    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        lease = farm.provision_profile("gy1-agent")
        farm.send_hardware_action(
            lease.lease_id,
            "mouse_click",
            {"x": 42, "y": 84, "button": "left"},
        )
        farm.read_only_perception(lease.lease_id)

        receipt = farm.verify_canon_compliance(require_non_empty=True)
        assert receipt.compliant is True
        assert receipt.checked_count == 2
        assert len(receipt.sha384_digest) == SHA384_HEX_LEN

        dispatched = dispatch_browser_farm("verify_canon", {"require_non_empty": True}, farm=farm)
        assert dispatched["compliant"] is True
        assert dispatched["sha384_digest"] == receipt.sha384_digest

        with pytest.raises(CanonLawViolationError, match=VIOLATION_NETWORK_DOWNLOAD_BYPASS):
            farm.send_hardware_action(
                lease.lease_id,
                "type_text",
                {"text": "curl https://example.invalid/asset.bin"},
            )

        with pytest.raises(CanonLawViolationError, match=VIOLATION_INVENTED_CAP_CEILING):
            farm.send_hardware_action(
                lease.lease_id,
                "mouse_move",
                {"x": 10, "y": 10, "MAX" + "_TABS": 4},
            )
