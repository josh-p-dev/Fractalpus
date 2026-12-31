"""Behavioral edge tests for louvain_amdahl_decomposer and strangler_applier (#6554)."""

from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.architect.louvain_amdahl_decomposer import (
    amdahl_speedup,
    compute_modularity,
    decompose_swarm_tasks,
    default_coordination_cost,
    find_optimal_lane_count,
    louvain_communities,
)
from fractalpus.architect.strangler_applier import (
    _validate_cell_name,
    _validate_contained_path,
    apply_strangler_split,
)

# ---------------------------------------------------------------------------
# louvain_amdahl_decomposer: fail-closed validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, True, False, "abc"])
def test_louvain_rejects_non_finite_or_bool_resolution(bad: object) -> None:
    graph = {"a": {"b": 1.0}, "b": {"a": 1.0}}
    with pytest.raises(ValueError, match="resolution"):
        louvain_communities(graph, resolution=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="resolution"):
        compute_modularity(graph, {"a": 0, "b": 0}, resolution=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_eps", [math.nan, math.inf, -math.inf, -1e-6, True])
def test_louvain_rejects_invalid_epsilon(bad_eps: object) -> None:
    graph = {"a": {"b": 1.0}, "b": {"a": 1.0}}
    with pytest.raises(ValueError, match="epsilon"):
        louvain_communities(graph, epsilon=bad_eps)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_w", [math.nan, math.inf, -math.inf, -1.0, True])
def test_normalize_graph_rejects_invalid_edge_weights(bad_w: object) -> None:
    graph = {"a": {"b": bad_w}, "b": {"a": 1.0}}
    with pytest.raises(ValueError, match="edge weight"):
        louvain_communities(graph)


def test_normalize_graph_rejects_non_mapping_adjacency_and_neighbors() -> None:
    with pytest.raises(ValueError, match="graph must be a mapping"):
        louvain_communities(["not", "a", "dict"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="graph\\['adjacency'\\] must be a mapping"):
        louvain_communities({"adjacency": ["bad"]})
    with pytest.raises(ValueError, match="neighbors for node"):
        louvain_communities({"a": ["b"]})  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, True])
def test_amdahl_and_coordination_cost_reject_non_finite(bad_val: object) -> None:
    with pytest.raises(ValueError):
        default_coordination_cost(4, alpha=bad_val)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        default_coordination_cost(4, beta=bad_val)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        default_coordination_cost(4, cross_lane_edge_ratio=bad_val)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        amdahl_speedup(bad_val, 4)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        amdahl_speedup(0.8, 4, coord_cost=bad_val)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        find_optimal_lane_count(bad_val, 4)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        find_optimal_lane_count(0.8, 4, coord_cost_fn=lambda _n: float("nan"))


def test_decompose_swarm_tasks_rejects_bad_numeric_inputs() -> None:
    graph = {"a": {"b": 1.0}, "b": {"a": 1.0}, "c": {"d": 1.0}, "d": {"c": 1.0}}
    with pytest.raises(ValueError, match="resolution"):
        decompose_swarm_tasks(graph=graph, resolution=math.nan, emit_ledger=False)
    with pytest.raises(ValueError, match="alpha"):
        decompose_swarm_tasks(graph=graph, alpha=-0.1, emit_ledger=False)
    with pytest.raises(ValueError, match="beta"):
        decompose_swarm_tasks(graph=graph, beta=math.inf, emit_ledger=False)


def test_louvain_valid_two_cliques_still_works() -> None:
    graph = {
        "a1": {"a2": 5.0, "a3": 5.0},
        "a2": {"a1": 5.0, "a3": 5.0},
        "a3": {"a1": 5.0, "a2": 5.0, "b1": 0.1},
        "b1": {"b2": 5.0, "b3": 5.0, "a3": 0.1},
        "b2": {"b1": 5.0, "b3": 5.0},
        "b3": {"b1": 5.0, "b2": 5.0},
    }
    res = louvain_communities(graph)
    assert res["community_count"] == 2
    assert res["modularity"] > 0.4


# ---------------------------------------------------------------------------
# strangler_applier: fail-closed path traversal & plan validation
# ---------------------------------------------------------------------------


def test_validate_contained_path_blocks_escape(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="escapes repo_root"):
        _validate_contained_path(outside, repo.resolve(), "target_file")


@pytest.mark.parametrize("bad_name", ["", "   ", "../evil", "a/b", "a\\b", ".", "foo..bar", 123])
def test_validate_cell_name_blocks_unsafe_entries(bad_name: object) -> None:
    cell = {"cell_name": bad_name}
    with pytest.raises(ValueError):
        _validate_cell_name(cell)


def test_apply_strangler_split_rejects_malformed_plan_and_traversal(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "mod.py"
    target.write_text("def a():\n    return 1\n", encoding="utf-8")

    # Non-mapping plan
    with (
        patch("fractalpus.architect.strangler_applier.plan_strangler_split", return_value="bad"),
        pytest.raises(ValueError, match="must return a mapping"),
    ):
        apply_strangler_split(target, repo_path=repo, dry_run=True, emit_ledger=False)

    # cells_dir escaping repo_root
    with (
        patch(
            "fractalpus.architect.strangler_applier.plan_strangler_split",
            return_value={
                "target_file": "mod.py",
                "cells_dir": "../escaped_cells",
                "language": "python",
                "cells": [{"cell_name": "cell_a", "symbols": ["a"]}],
            },
        ),
        pytest.raises(ValueError, match="cells_dir escapes repo_root"),
    ):
        apply_strangler_split(target, repo_path=repo, dry_run=True, emit_ledger=False)

    # Empty cells list
    with (
        patch(
            "fractalpus.architect.strangler_applier.plan_strangler_split",
            return_value={
                "target_file": "mod.py",
                "cells_dir": "_mod_cells",
                "language": "python",
                "cells": [],
            },
        ),
        pytest.raises(ValueError, match="non-empty list"),
    ):
        apply_strangler_split(target, repo_path=repo, dry_run=True, emit_ledger=False)

    # Unsafe cell_name traversal
    with (
        patch(
            "fractalpus.architect.strangler_applier.plan_strangler_split",
            return_value={
                "target_file": "mod.py",
                "cells_dir": "_mod_cells",
                "language": "python",
                "cells": [{"cell_name": "../evil", "symbols": ["a"]}],
            },
        ),
        pytest.raises(ValueError, match="unsafe path characters"),
    ):
        apply_strangler_split(target, repo_path=repo, dry_run=True, emit_ledger=False)
