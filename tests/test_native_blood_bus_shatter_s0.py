"""Benchmarks, parity checks, and concurrency tests for Blood/Python S0 bus & shatter."""

from __future__ import annotations

import json
import multiprocessing
import threading
import time
from pathlib import Path

from fractalpus.bus import merkle_s0, shatter

ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def _mp_append_worker(chain_path: str, proc_id: int, count: int) -> None:
    """Top-level helper for Windows spawn-safe multi-process Merkle append test."""
    chain = merkle_s0.MerkleProvenanceChain(chain_path)
    for i in range(count):
        chain.append(
            "mp_event",
            {"proc": proc_id, "idx": i},
            actor=f"proc-{proc_id}",
        )


def _build_realistic_wave_repo(root: Path, clusters: int = 12, per_cluster: int = 5) -> list[str]:
    """Create a realistic 60-file multi-module Python repo with disjoint clusters."""
    rel_files: list[str] = []
    for c in range(clusters):
        pkg = root / f"pkg_{c:02d}"
        pkg.mkdir(parents=True, exist_ok=True)
        for i in range(per_cluster):
            fname = f"mod_{i}.py"
            fpath = pkg / fname
            if i == 0:
                fpath.write_text(f'VALUE = {c}\n', encoding="utf-8")
            else:
                prev_mod = f"mod_{i - 1}"
                fpath.write_text(
                    f"from .{prev_mod} import VALUE as PREV_VALUE\n"
                    f"VALUE = PREV_VALUE + {i}\n",
                    encoding="utf-8",
                )
            rel_files.append(f"pkg_{c:02d}/{fname}")
    return rel_files


def test_sha256_standard_vector_and_merkle_determinism(tmp_path: Path) -> None:
    assert merkle_s0.sha256_hex("abc") == ABC_SHA256
    assert merkle_s0.sha256_hex(b"abc") == ABC_SHA256

    # Empty, 1, 2, 3 (odd leaf duplication), 8 leaves
    empty_root = merkle_s0.compute_merkle_root([])
    assert empty_root == merkle_s0.sha256_hex(b"")

    for count in (1, 2, 3, 8):
        leaves = [merkle_s0.sha256_hex(f"leaf-{i}") for i in range(count)]
        root_a = merkle_s0.compute_merkle_root(leaves)
        root_b = merkle_s0.compute_merkle_root(list(leaves))
        assert root_a == root_b
        assert len(root_a) == 64

    # Verify odd leaf duplication explicitly for 3 leaves (leaves are hashed first)
    l0, l1, l2 = [merkle_s0.sha256_hex(f"leaf-{i}") for i in range(3)]
    hl0, hl1, hl2 = (merkle_s0.sha256_hex(x) for x in (l0, l1, l2))
    h01 = merkle_s0.sha256_hex(f"{hl0}{hl1}")
    h22 = merkle_s0.sha256_hex(f"{hl2}{hl2}")
    expected_3 = merkle_s0.sha256_hex(f"{h01}{h22}")
    assert merkle_s0.compute_merkle_root([l0, l1, l2]) == expected_3

    # Provenance chain append -> verify -> single-byte tamper detection
    chain_path = tmp_path / "provenance.jsonl"
    chain = merkle_s0.MerkleProvenanceChain(chain_path)
    for i in range(5):
        receipt = chain.append("unit_event", {"i": i}, actor="tester")
        assert receipt["schema_version"] == merkle_s0.MERKLE_SCHEMA_VERSION
        assert receipt["seq"] == i

    ok_res = chain.verify()
    assert ok_res["ok"] is True
    assert ok_res["valid"] is True
    assert ok_res["length"] == 5

    entries = chain.entries()
    assert [e["seq"] for e in entries] == list(range(5))

    # Mutate a single byte in the middle JSONL line
    lines = chain_path.read_text(encoding="utf-8").splitlines()
    mid = json.loads(lines[2])
    mid["actor"] = "Xester"
    lines[2] = json.dumps(mid, separators=(",", ":"), sort_keys=True)
    chain_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    bad_res = chain.verify()
    assert bad_res["valid"] is False
    assert len(bad_res["errors"]) > 0


def test_shatter_benchmark_60_files_under_10ms_p95(tmp_path: Path) -> None:
    rel_files = _build_realistic_wave_repo(tmp_path, clusters=12, per_cluster=5)
    assert len(rel_files) == 60

    edges = merkle_s0.extract_fast_import_edges(tmp_path, rel_files)
    assert len(edges) > 0

    # Warm up once
    warm = merkle_s0.shatter_graph_s0(rel_files, edges=edges, repo_root=tmp_path)
    assert warm["ok"] is True
    assert warm["disjoint_verified"] is True
    assert warm["overlap_count"] == 0
    assert warm["lane_count"] == 12

    samples_ms: list[float] = []
    for _ in range(50):
        t0 = time.perf_counter()
        res = merkle_s0.shatter_graph_s0(rel_files, edges=edges, repo_root=tmp_path)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        samples_ms.append(elapsed_ms)
        assert res["disjoint_verified"] is True
        assert res["overlap_count"] == 0
        assert res["lane_count"] == 12

    samples_ms.sort()
    p50 = samples_ms[len(samples_ms) // 2]
    p95 = samples_ms[int(len(samples_ms) * 0.95) - 1]
    mx = samples_ms[-1]
    print(f"SHATTER_BENCH p50={p50:.3f}ms p95={p95:.3f}ms max={mx:.3f}ms")

    assert p95 < 10.0, f"Expected p95 < 10.0ms, got {p95:.3f}ms"

    # Also test shatter_wave_fast_s0 with append_merkle=False
    fast_res = shatter.shatter_wave_fast_s0(
        tmp_path,
        rel_files,
        edges=edges,
        wave_id="bench-wave",
        append_merkle=False,
    )
    assert fast_res["ok"] is True
    assert fast_res["disjoint_verified"] is True
    assert fast_res["lane_count"] == 12


def test_schema_parity_and_overlap_verification(tmp_path: Path) -> None:
    rel_files = _build_realistic_wave_repo(tmp_path, clusters=3, per_cluster=2)
    res = merkle_s0.shatter_graph_s0(rel_files, repo_root=tmp_path)

    required_keys = {
        "schema_version",
        "ok",
        "engine",
        "used_native",
        "elapsed_ms",
        "file_count",
        "lane_count",
        "disjoint_verified",
        "overlap_count",
        "overlaps",
        "lanes",
        "edges",
        "wave_levels",
        "merkle_root",
    }
    assert required_keys.issubset(res.keys())
    assert res["schema_version"] == merkle_s0.SHATTER_S0_SCHEMA_VERSION
    assert res["file_count"] == len(rel_files)
    assert res["lane_count"] == 3
    assert res["disjoint_verified"] is True
    assert res["overlap_count"] == 0
    assert len(res["merkle_root"]) == 64

    # Disjoint lanes parity
    disjoint_lanes = [
        {"slot": "L1", "files": ["a.py", "b.py"], "owned_files": ["a.py", "b.py"]},
        {"slot": "L2", "files": ["c.py", "d.py"], "owned_files": ["c.py", "d.py"]},
    ]
    s0_disjoint = merkle_s0.verify_lanes_disjoint_s0(disjoint_lanes)
    shatter_disjoint = shatter._collect_cross_lane_overlaps(disjoint_lanes)
    assert s0_disjoint["disjoint_verified"] is True
    assert s0_disjoint["overlap_count"] == 0
    assert len(shatter_disjoint) == 0

    # Overlapping lanes parity
    overlap_lanes = [
        {"slot": "L1", "files": ["a.py", "shared.py"], "owned_files": ["a.py", "shared.py"]},
        {"slot": "L2", "files": ["shared.py", "c.py"], "owned_files": ["shared.py", "c.py"]},
    ]
    s0_overlap = merkle_s0.verify_lanes_disjoint_s0(overlap_lanes)
    shatter_overlap = shatter._collect_cross_lane_overlaps(overlap_lanes)
    assert s0_overlap["disjoint_verified"] is False
    assert s0_overlap["overlap_count"] >= 1
    assert len(shatter_overlap) >= 1


def test_merkle_concurrent_multithreaded(tmp_path: Path) -> None:
    chain_path = tmp_path / "mt_merkle.jsonl"
    chain = merkle_s0.MerkleProvenanceChain(chain_path)

    threads: list[threading.Thread] = []
    errors: list[BaseException] = []

    def _worker(tid: int) -> None:
        try:
            for i in range(20):
                chain.append("mt_event", {"tid": tid, "i": i}, actor=f"t-{tid}")
        except (OSError, RuntimeError, TimeoutError, AssertionError, ValueError) as exc:  # pragma: no cover
            errors.append(exc)

    for tid in range(8):
        t = threading.Thread(target=_worker, args=(tid,))
        threads.append(t)
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors
    ver = chain.verify()
    assert ver["valid"] is True
    assert ver["length"] == 160
    seqs = [e["seq"] for e in chain.entries()]
    assert seqs == list(range(160))


def test_merkle_concurrent_multiprocess(tmp_path: Path) -> None:
    chain_path = tmp_path / "mp_merkle.jsonl"
    ctx = multiprocessing.get_context("spawn")
    procs = [
        ctx.Process(target=_mp_append_worker, args=(str(chain_path), pid, 15))
        for pid in range(4)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30)
        assert p.exitcode == 0

    chain = merkle_s0.MerkleProvenanceChain(chain_path)
    ver = chain.verify()
    assert ver["valid"] is True
    assert ver["length"] == 60
    seqs = [e["seq"] for e in chain.entries()]
    assert seqs == list(range(60))


def test_bus_state_store_transitions_and_fenced_leases(tmp_path: Path) -> None:
    store_path = tmp_path / "bus_state.json"
    store = merkle_s0.BusStateStore(store_path)

    # Valid state machine lifecycle
    chain_states = ["claimed", "in_progress", "in_review", "completed", "retired"]
    prev = None
    for nxt in chain_states:
        res = store.transition("slot-1", nxt, holder="worker-a")
        assert res["ok"] is True
        assert res["prev_state"] == prev
        assert res["state"] == nxt
        prev = nxt

    # Invalid transition from retired -> in_progress must fail cleanly
    bad = store.transition("slot-1", "in_progress", holder="worker-b")
    assert bad["ok"] is False
    assert store.get_state("slot-1")["state"] == "retired"

    # Exclusive lease acquire/release with monotonic fence
    acq1 = store.acquire_lease("res-alpha", "holder-1", ttl_seconds=60.0)
    assert acq1["ok"] is True
    assert acq1["acquired"] is True
    fence1 = acq1["fence"]

    # Contested acquire must fail while held
    contested = store.acquire_lease("res-alpha", "holder-2", ttl_seconds=60.0)
    assert contested["acquired"] is False

    # Wrong holder release fails
    wrong_holder = store.release_lease("res-alpha", "holder-2", fence=fence1)
    assert wrong_holder["released"] is False

    # Stale fence release fails
    stale_fence = store.release_lease("res-alpha", "holder-1", fence=fence1 - 1)
    assert stale_fence["released"] is False

    # Valid release succeeds
    rel1 = store.release_lease("res-alpha", "holder-1", fence=fence1)
    assert rel1["ok"] is True
    assert rel1["released"] is True

    # Re-acquire gets strictly greater fence
    acq2 = store.acquire_lease("res-alpha", "holder-2", ttl_seconds=60.0)
    assert acq2["ok"] is True
    assert acq2["acquired"] is True
    assert acq2["fence"] > fence1

    # Provenance chain stays valid
    prov = store.verify_provenance()
    assert prov["valid"] is True
    assert prov["length"] >= 7


def test_bus_state_store_multithreaded_exclusive_lease(tmp_path: Path) -> None:
    store = merkle_s0.BusStateStore(tmp_path / "mt_lease.json")
    winners: list[tuple[str, int]] = []
    lock = threading.Lock()

    def _contend(idx: int) -> None:
        holder = f"worker-{idx}"
        res = store.acquire_lease("shared-res", holder, ttl_seconds=60.0)
        if res["acquired"]:
            with lock:
                winners.append((holder, res["fence"]))

    threads = [threading.Thread(target=_contend, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert len(winners) == 1
    holder, fence = winners[0]
    rel = store.release_lease("shared-res", holder, fence=fence)
    assert rel["released"] is True
    assert store.verify_provenance()["valid"] is True
