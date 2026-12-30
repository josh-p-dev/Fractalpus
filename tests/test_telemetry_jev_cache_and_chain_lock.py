"""Live behavioral acceptance tests for Jev chain lock, response cache, and S2B reservations."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.jev_chain_lock import JevChainLock, append_jev_chain_record
from fractalpus.jev_response_cache import JevResponseCache, compute_cache_key

from fractalpus.cost_arbitrage import (
    S2BSwarmReservationLedger,
    _verify_jev_hash_chain,
    append_jev_receipt_locked,
    cached_s1_jev_call,
    collect_cost_arbitrage,
)


def _make_canonical_receipt(call_id: str, thread_idx: int, seq: int) -> dict[str, object]:
    return {
        "schema_version": "jev_receipt.v1",
        "call_id": call_id,
        "thread_idx": thread_idx,
        "seq": seq,
        "endpoint": "/v1/classify",
        "model": "jev-1.16.0",
        "cost_usd_est": 0.0005,
        "ts_utc": "2026-12-30T09:00:00Z",
    }


def test_jev_chain_lock_16_way_concurrent_append(tmp_path: Path) -> None:
    """16 concurrent threads appending 4 receipts each produce an unbroken 64-record hash chain."""
    ledger_path = tmp_path / "jev_chain.jsonl"
    num_threads = 16
    per_thread = 4
    expected_total = num_threads * per_thread

    barrier = threading.Barrier(num_threads)
    errors: list[BaseException] = []

    def worker(thread_idx: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            for seq in range(per_thread):
                rec = _make_canonical_receipt(
                    call_id=f"call-t{thread_idx:02d}-s{seq:02d}",
                    thread_idx=thread_idx,
                    seq=seq,
                )
                append_jev_chain_record(ledger_path, rec)
        except Exception as exc:  # noqa: BLE001 - captured for thread assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)

    assert not errors, f"Concurrent append errors: {errors!r}"
    assert all(not t.is_alive() for t in threads)

    verification = _verify_jev_hash_chain(ledger_path)
    assert verification["observed"] is True
    assert verification["valid"] is True
    assert verification["broken_links"] == 0
    assert verification["concurrent_append_forks"] == 0
    assert verification["tampered_records"] == 0
    assert verification["orphan_links"] == 0
    assert verification["total_chained"] == expected_total
    assert verification["verified_links"] == expected_total


def test_jev_chain_lock_class_append_and_context(tmp_path: Path) -> None:
    """JevChainLock context manager and .append() produce a valid chained ledger."""
    ledger_path = tmp_path / "jev_receipts_ctx.jsonl"
    chain_lock = JevChainLock(ledger_path)

    with chain_lock:
        assert ledger_path.parent.is_dir()

    r1 = chain_lock.append(_make_canonical_receipt("ctx-01", 0, 0))
    r2 = chain_lock.append(_make_canonical_receipt("ctx-02", 0, 1))

    assert r2["prev_receipt_sha256"] == r1["receipt_sha256"]

    verification = _verify_jev_hash_chain(ledger_path)
    assert verification["valid"] is True
    assert verification["total_chained"] == 2
    assert verification["broken_links"] == 0
    assert verification["concurrent_append_forks"] == 0
    assert verification["tampered_records"] == 0
    assert verification["orphan_links"] == 0


def test_s1_jev_response_cache_hit_ttl_and_isolation(tmp_path: Path) -> None:
    """Identical s1_jev queries hit cache, TTL expiry triggers refetch, and keys isolate."""
    now = [1_000.0]
    cache_path = tmp_path / "jev_cache.json"
    ledger_path = tmp_path / "jev_receipts.jsonl"
    cache = JevResponseCache(
        ttl_seconds=60.0,
        cache_path=cache_path,
        default_call_cost_usd=0.001,
        clock=lambda: now[0],
    )

    calls = 0

    def fetcher() -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"verdict": "ok", "call_number": calls, "usage": {"total_tokens": 120}}

    payload = {"prompt": "classify route", "tier": "s1"}

    first = cached_s1_jev_call(
        payload,
        fetcher,
        cache=cache,
        endpoint="/v1/triage",
        model="jev-1.16.0",
        estimated_cost_usd=0.001,
        ledger_path=ledger_path,
    )
    second = cached_s1_jev_call(
        payload,
        fetcher,
        cache=cache,
        endpoint="/v1/triage",
        model="jev-1.16.0",
        estimated_cost_usd=0.001,
        ledger_path=ledger_path,
    )

    assert calls == 1
    assert first["cache_hit"] is False
    assert second["cache_hit"] is True
    assert second["hit_rate"] > 0.0
    assert second["cache_savings_usd"] > 0.0
    assert second["response"] == first["response"]
    assert cache_path.is_file()

    # Advance past TTL -> cache miss and fetcher is invoked again.
    now[0] += 61.0
    third = cached_s1_jev_call(
        payload,
        fetcher,
        cache=cache,
        endpoint="/v1/triage",
        model="jev-1.16.0",
        estimated_cost_usd=0.001,
        ledger_path=ledger_path,
    )
    assert calls == 2
    assert third["cache_hit"] is False

    # Key order independence vs payload / endpoint / model isolation.
    key_a = compute_cache_key({"a": 1, "b": 2}, endpoint="/v1/a", model="jev-1.16.0")
    key_b = compute_cache_key({"b": 2, "a": 1}, endpoint="/v1/a", model="jev-1.16.0")
    key_diff_payload = compute_cache_key({"a": 1, "b": 3}, endpoint="/v1/a", model="jev-1.16.0")
    key_diff_endpoint = compute_cache_key({"a": 1, "b": 2}, endpoint="/v1/b", model="jev-1.16.0")
    key_diff_model = compute_cache_key({"a": 1, "b": 2}, endpoint="/v1/a", model="jev-1.17.0")

    assert key_a == key_b
    assert key_a != key_diff_payload
    assert key_a != key_diff_endpoint
    assert key_a != key_diff_model


def test_s2b_swarm_reservation_lifecycle_and_unified_reader(tmp_path: Path) -> None:
    """S2B reserve->commit (including after expiry) reconciles cleanly in collect_cost_arbitrage."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    t0 = datetime(2026, 12, 30, 8, 0, 0, tzinfo=timezone.utc)

    # 1. S2B Swarm reservation lifecycle
    res_ledger_path = ops_dir / "s2b_swarm_reservations.jsonl"
    ledger = S2BSwarmReservationLedger(res_ledger_path)

    # Reserve and commit normally
    ledger.reserve("res-normal", estimated_usd=0.05, ttl_seconds=300.0, now=t0)
    ledger.commit("res-normal", actual_usd=0.03, now=t0 + timedelta(seconds=10))

    # Reserve, let it expire past TTL, then commit anyway
    ledger.reserve("res-late", estimated_usd=0.04, ttl_seconds=5.0, now=t0)
    ledger.commit("res-late", actual_usd=0.02, now=t0 + timedelta(seconds=120))

    reconciled = ledger.reconcile(now=t0 + timedelta(seconds=180))
    assert reconciled["committed"] == 2
    assert reconciled["expired"] == 0
    assert reconciled["bus_expired"] == 0
    assert reconciled["committed_usd"] > 0.0

    # 2. SmartScripts receipt
    ss_dir = ops_dir / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    (ss_dir / "exec_receipts.jsonl").write_text(
        '{"ts_utc":"2026-12-30T08:05:00Z","script":"lint_check","cost_usd_est":0.0}\n',
        encoding="utf-8",
    )

    # 3. Jev S1 cached calls + chained receipt
    jev_ledger = ops_dir / "jev_receipts.jsonl"
    cache = JevResponseCache(ttl_seconds=300.0, default_call_cost_usd=0.001)
    cached_s1_jev_call(
        {"query": "check status"},
        lambda: {"status": "green", "usage": {"total_tokens": 50}},
        cache=cache,
        endpoint="/v1/triage",
        model="jev-1.16.0",
        estimated_cost_usd=0.001,
        ledger_path=jev_ledger,
    )
    cached_s1_jev_call(
        {"query": "check status"},
        lambda: {"status": "green", "usage": {"total_tokens": 50}},
        cache=cache,
        endpoint="/v1/triage",
        model="jev-1.16.0",
        estimated_cost_usd=0.001,
        ledger_path=jev_ledger,
    )
    append_jev_receipt_locked(
        jev_ledger,
        _make_canonical_receipt("manual-locked-01", 0, 0),
    )

    report = collect_cost_arbitrage(tmp_path)
    assert report["observed"] is True
    assert report["sources"]["smartscripts"]["observed"] is True
    assert report["sources"]["jev_s1"]["observed"] is True
    assert report["sources"]["s2b_swarm"]["observed"] is True
    assert report["cache_hit_rate"] > 0.0
    assert report["jev_chain"]["valid"] is True
    assert report["jev_chain"]["broken_links"] == 0
    assert report["s2b_swarm_reservations"]["committed"] > 0
    assert report["s2b_swarm_reservations"]["expired"] == 0
