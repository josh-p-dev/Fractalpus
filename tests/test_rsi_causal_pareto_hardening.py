"""Behavioral hardening tests for RSI causal memory lineage & Pareto evolver."""

from __future__ import annotations

import itertools
import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi.causal_memory import (
    BiTemporalCausalGraph,
    CausalLineageIntegrityError,
    CausalNode,
)
from fractalpus.rsi.pareto_evolver import (
    pareto_dominates,
    select_pareto_frontier,
)


def _make_node(
    node_id: str,
    *,
    kind: str = "scar",
    claim: str | None = None,
    parents: tuple[str, ...] = (),
    supersedes_id: str | None = None,
    valid_from: str = "2026-01-01T00:00:00Z",
) -> CausalNode:
    return CausalNode(
        node_id=node_id,
        kind=kind,
        claim=claim or f"claim-{node_id}",
        file_scope=("fractalpus/rsi/causal_memory.py",),
        valid_from_utc=valid_from,
        valid_until_utc=None,
        recorded_utc=valid_from,
        supersedes_id=supersedes_id,
        proven_on_commit=None,
        ttl_days=0,
        recurrence_count=1,
        causal_parent_ids=parents,
        receipt_sha256="a" * 64,
        metadata={},
    )


class TestCausalLineageIntegrity:
    def test_malformed_lineage_entry_invalid_timestamp_fails_closed(self, tmp_path: Path) -> None:
        lineage_path = tmp_path / "causal_memory_lineage.jsonl"
        bad = {
            "node_id": "n1",
            "kind": "scar",
            "valid_from_utc": "not-a-timestamp",
        }
        lineage_path.write_text(json.dumps(bad) + "\n", encoding="utf-8")

        with pytest.raises(CausalLineageIntegrityError, match="Malformed causal lineage entry"):
            BiTemporalCausalGraph(tmp_path)

    def test_malformed_lineage_entry_missing_required_fields_fails_closed(
        self, tmp_path: Path
    ) -> None:
        lineage_path = tmp_path / "causal_memory_lineage.jsonl"
        lineage_path.write_text(json.dumps({"node_id": "n1"}) + "\n", encoding="utf-8")

        with pytest.raises(CausalLineageIntegrityError, match="missing required fields"):
            BiTemporalCausalGraph(tmp_path)

    def test_malformed_lineage_entry_invalid_kind_fails_closed(self, tmp_path: Path) -> None:
        lineage_path = tmp_path / "causal_memory_lineage.jsonl"
        bad = {
            "node_id": "n1",
            "kind": "not_a_real_kind",
            "valid_from_utc": "2026-01-01T00:00:00Z",
        }
        lineage_path.write_text(json.dumps(bad) + "\n", encoding="utf-8")

        with pytest.raises(CausalLineageIntegrityError, match="Malformed causal lineage entry"):
            BiTemporalCausalGraph(tmp_path)

    def test_dangling_parent_reference_fails_closed(self, tmp_path: Path) -> None:
        graph = BiTemporalCausalGraph(tmp_path)
        graph.record_node(_make_node("child", parents=("missing-parent",)), persist=False)

        with pytest.raises(CausalLineageIntegrityError, match="Dangling parent reference"):
            graph.get_causal_lineage("child", strict=True)

    def test_self_loop_cycle_fails_closed(self, tmp_path: Path) -> None:
        graph = BiTemporalCausalGraph(tmp_path)
        graph.record_node(_make_node("self-node", parents=("self-node",)), persist=False)

        with pytest.raises(CausalLineageIntegrityError, match="Cycle detected"):
            graph.get_causal_lineage("self-node", strict=True)

    def test_two_node_cycle_fails_closed(self, tmp_path: Path) -> None:
        graph = BiTemporalCausalGraph(tmp_path)
        graph.record_node(_make_node("a", parents=("b",)), persist=False)
        graph.record_node(_make_node("b", parents=("a",)), persist=False)

        with pytest.raises(CausalLineageIntegrityError, match="Cycle detected"):
            graph.get_causal_lineage("a", strict=True)

    def test_valid_diamond_dag_lineage_succeeds_without_false_cycle(
        self, tmp_path: Path
    ) -> None:
        graph = BiTemporalCausalGraph(tmp_path)
        graph.record_node(_make_node("root"), persist=False)
        graph.record_node(_make_node("left", parents=("root",)), persist=False)
        graph.record_node(_make_node("right", parents=("root",)), persist=False)
        graph.record_node(_make_node("leaf", parents=("left", "right")), persist=False)

        lineage = graph.get_causal_lineage("leaf", strict=True)
        assert [n.node_id for n in lineage] == ["left", "root", "right"]


class TestParetoDominanceAndFrontierHardening:
    @pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, True, "1.0"])
    def test_pareto_dominates_rejects_non_finite_or_invalid_values(
        self, bad_value: object
    ) -> None:
        with pytest.raises(ValueError):
            pareto_dominates({"a": bad_value, "b": 1.0}, {"a": 0.5, "b": 0.5})  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            pareto_dominates({"a": 0.5, "b": 0.5}, {"a": bad_value, "b": 1.0})  # type: ignore[arg-type]

    def test_pareto_dominates_edge_cases(self) -> None:
        # Strict dominance (maximize)
        assert pareto_dominates({"acc": 0.9, "speed": 1.0}, {"acc": 0.8, "speed": 1.0}) is True
        # Equal vectors do not dominate each other
        assert pareto_dominates({"acc": 0.9, "speed": 1.0}, {"acc": 0.9, "speed": 1.0}) is False
        # Tradeoff vectors do not dominate each other
        assert pareto_dominates({"acc": 0.9, "speed": 0.5}, {"acc": 0.8, "speed": 1.0}) is False
        # Mixed maximize/minimize
        assert (
            pareto_dominates(
                {"acc": 0.9, "latency_ms": 10.0},
                {"acc": 0.9, "latency_ms": 20.0},
                maximize={"acc": True, "latency_ms": False},
            )
            is True
        )
        # Sequence objectives
        assert pareto_dominates((2.0, 3.0), (1.0, 3.0)) is True
        assert pareto_dominates((1.0, 2.0), (1.0, 3.0), maximize=False) is True

    def test_pareto_dominates_rejects_empty_and_mismatched_keys(self) -> None:
        with pytest.raises(ValueError, match="empty"):
            pareto_dominates({}, {})
        with pytest.raises(ValueError, match="mismatch"):
            pareto_dominates({"a": 1.0}, {"b": 1.0})

    @pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
    def test_select_pareto_frontier_rejects_non_finite_scores(
        self, bad_value: float
    ) -> None:
        candidates = [
            {"id": "c1", "acc": 0.9, "latency": 10.0},
            {"id": "c2", "acc": bad_value, "latency": 5.0},
        ]
        with pytest.raises(ValueError, match="finite"):
            select_pareto_frontier(
                candidates,
                objective_keys=("acc", "latency"),
                maximize={"acc": True, "latency": False},
            )

    def test_select_pareto_frontier_deterministic_under_ties_and_permutations(self) -> None:
        candidates = [
            {"id": "tie-b", "acc": 0.9, "latency": 10.0},
            {"id": "tie-a", "acc": 0.9, "latency": 10.0},
            {"id": "fast", "acc": 0.8, "latency": 5.0},
            {"id": "dominated", "acc": 0.7, "latency": 20.0},
        ]
        expected_ids = ["tie-a", "tie-b", "fast"]
        for perm in itertools.permutations(candidates):
            frontier = select_pareto_frontier(
                list(perm),
                objective_keys=("acc", "latency"),
                maximize={"acc": True, "latency": False},
            )
            assert [item["id"] for item in frontier] == expected_ids
