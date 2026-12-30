"""Behavioral tests for fractalpus.ghost_hands.shared_world_state."""

from __future__ import annotations

import concurrent.futures
import hashlib
import multiprocessing
import threading
import time
from pathlib import Path

import pytest

from fractalpus.ghost_hands.shared_world_state import (
    AtlasEntry,
    AtlasLookupResult,
    FabricMetrics,
    LeaseResult,
    ResourceLease,
    SharedWorldStateFabric,
)


def _proc_try_acquire(db_path: str, resource_kind: str, resource_id: str, agent_id: str, now_ms: int) -> tuple[bool, str, str]:
    """Top-level helper for ProcessPoolExecutor (Windows spawn-safe)."""
    with SharedWorldStateFabric(db_path=db_path, prefer_native=False) as fabric:
        res = fabric.acquire_lease(resource_kind, resource_id, agent_id, ttl_ms=30_000, now_ms=now_ms)
        return (res.ok, res.status, res.holder_agent_id)


def _proc_disjoint_and_atlas(db_path: str, agent_idx: int, now_ms: int) -> tuple[bool, bool]:
    """Acquire a disjoint lease and write/read a shared atlas entry across processes."""
    agent_id = f"proc-agent-{agent_idx}"
    with SharedWorldStateFabric(db_path=db_path, prefer_native=False) as fabric:
        lease_res = fabric.acquire_lease("chrome_profile", f"profile-{agent_idx}", agent_id, ttl_ms=30_000, now_ms=now_ms)
        fabric.put_atlas(
            key="shared/desktop-state",
            kind="ui_tree",
            payload_json=f'{{"writer": "{agent_id}"}}',
            dirty_hash="hash-v1",
            author_agent_id=agent_id,
            ttl_ms=60_000,
            now_ms=now_ms,
        )
        lookup = fabric.get_atlas("shared/desktop-state", expected_dirty_hash="hash-v1", now_ms=now_ms + 5)
        return (lease_res.ok, lookup.ok)


# ---------------------------------------------------------------------------
# 1. Disjoint lease contention, renewal, release, wrong-token denial, TTL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("resource_kind", ["hdesk", "hwnd", "chrome_profile", "input_lock"])
def test_lease_lifecycle_and_wrong_token_denial(resource_kind: str) -> None:
    with SharedWorldStateFabric(prefer_native=False) as fabric:
        t0 = 1_000
        res1 = fabric.acquire_lease(resource_kind, "res-1", "agent-a", ttl_ms=5_000, now_ms=t0)
        assert isinstance(res1, LeaseResult)
        assert res1.ok is True
        assert isinstance(res1.lease, ResourceLease)
        assert res1.lease.resource_kind == resource_kind
        assert res1.lease.resource_id == "res-1"
        assert res1.lease.agent_id == "agent-a"
        assert res1.lease.expires_at_ms == t0 + 5_000
        token = res1.lease.lease_token
        gen1 = res1.lease.generation

        # Different agent blocked while unexpired
        conflict = fabric.acquire_lease(resource_kind, "res-1", "agent-b", ttl_ms=5_000, now_ms=t0 + 1_000)
        assert conflict.ok is False
        assert conflict.status == "LEASE_CONFLICT"
        assert conflict.holder_agent_id == "agent-a"
        assert conflict.expires_at_ms == t0 + 5_000
        assert conflict.generation == gen1

        # Same agent re-acquiring refreshes lease and increments generation
        reacq = fabric.acquire_lease(resource_kind, "res-1", "agent-a", ttl_ms=5_000, now_ms=t0 + 1_500)
        assert reacq.ok is True
        assert reacq.lease is not None
        assert reacq.lease.generation > gen1
        token = reacq.lease.lease_token

        # Owner renew succeeds
        renewed = fabric.renew_lease(resource_kind, "res-1", "agent-a", token, ttl_ms=10_000, now_ms=t0 + 2_000)
        assert renewed.ok is True
        assert renewed.lease is not None
        assert renewed.lease.expires_at_ms == t0 + 12_000

        # Wrong-token renew denied
        bad_renew = fabric.renew_lease(resource_kind, "res-1", "agent-a", "wrong-token", ttl_ms=10_000, now_ms=t0 + 2_500)
        assert bad_renew.ok is False

        # Wrong-token release denied and lease stays held
        bad_rel = fabric.release_lease(resource_kind, "res-1", "agent-a", "wrong-token")
        assert bad_rel.ok is False
        still_held = fabric.acquire_lease(resource_kind, "res-1", "agent-b", ttl_ms=5_000, now_ms=t0 + 3_000)
        assert still_held.ok is False
        assert still_held.status == "LEASE_CONFLICT"

        # Wrong-agent release denied
        wrong_agent_rel = fabric.release_lease(resource_kind, "res-1", "agent-b", token)
        assert wrong_agent_rel.ok is False

        # Owner release succeeds, then agent-b can acquire
        rel = fabric.release_lease(resource_kind, "res-1", "agent-a", token)
        assert rel.ok is True
        takeover = fabric.acquire_lease(resource_kind, "res-1", "agent-b", ttl_ms=5_000, now_ms=t0 + 3_100)
        assert takeover.ok is True
        assert takeover.lease is not None
        assert takeover.lease.agent_id == "agent-b"


def test_lease_ttl_expiry_takeover() -> None:
    with SharedWorldStateFabric(prefer_native=False) as fabric:
        t0 = 10_000
        res1 = fabric.acquire_lease("input_lock", "global", "agent-a", ttl_ms=500, now_ms=t0)
        assert res1.ok is True

        # Still held 1ms before expiry
        too_early = fabric.acquire_lease("input_lock", "global", "agent-b", ttl_ms=500, now_ms=t0 + 499)
        assert too_early.ok is False
        assert too_early.status == "LEASE_CONFLICT"

        # Expired at now_ms == expires_at_ms -> takeover allowed
        takeover = fabric.acquire_lease("input_lock", "global", "agent-b", ttl_ms=500, now_ms=t0 + 500)
        assert takeover.ok is True
        assert takeover.lease is not None
        assert takeover.lease.agent_id == "agent-b"


def test_concurrent_same_resource_contention_zero_collisions() -> None:
    with SharedWorldStateFabric(prefer_native=False) as fabric:
        n_agents = 32
        barrier = threading.Barrier(n_agents)
        t0 = 50_000

        def worker(i: int) -> LeaseResult:
            barrier.wait()
            return fabric.acquire_lease("hdesk", "desktop-0", f"agent-{i}", ttl_ms=10_000, now_ms=t0)

        with concurrent.futures.ThreadPoolExecutor(max_workers=n_agents) as pool:
            results = list(pool.map(worker, range(n_agents)))

        winners = [r for r in results if r.ok]
        conflicts = [r for r in results if not r.ok and r.status == "LEASE_CONFLICT"]
        assert len(winners) == 1
        assert len(conflicts) == n_agents - 1

        m = fabric.metrics()
        assert isinstance(m, FabricMetrics)
        assert m.active_leases == 1
        assert m.lease_conflicts == n_agents - 1


# ---------------------------------------------------------------------------
# 2. Stale-delta invalidation & monotonic generation
# ---------------------------------------------------------------------------


def test_atlas_ttl_expiry_dirty_hash_and_invalidation() -> None:
    with SharedWorldStateFabric(prefer_native=False) as fabric:
        t0 = 100_000
        e1 = fabric.put_atlas("k1", "ax_tree", '{"nodes": 1}', "hash-1", "agent-a", ttl_ms=1_000, now_ms=t0)
        e2 = fabric.put_atlas("k2", "ax_tree", '{"nodes": 2}', "hash-1", "agent-a", ttl_ms=1_000, now_ms=t0)
        e3 = fabric.put_atlas("k3", "ax_tree", '{"nodes": 3}', "hash-2", "agent-b", ttl_ms=1_000, now_ms=t0)
        assert isinstance(e1, AtlasEntry)
        assert e1.generation < e2.generation < e3.generation

        # Fresh hit
        hit = fabric.get_atlas("k1", expected_dirty_hash="hash-1", now_ms=t0 + 250)
        assert isinstance(hit, AtlasLookupResult)
        assert hit.ok is True
        assert hit.entry is not None
        assert hit.entry.payload_json == '{"nodes": 1}'
        assert hit.age_ms == 250

        # Dirty-hash mismatch
        mismatch = fabric.get_atlas("k1", expected_dirty_hash="hash-stale", now_ms=t0 + 300)
        assert mismatch.ok is False
        assert mismatch.status == "DIRTY_HASH_MISMATCH"

        # TTL expiry (now_ms - updated_at_ms > ttl_ms)
        expired = fabric.get_atlas("k1", expected_dirty_hash="hash-1", now_ms=t0 + 1_001)
        assert expired.ok is False
        assert expired.status == "ATLAS_EXPIRED"

        # Explicit invalidation by dirty_hash removes remaining entry k2 (k1 was evicted on TTL expiry)
        removed_by_hash = fabric.invalidate_atlas("hash-1")
        assert removed_by_hash == 1
        assert fabric.get_atlas("k1", now_ms=t0 + 100).ok is False
        assert fabric.get_atlas("k2", now_ms=t0 + 100).ok is False

        # k3 still valid, then invalidated by key
        assert fabric.get_atlas("k3", expected_dirty_hash="hash-2", now_ms=t0 + 100).ok is True
        removed_by_key = fabric.invalidate_atlas("k3")
        assert removed_by_key == 1
        assert fabric.get_atlas("k3", now_ms=t0 + 100).ok is False

        m = fabric.metrics()
        assert m.atlas_hits >= 2
        assert m.atlas_misses >= 2
        assert 0.0 <= m.atlas_hit_rate <= 1.0


# ---------------------------------------------------------------------------
# 3. Concurrent multi-agent freshness & hit-rate scaling (1 -> 10 -> 50 -> 100)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("agent_count", [1, 10, 50, 100])
def test_scaling_tiers_zero_collisions_and_high_hit_rate(agent_count: int) -> None:
    with SharedWorldStateFabric(prefer_native=False) as fabric:
        t0 = int(time.monotonic() * 1000)
        # Seed shared atlas once (simulates initial observation)
        fabric.put_atlas("desktop/root", "ax_tree", '{"ok": true}', "h-root", "seed", ttl_ms=60_000, now_ms=t0)

        def run_agent(i: int) -> tuple[bool, int]:
            lease_res = fabric.acquire_lease("hwnd", f"hwnd-{i}", f"agent-{i}", ttl_ms=30_000, now_ms=t0)
            hits = 0
            for _ in range(5):
                lookup = fabric.get_atlas("desktop/root", expected_dirty_hash="h-root", now_ms=t0 + 10)
                if lookup.ok:
                    hits += 1
            return (lease_res.ok, hits)

        with concurrent.futures.ThreadPoolExecutor(max_workers=agent_count) as pool:
            outcomes = list(pool.map(run_agent, range(agent_count)))

        assert all(ok for ok, _ in outcomes)
        total_hits = sum(hits for _, hits in outcomes)
        assert total_hits == agent_count * 5
        m = fabric.metrics()
        assert m.lease_conflicts == 0
        assert m.atlas_hit_rate == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 4. Multi-process shared SQLite db_path contention
# ---------------------------------------------------------------------------


def test_multiprocess_sqlite_lease_contention_and_shared_atlas(tmp_path: Path) -> None:
    db_path = str(tmp_path / "world_state.db")
    t0 = 200_000
    n_procs = 4
    mp_ctx = multiprocessing.get_context("spawn")

    with concurrent.futures.ProcessPoolExecutor(max_workers=n_procs, mp_context=mp_ctx) as pool:
        futures = [pool.submit(_proc_try_acquire, db_path, "hdesk", "shared-desk", f"proc-{i}", t0) for i in range(n_procs)]
        results = [f.result(timeout=30) for f in futures]

    winners = [r for r in results if r[0]]
    conflicts = [r for r in results if not r[0] and r[1] == "LEASE_CONFLICT"]
    assert len(winners) == 1
    assert len(conflicts) == n_procs - 1

    with concurrent.futures.ProcessPoolExecutor(max_workers=n_procs, mp_context=mp_ctx) as pool:
        disjoint_futures = [pool.submit(_proc_disjoint_and_atlas, db_path, i, t0 + 100) for i in range(n_procs)]
        disjoint_results = [f.result(timeout=30) for f in disjoint_futures]

    assert all(lease_ok and atlas_ok for lease_ok, atlas_ok in disjoint_results)


# ---------------------------------------------------------------------------
# 5. Native/Python parity & fail-closed SHA-256 mismatch fallback
# ---------------------------------------------------------------------------


def test_fail_closed_sha256_mismatch(tmp_path: Path) -> None:
    dummy_bin = tmp_path / "world_state_s0_dummy.exe"
    dummy_bytes = b"not-a-real-native-binary-payload"
    dummy_bin.write_bytes(dummy_bytes)
    actual_sha = hashlib.sha256(dummy_bytes).hexdigest()
    wrong_sha = "0" * 64

    with SharedWorldStateFabric(binary_path=dummy_bin, expected_sha256=wrong_sha, prefer_native=True) as fabric:
        assert fabric.used_native is False
        assert fabric.binary_sha256.lower() == actual_sha.lower()
        assert fabric.fallback_reason == "sha256_mismatch"

        m = fabric.metrics()
        assert m.used_native is False
        assert m.binary_sha256.lower() == actual_sha.lower()
        assert m.fallback_reason == "sha256_mismatch"


def test_fail_closed_binary_not_found_and_native_disabled(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.exe"
    with SharedWorldStateFabric(binary_path=missing, prefer_native=True) as fabric:
        assert fabric.used_native is False
        assert fabric.binary_sha256 == ""
        assert fabric.fallback_reason == "binary_not_found"

    with SharedWorldStateFabric(prefer_native=False) as fabric:
        assert fabric.used_native is False
        assert fabric.fallback_reason == "native_disabled"
