"""Behavioral tests for deterministic tick-latency anomaly telemetry and CAS/mtime PR lease eviction."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from fractalpus.autopilot.pr_lease_registry import PRLeaseRegistry
from fractalpus.autopilot.tick_latency_guard import (
    CIRCUIT_CLOSED,
    CIRCUIT_HALF_OPEN,
    CIRCUIT_OPEN,
    CLASS_OK,
    CLASS_SLOW_LIVE,
    CLASS_STALE_POST_RESTART,
    TickLatencyGuard,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self._now = float(start)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += float(seconds)
        return self._now


def test_deterministic_anomaly_metrics_and_percentiles() -> None:
    clock = _FakeClock(100.0)
    guard = TickLatencyGuard(
        default_budget_ms=100.0,
        failure_threshold=4,
        cooldown_s=10.0,
        stale_threshold_ms=5_000.0,
        history_size=20,
        clock=clock,
    )

    for ms in (10.0, 20.0, 30.0, 120.0, 150.0):
        guard.record_observed_latency("heartbeat", ms)

    tel = guard.telemetry("heartbeat")
    assert tel.sample_count == 5
    assert tel.p50_ms == 30.0
    assert tel.p95_ms == 144.0
    assert tel.p99_ms == 148.8
    assert tel.max_ms == 150.0
    assert tel.jitter_ms == 35.0
    assert tel.breach_count == 2
    assert tel.breach_rate == 0.4
    assert tel.consecutive_breaches == 2
    assert "budget_breach" in tel.anomaly_flags
    assert "consecutive_breach" in tel.anomaly_flags
    assert "high_jitter" in tel.anomaly_flags
    assert tel.circuit_state == CIRCUIT_CLOSED


def test_stale_post_restart_and_circuit_transitions() -> None:
    clock = _FakeClock(500.0)
    guard = TickLatencyGuard(
        default_budget_ms=100.0,
        failure_threshold=2,
        cooldown_s=10.0,
        stale_threshold_ms=1_000.0,
        clock=clock,
    )

    # Stale post-restart sample is flagged without polluting rolling latency samples.
    assert guard.record_observed_latency("sync", 2_500.0) == CLASS_STALE_POST_RESTART
    tel_stale = guard.telemetry("sync")
    assert tel_stale.stale_count == 1
    assert tel_stale.sample_count == 0
    assert "stale_post_restart" in tel_stale.anomaly_flags

    # Two slow live ticks trip CLOSED -> OPEN.
    assert guard.record_observed_latency("sync", 150.0) == CLASS_SLOW_LIVE
    assert guard.telemetry("sync").circuit_state == CIRCUIT_CLOSED
    assert guard.record_observed_latency("sync", 160.0) == CLASS_SLOW_LIVE
    tel_open = guard.telemetry("sync")
    assert tel_open.circuit_state == CIRCUIT_OPEN
    assert "circuit_open" in tel_open.anomaly_flags

    # During cooldown, run_tick skips execution without calling fn.
    called = False

    def _never_called() -> str:
        nonlocal called
        called = True
        return "should-not-run"

    clock.advance(5.0)
    skipped = guard.run_tick("sync", _never_called)
    assert skipped.skipped_circuit_open is True
    assert skipped.circuit_state == CIRCUIT_OPEN
    assert not called

    # After cooldown, a fast tick transitions OPEN -> HALF_OPEN -> CLOSED.
    clock.advance(10.0)
    recovered = guard.run_tick("sync", lambda: "ok")
    assert recovered.ok is True
    assert recovered.classification == CLASS_OK
    assert recovered.circuit_state == CIRCUIT_CLOSED
    tel_closed = guard.telemetry("sync")
    assert tel_closed.consecutive_breaches == 0
    assert tel_closed.consecutive_failures == 0
    assert "circuit_open" not in tel_closed.anomaly_flags
    assert "circuit_half_open" not in tel_closed.anomaly_flags
    assert CIRCUIT_HALF_OPEN != tel_closed.circuit_state


def test_evict_stale_lease_fail_closed_cas_and_mtime(tmp_path: Path) -> None:
    clock = _FakeClock(1_000.0)
    registry = PRLeaseRegistry(leases_dir=tmp_path / "leases", default_ttl_sec=10.0, clock=clock)

    claim = registry.claim_pr(5892, "shard-a", ttl_sec=10.0)
    assert claim.acquired is True
    path = registry.claim_path(5892)
    st = os.stat(str(path))

    # Active lease is never evicted.
    active_res = registry.evict_stale_lease(
        5892,
        expected_lease_token=claim.lease_token,
        expected_mtime_ns=st.st_mtime_ns,
        expected_size=st.st_size,
    )
    assert active_res["evicted"] is False
    assert active_res["reason"] == "lease_active"

    # Expire the lease and verify CAS/mtime mismatch guards fail closed.
    clock.advance(20.0)
    assert (
        registry.evict_stale_lease(5892, expected_lease_token="wrong-token")["reason"]
        == "token_mismatch"
    )
    assert (
        registry.evict_stale_lease(5892, expected_mtime_ns=st.st_mtime_ns + 1)["reason"]
        == "mtime_mismatch"
    )
    assert (
        registry.evict_stale_lease(5892, expected_size=st.st_size + 1)["reason"] == "size_mismatch"
    )
    assert path.exists()

    # Matching token/mtime/size evicts cleanly.
    ok_res = registry.evict_stale_lease(
        5892,
        expected_lease_token=claim.lease_token,
        expected_mtime_ns=st.st_mtime_ns,
        expected_size=st.st_size,
    )
    assert ok_res["evicted"] is True
    assert ok_res["reason"] == "evicted_stale"
    assert not path.exists()


def test_concurrent_stale_reclamation_and_renew_protection(tmp_path: Path) -> None:
    clock = _FakeClock(2_000.0)
    registry = PRLeaseRegistry(leases_dir=tmp_path / "leases", default_ttl_sec=10.0, clock=clock)

    claim = registry.claim_pr(7001, "shard-orig", ttl_sec=10.0)
    assert claim.acquired is True
    path = registry.claim_path(7001)
    st = os.stat(str(path))

    clock.advance(15.0)
    barrier = threading.Barrier(6)
    results: list[dict[str, object]] = []
    lock = threading.Lock()

    def _contender() -> None:
        barrier.wait()
        res = registry.evict_stale_lease(
            7001,
            expected_lease_token=claim.lease_token,
            expected_mtime_ns=st.st_mtime_ns,
            expected_size=st.st_size,
        )
        with lock:
            results.append(res)

    threads = [threading.Thread(target=_contender) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    evicted_count = sum(1 for r in results if r.get("evicted") is True)
    assert evicted_count == 1
    assert not path.exists()

    # Freshly renewed lease is never evicted by a stale snapshot.
    claim2 = registry.claim_pr(7002, "shard-b", ttl_sec=10.0)
    assert claim2.acquired is True
    old_st = os.stat(str(registry.claim_path(7002)))
    clock.advance(5.0)
    renewed = registry.renew_lease(7002, "shard-b", lease_token=claim2.lease_token, ttl_sec=60.0)
    assert renewed.acquired is True
    clock.advance(10.0)

    blocked = registry.evict_stale_lease(
        7002,
        expected_lease_token=claim2.lease_token,
        expected_mtime_ns=old_st.st_mtime_ns,
        expected_size=old_st.st_size,
    )
    assert blocked["evicted"] is False
    assert blocked["reason"] in ("mtime_mismatch", "lease_active")
    assert registry.claim_path(7002).exists()


def test_main_merge_lock_cas_release_preserves_new_owner(tmp_path: Path) -> None:
    clock = _FakeClock(3_000.0)
    registry = PRLeaseRegistry(leases_dir=tmp_path / "leases", clock=clock)
    meta_path = registry.leases_dir / ".main_merge.lock.meta"

    with registry.main_merge_lock("shard-1", pr_number=101, timeout_sec=5.0, lease_ttl_sec=10.0):
        # Simulate another owner replacing the lock metadata after TTL expiry.
        replacement = {
            "shard_id": "shard-2",
            "pr_number": 102,
            "lock_token": "foreign-token-xyz",
            "acquired_at": time.time(),
            "expires_at": time.time() + 60.0,
            "pid": os.getpid(),
        }
        meta_path.write_text(json.dumps(replacement), encoding="utf-8")

    # Old owner's finally block must NOT delete shard-2's metadata.
    assert meta_path.exists()
    persisted = json.loads(meta_path.read_text(encoding="utf-8"))
    assert persisted["lock_token"] == "foreign-token-xyz"
