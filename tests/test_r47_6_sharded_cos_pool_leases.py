"""Deterministic concurrency, crash-recovery, and legacy compatibility tests for pr_lease_registry."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime
import json
import multiprocessing
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from fractalpus.autopilot.pr_lease_registry import (
    PR_LEASE_SCHEMA_VERSION,
    PRLeaseRegistry,
    parse_legacy_claim_text,
    resolve_default_leases_dir,
)


LEGACY_LIVE_CLAIM_TEXT = (
    "4fe051c0-cc0b-40cb-8941-e57cab632ce4|@cos-3|2026-12-25T19:57:04.4278876-07:00"
)


def _mp_claim_worker(
    leases_dir_str: str,
    shard_id: str,
    pr_numbers: list[int],
    start_at: float,
) -> list[tuple[int, bool, str, str]]:
    """Top-level picklable worker for multi-process PR lease contention tests."""
    delay = start_at - time.time()
    if delay > 0:
        time.sleep(delay)

    registry = PRLeaseRegistry(leases_dir=Path(leases_dir_str), lock_timeout_sec=15.0)
    results: list[tuple[int, bool, str, str]] = []
    for pr_number in pr_numbers:
        res = registry.claim_pr(
            pr_number,
            shard_id,
            conversation_id=f"conv-{shard_id}",
            ttl_sec=300.0,
        )
        results.append((pr_number, res.acquired, res.reason, res.lease_token))
    return results


def _mp_merge_lock_worker(
    leases_dir_str: str,
    shard_id: str,
    iterations: int,
    hold_sec: float,
    start_at: float,
) -> list[tuple[str, float, float, bool]]:
    """Top-level picklable worker for multi-process main_merge_lock exclusivity proof."""
    delay = start_at - time.time()
    if delay > 0:
        time.sleep(delay)

    leases_dir = Path(leases_dir_str)
    sentinel_path = leases_dir / "_active_merge_sentinel.txt"
    registry = PRLeaseRegistry(leases_dir=leases_dir, lock_timeout_sec=15.0)
    intervals: list[tuple[str, float, float, bool]] = []

    for idx in range(iterations):
        with registry.main_merge_lock(
            shard_id,
            pr_number=100 + idx,
            timeout_sec=30.0,
            lease_ttl_sec=30.0,
        ):
            t_enter = time.time()
            overlap_detected = sentinel_path.exists()
            marker = f"{shard_id}:{idx}"
            sentinel_path.write_text(marker, encoding="utf-8")
            time.sleep(hold_sec)
            if sentinel_path.read_text(encoding="utf-8") != marker:
                overlap_detected = True
            sentinel_path.unlink()
            t_exit = time.time()
            intervals.append((shard_id, t_enter, t_exit, overlap_detected))

    return intervals


def test_10_threads_concurrent_50_prs_exact_single_winner(tmp_path: Path) -> None:
    """10 threads racing over 50 PRs must yield exact 1-winner exclusivity on every PR."""
    num_threads = 10
    pr_numbers = list(range(1, 51))
    registry = PRLeaseRegistry(leases_dir=tmp_path, lock_timeout_sec=15.0)
    barrier = threading.Barrier(num_threads)

    def _worker(shard_idx: int) -> list[tuple[int, str, bool, str, str, str]]:
        shard_id = f"cos-thread-{shard_idx}"
        barrier.wait(timeout=10.0)
        outcomes: list[tuple[int, str, bool, str, str, str]] = []
        for pr_num in pr_numbers:
            res = registry.claim_pr(
                pr_num,
                shard_id,
                conversation_id=f"conv-{shard_id}",
                ttl_sec=300.0,
            )
            holder_shard = res.holder.shard_id if res.holder is not None else ""
            outcomes.append(
                (pr_num, shard_id, res.acquired, res.reason, res.lease_token, holder_shard)
            )
        return outcomes

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        futures = [pool.submit(_worker, i) for i in range(num_threads)]
        all_outcomes = [f.result() for f in futures]

    winners_by_pr: dict[int, list[tuple[str, str]]] = {pr: [] for pr in pr_numbers}
    losers_by_pr: dict[int, list[tuple[str, str, str]]] = {pr: [] for pr in pr_numbers}

    for worker_outcomes in all_outcomes:
        for pr_num, shard_id, acquired, reason, token, holder_shard in worker_outcomes:
            if acquired:
                winners_by_pr[pr_num].append((shard_id, token))
            else:
                losers_by_pr[pr_num].append((shard_id, reason, holder_shard))

    assert len(winners_by_pr) == len(pr_numbers)
    for pr_num in pr_numbers:
        assert len(winners_by_pr[pr_num]) == 1, f"PR {pr_num} had {winners_by_pr[pr_num]}"
        assert len(losers_by_pr[pr_num]) == num_threads - 1
        win_shard, win_token = winners_by_pr[pr_num][0]
        for _, reason, holder_shard in losers_by_pr[pr_num]:
            assert reason == "lease_held"
            assert holder_shard == win_shard

        lease = registry.inspect_lease(pr_num)
        assert lease is not None
        assert lease.schema_version == PR_LEASE_SCHEMA_VERSION
        assert lease.shard_id == win_shard
        assert lease.lease_token == win_token


def test_10_processes_concurrent_50_prs_exact_single_winner(tmp_path: Path) -> None:
    """10 OS processes racing over 50 PRs must yield exact 1-winner exclusivity on every PR."""
    num_procs = 10
    pr_numbers = list(range(1001, 1051))
    start_at = time.time() + 0.5

    with ProcessPoolExecutor(max_workers=num_procs) as pool:
        futures = [
            pool.submit(
                _mp_claim_worker,
                str(tmp_path),
                f"cos-proc-{i}",
                pr_numbers,
                start_at,
            )
            for i in range(num_procs)
        ]
        all_results = [(f"cos-proc-{i}", f.result()) for i, f in enumerate(futures)]

    winners_by_pr: dict[int, list[tuple[str, str]]] = {pr: [] for pr in pr_numbers}
    losers_by_pr: dict[int, list[tuple[str, str]]] = {pr: [] for pr in pr_numbers}

    for shard_id, worker_results in all_results:
        for pr_num, acquired, reason, token in worker_results:
            if acquired:
                winners_by_pr[pr_num].append((shard_id, token))
            else:
                losers_by_pr[pr_num].append((shard_id, reason))

    registry = PRLeaseRegistry(leases_dir=tmp_path)
    for pr_num in pr_numbers:
        assert len(winners_by_pr[pr_num]) == 1, f"PR {pr_num} winners: {winners_by_pr[pr_num]}"
        assert len(losers_by_pr[pr_num]) == num_procs - 1
        for _, reason in losers_by_pr[pr_num]:
            assert reason == "lease_held"

        win_shard, win_token = winners_by_pr[pr_num][0]
        lease = registry.inspect_lease(pr_num)
        assert lease is not None
        assert lease.shard_id == win_shard
        assert lease.lease_token == win_token


def test_crash_ttl_expiry_reclaim_and_stale_token_rejection(tmp_path: Path) -> None:
    """Simulated shard crash + TTL expiry allows clean reclaim and rejects stale-token mutations."""
    now = [1_700_000_000.0]
    registry = PRLeaseRegistry(leases_dir=tmp_path, clock=lambda: now[0])

    # cos-1 acquires PR 42 with 60s TTL.
    claim1 = registry.claim_pr(42, "cos-1", conversation_id="conv-1", ttl_sec=60.0)
    assert claim1.acquired is True
    assert claim1.reclaimed_stale is False
    token_1 = claim1.lease_token
    assert token_1

    # Before expiry, cos-2 is blocked.
    now[0] += 59.0
    blocked = registry.claim_pr(42, "cos-2", conversation_id="conv-2", ttl_sec=60.0)
    assert blocked.acquired is False
    assert blocked.reason == "lease_held"
    assert blocked.holder is not None
    assert blocked.holder.shard_id == "cos-1"

    # Advance past TTL to simulate cos-1 crash.
    now[0] += 5.0
    claim2 = registry.claim_pr(42, "cos-2", conversation_id="conv-2", ttl_sec=120.0)
    assert claim2.acquired is True
    assert claim2.reclaimed_stale is True
    assert claim2.reason == "reclaimed_stale"
    token_2 = claim2.lease_token
    assert token_2
    assert token_2 != token_1

    # Stale-token renew_lease from cos-1 must be rejected.
    stale_renew = registry.renew_lease(42, "cos-1", lease_token=token_1, ttl_sec=60.0)
    assert stale_renew.acquired is False

    # Stale-token release_lease from cos-1 must be rejected and MUST NOT delete cos-2's lease.
    stale_release = registry.release_lease(42, "cos-1", lease_token=token_1)
    assert stale_release["released"] is False

    current = registry.inspect_lease(42)
    assert current is not None
    assert current.shard_id == "cos-2"
    assert current.lease_token == token_2

    # Active owner cos-2 can renew and then release cleanly.
    renew2 = registry.renew_lease(42, "cos-2", lease_token=token_2, ttl_sec=180.0)
    assert renew2.acquired is True
    assert renew2.lease is not None
    assert renew2.lease.renew_count == 1

    release2 = registry.release_lease(42, "cos-2", lease_token=token_2)
    assert release2["released"] is True
    assert registry.inspect_lease(42) is None


@pytest.mark.parametrize("operation", ["renew", "release", "reenter"])
def test_recycled_shard_cannot_mutate_successor_without_token(tmp_path: Path, operation: str) -> None:
    now = 1_700_000_000.0
    registry = PRLeaseRegistry(tmp_path, clock=lambda: now)
    first = registry.claim_pr(42, "cos-1", ttl_sec=10)
    now += 11
    successor = registry.claim_pr(42, "cos-1", ttl_sec=60)
    assert successor.reclaimed_stale and first.lease_token != successor.lease_token

    for kwargs in ({}, {"lease_token": first.lease_token}):
        if operation == "renew":
            assert not registry.renew_lease(42, "cos-1", **kwargs).acquired
        elif operation == "release":
            assert not registry.release_lease(42, "cos-1", **kwargs)["released"]
        else:
            assert not registry.claim_pr(42, "cos-1", allow_same_owner_reenter=True, **kwargs).acquired
        assert registry.inspect_lease(42) == successor.lease
    assert registry.release_lease(42, "admin", force=True)["released"]


def test_validate_lease_checks_active_token_without_extending_ttl(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    registry = PRLeaseRegistry(tmp_path, clock=lambda: now)
    claim = registry.claim_pr(42, "cos-1", ttl_sec=10)
    now += 9
    assert registry.validate_lease(42, "cos-1", lease_token=claim.lease_token).acquired
    assert not registry.validate_lease(42, "cos-1", lease_token="").acquired
    assert not registry.validate_lease(42, "cos-2", lease_token=claim.lease_token).acquired
    assert registry.inspect_lease(42) == claim.lease
    now += 1
    expired = registry.validate_lease(42, "cos-1", lease_token=claim.lease_token)
    assert not expired.acquired and expired.reason == "lease_expired"


def test_legacy_claim_format_blocks_before_expiry_and_reclaims_after(tmp_path: Path) -> None:
    """Exact live legacy pipe-delimited .claim blocks rivals before TTL and reclaims after."""
    parsed = parse_legacy_claim_text(LEGACY_LIVE_CLAIM_TEXT, 77, default_ttl_sec=300.0)
    assert parsed is not None
    assert parsed.legacy_format is True
    assert parsed.pr_number == 77
    assert parsed.conversation_id == "4fe051c0-cc0b-40cb-8941-e57cab632ce4"
    assert parsed.shard_id == "@cos-3"
    assert parsed.lease_token
    expected_ts = datetime.fromisoformat("2026-12-25T19:57:04.427887-07:00").timestamp()
    assert abs(parsed.acquired_at - expected_ts) < 1e-3
    assert abs(parsed.expires_at - (parsed.acquired_at + 300.0)) < 1e-3

    # Write exact legacy claim file to disk.
    (tmp_path / "pr_77.claim").write_text(LEGACY_LIVE_CLAIM_TEXT + "\n", encoding="utf-8")

    now = [parsed.acquired_at + 120.0]
    registry = PRLeaseRegistry(leases_dir=tmp_path, default_ttl_sec=300.0, clock=lambda: now[0])

    inspected = registry.inspect_lease(77)
    assert inspected is not None
    assert inspected.legacy_format is True
    assert inspected.shard_id == "@cos-3"

    # Active legacy lease blocks rival shard before TTL expiry.
    blocked = registry.claim_pr(77, "@cos-4", conversation_id="conv-4")
    assert blocked.acquired is False
    assert blocked.reason == "lease_held"
    assert blocked.holder is not None
    assert blocked.holder.shard_id == "@cos-3"

    # Past TTL expiry, rival shard cleanly reclaims and upgrades to pr_lease.v1 JSON.
    now[0] = parsed.expires_at + 1.0
    reclaimed = registry.claim_pr(77, "@cos-4", conversation_id="conv-4", ttl_sec=300.0)
    assert reclaimed.acquired is True
    assert reclaimed.reclaimed_stale is True
    assert reclaimed.lease is not None
    assert reclaimed.lease.legacy_format is False
    assert reclaimed.lease.shard_id == "@cos-4"
    assert reclaimed.lease.schema_version == PR_LEASE_SCHEMA_VERSION


def test_main_merge_lock_multithread_non_overlap(tmp_path: Path) -> None:
    """Multi-thread main_merge_lock must guarantee zero overlapping critical sections."""
    num_threads = 8
    iterations = 3
    registry = PRLeaseRegistry(leases_dir=tmp_path, lock_timeout_sec=15.0)
    barrier = threading.Barrier(num_threads)
    intervals: list[tuple[str, float, float]] = []
    intervals_lock = threading.Lock()

    def _worker(idx: int) -> None:
        shard_id = f"cos-mt-{idx}"
        barrier.wait(timeout=10.0)
        for it in range(iterations):
            with registry.main_merge_lock(
                shard_id,
                pr_number=200 + it,
                timeout_sec=30.0,
                lease_ttl_sec=30.0,
            ) as receipt:
                assert receipt.acquired is True
                assert receipt.shard_id == shard_id
                t_enter = time.perf_counter()
                time.sleep(0.01)
                t_exit = time.perf_counter()
                with intervals_lock:
                    intervals.append((shard_id, t_enter, t_exit))

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        futures = [pool.submit(_worker, i) for i in range(num_threads)]
        for f in futures:
            f.result()

    assert len(intervals) == num_threads * iterations
    intervals.sort(key=lambda item: item[1])
    for prev, curr in zip(intervals, intervals[1:]):
        assert prev[2] <= curr[1], f"Overlap detected between {prev} and {curr}"


def test_main_merge_lock_multiprocess_non_overlap(tmp_path: Path) -> None:
    """Multi-process main_merge_lock must guarantee zero overlapping critical sections."""
    num_procs = 4
    iterations = 3
    start_at = time.time() + 0.4

    with ProcessPoolExecutor(max_workers=num_procs) as pool:
        futures = [
            pool.submit(
                _mp_merge_lock_worker,
                str(tmp_path),
                f"cos-mp-{i}",
                iterations,
                0.02,
                start_at,
            )
            for i in range(num_procs)
        ]
        all_intervals = [item for f in futures for item in f.result()]

    assert len(all_intervals) == num_procs * iterations
    for shard_id, _, _, overlap_detected in all_intervals:
        assert overlap_detected is False, f"Concurrent critical section overlap in {shard_id}"

    all_intervals.sort(key=lambda item: item[1])
    for prev, curr in zip(all_intervals, all_intervals[1:]):
        assert prev[2] <= curr[1] + 1e-3, f"Timestamp overlap between {prev} and {curr}"


def _try_merge_after_ttl(leases_dir: Path, now: float) -> bool:
    registry = PRLeaseRegistry(leases_dir, clock=lambda: now)
    try:
        with registry.main_merge_lock("cos-waiter", timeout_sec=0.15):
            return True
    except TimeoutError:
        return False


def test_live_merge_owner_survives_ttl_across_processes(tmp_path: Path) -> None:
    registry = PRLeaseRegistry(tmp_path, clock=lambda: 1_700_000_000.0)
    # Spawn a fresh interpreter so the contender cannot inherit the thread lock or fd.
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        with registry.main_merge_lock("cos-holder", lease_ttl_sec=30) as receipt:
            after_ttl = receipt.expires_at + 1
            assert not pool.submit(_try_merge_after_ttl, tmp_path, after_ttl).result(timeout=15)
            meta = json.loads(Path(receipt.lock_path).read_text(encoding="utf-8"))
            assert meta["lock_token"] == receipt.lock_token
        assert not Path(receipt.lock_path).exists()
        assert pool.submit(_try_merge_after_ttl, tmp_path, after_ttl).result(timeout=15)


def test_main_merge_lock_stale_recovery_and_timeout(tmp_path: Path) -> None:
    """main_merge_lock recovers stale crashed-holder leases and raises TimeoutError when held."""
    # 1. Stale crashed-holder recovery past lease_ttl_sec.
    now = [1_700_000_000.0]
    stale_meta: dict[str, Any] = {
        "shard_id": "cos-crashed",
        "pr_number": 55,
        "lock_token": "dead-token-123",
        "acquired_at": now[0] - 60.0,
        "expires_at": now[0] - 30.0,
        "pid": 999999,
    }
    meta_path = tmp_path / ".main_merge.lock.meta"
    meta_path.write_text(json.dumps(stale_meta), encoding="utf-8")

    registry = PRLeaseRegistry(leases_dir=tmp_path, clock=lambda: now[0])
    with registry.main_merge_lock("cos-live", pr_number=56, timeout_sec=5.0, lease_ttl_sec=30.0) as receipt:
        assert receipt.acquired is True
        assert receipt.reclaimed_stale is True
        assert receipt.shard_id == "cos-live"
        assert receipt.lock_token != "dead-token-123"
    assert not meta_path.exists()

    # 2. TimeoutError when lock is actively held by another shard.
    real_registry = PRLeaseRegistry(leases_dir=tmp_path)
    held_event = threading.Event()
    release_event = threading.Event()

    def _holder() -> None:
        with real_registry.main_merge_lock("cos-holder", pr_number=57, timeout_sec=5.0, lease_ttl_sec=30.0):
            held_event.set()
            release_event.wait(timeout=5.0)

    t = threading.Thread(target=_holder)
    t.start()
    try:
        assert held_event.wait(timeout=5.0)
        with pytest.raises(TimeoutError):
            with real_registry.main_merge_lock("cos-waiter", pr_number=58, timeout_sec=0.15, lease_ttl_sec=30.0):
                pass
    finally:
        release_event.set()
        t.join(timeout=5.0)


def test_list_reap_reenter_and_default_path_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers list_leases, reap_expired_leases, allow_same_owner_reenter, and FRACTALPUS_OPS_DIR."""
    now = [1_700_000_000.0]
    registry = PRLeaseRegistry(leases_dir=tmp_path / "leases", clock=lambda: now[0])

    # Claim PR 1 (short TTL) and PR 2 (long TTL).
    r1 = registry.claim_pr(1, "cos-a", ttl_sec=30.0)
    r2 = registry.claim_pr(2, "cos-b", ttl_sec=300.0)
    assert r1.acquired is True
    assert r2.acquired is True

    # Reentry requires both explicit opt-in and the current token.
    denied = registry.claim_pr(2, "cos-b", ttl_sec=300.0, allow_same_owner_reenter=False)
    assert denied.acquired is False
    assert denied.reason == "lease_held"

    reentered = registry.claim_pr(
        2, "cos-b", ttl_sec=400.0, allow_same_owner_reenter=True, lease_token=r2.lease_token
    )
    assert reentered.acquired is True
    assert reentered.reason == "reentered"

    # Advance clock so PR 1 expires while PR 2 remains active.
    now[0] += 45.0
    active_only = registry.list_leases(include_expired=False)
    all_leases = registry.list_leases(include_expired=True)
    assert [lease.pr_number for lease in active_only] == [2]
    assert sorted(lease.pr_number for lease in all_leases) == [1, 2]

    # reap_expired_leases removes PR 1 only and returns summary.
    reaped = registry.reap_expired_leases()
    assert len(reaped) == 1
    assert reaped[0]["pr_number"] == 1
    assert reaped[0]["shard_id"] == "cos-a"
    assert reaped[0]["lease_token"] == r1.lease_token
    assert "expired_at" in reaped[0]
    assert registry.inspect_lease(1) is None
    assert registry.inspect_lease(2) is not None

    # Default path resolution via FRACTALPUS_OPS_DIR env var.
    custom_ops = tmp_path / "custom_ops_runtime"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(custom_ops))
    assert resolve_default_leases_dir(repo_root=tmp_path) == custom_ops / "cos_pr_leases"

    # Fallback to <repo_root>/.ops/cos_pr_leases when env var is unset and no config overrides it.
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    isolated_repo = tmp_path / "isolated_repo"
    isolated_repo.mkdir()
    assert resolve_default_leases_dir(repo_root=isolated_repo) == isolated_repo / ".ops" / "cos_pr_leases"
