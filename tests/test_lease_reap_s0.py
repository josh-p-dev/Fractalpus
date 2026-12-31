"""Behavioral and native-vs-Python parity tests for lease_reap_s0."""

from __future__ import annotations

import pytest

from fractalpus.desktop_pool.native_lease_reap_bridge import (
    ENGINE_NAME,
    ENGINE_VERSION,
    find_lease_reap_binary,
    reap_leases,
    reap_leases_python,
    self_test,
)


def _sample_leases() -> list[dict[str, object]]:
    return [
        {
            "lease_id": "lease-active",
            "holder_cid": "cid-active",
            "pid": 1001,
            "expires_at_ms": 5000,
            "status": "active",
            "pid_alive": True,
        },
        {
            "lease_id": "lease-expired",
            "holder_cid": "cid-expired",
            "pid": 1002,
            "expires_at_ms": 1000,
            "status": "active",
            "pid_alive": True,
        },
        {
            "lease_id": "lease-dead-pid",
            "holder_cid": "cid-dead",
            "pid": 1003,
            "expires_at_ms": 9000,
            "status": "active",
            "pid_alive": False,
        },
        {
            "lease_id": "lease-released",
            "holder_cid": "cid-released",
            "pid": 1004,
            "expires_at_ms": 9000,
            "status": "released",
            "pid_alive": True,
        },
        {
            "lease_id": "lease-stale",
            "holder_cid": "cid-stale",
            "pid": 1005,
            "expires_at_ms": 9000,
            "status": "stale",
            "pid_alive": False,
        },
    ]


def test_python_fallback_partitions_all_reason_codes() -> None:
    resp = reap_leases_python(now_ms=1000, leases=_sample_leases())

    assert resp["ok"] is True
    assert resp["backend"] == "python_fallback"
    assert resp["engine"] == ENGINE_NAME
    assert resp["now_ms"] == 1000
    assert resp["keep_count"] == 1
    assert resp["reap_count"] == 4

    assert [item["lease_id"] for item in resp["keep"]] == ["lease-active"]
    assert resp["keep"][0]["reason"] == "active"

    reasons = {item["lease_id"]: item["reason"] for item in resp["reap"]}
    assert reasons == {
        "lease-expired": "ttl_expired",
        "lease-dead-pid": "dead_pid",
        "lease-released": "already_released",
        "lease-stale": "already_released",
    }


def test_python_fallback_self_test() -> None:
    resp = self_test(force_python=True)
    assert resp == {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "version": ENGINE_VERSION,
    }


def test_batch_scaling_500_leases_no_caps() -> None:
    now_ms = 10_000
    leases: list[dict[str, object]] = []
    for idx in range(500):
        bucket = idx % 4
        if bucket == 0:
            status, pid_alive, exp = "active", True, now_ms + 5000
        elif bucket == 1:
            status, pid_alive, exp = "active", True, now_ms - 1
        elif bucket == 2:
            status, pid_alive, exp = "active", False, now_ms + 5000
        else:
            status, pid_alive, exp = "released", True, now_ms + 5000
        leases.append(
            {
                "lease_id": f"lease-{idx}",
                "holder_cid": f"cid-{idx}",
                "pid": 2000 + idx,
                "expires_at_ms": exp,
                "status": status,
                "pid_alive": pid_alive,
            }
        )

    resp = reap_leases(now_ms, leases, force_python=True)
    assert resp["ok"] is True
    assert resp["keep_count"] == 125
    assert resp["reap_count"] == 375
    assert len(resp["keep"]) + len(resp["reap"]) == 500


def test_native_vs_python_parity() -> None:
    binary = find_lease_reap_binary()
    if binary is None:
        pytest.skip("lease_reap_s0 native binary not built yet")

    native_st = self_test(binary_path=binary)
    py_st = self_test(force_python=True)
    assert {"ok", "backend", "engine", "version"} <= set(native_st.keys())
    assert {"ok", "backend", "engine", "version"} <= set(py_st.keys())
    assert native_st["ok"] is True
    assert native_st["engine"] == ENGINE_NAME
    assert native_st["version"] == ENGINE_VERSION

    leases = _sample_leases()
    native_resp = reap_leases(1000, leases, binary_path=binary)
    py_resp = reap_leases(1000, leases, force_python=True)

    assert {"ok", "backend", "engine", "now_ms", "reap", "keep", "reap_count", "keep_count"} <= set(
        native_resp.keys()
    )
    assert {"ok", "backend", "engine", "now_ms", "reap", "keep", "reap_count", "keep_count"} <= set(
        py_resp.keys()
    )
    assert native_resp["ok"] is True
    assert native_resp["backend"] == "blood_s0"
    assert native_resp["now_ms"] == py_resp["now_ms"]
    assert native_resp["reap_count"] == py_resp["reap_count"]
    assert native_resp["keep_count"] == py_resp["keep_count"]
    assert native_resp["reap"] == py_resp["reap"]
    assert native_resp["keep"] == py_resp["keep"]


def test_desktop_pool_live_reexport_entrypoint() -> None:
    from fractalpus.desktop_pool import (
        classify_lease_reason as pool_classify,
    )
    from fractalpus.desktop_pool import (
        reap_leases as pool_reap,
    )

    sample = _sample_leases()
    assert pool_classify(sample[0], 1000) == "active"
    assert pool_classify(sample[1], 1000) == "ttl_expired"
    resp = pool_reap(1000, sample, force_python=True)
    assert resp["ok"] is True
    assert resp["keep_count"] == 1
    assert resp["reap_count"] == 4

