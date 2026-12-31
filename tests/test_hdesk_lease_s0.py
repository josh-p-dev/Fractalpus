"""Behavioral and native-vs-Python parity tests for hdesk_lease_s0."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.native_hdesk_lease_bridge import (
    ENGINE_NAME,
    ENGINE_VERSION,
    classify_hdesk_lease,
    find_hdesk_lease_binary,
    self_test,
    validate_hdesk_leases,
    validate_hdesk_leases_python,
)


def _sample_leases() -> list[dict[str, object]]:
    return [
        {
            "lease_id": "h-valid",
            "holder_cid": "cid-1",
            "desktop_name": "fp_desk_alpha",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 5000,
        },
        {
            "lease_id": "h-dup",
            "holder_cid": "cid-2",
            "desktop_name": "fp_desk_alpha",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 5000,
        },
        {
            "lease_id": "h-default",
            "holder_cid": "cid-3",
            "desktop_name": "Default",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 5000,
        },
        {
            "lease_id": "h-not-iso",
            "holder_cid": "cid-4",
            "desktop_name": "fp_desk_beta",
            "window_station": "WinSta0",
            "isolated": False,
            "expires_at_ms": 5000,
        },
        {
            "lease_id": "h-expired",
            "holder_cid": "cid-5",
            "desktop_name": "fp_desk_gamma",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 1000,
        },
    ]


def test_python_fallback_validates_all_reason_codes() -> None:
    resp = validate_hdesk_leases_python(now_ms=1000, leases=_sample_leases())

    assert resp["ok"] is True
    assert resp["backend"] == "python_fallback"
    assert resp["engine"] == ENGINE_NAME
    assert resp["now_ms"] == 1000
    assert resp["accepted_count"] == 1
    assert resp["rejected_count"] == 4

    assert [item["lease_id"] for item in resp["accepted"]] == ["h-valid"]
    assert resp["accepted"][0]["valid"] is True
    assert resp["accepted"][0]["reason"] == "isolated_valid"

    reasons = {item["lease_id"]: item["reason"] for item in resp["rejected"]}
    assert reasons == {
        "h-dup": "duplicate_desktop",
        "h-default": "non_isolated_default_desktop",
        "h-not-iso": "not_isolated",
        "h-expired": "ttl_expired",
    }


def test_classify_empty_and_lowercase_default_desktop() -> None:
    assert (
        classify_hdesk_lease(
            {"desktop_name": "", "isolated": True, "expires_at_ms": 5000},
            1000,
        )
        == "non_isolated_default_desktop"
    )
    assert (
        classify_hdesk_lease(
            {"desktop_name": "default", "isolated": True, "expires_at_ms": 5000},
            1000,
        )
        == "non_isolated_default_desktop"
    )


def test_python_fallback_self_test() -> None:
    resp = self_test(force_python=True)
    assert resp == {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "version": ENGINE_VERSION,
    }


def test_batch_scaling_200_leases_no_caps() -> None:
    now_ms = 10_000
    leases: list[dict[str, object]] = []
    for idx in range(200):
        bucket = idx % 4
        if bucket == 0:
            desk, iso, exp = f"fp_desk_{idx}", True, now_ms + 5000
        elif bucket == 1:
            desk, iso, exp = "Default", True, now_ms + 5000
        elif bucket == 2:
            desk, iso, exp = f"fp_desk_{idx}", False, now_ms + 5000
        else:
            desk, iso, exp = f"fp_desk_{idx}", True, now_ms - 1
        leases.append(
            {
                "lease_id": f"h-{idx}",
                "holder_cid": f"cid-{idx}",
                "desktop_name": desk,
                "window_station": "WinSta0",
                "isolated": iso,
                "expires_at_ms": exp,
            }
        )

    resp = validate_hdesk_leases(now_ms, leases, force_python=True)
    assert resp["ok"] is True
    assert resp["accepted_count"] == 50
    assert resp["rejected_count"] == 150
    assert len(resp["accepted"]) + len(resp["rejected"]) == 200


def test_native_vs_python_parity() -> None:
    binary = find_hdesk_lease_binary()
    if binary is None:
        pytest.skip("hdesk_lease_s0 native binary not built yet")

    native_st = self_test(binary_path=binary)
    py_st = self_test(force_python=True)
    assert {"ok", "backend", "engine", "version"} <= set(native_st.keys())
    assert {"ok", "backend", "engine", "version"} <= set(py_st.keys())
    assert native_st["ok"] is True
    assert native_st["engine"] == ENGINE_NAME
    assert native_st["version"] == ENGINE_VERSION

    leases = _sample_leases()
    native_resp = validate_hdesk_leases(1000, leases, binary_path=binary)
    py_resp = validate_hdesk_leases(1000, leases, force_python=True)

    assert {
        "ok",
        "backend",
        "engine",
        "now_ms",
        "accepted",
        "rejected",
        "accepted_count",
        "rejected_count",
    } <= set(native_resp.keys())
    assert native_resp["ok"] is True
    assert native_resp["backend"] == "blood_s0"
    assert native_resp["now_ms"] == py_resp["now_ms"]
    assert native_resp["accepted_count"] == py_resp["accepted_count"]
    assert native_resp["rejected_count"] == py_resp["rejected_count"]
    assert native_resp["accepted"] == py_resp["accepted"]
    assert native_resp["rejected"] == py_resp["rejected"]


def test_ghost_hands_live_reexport_entrypoint() -> None:
    from fractalpus.ghost_hands import (
        classify_hdesk_lease as gh_classify,
    )
    from fractalpus.ghost_hands import (
        validate_hdesk_leases as gh_validate,
    )

    sample = _sample_leases()
    assert gh_classify(sample[0], 1000) == "isolated_valid"
    assert gh_classify(sample[2], 1000) == "non_isolated_default_desktop"
    resp = gh_validate(1000, sample, force_python=True)
    assert resp["ok"] is True
    assert resp["accepted_count"] == 1
    assert resp["rejected_count"] == 4


def test_seat_runtime_dispatch_validate_hdesk_leases() -> None:
    from fractalpus.ghost_hands.seat_runtime import dispatch_seat_runtime

    sample = _sample_leases()
    resp = dispatch_seat_runtime(
        "validate-hdesk-leases",
        now_ms=1000,
        leases=sample,
        force_python=True,
    )
    assert resp["ok"] is True
    assert resp["engine"] == ENGINE_NAME
    assert resp["accepted_count"] == 1
    assert resp["rejected_count"] == 4


