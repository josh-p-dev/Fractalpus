"""Cross-module behavioral, parity, scaling, and latency tests for seat_pressure_s0 and lease_reap_s0."""

from __future__ import annotations

import time

from fractalpus.desktop_pool.native_lease_reap_bridge import (
    ENGINE_NAME as LEASE_ENGINE_NAME,
)
from fractalpus.desktop_pool.native_lease_reap_bridge import (
    find_lease_reap_binary,
    reap_leases,
    reap_leases_python,
)
from fractalpus.desktop_pool.native_seat_pressure_bridge import (
    ENGINE_NAME as SEAT_ENGINE_NAME,
)
from fractalpus.desktop_pool.native_seat_pressure_bridge import (
    evaluate_seat_pressure,
    evaluate_seat_pressure_python,
    find_seat_pressure_binary,
)


def _pressure_sequence() -> list[tuple[str, dict[str, object], str, str]]:
    """Return ordered (label, kwargs, expected_decision, expected_reason) transitions."""
    return [
        (
            "healthy_initial",
            {"requested_seats": 10, "ram_used_pct": 35.0, "cpu_used_pct": 25.0},
            "admit",
            "healthy",
        ),
        (
            "ram_throttle",
            {"requested_seats": 10, "ram_used_pct": 88.0, "cpu_used_pct": 30.0},
            "throttle",
            "ram_pressure",
        ),
        (
            "cpu_throttle",
            {"requested_seats": 10, "ram_used_pct": 40.0, "cpu_used_pct": 90.0},
            "throttle",
            "cpu_pressure",
        ),
        (
            "ram_and_cpu_throttle",
            {"requested_seats": 10, "ram_used_pct": 88.0, "cpu_used_pct": 90.0},
            "throttle",
            "ram_and_cpu_pressure",
        ),
        (
            "critical_pressure",
            {"requested_seats": 10, "ram_used_pct": 95.0, "cpu_used_pct": 95.0},
            "throttle",
            "ram_and_cpu_pressure",
        ),
        (
            "rate_limited_429_backoff",
            {
                "requested_seats": 10,
                "ram_used_pct": 25.0,
                "cpu_used_pct": 20.0,
                "retry_after_ms": 1500,
                "rate_limited": True,
            },
            "backoff",
            "rate_limited_429",
        ),
        (
            "recovered_healthy",
            {"requested_seats": 10, "ram_used_pct": 30.0, "cpu_used_pct": 20.0},
            "admit",
            "healthy",
        ),
    ]


def test_seat_pressure_backpressure_transitions_and_optional_native_parity() -> None:
    binary = find_seat_pressure_binary()

    for label, kwargs, expected_decision, expected_reason in _pressure_sequence():
        py_res = evaluate_seat_pressure_python(**kwargs)  # type: ignore[arg-type]
        assert py_res["ok"] is True, label
        assert py_res["engine"] == SEAT_ENGINE_NAME, label
        assert py_res["decision"] == expected_decision, label
        assert py_res["reason"] == expected_reason, label

        if label in ("healthy_initial", "recovered_healthy"):
            assert py_res["admitted_seats"] == 10, label
            assert py_res["recommended_delay_ms"] == 0, label
        elif label == "critical_pressure":
            assert py_res["admitted_seats"] == 0, label
            assert py_res["recommended_delay_ms"] > 0, label
        elif label == "rate_limited_429_backoff":
            assert py_res["admitted_seats"] == 0, label
            assert py_res["recommended_delay_ms"] == 1500, label
        else:
            assert py_res["recommended_delay_ms"] > 0, label

        if binary is not None:
            native_res = evaluate_seat_pressure(binary_path=binary, **kwargs)  # type: ignore[arg-type]
            for key in (
                "ok",
                "engine",
                "decision",
                "reason",
                "requested_seats",
                "admitted_seats",
            ):
                assert native_res[key] == py_res[key], f"{label}:{key}"


def test_lease_reap_ttl_boundary_precedence_and_empty_batch() -> None:
    now_ms = 5000

    empty_resp = reap_leases_python(now_ms=now_ms, leases=[])
    assert empty_resp["ok"] is True
    assert empty_resp["engine"] == LEASE_ENGINE_NAME
    assert empty_resp["keep_count"] == 0
    assert empty_resp["reap_count"] == 0
    assert empty_resp["keep"] == []
    assert empty_resp["reap"] == []

    leases: list[dict[str, object]] = [
        # Precedence 1: already_released beats dead_pid and ttl_expired
        {
            "lease_id": "prec-released-all",
            "holder_cid": "cid-1",
            "pid": 1001,
            "expires_at_ms": now_ms - 100,
            "status": "released",
            "pid_alive": False,
        },
        # Precedence 2: dead_pid beats ttl_expired
        {
            "lease_id": "prec-dead-and-expired",
            "holder_cid": "cid-2",
            "pid": 1002,
            "expires_at_ms": now_ms - 100,
            "status": "active",
            "pid_alive": False,
        },
        # Precedence 3: exact TTL boundary (expires_at_ms == now_ms) is expired
        {
            "lease_id": "ttl-exact-boundary",
            "holder_cid": "cid-3",
            "pid": 1003,
            "expires_at_ms": now_ms,
            "status": "active",
            "pid_alive": True,
        },
        # Precedence 4: active when status active, pid alive, expires_at_ms > now_ms
        {
            "lease_id": "ttl-one-ms-future",
            "holder_cid": "cid-4",
            "pid": 1004,
            "expires_at_ms": now_ms + 1,
            "status": "active",
            "pid_alive": True,
        },
    ]

    py_resp = reap_leases_python(now_ms=now_ms, leases=leases)
    assert py_resp["ok"] is True
    assert py_resp["engine"] == LEASE_ENGINE_NAME
    assert py_resp["keep_count"] == 1
    assert py_resp["reap_count"] == 3
    assert [item["lease_id"] for item in py_resp["keep"]] == ["ttl-one-ms-future"]
    assert py_resp["keep"][0]["reason"] == "active"

    reasons = {item["lease_id"]: item["reason"] for item in py_resp["reap"]}
    assert reasons == {
        "prec-released-all": "already_released",
        "prec-dead-and-expired": "dead_pid",
        "ttl-exact-boundary": "ttl_expired",
    }

    binary = find_lease_reap_binary()
    if binary is not None:
        native_empty = reap_leases(now_ms, [], binary_path=binary)
        assert native_empty["ok"] is True
        assert native_empty["keep_count"] == 0
        assert native_empty["reap_count"] == 0

        native_resp = reap_leases(now_ms, leases, binary_path=binary)
        assert native_resp["ok"] is True
        assert native_resp["reap_count"] == py_resp["reap_count"]
        assert native_resp["keep_count"] == py_resp["keep_count"]
        assert native_resp["reap"] == py_resp["reap"]
        assert native_resp["keep"] == py_resp["keep"]


def test_zero_invented_caps_high_volume() -> None:
    seat_res = evaluate_seat_pressure_python(
        requested_seats=100_000,
        ram_used_pct=20.0,
        cpu_used_pct=15.0,
    )
    assert seat_res["ok"] is True
    assert seat_res["decision"] == "admit"
    assert seat_res["admitted_seats"] == 100_000

    now_ms = 20_000
    leases: list[dict[str, object]] = [
        {
            "lease_id": f"lease-{idx}",
            "holder_cid": f"cid-{idx}",
            "pid": 3000 + idx,
            "expires_at_ms": now_ms + 5000 if idx % 2 == 0 else now_ms - 1,
            "status": "active",
            "pid_alive": True,
        }
        for idx in range(1_000)
    ]

    reap_res = reap_leases_python(now_ms=now_ms, leases=leases)
    assert reap_res["ok"] is True
    assert reap_res["keep_count"] == 500
    assert reap_res["reap_count"] == 500
    assert len(reap_res["keep"]) + len(reap_res["reap"]) == 1_000


def test_latency_sanity_thresholds() -> None:
    t0 = time.perf_counter()
    seat_res = evaluate_seat_pressure_python(
        requested_seats=100,
        ram_used_pct=40.0,
        cpu_used_pct=30.0,
    )
    seat_elapsed = time.perf_counter() - t0
    assert seat_res["ok"] is True
    assert seat_elapsed < 2.0

    now_ms = 30_000
    leases: list[dict[str, object]] = [
        {
            "lease_id": f"lat-lease-{idx}",
            "holder_cid": f"lat-cid-{idx}",
            "pid": 4000 + idx,
            "expires_at_ms": now_ms + 1000 if idx % 3 == 0 else now_ms,
            "status": "active",
            "pid_alive": True,
        }
        for idx in range(1_000)
    ]
    t1 = time.perf_counter()
    reap_res = reap_leases_python(now_ms=now_ms, leases=leases)
    reap_elapsed = time.perf_counter() - t1
    assert reap_res["ok"] is True
    assert reap_elapsed < 2.0
