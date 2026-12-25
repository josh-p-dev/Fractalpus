"""Behavioral tests for the Quality-Diversity MAP-Elites Stepping-Stone Archive."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from fractalpus.arena.pareto_archive import ParetoArchiveNode
from fractalpus.map_elites import (
    DESCRIPTOR_AXES,
    BehavioralDescriptor,
    EliteEntry,
    MapElitesArchive,
    run_cli,
)


def _make_entry(
    cid: str,
    fitness: float,
    desc: tuple[float, float, float, float],
    *,
    parent_id: str | None = None,
    generation: int = 0,
    op: str = "mutate_prompt",
    metadata: dict | None = None,
) -> EliteEntry:
    return EliteEntry(
        candidate_id=cid,
        payload_ref=f"artifacts/{cid}.json",
        fitness=fitness,
        descriptor=BehavioralDescriptor(*desc),
        parent_id=parent_id,
        generation=generation,
        mutation_operator=op,
        metadata=metadata or {},
    )


def test_descriptor_clamping_and_4d_cell_mapping() -> None:
    d_low = BehavioralDescriptor(-0.5, 0.0, 0.01, -10.0)
    assert d_low.as_tuple() == (0.0, 0.0, 0.01, 0.0)
    assert d_low.to_cell_coord((4, 5, 2, 3)) == (0, 0, 0, 0)

    d_high = BehavioralDescriptor(1.0, 1.5, 0.9999, 100.0)
    assert d_high.as_tuple() == (1.0, 1.0, 0.9999, 1.0)
    assert d_high.to_cell_coord((4, 5, 2, 3)) == (3, 4, 1, 2)

    d_mid = BehavioralDescriptor(0.5, 0.25, 0.75, 0.6)
    assert d_mid.to_cell_coord((4, 4, 4, 5)) == (2, 1, 3, 3)

    with pytest.raises(ValueError):
        BehavioralDescriptor(float("nan"), 0.5, 0.5, 0.5)


def test_insert_displacement_and_deterministic_tie_break() -> None:
    archive = MapElitesArchive(bins=(4, 4, 4, 4))

    e1 = _make_entry("cand-1", 0.70, (0.1, 0.1, 0.1, 0.1), generation=0)
    r1 = archive.insert(e1)
    assert r1.accepted is True
    assert r1.displaced_id is None
    assert r1.cell == (0, 0, 0, 0)
    assert r1.event is not None and r1.event.reason == "new_niche"

    # Lower fitness in same niche is rejected
    e_low = _make_entry("cand-low", 0.65, (0.12, 0.12, 0.12, 0.12), generation=1)
    r_low = archive.insert(e_low)
    assert r_low.accepted is False
    assert archive.get_cell((0, 0, 0, 0)) == e1

    # Higher fitness displaces incumbent
    e2 = _make_entry("cand-2", 0.85, (0.15, 0.15, 0.15, 0.15), parent_id="cand-1", generation=1)
    r2 = archive.insert(e2)
    assert r2.accepted is True
    assert r2.displaced_id == "cand-1"
    assert r2.event is not None and r2.event.reason == "higher_fitness"
    assert archive.get_cell((0, 0, 0, 0)) == e2

    # Exact fitness tie uses deterministic (generation, candidate_id) tie-break
    e3 = _make_entry("cand-3", 0.85, (0.15, 0.15, 0.15, 0.15), parent_id="cand-2", generation=2)
    r3 = archive.insert(e3)
    assert r3.accepted is True
    assert r3.displaced_id == "cand-2"
    assert r3.event is not None and r3.event.reason == "deterministic_tie_break"
    assert archive.get_cell((0, 0, 0, 0)) == e3
    assert len(archive.displacements) == 3


def test_stepping_stone_lineage_survives_ancestor_displacement() -> None:
    archive = MapElitesArchive(bins=5)
    root = _make_entry("root", 0.40, (0.1, 0.1, 0.1, 0.1), generation=0, op="seed")
    mid = _make_entry("mid", 0.60, (0.1, 0.1, 0.1, 0.1), parent_id="root", generation=1)
    leaf = _make_entry("leaf", 0.92, (0.9, 0.8, 0.7, 0.9), parent_id="mid", generation=2, op="crossover")

    archive.insert(root)
    archive.insert(mid)  # displaces root in (0, 0, 0, 0)
    archive.insert(leaf)

    path = archive.stepping_stone_path("leaf")
    assert [e.candidate_id for e in path] == ["root", "mid", "leaf"]

    with pytest.raises(KeyError):
        archive.stepping_stone_path("nonexistent")


def test_parent_sampling_strategies_uniform_curiosity_and_elite() -> None:
    archive = MapElitesArchive(bins=(4, 4, 4, 4))
    assert archive.sample_parents(3, strategy="uniform") == []

    # Dense cluster around (0, 0, 0, 0) + isolated sparse niche at (3, 3, 3, 3)
    archive.insert(_make_entry("dense-0", 0.20, (0.05, 0.05, 0.05, 0.05)))
    archive.insert(_make_entry("dense-1", 0.25, (0.30, 0.05, 0.05, 0.05)))
    archive.insert(_make_entry("dense-2", 0.30, (0.05, 0.30, 0.05, 0.05)))
    archive.insert(_make_entry("sparse-hi", 0.98, (0.95, 0.95, 0.95, 0.95)))

    # Uniform deterministic sampling without replacement
    u1 = archive.sample_parents(2, strategy="uniform", rng=random.Random(42))
    assert len(u1) == 2
    assert len({e.candidate_id for e in u1}) == 2

    # Elite strategy favors high-fitness candidate
    elite_picks = archive.sample_parents(
        200, strategy="elite", rng=random.Random(7), replace=True
    )
    hi_count = sum(1 for e in elite_picks if e.candidate_id == "sparse-hi")
    low_count = sum(1 for e in elite_picks if e.candidate_id == "dense-0")
    assert hi_count > low_count * 2

    # Curiosity/novelty strategy favors under-selected / sparse niche
    curiosity_archive = MapElitesArchive(bins=(4, 4, 4, 4))
    curiosity_archive.insert(_make_entry("a", 0.5, (0.05, 0.05, 0.05, 0.05)))
    curiosity_archive.insert(_make_entry("b", 0.5, (0.30, 0.05, 0.05, 0.05)))
    curiosity_archive.insert(_make_entry("c", 0.5, (0.05, 0.30, 0.05, 0.05)))
    curiosity_archive.insert(_make_entry("isolated", 0.5, (0.95, 0.95, 0.95, 0.95)))
    curiosity_picks = curiosity_archive.sample_parents(
        300, strategy="curiosity", rng=random.Random(11), replace=True
    )
    iso_count = sum(1 for e in curiosity_picks if e.candidate_id == "isolated")
    center_count = sum(1 for e in curiosity_picks if e.candidate_id == "a")
    assert iso_count > center_count


def test_coverage_metrics_and_pareto_bridge() -> None:
    archive = MapElitesArchive(bins={"speed": 2, "cost": 2, "simplicity": 2, "generality": 2})
    empty = archive.coverage_metrics()
    assert empty.filled_cells == 0
    assert empty.total_cells == 16
    assert empty.coverage_ratio == 0.0
    assert empty.qd_score == 0.0
    assert empty.max_fitness is None

    archive.insert(_make_entry("fast", 0.80, (0.9, 0.2, 0.3, 0.4), metadata={"jev_call_id": "jev-1"}))
    archive.insert(_make_entry("cheap", 0.90, (0.2, 0.9, 0.8, 0.9)))

    metrics = archive.coverage_metrics()
    assert metrics.filled_cells == 2
    assert metrics.total_cells == 16
    assert metrics.coverage_ratio == pytest.approx(2 / 16)
    assert metrics.qd_score == pytest.approx(1.70)
    assert metrics.max_fitness == pytest.approx(0.90)
    assert metrics.mean_fitness == pytest.approx(0.85)
    assert 0.0 < metrics.niche_entropy <= 1.0
    for axis in DESCRIPTOR_AXES:
        assert metrics.per_axis_spread[axis]["unique_bins"] == 2.0
        assert metrics.per_axis_spread[axis]["bin_coverage"] == pytest.approx(1.0)

    nodes = archive.export_pareto_bridge(limit=2)
    assert len(nodes) == 2
    assert all(isinstance(n, ParetoArchiveNode) for n in nodes)
    assert nodes[0].candidate_id == "cheap"
    assert nodes[1].candidate_id == "fast"
    assert nodes[1].jev_call_id == "jev-1"
    assert "map_elites" in nodes[0].metadata
    assert nodes[0].metrics.holdout_pass_rate == pytest.approx(0.90)


@pytest.mark.parametrize("filename", ["archive.json", "archive.jsonl"])
def test_atomic_persistence_roundtrip_json_and_jsonl(tmp_path: Path, filename: str) -> None:
    archive = MapElitesArchive(bins=(3, 4, 3, 2))
    archive.insert(_make_entry("root", 0.50, (0.1, 0.1, 0.1, 0.1), generation=0))
    archive.insert(_make_entry("child", 0.88, (0.1, 0.1, 0.1, 0.1), parent_id="root", generation=1))
    archive.insert(_make_entry("branch", 0.77, (0.9, 0.9, 0.9, 0.9), parent_id="root", generation=1))
    archive.sample_parents(1, strategy="curiosity", rng=random.Random(3))

    out_path = tmp_path / filename
    archive.save(out_path)
    assert out_path.is_file()

    loaded = MapElitesArchive.load(out_path)
    assert loaded.bins == (3, 4, 3, 2)
    assert len(loaded) == 2
    assert loaded.coverage_metrics().qd_score == pytest.approx(
        archive.coverage_metrics().qd_score
    )
    assert [e.candidate_id for e in loaded.stepping_stone_path("child")] == ["root", "child"]
    assert [e.candidate_id for e in loaded.stepping_stone_path("branch")] == ["root", "branch"]
    assert len(loaded.displacements) == 3


def test_cli_command_stats_top_and_lineage(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    archive_path = tmp_path / "cli_archive.json"
    archive = MapElitesArchive(bins=3)
    archive.insert(_make_entry("seed-0", 0.55, (0.1, 0.2, 0.3, 0.4), generation=0))
    archive.insert(_make_entry("evo-1", 0.91, (0.8, 0.9, 0.7, 0.8), parent_id="seed-0", generation=1))
    archive.save(archive_path)

    # stats --json
    assert run_cli(["--archive-path", str(archive_path), "--json", "stats"]) == 0
    stats_out = json.loads(capsys.readouterr().out)
    assert stats_out["filled_cells"] == 2
    assert stats_out["max_fitness"] == pytest.approx(0.91)

    # top --json
    assert run_cli(["--archive-path", str(archive_path), "--json", "top", "--limit", "1"]) == 0
    top_out = json.loads(capsys.readouterr().out)
    assert top_out["count"] == 1
    assert top_out["elites"][0]["candidate_id"] == "evo-1"

    # lineage --json
    assert run_cli(["--archive-path", str(archive_path), "--json", "lineage", "evo-1"]) == 0
    lin_out = json.loads(capsys.readouterr().out)
    assert [e["candidate_id"] for e in lin_out["lineage"]] == ["seed-0", "evo-1"]

    # missing lineage entry returns 1
    assert run_cli(["--archive-path", str(archive_path), "--json", "lineage", "missing"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "not_found"
