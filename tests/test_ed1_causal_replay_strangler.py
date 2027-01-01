"""Behavioral, adversarial, and facade-parity tests for the ED-1 causal_replay strangler extraction."""

from __future__ import annotations

import subprocess
import sys

import pytest

from fractalpus import causal_replay
from fractalpus.bus import causal_trace_reducer as reducer


def test_facade_identity_parity() -> None:
    """Every extracted symbol is re-exported directly from causal_replay."""
    for name in (
        "BlameScore",
        "CausalEdgeIndex",
        "CausalNode",
        "ExecutionDAG",
        "LoggedTrace",
        "ReducedTraceState",
        "ReplayDiffReport",
        "ReplayDivergence",
        "WaveExecutionFactor",
        "build_causal_edge_index",
        "build_wave_execution_dag",
        "diff_replay_traces",
        "reduce_causal_trace",
        "sanitize_text",
    ):
        assert getattr(causal_replay, name) is getattr(reducer, name), name


def test_fresh_import_zero_circular_dependency() -> None:
    """Importing causal_trace_reducer directly does not import causal_replay."""
    code = (
        "import sys; "
        "import fractalpus.bus.causal_trace_reducer as r; "
        "assert 'fractalpus.causal_replay' not in sys.modules, "
        "'circular import detected'; "
        "assert r.CausalNode is not None"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_reduce_causal_trace_single_pass_and_deterministic_digest() -> None:
    """Folding the same causal events in any order yields identical digest and topology."""
    events_a = [
        {"node_id": "root", "parents": (), "value": 1.0},
        {"node_id": "mid", "parents": ("root",), "value": 2.0},
        {"node_id": "leaf", "parents": ("mid",), "value": 3.0},
    ]
    events_b = [events_a[2], events_a[0], events_a[1]]

    state_a = reducer.reduce_causal_trace(events_a, trace_id="t-1")
    state_b = reducer.reduce_causal_trace(events_b, trace_id="t-1")

    assert state_a.event_count == 3
    assert state_a.duplicate_ids == ()
    assert state_a.digest_sha256 == state_b.digest_sha256
    assert state_a.edge_index.roots == ("root",)
    assert state_a.edge_index.leaves == ("leaf",)
    assert state_a.edge_index.topological_order == ("root", "mid", "leaf")
    assert state_a.edge_index.children == {"leaf": (), "mid": ("leaf",), "root": ("mid",)}
    assert state_a.edge_index.parents == {"leaf": ("mid",), "mid": ("root",), "root": ()}


def test_reduce_causal_trace_empty_input() -> None:
    """Empty trace reduces cleanly with zero nodes, roots, leaves, or cycles."""
    state = reducer.reduce_causal_trace([], trace_id="empty")
    assert state.event_count == 0
    assert state.nodes == {}
    assert state.duplicate_ids == ()
    assert state.edge_index.roots == ()
    assert state.edge_index.leaves == ()
    assert state.edge_index.has_cycle is False
    assert state.edge_index.missing_parents == ()


def test_reduce_causal_trace_duplicates_missing_parents_and_cycles() -> None:
    """Adversarial inputs report duplicate IDs, missing parents, and cycles honestly."""
    dup_state = reducer.reduce_causal_trace(
        [
            {"node_id": "a", "value": 1},
            {"node_id": "a", "value": 2},
            {"node_id": "b", "parents": ("ghost",), "value": 3},
        ]
    )
    assert dup_state.duplicate_ids == ("a",)
    assert dup_state.nodes["a"].value == 2
    assert dup_state.edge_index.missing_parents == (("b", "ghost"),)

    cyc_state = reducer.reduce_causal_trace(
        [
            {"node_id": "x", "parents": ("y",), "value": 1},
            {"node_id": "y", "parents": ("x",), "value": 2},
        ]
    )
    assert cyc_state.edge_index.has_cycle is True
    assert cyc_state.edge_index.topological_order == ()


def test_reduce_causal_trace_rejects_malformed_events() -> None:
    """Missing node_id or wrong item type raises explicit errors."""
    with pytest.raises(ValueError, match="missing node_id"):
        reducer.reduce_causal_trace([{"value": 1}])
    with pytest.raises(TypeError, match="Expected Mapping or CausalNode"):
        reducer.reduce_causal_trace(["not-an-event"])  # type: ignore[list-item]


def test_diff_replay_traces_identical_and_divergences() -> None:
    """diff_replay_traces distinguishes identical, length, node ID, value, and timestamp diffs."""
    base = [
        {"node_id": "n1", "value": 10, "timestamp": "2027-01-01T00:00:00Z"},
        {"node_id": "n2", "value": 20, "timestamp": "2027-01-01T00:00:01Z"},
    ]
    same = reducer.diff_replay_traces(base, list(base))
    assert same.identical is True
    assert same.divergences == ()
    assert same.expected_digest == same.actual_digest

    diff = reducer.diff_replay_traces(
        base,
        [
            {"node_id": "n1", "value": 99, "timestamp": "2027-01-01T00:00:05Z"},
        ],
    )
    assert diff.identical is False
    kinds = {d.kind for d in diff.divergences}
    assert "length_mismatch" in kinds
    assert "field_mismatch:value" in kinds
    assert "timestamp_mismatch" in kinds

    id_diff = reducer.diff_replay_traces(
        [{"node_id": "a", "value": 1}],
        [{"node_id": "b", "value": 1}],
    )
    assert id_diff.identical is False
    assert id_diff.divergences[0].kind == "node_id_mismatch"


def test_build_wave_execution_dag_parity() -> None:
    """build_wave_execution_dag produces a valid acyclic ExecutionDAG with edge index."""
    record = {
        "wave_id": "w-ed1",
        "outcome": 0.9,
        "baseline_outcome": 0.5,
        "task_complexity": "high",
        "decomposition_topology": "parallel",
        "specialization_overlay": "builder",
        "tool_reflex": "pytest",
        "model_tier": "medium",
    }
    dag = causal_replay.build_wave_execution_dag(record)
    order = dag.topological_order()
    assert order[0] == "task_complexity"
    assert order[-1] == "outcome"
    idx = reducer.build_causal_edge_index(dag)
    assert idx.has_cycle is False
    assert idx.roots == ("task_complexity",)
    assert idx.leaves == ("outcome",)
