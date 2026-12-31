"""Tests for World-Fabric 1 -> 16 -> 64 scaling tier witness receipts."""

from __future__ import annotations

import copy
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    emit_scaling_tier_receipts,
    verify_witness_receipt,
)

_COLD_LATENCY_MS = 100.0
_WARM_LATENCY_MS = 5.0
_COLD_COST_USD = 0.02
_WARM_COST_USD = 0.001
_COLD_BYTES = 4096
_WARM_BYTES = 256
_SHARED_KEYS = ("wf:chunk:0", "wf:chunk:1", "wf:chunk:2", "wf:chunk:3")


def _run_concurrent_tier(seat_count: int) -> ReadShareLedger:
    """Execute real concurrent reader threads for ``seat_count`` seats."""
    ledger = ReadShareLedger()
    key_lock = threading.Lock()
    populated: set[str] = set()
    barrier = threading.Barrier(seat_count)

    def _reader(seat_index: int) -> None:
        agent_id = f"seat-{seat_index}"
        barrier.wait()
        for key in _SHARED_KEYS:
            with key_lock:
                is_first = key not in populated
                if is_first:
                    populated.add(key)
            if is_first:
                ledger.record_lookup(
                    agent_id,
                    key,
                    hit=False,
                    write_back=True,
                    latency_ms=_COLD_LATENCY_MS,
                    cost_usd=_COLD_COST_USD,
                    cold_baseline_latency_ms=_COLD_LATENCY_MS,
                    cold_baseline_cost_usd=_COLD_COST_USD,
                    entry_version=1,
                    current_version=1,
                    bytes_served=_COLD_BYTES,
                    cold_baseline_bytes=_COLD_BYTES,
                )
            else:
                ledger.record_lookup(
                    agent_id,
                    key,
                    hit=True,
                    write_back=False,
                    latency_ms=_WARM_LATENCY_MS,
                    cost_usd=_WARM_COST_USD,
                    cold_baseline_latency_ms=_COLD_LATENCY_MS,
                    cold_baseline_cost_usd=_COLD_COST_USD,
                    entry_version=1,
                    current_version=1,
                    bytes_served=_WARM_BYTES,
                    cold_baseline_bytes=_COLD_BYTES,
                )

    with ThreadPoolExecutor(max_workers=seat_count) as pool:
        futures = [pool.submit(_reader, idx) for idx in range(seat_count)]
        for fut in futures:
            fut.result()

    return ledger


def test_scaling_tiers_1_16_64_concurrent_readers() -> None:
    """Concurrent 1 -> 16 -> 64 reader tiers produce valid, monotonic witness receipts."""
    tiers = {seats: _run_concurrent_tier(seats) for seats in (1, 16, 64)}
    bundle = emit_scaling_tier_receipts(tiers, verification_level="unit_verified")

    assert verify_witness_receipt(bundle) is True
    assert bundle["seat_counts"] == [1, 16, 64]
    assert bundle["all_tiers_coherent"] is True
    assert bundle["superlinear_lift"] is True
    assert bundle["monotonic_reuse"] is True

    tier_receipts = bundle["tiers"]
    if isinstance(tier_receipts, dict):
        receipt_by_seat = {int(k): v for k, v in tier_receipts.items()}
    else:
        receipt_by_seat = {
            int(item["raw_counters"]["active_agents"]): item for item in tier_receipts
        }

    assert {1, 16, 64}.issubset(receipt_by_seat)
    for receipt in receipt_by_seat.values():
        assert verify_witness_receipt(receipt) is True

    r1 = receipt_by_seat[1]
    r16 = receipt_by_seat[16]
    r64 = receipt_by_seat[64]

    assert r16["metrics"]["cross_agent_reuse_ratio"] > r1["metrics"]["cross_agent_reuse_ratio"]
    assert r64["metrics"]["cross_agent_reuse_ratio"] >= r16["metrics"]["cross_agent_reuse_ratio"]
    assert r16["metrics"]["read_share_lift"] > r1["metrics"]["read_share_lift"]
    assert r64["metrics"]["read_share_lift"] > r16["metrics"]["read_share_lift"]

    for seat_count, receipt in ((16, r16), (64, r64)):
        metrics = receipt["metrics"]
        counters = receipt["raw_counters"]
        expected_hits = (seat_count - 1) * len(_SHARED_KEYS)
        expected_bytes_saved = expected_hits * (_COLD_BYTES - _WARM_BYTES)
        assert metrics["latency_reduction_pct"] > 0.0
        assert metrics["cost_reduction_pct"] > 0.0
        assert counters["bytes_saved"] == expected_bytes_saved


def test_witness_receipt_tamper_detection() -> None:
    """Any mutation or removal of the SHA-256 witness seal fails verification."""
    ledger = _run_concurrent_tier(16)
    ledger_receipt = ledger.to_witness_receipt(verification_level="unit_verified")
    bundle = emit_scaling_tier_receipts({16: ledger}, verification_level="unit_verified")

    assert verify_witness_receipt(ledger_receipt) is True
    assert verify_witness_receipt(bundle) is True

    # Tamper with ledger receipt metric
    tampered_metric = copy.deepcopy(ledger_receipt)
    tampered_metric["metrics"]["hit_rate_n"] = 0.1234
    assert verify_witness_receipt(tampered_metric) is False

    # Tamper with ledger receipt hash
    tampered_hash = copy.deepcopy(ledger_receipt)
    tampered_hash["witness_sha256"] = "0" * 64
    assert verify_witness_receipt(tampered_hash) is False

    # Remove ledger receipt hash
    missing_hash = copy.deepcopy(ledger_receipt)
    missing_hash.pop("witness_sha256")
    assert verify_witness_receipt(missing_hash) is False

    # Tamper with bundle field
    tampered_bundle = copy.deepcopy(bundle)
    tampered_bundle["all_tiers_coherent"] = False
    assert verify_witness_receipt(tampered_bundle) is False

    # Tamper with bundle hash
    tampered_bundle_hash = copy.deepcopy(bundle)
    tampered_bundle_hash["witness_sha256"] = "f" * 64
    assert verify_witness_receipt(tampered_bundle_hash) is False

    # Remove bundle hash
    missing_bundle_hash = copy.deepcopy(bundle)
    missing_bundle_hash.pop("witness_sha256")
    assert verify_witness_receipt(missing_bundle_hash) is False


def test_coherency_fault_accounting() -> None:
    """Stale hits mark coherency as faulted on both ledger summary and tier bundle."""
    ledger = ReadShareLedger()
    receipt = ledger.record_lookup(
        "agent-a",
        "wf:stale:0",
        hit=True,
        latency_ms=2.0,
        entry_version=1,
        current_version=2,
    )

    assert receipt.stale_read_fault is True
    summary = ledger.summarize_scaling()
    assert summary.stale_read_faults == 1
    assert summary.coherency_verified is False
    assert summary.coherency_fault_rate > 0.0

    bundle = emit_scaling_tier_receipts({1: ledger})
    assert bundle["all_tiers_coherent"] is False


def test_fail_closed_validation() -> None:
    """Invalid metrics, identifiers, epoch drift, and bundle inputs fail closed."""
    ledger = ReadShareLedger()

    for bad_float in (-1, float("nan"), float("inf"), True):
        with pytest.raises((TypeError, ValueError)):
            ledger.record_lookup("agent-a", "k1", hit=True, latency_ms=bad_float)

    for bad_int in (-1, True):
        with pytest.raises((TypeError, ValueError)):
            ledger.record_lookup("agent-a", "k1", hit=True, latency_ms=1.0, bytes_served=bad_int)

    for bad_id in ("", "   "):
        with pytest.raises(ValueError):
            ledger.record_lookup(bad_id, "k1", hit=True, latency_ms=1.0)
        with pytest.raises(ValueError):
            ledger.record_lookup("agent-a", bad_id, hit=True, latency_ms=1.0)

    with pytest.raises(ValueError, match="epoch version drift"):
        ledger.record_lookup(
            "agent-a",
            "k1",
            hit=True,
            latency_ms=1.0,
            entry_version=3,
            current_version=2,
        )

    with pytest.raises((TypeError, ValueError)):
        emit_scaling_tier_receipts({})
    with pytest.raises((TypeError, ValueError)):
        emit_scaling_tier_receipts({0: ledger})
    with pytest.raises((TypeError, ValueError)):
        emit_scaling_tier_receipts({-1: ledger})
    with pytest.raises((TypeError, ValueError)):
        emit_scaling_tier_receipts({True: ledger})
    with pytest.raises((TypeError, ValueError)):
        emit_scaling_tier_receipts({1: "not-a-ledger"})  # type: ignore[dict-item]
    with pytest.raises((TypeError, ValueError)):
        emit_scaling_tier_receipts({1: ledger}, verification_level="")
