"""Behavioral tests for HG-1 (#9270) HDesk Lease-Bridge Canon Law 1 Verifier."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.hdesk_lease_canon_verifier import (
    HDeskLeaseRecord,
    HDeskLeaseRegistry,
    detect_banned_bypass_markers,
    verify_hdesk_lease_canon_invariants,
)
from fractalpus.ghost_hands.native_hdesk_lease_bridge import (
    classify_hdesk_lease,
    find_hdesk_lease_binary,
    self_test,
    validate_hdesk_leases,
    validate_hdesk_leases_python,
    verify_hdesk_leases_with_canon,
)

NOW_MS = 1_700_000_000_000


def test_clean_perception_and_hardware_ops_compliant() -> None:
    events = [
        HDeskLeaseRecord(
            event_type="acquire",
            lease_id="lease-1",
            holder_cid="cid-a",
            desktop_name="FractalDesk_01",
            window_station="WinSta0",
            isolated=True,
            expires_at_ms=NOW_MS + 60_000,
            operation_kind="uia_inspect",
            detail="read-only accessibility snapshot",
        ),
        HDeskLeaseRecord(
            event_type="hardware_write",
            lease_id="lease-1",
            holder_cid="cid-a",
            desktop_name="FractalDesk_01",
            operation_kind="mouse_click",
            detail="genuine OS hardware click",
        ),
        HDeskLeaseRecord(
            event_type="release",
            lease_id="lease-1",
        ),
    ]
    receipt = verify_hdesk_lease_canon_invariants(NOW_MS, events)
    assert receipt.compliant is True
    assert receipt.violations == ()
    assert receipt.perception_ops == 1
    assert receipt.hardware_mutation_ops == 1
    assert receipt.accepted_count == 1
    assert receipt.released_count == 1
    assert len(receipt.sha384_digest) == 96


@pytest.mark.parametrize(
    "marker",
    [
        "WM_SETTEXT",
        "bpy.ops.mesh",
        "--background",
        "Runtime.evaluate",
        "fluidsynth -ni",
        "-renderproject song.rpp",
        "private osc bypass",
        "cdp_js",
    ],
)
def test_banned_bypass_markers_rejected(marker: str) -> None:
    hits = detect_banned_bypass_markers(marker)
    assert len(hits) >= 1

    receipt = verify_hdesk_lease_canon_invariants(
        NOW_MS,
        [
            {
                "event_type": "acquire",
                "lease_id": "lease-bypass",
                "holder_cid": "cid-x",
                "desktop_name": "FractalDesk_02",
                "isolated": True,
                "expires_at_ms": NOW_MS + 60_000,
                "detail": f"attempted {marker}",
            }
        ],
    )
    assert receipt.compliant is False
    assert any("banned_bypass_marker" in v for v in receipt.violations)


def test_lease_conflict_rejection() -> None:
    events = [
        # Non-isolated default desktop
        {
            "event_type": "acquire",
            "lease_id": "l-default",
            "holder_cid": "cid-1",
            "desktop_name": "Default",
            "isolated": True,
            "expires_at_ms": NOW_MS + 60_000,
        },
        # Expired TTL
        {
            "event_type": "acquire",
            "lease_id": "l-expired",
            "holder_cid": "cid-1",
            "desktop_name": "FractalDesk_Exp",
            "isolated": True,
            "expires_at_ms": NOW_MS - 1,
        },
        # Valid acquire
        {
            "event_type": "acquire",
            "lease_id": "l-ok",
            "holder_cid": "cid-1",
            "desktop_name": "FractalDesk_A",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": NOW_MS + 60_000,
        },
        # Conflicting holder on same desktop/window_station
        {
            "event_type": "acquire",
            "lease_id": "l-conflict",
            "holder_cid": "cid-2",
            "desktop_name": "FractalDesk_A",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": NOW_MS + 60_000,
        },
    ]
    receipt = verify_hdesk_lease_canon_invariants(NOW_MS, events)
    assert receipt.compliant is False
    assert receipt.accepted_count == 1
    assert receipt.rejected_count == 3
    assert receipt.reclaimed_expired_count == 1
    assert any("non_isolated_default_desktop" in v for v in receipt.violations)
    assert any("ttl_expired" in v for v in receipt.violations)
    assert any("conflicting_holder_cid" in v for v in receipt.violations)


def test_deterministic_release_semantics() -> None:
    reg = HDeskLeaseRegistry()
    lease_a = HDeskLeaseRecord(
        lease_id="l-1",
        holder_cid="cid-1",
        desktop_name="FractalDesk_R",
        window_station="WinSta0",
        isolated=True,
        expires_at_ms=NOW_MS + 10_000,
    )
    ok, reason = reg.acquire(lease_a, NOW_MS)
    assert ok is True
    assert reason == "isolated_valid"

    # Unknown release
    ok, reason = reg.release("nonexistent", NOW_MS)
    assert ok is False
    assert reason == "unknown_lease"

    # Active release frees desktop
    ok, reason = reg.release("l-1", NOW_MS)
    assert ok is True
    assert reason == "released"

    # Double release reported cleanly
    ok, reason = reg.release("l-1", NOW_MS)
    assert ok is False
    assert reason == "already_released"

    # Re-acquire by a different holder now succeeds
    lease_b = HDeskLeaseRecord(
        lease_id="l-2",
        holder_cid="cid-2",
        desktop_name="FractalDesk_R",
        window_station="WinSta0",
        isolated=True,
        expires_at_ms=NOW_MS + 20_000,
    )
    ok, reason = reg.acquire(lease_b, NOW_MS)
    assert ok is True
    assert reason == "isolated_valid"

    # Expired release is reclaimed deterministically
    ok, reason = reg.release("l-2", NOW_MS + 25_000)
    assert ok is False
    assert reason == "ttl_expired_reclaimed"
    assert reg.reclaimed_expired_count == 1
    assert reg.active_leases() == []


def test_sha384_digest_determinism() -> None:
    trace = [
        {
            "event_type": "acquire",
            "lease_id": "l-det",
            "holder_cid": "cid-1",
            "desktop_name": "FractalDesk_Det",
            "isolated": True,
            "expires_at_ms": NOW_MS + 60_000,
        }
    ]
    r1 = verify_hdesk_lease_canon_invariants(NOW_MS, trace)
    r2 = verify_hdesk_lease_canon_invariants(NOW_MS, trace)
    assert r1.sha384_digest == r2.sha384_digest
    assert len(r1.sha384_digest) == 96

    r3 = verify_hdesk_lease_canon_invariants(
        NOW_MS,
        [{**trace[0], "lease_id": "l-det-2"}],
    )
    assert r1.sha384_digest != r3.sha384_digest


def test_native_bridge_backward_compat_and_canon_hook() -> None:
    assert callable(find_hdesk_lease_binary)
    assert classify_hdesk_lease(
        {"desktop_name": "FractalDesk_1", "isolated": True, "expires_at_ms": NOW_MS + 1000},
        NOW_MS,
    ) == "isolated_valid"
    assert self_test(force_python=True)["ok"] is True

    leases = [
        {
            "lease_id": "l-bridge-1",
            "holder_cid": "cid-1",
            "desktop_name": "FractalDesk_Bridge",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": NOW_MS + 60_000,
        }
    ]
    py_res = validate_hdesk_leases_python(NOW_MS, leases)
    assert py_res["accepted_count"] == 1
    v_res = validate_hdesk_leases(NOW_MS, leases, force_python=True)
    assert v_res["accepted_count"] == 1

    hook_res = verify_hdesk_leases_with_canon(NOW_MS, leases, force_python=True)
    assert hook_res["accepted_count"] == 1
    assert hook_res["canon_receipt"]["compliant"] is True
    assert len(hook_res["canon_receipt"]["sha384_digest"]) == 96
