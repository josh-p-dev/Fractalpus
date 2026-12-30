"""Behavioral and live-CLI tests for the Cross-Seat Visual Landmark Graph."""

from __future__ import annotations

import argparse
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.ghost_hands.landmark_graph import (
    VALID_EDGE_RELATIONS,
    JevBoxGrounding,
    NormalizedBBox,
    VisualLandmarkGraph,
    compute_dynamic_entry_budget,
    get_os_available_memory_bytes,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def _basis_embedding(dim: int, index: int, jitter: float = 0.0) -> list[float]:
    vec = [jitter] * dim
    vec[index % dim] = 1.0
    return vec


def test_cross_seat_inheritance_fast_zero_cost() -> None:
    graph = VisualLandmarkGraph()
    shared_emb = _basis_embedding(16, 3)

    for i in range(1, 50):
        emb = shared_emb if i == 7 else _basis_embedding(16, i % 16, jitter=0.01 * i)
        graph.record_landmark(
            role="button",
            bbox=NormalizedBBox(0.1, 0.2, 0.15, 0.08),
            embedding=emb,
            frame_hash="frame-shared",
            seat_id=f"seat-{i}",
            grounding=JevBoxGrounding(
                label="submit",
                confidence=0.98,
                box=NormalizedBBox(0.1, 0.2, 0.15, 0.08),
            ),
        )

    hits = graph.lookup(
        embedding=shared_emb,
        seat_id="seat-50",
        role="button",
        expected_frame_hash="frame-shared",
        metric="cosine",
        min_similarity=0.95,
        top_k=3,
    )
    assert hits
    best = hits[0]
    assert best.cost_usd == 0.0
    assert best.lookup_latency_ms < 5.0
    assert best.inherited_from_seat != "seat-50"
    assert best.similarity >= 0.99

    stats = graph.stats()
    assert stats.cross_seat_hits >= 1
    assert stats.hits >= 1
    assert stats.distinct_seats == 49
    assert stats.grounding_model == MODEL_SLUG_JEV_1_16_0


def test_normalized_geometry_and_topology_edges() -> None:
    graph = VisualLandmarkGraph()
    parent_box = NormalizedBBox(0.1, 0.1, 0.8, 0.6)
    child_box = NormalizedBBox(0.2, 0.2, 0.2, 0.1)
    sibling_box = NormalizedBBox(0.5, 0.2, 0.2, 0.1)

    parent = graph.record_landmark(
        landmark_id="panel-main",
        role="panel",
        bbox=parent_box,
        embedding=_basis_embedding(8, 0),
        frame_hash="f1",
        seat_id="seat-1",
    )
    child = graph.record_landmark(
        landmark_id="btn-save",
        role="button",
        bbox=child_box,
        embedding=_basis_embedding(8, 1),
        frame_hash="f1",
        seat_id="seat-1",
    )
    sibling = graph.record_landmark(
        landmark_id="btn-cancel",
        role="button",
        bbox=sibling_box,
        embedding=_basis_embedding(8, 2),
        frame_hash="f1",
        seat_id="seat-1",
    )

    assert "contains" in VALID_EDGE_RELATIONS
    assert "triggers" in VALID_EDGE_RELATIONS
    assert "sibling" in VALID_EDGE_RELATIONS

    edge_contains = graph.add_edge(
        source_id=parent.landmark_id,
        target_id=child.landmark_id,
        relation="contains",
        seat_id="seat-1",
    )
    px, py = parent_box.center()
    cx, cy = child_box.center()
    assert edge_contains.dx == pytest.approx(cx - px)
    assert edge_contains.dy == pytest.approx(cy - py)

    graph.add_edge(
        source_id=child.landmark_id,
        target_id=sibling.landmark_id,
        relation="sibling",
        seat_id="seat-1",
    )

    neighbors = graph.get_neighbors(parent.landmark_id, relation="contains")
    assert len(neighbors) == 1
    assert neighbors[0].target_id == child.landmark_id

    traversed = graph.traverse_topology(parent.landmark_id, max_depth=2)
    by_id = {node.landmark_id: depth for node, depth in traversed}
    assert by_id[child.landmark_id] == 1
    assert by_id[sibling.landmark_id] == 2

    with pytest.raises(ValueError):
        NormalizedBBox(-0.1, 0.2, 0.2, 0.2)
    with pytest.raises(ValueError):
        NormalizedBBox(0.8, 0.2, 0.5, 0.2)
    with pytest.raises(ValueError):
        NormalizedBBox(0.1, 0.2, 0.0, 0.2)
    with pytest.raises(ValueError):
        graph.add_edge(
            source_id=parent.landmark_id,
            target_id=child.landmark_id,
            relation="teleports_to",
            seat_id="seat-1",
        )


def test_visual_delta_invalidation_and_frame_hash_filter() -> None:
    graph = VisualLandmarkGraph()
    emb = _basis_embedding(8, 4)

    graph.record_landmark(
        landmark_id="lm-v1",
        role="input",
        bbox=NormalizedBBox(0.1, 0.1, 0.3, 0.05),
        embedding=emb,
        frame_hash="frame-v1",
        seat_id="seat-1",
    )
    graph.record_landmark(
        landmark_id="lm-region",
        role="button",
        bbox=NormalizedBBox(0.7, 0.7, 0.2, 0.1),
        embedding=_basis_embedding(8, 5),
        frame_hash="frame-keep",
        seat_id="seat-1",
    )

    assert graph.lookup(
        embedding=emb,
        seat_id="seat-2",
        expected_frame_hash="frame-v1",
    )
    assert not graph.lookup(
        embedding=emb,
        seat_id="seat-2",
        expected_frame_hash="frame-v2",
    )

    invalidated = graph.invalidate_on_visual_delta(
        old_frame_hash="frame-v1",
        new_frame_hash="frame-v2",
    )
    assert invalidated == 1
    assert not graph.lookup(embedding=emb, seat_id="seat-2")

    region_invalidated = graph.invalidate_on_visual_delta(
        region=NormalizedBBox(0.65, 0.65, 0.3, 0.3),
        purge=True,
    )
    assert region_invalidated == 1
    stats = graph.stats()
    assert stats.stale_landmarks == 1
    assert stats.active_landmarks == 0


def test_app_agnostic_invariance_and_model_slug() -> None:
    graph = VisualLandmarkGraph()
    emb = _basis_embedding(12, 2)

    node = graph.record_landmark(
        role="menuitem",
        bbox=NormalizedBBox(0.25, 0.25, 0.25, 0.1),
        embedding=emb,
        frame_hash="hash-agnostic",
        seat_id="seat-alpha",
        grounding=JevBoxGrounding(label="open"),
    )
    assert node.grounding is not None
    assert node.grounding.model_slug == MODEL_SLUG_JEV_1_16_0

    hits = graph.lookup(embedding=emb, seat_id="seat-beta", metric="l2", max_l2=0.05)
    assert len(hits) == 1
    assert hits[0].l2_distance == pytest.approx(0.0)
    assert hits[0].inherited_from_seat == "seat-alpha"


def test_privacy_rail_and_dynamic_memory_budget() -> None:
    live_bytes = get_os_available_memory_bytes()
    assert live_bytes > 0

    low_budget = compute_dynamic_entry_budget(1024 * 1024, memory_fraction=0.01, bytes_per_entry=4096)
    high_budget = compute_dynamic_entry_budget(64 * 1024 * 1024, memory_fraction=0.01, bytes_per_entry=4096)
    assert high_budget > low_budget

    graph = VisualLandmarkGraph(
        memory_fraction=0.01,
        bytes_per_entry=4096,
        memory_probe=lambda: 12 * 1024 * 1024,  # budget = int(12MB * 0.01 / 4096) = 30
    )

    fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode("ascii")
    with pytest.raises(ValueError):
        graph.record_landmark(
            role="canvas",
            bbox=NormalizedBBox(0.0, 0.0, 0.5, 0.5),
            embedding=_basis_embedding(4, 0),
            frame_hash="h1",
            seat_id="seat-1",
            metadata={"screenshot": f"data:image/png;base64,{fake_png}"},
        )

    with pytest.raises(ValueError):
        graph.record_landmark(
            role="canvas",
            bbox=NormalizedBBox(0.0, 0.0, 0.5, 0.5),
            embedding=_basis_embedding(4, 0),
            frame_hash="h1",
            seat_id="seat-1",
            metadata={"raw_bytes": b"binary-image-data"},
        )

    budget = graph.stats().dynamic_entry_budget
    for i in range(budget + 10):
        graph.record_landmark(
            landmark_id=f"lm-{i}",
            role="button",
            bbox=NormalizedBBox(0.1, 0.1, 0.1, 0.1),
            embedding=_basis_embedding(8, i),
            frame_hash="h-evict",
            seat_id=f"seat-{i}",
        )

    stats = graph.stats()
    assert stats.total_landmarks <= budget
    assert stats.evictions >= 10


def test_concurrent_seat_thread_safety() -> None:
    graph = VisualLandmarkGraph()
    shared = _basis_embedding(8, 1)

    def worker(idx: int) -> None:
        seat = f"seat-{idx}"
        lm_a = graph.record_landmark(
            landmark_id=f"a-{idx}",
            role="panel",
            bbox=NormalizedBBox(0.1, 0.1, 0.3, 0.3),
            embedding=shared,
            frame_hash="f-conc",
            seat_id=seat,
        )
        lm_b = graph.record_landmark(
            landmark_id=f"b-{idx}",
            role="button",
            bbox=NormalizedBBox(0.2, 0.2, 0.1, 0.1),
            embedding=_basis_embedding(8, idx),
            frame_hash="f-conc",
            seat_id=seat,
        )
        graph.add_edge(
            source_id=lm_a.landmark_id,
            target_id=lm_b.landmark_id,
            relation="contains",
            seat_id=seat,
        )
        _ = graph.lookup(embedding=shared, seat_id=seat)
        if idx % 5 == 0:
            graph.invalidate_on_visual_delta(landmark_ids=[lm_b.landmark_id])

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(worker, i) for i in range(24)]
        for fut in futures:
            fut.result()

    stats = graph.stats()
    assert stats.total_landmarks == 48
    assert stats.total_edges == 24
    assert stats.lookups == 24


def test_cli_live_entrypoint_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    commands = discover_commands()
    assert "gh-landmarks" in commands
    spec = commands["gh-landmarks"]
    assert spec.register_parser is not None

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    store_path = str(tmp_path / "landmarks.json")

    def run_cli(argv: list[str]) -> dict[str, object]:
        args = parser.parse_args(["gh-landmarks", *argv])
        rc = args.func(args)
        assert rc == 0
        captured = capsys.readouterr()
        return json.loads(captured.out)

    rec = run_cli(
        [
            "record",
            "--store",
            store_path,
            "--json",
            "--role",
            "button",
            "--bbox",
            "0.1,0.2,0.15,0.08",
            "--embedding",
            "1,0,0,0,0,0,0,0",
            "--frame-hash",
            "cli-v1",
            "--seat-id",
            "seat-1",
            "--label",
            "ok",
        ]
    )
    assert rec["ok"] is True
    assert rec["landmark"]["role"] == "button"

    looked = run_cli(
        [
            "lookup",
            "--store",
            store_path,
            "--json",
            "--embedding",
            "1,0,0,0,0,0,0,0",
            "--seat-id",
            "seat-2",
            "--frame-hash",
            "cli-v1",
        ]
    )
    assert looked["hits"]

    st = run_cli(["stats", "--store", store_path, "--json"])
    assert st["total_landmarks"] == 1

    inv = run_cli(
        [
            "invalidate",
            "--store",
            store_path,
            "--json",
            "--old-frame-hash",
            "cli-v1",
            "--new-frame-hash",
            "cli-v2",
        ]
    )
    assert inv["invalidated"] == 1

    bench = run_cli(["bench", "--store", store_path, "--json", "--seats", "20", "--dims", "8"])
    assert bench["cost_usd"] == 0.0
    assert bench["cross_seat_hits"] >= 1
