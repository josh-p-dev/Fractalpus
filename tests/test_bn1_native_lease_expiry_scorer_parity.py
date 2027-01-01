"""Parity tests for BN-1 #8191 Pure-Blood S0 lease expiry & contention scorer."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fractalpus.bus.lease_broker_bridge import (
    resolve_lease_broker_s0_binary,
    score_lease_expiry,
)


def _sample_leases() -> list[dict]:
    return [
        {
            "holder_cid": "holder-healthy",
            "lease_id": "L-1",
            "acquired_at_ms": 1000,
            "ttl_ms": 10000,
            "priority": 5,
            "contender_count": 0,
        },
        {
            "holder_cid": "holder-soon",
            "lease_id": "L-2",
            "acquired_at_ms": 1000,
            "ttl_ms": 4000,
            "priority": 10,
            "contender_count": 2,
        },
        {
            "holder_cid": "holder-expired",
            "lease_id": "L-3",
            "acquired_at_ms": 1000,
            "ttl_ms": 2000,
            "priority": 1,
            "contender_count": 3,
        },
    ]


def test_python_fallback_expiry_and_contention_scores(monkeypatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    res = score_lease_expiry(
        now_ms=4000,
        leases=_sample_leases(),
        warn_window_ms=1500,
    )
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["engine"] == "lease_broker_s0"
    assert res["used_native"] is False
    assert res["fallback_reason"] == "native_disabled"
    assert res["total_count"] == 3
    assert res["expired_count"] == 1
    assert res["expiring_soon_count"] == 1

    by_id = {row["lease_id"]: row for row in res["scores"]}
    assert by_id["L-1"]["status"] == "healthy"
    assert by_id["L-1"]["expired"] is False
    assert by_id["L-1"]["remaining_ms"] == 7000
    assert by_id["L-1"]["expiry_ratio_bp"] == 3000
    assert by_id["L-1"]["contention_score"] == 150

    assert by_id["L-2"]["status"] == "expiring_soon"
    assert by_id["L-2"]["expired"] is False
    assert by_id["L-2"]["remaining_ms"] == 1000
    assert by_id["L-2"]["expiry_ratio_bp"] == 7500
    assert by_id["L-2"]["contention_score"] == 2 * 250 + 375

    assert by_id["L-3"]["status"] == "expired"
    assert by_id["L-3"]["expired"] is True
    assert by_id["L-3"]["remaining_ms"] == 0
    assert by_id["L-3"]["expiry_ratio_bp"] == 10000
    assert by_id["L-3"]["contention_score"] == 3 * 250 + 500 + 100
    assert res["max_contention_score"] == by_id["L-3"]["contention_score"]


def test_empty_leases_and_zero_ttl_edge_cases() -> None:
    res_empty = score_lease_expiry(now_ms=100, leases=[], use_native=False)
    assert res_empty["ok"] is True
    assert res_empty["total_count"] == 0
    assert res_empty["expired_count"] == 0
    assert res_empty["expiring_soon_count"] == 0
    assert res_empty["max_contention_score"] == 0
    assert res_empty["scores"] == []

    res_zero_ttl = score_lease_expiry(
        now_ms=1000,
        leases=[{"holder_cid": "z", "acquired_at_ms": 1000, "ttl_ms": 0}],
        use_native=False,
    )
    assert res_zero_ttl["ok"] is True
    assert res_zero_ttl["expired_count"] == 1
    assert res_zero_ttl["scores"][0]["expiry_ratio_bp"] == 10000
    assert res_zero_ttl["scores"][0]["status"] == "expired"


def test_invalid_inputs_fail_closed() -> None:
    assert score_lease_expiry(now_ms=-1, leases=[], use_native=False)["ok"] is False
    assert (
        score_lease_expiry(now_ms=0, leases=[], warn_window_ms=-5, use_native=False)["ok"]
        is False
    )
    assert (
        score_lease_expiry(
            now_ms=100,
            leases=[{"holder_cid": "   ", "acquired_at_ms": 0, "ttl_ms": 10}],
            use_native=False,
        )["ok"]
        is False
    )
    assert (
        score_lease_expiry(
            now_ms=100,
            leases=[{"holder_cid": "a", "acquired_at_ms": -1, "ttl_ms": 10}],
            use_native=False,
        )["ok"]
        is False
    )
    assert (
        score_lease_expiry(
            now_ms=100,
            leases=[{"holder_cid": "a", "acquired_at_ms": 0, "ttl_ms": -1}],
            use_native=False,
        )["ok"]
        is False
    )


def test_native_and_python_parity_when_binary_available() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    binary = resolve_lease_broker_s0_binary(repo_root=repo_root)
    if binary is None:
        return
    if os.environ.get("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return

    payload = {
        "now_ms": 4000,
        "warn_window_ms": 1500,
        "leases": _sample_leases(),
    }
    py_res = score_lease_expiry(payload, use_native=False)
    nat_res = score_lease_expiry(payload, binary_path=binary, use_native=True)

    assert nat_res["ok"] is True
    assert nat_res["backend"] == "blood_s0"
    assert nat_res["used_native"] is True
    for key in (
        "now_ms",
        "total_count",
        "expired_count",
        "expiring_soon_count",
        "max_contention_score",
    ):
        assert nat_res[key] == py_res[key], f"mismatch on {key}: {nat_res[key]} vs {py_res[key]}"

    assert json.dumps(nat_res["scores"], sort_keys=True) == json.dumps(
        py_res["scores"], sort_keys=True
    )
