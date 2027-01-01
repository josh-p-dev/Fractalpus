"""Tests for GZ-2 bus directory session-pool failover & stale-endpoint eviction verifier."""
from __future__ import annotations

import inspect

import pytest

from fractalpus.bus_cells import directory_pool_failover_verifier as mod
from fractalpus.bus_cells.directory_pool_failover_verifier import (
    INVALID_POOL_INPUT,
    LEASE_FENCE_CONFLICT,
    QUORUM_UNAVAILABLE,
    ROTATION_SEQ_REGRESSION,
    SPLIT_BRAIN_DETECTED,
    verify_session_pool_failover,
)

TS = "2027-01-01T15:00:00+00:00"


def _ep(
    role_key: str,
    lease_cid: str,
    rotation_seq: int,
    *,
    status: str = "active",
    endpoint_id: str | None = None,
    fenced_at_utc: str = TS,
) -> dict[str, object]:
    return {
        "endpoint_id": endpoint_id or f"{role_key}:{lease_cid}",
        "role_key": role_key,
        "lease_cid": lease_cid,
        "rotation_seq": rotation_seq,
        "status": status,
        "fenced_at_utc": fenced_at_utc,
    }


def test_zero_drop_failover_and_stale_eviction() -> None:
    snap0 = [
        _ep("pool-a", "cid-1", 1, status="active"),
        _ep("pool-b", "cid-2", 1, status="active"),
        _ep("pool-c", "cid-3", 1, status="active"),
    ]
    snap1 = [
        _ep("pool-a", "cid-1", 1, status="dead"),
        _ep("pool-b", "cid-2", 2, status="active"),
        _ep("pool-c", "cid-3", 2, status="active"),
    ]
    messages = [f"msg-{i}" for i in range(12)]
    result = verify_session_pool_failover(
        [snap0, snap1],
        pool_id="gz2-pool",
        messages=messages,
        quorum_required=2,
        verified_at_utc=TS,
    )
    assert result.ok is True
    assert result.error_code == ""
    assert result.delivered_messages == 12
    assert result.dropped_messages == 0
    assert result.routed_to_quarantined == 0
    assert len(result.healthy_endpoints) == 2
    assert any(q.endpoint_id == "pool-a:cid-1" for q in result.quarantined_endpoints)
    assert "pool-a:cid-1" not in set(result.routing_table.values())
    assert len(result.receipt.digest_sha384) == 96


def test_dynamic_pool_size_without_invented_cap() -> None:
    large_pool = [_ep(f"node-{i}", f"cid-{i}", 1) for i in range(150)]
    messages = [f"m-{i}" for i in range(300)]
    result = verify_session_pool_failover(
        [large_pool],
        pool_id="dynamic-150",
        messages=messages,
        quorum_required=100,
        verified_at_utc=TS,
    )
    assert result.ok is True
    assert len(result.healthy_endpoints) == len(large_pool)
    assert result.delivered_messages == len(messages)
    assert result.dropped_messages == 0

    src = inspect.getsource(mod)
    for forbidden in ("HARD_CAP_", "MAX_ENDPOINTS", "MAX_WORKERS", "MAX_TABS"):
        assert forbidden not in src


def test_fail_closed_quorum_loss() -> None:
    snap0 = [
        _ep("n1", "c1", 1, status="active"),
        _ep("n2", "c2", 1, status="active"),
    ]
    snap1 = [
        _ep("n1", "c1", 1, status="fenced"),
        _ep("n2", "c2", 2, status="active"),
    ]
    result = verify_session_pool_failover(
        [snap0, snap1],
        messages=["m1", "m2"],
        quorum_required=2,
        verified_at_utc=TS,
    )
    assert result.ok is False
    assert result.error_code == QUORUM_UNAVAILABLE
    assert result.delivered_messages == 0
    assert result.dropped_messages == 2


def test_split_brain_active_holders_rejected() -> None:
    snap = [
        _ep("primary", "cid-alpha", 3, status="active"),
        _ep("primary", "cid-beta", 3, status="active"),
    ]
    result = verify_session_pool_failover(
        [snap],
        messages=["m1"],
        quorum_required=1,
        verified_at_utc=TS,
    )
    assert result.ok is False
    assert result.error_code == SPLIT_BRAIN_DETECTED
    assert result.dropped_messages == 1


def test_rotation_seq_regression_rejected() -> None:
    snap0 = [_ep("primary", "cid-1", 5, status="active")]
    snap1 = [_ep("primary", "cid-2", 4, status="active")]
    result = verify_session_pool_failover(
        [snap0, snap1],
        messages=["m1"],
        quorum_required=1,
        verified_at_utc=TS,
    )
    assert result.ok is False
    assert result.error_code == ROTATION_SEQ_REGRESSION
    assert any(q.reason == "rotation_seq_regression" for q in result.quarantined_endpoints)


def test_lease_fence_conflict_on_bad_timestamp() -> None:
    snap = [_ep("primary", "cid-1", 1, fenced_at_utc="2027-01-01T15:00:00")]
    result = verify_session_pool_failover(
        [snap],
        messages=["m1"],
        verified_at_utc=TS,
    )
    assert result.ok is False
    assert result.error_code == LEASE_FENCE_CONFLICT


def test_deterministic_sha384_receipt() -> None:
    snap = [
        _ep("n1", "c1", 2, status="active"),
        _ep("n2", "c2", 2, status="superseded"),
    ]
    r1 = verify_session_pool_failover(
        [snap],
        pool_id="det-pool",
        messages=["a", "b"],
        verified_at_utc=TS,
    )
    r2 = verify_session_pool_failover(
        [snap],
        pool_id="det-pool",
        messages=["a", "b"],
        verified_at_utc=TS,
    )
    assert r1.ok is True
    assert r1.receipt.digest_sha384 == r2.receipt.digest_sha384
    assert r1.receipt.to_dict() == r2.receipt.to_dict()


@pytest.mark.parametrize("bad_snapshots", [[], "not-a-list", [["bad-entry"]]])
def test_invalid_pool_input_fails_closed(bad_snapshots: object) -> None:
    result = verify_session_pool_failover(bad_snapshots, verified_at_utc=TS)  # type: ignore[arg-type]
    assert result.ok is False
    assert result.error_code == INVALID_POOL_INPUT


def test_live_entrypoint_wiring_via_directory_lease_verifier() -> None:
    import fractalpus.bus as bus_pkg
    from fractalpus.bus_cells.directory_lease_verifier import (
        verify_directory_session_pool_failover,
    )

    assert hasattr(bus_pkg, "__name__")
    snap = [
        _ep("pool-live-a", "cid-live-1", 1, status="active"),
        _ep("pool-live-b", "cid-live-2", 1, status="dead"),
    ]
    res = verify_directory_session_pool_failover(
        [snap],
        pool_id="live-wiring-pool",
        messages=["ping-1", "ping-2"],
        quorum_required=1,
        verified_at_utc=TS,
    )
    assert res.ok is True
    assert res.delivered_messages == 2
    assert res.dropped_messages == 0
    assert res.routed_to_quarantined == 0
    assert len(res.quarantined_endpoints) == 1
    assert res.quarantined_endpoints[0].endpoint_id == "pool-live-b:cid-live-2"
