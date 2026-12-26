"""Blood 2C native memory benchmark and 200-record bi-temporal PPR tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.research.bitemporal_pyramid import (
    BiTemporalHypergraph,
    compute_content_sha256,
    make_claim_id,
)
from fractalpus.stigmergic_board.pheromone import Pheromone

REPO_ROOT = Path(__file__).resolve().parents[1]
MEMORY_DIR = REPO_ROOT / "fractalpus-native" / "memory"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

BENCHMARK_QUERY = "fractalpus-native/memory bitemporal ppr hypergraph"
BENCHMARK_GLOBS = "fractalpus-native/memory/**"


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


@pytest.fixture(scope="module")
def memory_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")
    if not MEMORY_DIR.is_dir():
        pytest.skip(f"Native memory package directory not present yet: {MEMORY_DIR}")

    build_dir = tmp_path_factory.mktemp("blood_2c_memory_build")
    cache_db = build_dir / "blood_cache.db"
    out_bin = build_dir / (
        "fractalpus-memory.exe" if sys.platform == "win32" else "fractalpus-memory"
    )

    build_cmd = [
        str(blood_bin),
        "build",
        "--release",
        "--db",
        str(cache_db),
        "-o",
        str(out_bin),
    ]
    try:
        res = subprocess.run(
            build_cmd,
            cwd=str(MEMORY_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res.returncode != 0:
            pytest.fail(
                f"blood build --release failed (rc={res.returncode}):\n"
                f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )
        assert out_bin.is_file(), f"Expected built binary at {out_bin}"
        yield out_bin
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(cache_db)],
            cwd=str(MEMORY_DIR),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    lines = [json.dumps(rec, ensure_ascii=False, sort_keys=True) for rec in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def _generate_200_record_graph(base_dir: Path) -> dict[str, Any]:
    """Generate a deterministic 200-record graph across pyramid, graveyard, and pheromones."""
    base_dir.mkdir(parents=True, exist_ok=True)
    pyramid_path = base_dir / "prior_art_pyramid.jsonl"
    graveyard_path = base_dir / "graveyard.jsonl"
    pheromones_path = base_dir / "pheromones.jsonl"

    base_valid = "2025-01-15T00:00:00Z"
    past_invalid = "2025-06-01T00:00:00Z"
    future_ingested = "2030-01-01T00:00:00Z"

    # ------------------------------------------------------------------
    # 1. prior_art_pyramid.jsonl (100 records)
    #    70 active, 15 superseded, 10 expired, 5 future-ingested
    # ------------------------------------------------------------------
    pyramid_records: list[dict[str, Any]] = []
    hop1_claim_ids: list[str] = []

    def _make_pyramid(
        idx: int,
        *,
        summary: str,
        t_valid: str = base_valid,
        t_invalid: str | None = None,
        t_tx_ingested: str = base_valid,
        superseded_by: str | None = None,
        parent_record_ids: list[str] | None = None,
        entities: list[str] | None = None,
        tags: list[str] | None = None,
        source_url: str | None = None,
    ) -> dict[str, Any]:
        url = source_url or f"https://example.invalid/prior-art/{idx:03d}"
        sha = compute_content_sha256(f"{url}|{summary}")
        claim_id = make_claim_id(url, sha, t_valid)
        return {
            "claim_id": claim_id,
            "source_url": url,
            "content_sha256": sha,
            "summary": summary,
            "valid_from": t_valid,
            "invalid_at": t_invalid,
            "t_valid": t_valid,
            "t_invalid": t_invalid,
            "t_tx_ingested": t_tx_ingested,
            "superseded_by": superseded_by,
            "parent_record_ids": list(parent_record_ids or []),
            "entities": list(entities or []),
            "tags": list(tags or []),
        }

    # Active hop-1 claims (25 records, indices 0..24) directly matching query terms.
    for i in range(25):
        bridge_ent = f"bridge_topic_{i % 5}"
        rec = _make_pyramid(
            i,
            summary=(
                f"Active claim {i:02d}: fractalpus-native/memory bitemporal ppr "
                f"hypergraph ranking note with {bridge_ent}"
            ),
            entities=["bitemporal", "ppr", "hypergraph", bridge_ent, f"node_{i:02d}"],
            tags=["prior_art", "bench", "active"],
        )
        pyramid_records.append(rec)
        hop1_claim_ids.append(rec["claim_id"])

    # Active hop-2 claims (25 records, indices 25..49) with NO direct query tokens;
    # reachable only via parent_record_ids or bridge entities from hop-1 claims.
    for i in range(25, 50):
        parent_id = hop1_claim_ids[i % len(hop1_claim_ids)]
        bridge_ent = f"bridge_topic_{i % 5}"
        rec = _make_pyramid(
            i,
            summary=(
                f"Secondary dossier {i:02d}: archival citation linkage through "
                f"{bridge_ent} and relay_{i % 7}"
            ),
            source_url=f"https://example.invalid/archive/item-{i:03d}",
            parent_record_ids=[parent_id],
            entities=[bridge_ent, f"relay_{i % 7}", f"artifact_{i:02d}"],
            tags=["citation", "secondary", "chain"],
        )
        pyramid_records.append(rec)

    # Active background claims (20 records, indices 50..69)
    for i in range(50, 70):
        parent_id = pyramid_records[25 + (i % 25)]["claim_id"]
        rec = _make_pyramid(
            i,
            summary=f"Background note {i:02d}: scheduler throughput study for shard_{i % 4}",
            source_url=f"https://example.invalid/study/shard-{i:03d}",
            parent_record_ids=[parent_id] if i % 2 == 0 else [],
            entities=[f"shard_{i % 4}", "throughput", f"cohort_{i % 3}"],
            tags=["study", "background"],
        )
        pyramid_records.append(rec)

    # Superseded claims (15 records, indices 70..84)
    for i in range(70, 85):
        replacement_id = hop1_claim_ids[i % len(hop1_claim_ids)]
        rec = _make_pyramid(
            i,
            summary=(
                f"Superseded claim {i:02d}: outdated bitemporal ppr hypergraph "
                f"baseline replaced by newer revision"
            ),
            t_invalid=past_invalid,
            superseded_by=replacement_id,
            entities=["bitemporal", "ppr", "hypergraph", f"legacy_{i:02d}"],
            tags=["prior_art", "superseded"],
        )
        pyramid_records.append(rec)

    # Expired claims (10 records, indices 85..94)
    for i in range(85, 95):
        rec = _make_pyramid(
            i,
            summary=(
                f"Expired claim {i:02d}: deprecated hypergraph index note for "
                f"window_{i % 4}"
            ),
            t_invalid=past_invalid,
            superseded_by=None,
            entities=["hypergraph", "bitemporal", f"window_{i % 4}"],
            tags=["prior_art", "expired"],
        )
        pyramid_records.append(rec)

    # Future-ingested claims (5 records, indices 95..99)
    for i in range(95, 100):
        rec = _make_pyramid(
            i,
            summary=(
                f"Future claim {i:02d}: upcoming fractalpus-native/memory bitemporal "
                f"ppr hypergraph projection"
            ),
            t_valid="2030-01-01T00:00:00Z",
            t_tx_ingested=future_ingested,
            entities=["bitemporal", "ppr", "hypergraph", f"future_{i:02d}"],
            tags=["prior_art", "future"],
        )
        pyramid_records.append(rec)

    assert len(pyramid_records) == 100

    # ------------------------------------------------------------------
    # 2. graveyard.jsonl (60 records)
    #    48 active, 12 superseded/expired
    # ------------------------------------------------------------------
    graveyard_records: list[dict[str, Any]] = []
    for i in range(60):
        is_active = i < 48
        scar_id = f"scar-{i:04d}"
        parents: list[str] = []
        if i % 3 == 0:
            parents.append(hop1_claim_ids[i % len(hop1_claim_ids)])
        if i > 0 and i % 4 == 0:
            parents.append(f"scar-{i - 1:04d}")
        relevant_glob = i % 2 == 0
        owned_globs = (
            ["fractalpus-native/memory/**"]
            if relevant_glob
            else [f"fractalpus/module_{i % 5}/**"]
        )
        rec = {
            "scar_id": scar_id,
            "kind": "harvested_scar",
            "symptom": (
                f"Scar {i:02d}: {'stale bitemporal edge weight' if relevant_glob else 'timeout in worker batch'}"
            ),
            "antibody_advice": (
                f"Revalidate {'ppr hypergraph index' if relevant_glob else 'retry backoff window'} for case {i:02d}"
            ),
            "owned_globs": owned_globs,
            "tags": ["graveyard", "scar", "active" if is_active else "retired"],
            "entities": (
                ["bitemporal", "ppr", "hypergraph", f"bridge_topic_{i % 5}"]
                if relevant_glob
                else [f"worker_{i % 5}", "backoff"]
            ),
            "t_valid": base_valid,
            "t_invalid": None if is_active else past_invalid,
            "t_tx_ingested": base_valid,
            "superseded_by": None if is_active else f"scar-{(i + 1) % 48:04d}",
            "parent_record_ids": parents,
        }
        graveyard_records.append(rec)

    assert len(graveyard_records) == 60

    # ------------------------------------------------------------------
    # 3. pheromones.jsonl (40 records)
    #    18 active, 8 reinforced (access_count > 0), 8 expired, 6 superseded
    # ------------------------------------------------------------------
    pheromones_records: list[dict[str, Any]] = []
    base_epoch = 1_700_000_000.0
    long_ttl = 500_000_000.0  # Active through 2039
    expired_ttl = 60.0

    for i in range(40):
        if i < 18:
            kind = "attract" if i % 2 == 0 else "claim"
            access_count = 0
            ttl = long_ttl
            superseded_by = None
            state_tag = "active"
        elif i < 26:
            kind = "attract"
            access_count = (i - 17) * 2
            ttl = long_ttl
            superseded_by = None
            state_tag = "reinforced"
        elif i < 34:
            kind = "repel"
            access_count = 0
            ttl = expired_ttl
            superseded_by = None
            state_tag = "expired"
        else:
            kind = "repel"
            access_count = 0
            ttl = long_ttl
            superseded_by = f"ph-bench-{(i - 34):04d}"
            state_tag = "superseded"

        ph = Pheromone(
            pheromone_id=f"ph-bench-{i:04d}",
            kind=kind,
            scope="fractalpus-native/memory" if i % 2 == 0 else f"subsystem/part_{i % 4}",
            summary=(
                f"Pheromone {i:02d} ({state_tag}): observed bitemporal ppr "
                f"hypergraph pattern {i:02d}"
            ),
            evidence=f"bench-fixture-row-{i:04d}",
            author_cid=f"cid-bench-{i % 5}",
            worktree_id=f"wt-bench-{i % 3}",
            created_at=base_epoch,
            ttl_seconds=ttl,
            strength=0.9 if state_tag != "expired" else 0.5,
            access_count=access_count,
            superseded_by=superseded_by,
            tags=("bench", state_tag, "ppr" if i % 2 == 0 else "routing"),
        )
        pheromones_records.append(ph.to_dict())

    assert len(pheromones_records) == 40

    _write_jsonl(pyramid_path, pyramid_records)
    _write_jsonl(graveyard_path, graveyard_records)
    _write_jsonl(pheromones_path, pheromones_records)

    counts = {
        "pyramid": len(pyramid_records),
        "graveyard": len(graveyard_records),
        "pheromones": len(pheromones_records),
    }
    total_records = sum(counts.values())
    assert total_records == 200

    return {
        "pyramid_path": pyramid_path,
        "graveyard_path": graveyard_path,
        "pheromones_path": pheromones_path,
        "query": BENCHMARK_QUERY,
        "globs": BENCHMARK_GLOBS,
        "counts": counts,
        "total_records": total_records,
    }


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = rank - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def _benchmark_python_ppr(
    graph: BiTemporalHypergraph,
    query: str,
    *,
    iters: int = 100,
    hops: int = 2,
    top_k: int = 10,
) -> dict[str, Any]:
    timings_us: list[float] = []
    last_results = []
    for _ in range(iters):
        t0 = time.perf_counter_ns()
        last_results = graph.ppr_recall(query, hops=hops, top_k=top_k)
        elapsed_ns = time.perf_counter_ns() - t0
        timings_us.append(elapsed_ns / 1000.0)

    sorted_us = sorted(timings_us)
    mean_us = sum(timings_us) / len(timings_us)
    return {
        "min_us": sorted_us[0],
        "p50_us": _percentile(sorted_us, 50.0),
        "p95_us": _percentile(sorted_us, 95.0),
        "max_us": sorted_us[-1],
        "mean_us": mean_us,
        "mean_ms": mean_us / 1000.0,
        "iters": iters,
        "result_count": len(last_results),
    }


def test_200_record_graph_sanity_and_multihop_ppr(tmp_path: Path) -> None:
    graph_info = _generate_200_record_graph(tmp_path)
    counts = graph_info["counts"]
    assert counts["pyramid"] == 100
    assert counts["graveyard"] == 60
    assert counts["pheromones"] == 40
    assert graph_info["total_records"] == 200

    # Validate every pheromone line round-trips cleanly via Pheromone.from_dict.
    ph_lines = [
        line.strip()
        for line in graph_info["pheromones_path"].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(ph_lines) == counts["pheromones"]
    for line in ph_lines:
        raw = json.loads(line)
        restored = Pheromone.from_dict(raw)
        assert restored.to_dict() == raw

    graph = BiTemporalHypergraph()
    graph.load_jsonl(graph_info["pyramid_path"])
    graph.load_jsonl(graph_info["graveyard_path"])
    graph.load_jsonl(graph_info["pheromones_path"])
    assert len(graph.records) == graph_info["total_records"]

    hits = graph.ppr_recall(graph_info["query"], hops=2, top_k=200)
    assert hits, "Expected non-empty PPR recall results on 200-record graph"
    hop_distances = {h.hop_distance for h in hits}
    assert 1 in hop_distances, f"Expected hop_distance == 1 hit, got {hop_distances}"
    assert any(d >= 2 for d in hop_distances), (
        f"Expected hop_distance >= 2 hit, got {hop_distances}"
    )

    # Transaction-time filter must exclude future-ingested (2030-01-01T00:00:00Z) records.
    active_2027 = graph.active_records(tx_as_of="2027-01-01T00:00:00Z")
    assert all(rec.t_tx_ingested <= "2027-01-01T00:00:00Z" for rec in active_2027)
    hits_2027 = graph.ppr_recall(
        graph_info["query"], tx_as_of="2027-01-01T00:00:00Z", hops=2, top_k=50
    )
    assert all(h.record.t_tx_ingested <= "2027-01-01T00:00:00Z" for h in hits_2027)


def test_blood_bin_200_record_ppr_under_3ms(memory_binary: Path, tmp_path: Path) -> None:
    graph_info = _generate_200_record_graph(tmp_path)
    pyramid_path: Path = graph_info["pyramid_path"]
    graveyard_path: Path = graph_info["graveyard_path"]
    pheromones_path: Path = graph_info["pheromones_path"]
    query: str = graph_info["query"]
    globs: str = graph_info["globs"]

    cmd = [
        str(memory_binary),
        "benchmark",
        "--pyramid",
        str(pyramid_path),
        "--graveyard",
        str(graveyard_path),
        "--pheromones",
        str(pheromones_path),
        "--query",
        query,
        "--globs",
        globs,
        "--iters",
        "100",
        "--hops",
        "2",
        "--top-k",
        "10",
        "--json",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, (
        f"blood memory benchmark failed (rc={res.returncode}):\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )

    data = json.loads(res.stdout.strip())
    expected_keys = {
        "min_us",
        "p50_us",
        "p95_us",
        "max_us",
        "mean_us",
        "mean_ms",
        "iters",
        "result_count",
    }
    missing = expected_keys - set(data.keys())
    assert not missing, f"Missing frozen L2-A benchmark JSON keys {missing}: {data}"

    assert data["iters"] == 100
    assert data["result_count"] > 0
    assert float(data["mean_ms"]) < 3.0, f"Expected mean_ms < 3.0, got {data}"
    assert float(data["p95_us"]) < 3000.0, f"Expected p95_us < 3000, got {data}"

    graph = BiTemporalHypergraph()
    graph.load_jsonl(pyramid_path)
    graph.load_jsonl(graveyard_path)
    graph.load_jsonl(pheromones_path)
    py_stats = _benchmark_python_ppr(graph, query, iters=100, hops=2, top_k=10)

    blood_mean_ms = float(data["mean_ms"])
    blood_p95_us = float(data["p95_us"])
    python_mean_ms = float(py_stats["mean_ms"])
    python_p95_us = float(py_stats["p95_us"])
    speedup_ratio = python_mean_ms / max(blood_mean_ms, 1e-9)

    print(
        f"blood_mean_ms={blood_mean_ms:.4f} blood_p95_us={blood_p95_us:.2f} "
        f"python_mean_ms={python_mean_ms:.4f} python_p95_us={python_p95_us:.2f} "
        f"speedup_ratio={speedup_ratio:.2f}x"
    )
    assert blood_mean_ms < python_mean_ms, (
        f"Expected Blood ({blood_mean_ms:.4f} ms) < Python ({python_mean_ms:.4f} ms)"
    )
