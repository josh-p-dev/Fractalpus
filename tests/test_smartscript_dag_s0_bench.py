"""Parity and latency benchmark tests for ``smartscript_dag_s0``.

Provides a pure-Python Kahn's topological sort + wave-grouping + cycle-detection
reference implementation matching the ``smartscript_dag_s0`` JSON schema, verifies
all structural edge cases, measures pure-Python latency on a 50-node layered DAG,
and—when the compiled Pure-Blood binary is present—verifies exact parity and
reports both Python and native Blood latencies.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections import defaultdict
from typing import Any

import pytest

from fractalpus.smartscripts.blood_motif_bridge import resolve_smartscript_dag_s0_binary
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

ERROR_DUPLICATE_NODE_ID = "DUPLICATE_NODE_ID"
ERROR_MISSING_DEPENDENCY = "MISSING_DEPENDENCY"
ERROR_SELF_LOOP = "SELF_LOOP"
ERROR_CYCLE_DETECTED = "CYCLE_DETECTED"


def reference_kahn_dag_s0(plan: dict[str, Any]) -> dict[str, Any]:
    """Pure-Python Kahn's topological sort, wave grouping, and cycle detection.

    Matches the ``smartscript_dag_s0`` JSON contract:
    - Input keys: ``plan_id``, ``nodes`` (list of ``id``, ``kind``, ``depends_on``, ``spec_json``)
    - Output keys: ``ok``, ``topo_order``, ``waves``, ``error_code``
    """
    nodes = plan.get("nodes", [])
    if not nodes:
        return {"ok": True, "topo_order": [], "waves": [], "error_code": None}

    node_ids: set[str] = set()
    for node in nodes:
        nid = str(node["id"])
        if nid in node_ids:
            return {
                "ok": False,
                "topo_order": [],
                "waves": [],
                "error_code": ERROR_DUPLICATE_NODE_ID,
            }
        node_ids.add(nid)

    in_degree: dict[str, int] = {nid: 0 for nid in node_ids}
    dependents: dict[str, list[str]] = defaultdict(list)

    for node in nodes:
        nid = str(node["id"])
        seen_deps: set[str] = set()
        for raw_dep in node.get("depends_on", []):
            dep = str(raw_dep)
            if dep == nid:
                return {
                    "ok": False,
                    "topo_order": [],
                    "waves": [],
                    "error_code": ERROR_SELF_LOOP,
                }
            if dep not in node_ids:
                return {
                    "ok": False,
                    "topo_order": [],
                    "waves": [],
                    "error_code": ERROR_MISSING_DEPENDENCY,
                }
            if dep in seen_deps:
                continue
            seen_deps.add(dep)
            in_degree[nid] += 1
            dependents[dep].append(nid)

    frontier = sorted(nid for nid, deg in in_degree.items() if deg == 0)
    topo_order: list[str] = []
    waves: list[list[str]] = []

    while frontier:
        waves.append(frontier)
        topo_order.extend(frontier)
        next_frontier: list[str] = []
        for nid in frontier:
            for child in dependents[nid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_frontier.append(child)
        frontier = sorted(next_frontier)

    if len(topo_order) != len(node_ids):
        return {
            "ok": False,
            "topo_order": [],
            "waves": [],
            "error_code": ERROR_CYCLE_DETECTED,
        }

    return {
        "ok": True,
        "topo_order": topo_order,
        "waves": waves,
        "error_code": None,
    }


def _node(node_id: str, depends_on: list[str] | None = None, kind: str = "step") -> dict[str, Any]:
    return {
        "id": node_id,
        "kind": kind,
        "depends_on": depends_on or [],
        "spec_json": "{}",
    }


def _build_layered_dag(layers: int = 10, width: int = 5) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    prev_layer: list[str] = []
    for layer in range(layers):
        current_layer: list[str] = []
        for col in range(width):
            nid = f"L{layer}_N{col}"
            deps: list[str] = []
            if prev_layer:
                deps.append(prev_layer[col])
                deps.append(prev_layer[(col + 1) % len(prev_layer)])
            nodes.append(_node(nid, deps))
            current_layer.append(nid)
        prev_layer = current_layer
    return {"plan_id": f"bench_{layers}x{width}", "nodes": nodes}


EDGE_CASES: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "empty_dag": (
        {"plan_id": "empty_dag", "nodes": []},
        {"ok": True, "topo_order": [], "waves": [], "error_code": None},
    ),
    "single_node": (
        {"plan_id": "single_node", "nodes": [_node("a")]},
        {"ok": True, "topo_order": ["a"], "waves": [["a"]], "error_code": None},
    ),
    "diamond_dag": (
        {
            "plan_id": "diamond_dag",
            "nodes": [
                _node("a"),
                _node("b", ["a"]),
                _node("c", ["a"]),
                _node("d", ["b", "c"]),
            ],
        },
        {
            "ok": True,
            "topo_order": ["a", "b", "c", "d"],
            "waves": [["a"], ["b", "c"], ["d"]],
            "error_code": None,
        },
    ),
    "self_loop": (
        {"plan_id": "self_loop", "nodes": [_node("a", ["a"])]},
        {"ok": False, "topo_order": [], "waves": [], "error_code": ERROR_SELF_LOOP},
    ),
    "two_cycle": (
        {
            "plan_id": "two_cycle",
            "nodes": [_node("a", ["b"]), _node("b", ["a"])],
        },
        {"ok": False, "topo_order": [], "waves": [], "error_code": ERROR_CYCLE_DETECTED},
    ),
    "three_cycle": (
        {
            "plan_id": "three_cycle",
            "nodes": [_node("a", ["c"]), _node("b", ["a"]), _node("c", ["b"])],
        },
        {"ok": False, "topo_order": [], "waves": [], "error_code": ERROR_CYCLE_DETECTED},
    ),
    "disconnected_components": (
        {
            "plan_id": "disconnected_components",
            "nodes": [
                _node("a"),
                _node("b", ["a"]),
                _node("x"),
                _node("y", ["x"]),
            ],
        },
        {
            "ok": True,
            "topo_order": ["a", "x", "b", "y"],
            "waves": [["a", "x"], ["b", "y"]],
            "error_code": None,
        },
    ),
    "duplicate_edges": (
        {
            "plan_id": "duplicate_edges",
            "nodes": [_node("a"), _node("b", ["a", "a", "a"])],
        },
        {
            "ok": True,
            "topo_order": ["a", "b"],
            "waves": [["a"], ["b"]],
            "error_code": None,
        },
    ),
    "missing_dependency": (
        {"plan_id": "missing_dependency", "nodes": [_node("a", ["ghost"])]},
        {"ok": False, "topo_order": [], "waves": [], "error_code": ERROR_MISSING_DEPENDENCY},
    ),
    "duplicate_node_id": (
        {"plan_id": "duplicate_node_id", "nodes": [_node("a"), _node("a")]},
        {"ok": False, "topo_order": [], "waves": [], "error_code": ERROR_DUPLICATE_NODE_ID},
    ),
}


def _invoke_blood_binary(bin_path: str, plan: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [bin_path],
        input=json.dumps(plan),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=10.0,
        **windows_silent_subprocess_kwargs(),
    )
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    return {
        "ok": bool(payload.get("ok")),
        "topo_order": list(payload.get("topo_order", [])),
        "waves": [list(w) for w in payload.get("waves", [])],
        "error_code": payload.get("error_code"),
    }


@pytest.mark.parametrize("case_name", sorted(EDGE_CASES))
def test_reference_kahn_edge_cases(case_name: str) -> None:
    plan, expected = EDGE_CASES[case_name]
    actual = reference_kahn_dag_s0(plan)
    assert actual == expected


def test_reference_kahn_latency_50_node_layered_dag() -> None:
    plan = _build_layered_dag(layers=10, width=5)
    t0 = time.perf_counter()
    result = reference_kahn_dag_s0(plan)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert result["ok"] is True
    assert result["error_code"] is None
    assert len(result["topo_order"]) == 50
    assert len(result["waves"]) == 10
    assert all(len(wave) == 5 for wave in result["waves"])
    print(f"\n[bench] python_reference 50-node layered DAG: {elapsed_ms:.3f} ms")


def test_blood_binary_parity_and_latency() -> None:
    bin_path, _source = resolve_smartscript_dag_s0_binary()
    if bin_path is None:
        pytest.skip("smartscript_dag_s0 binary not built")

    bin_str = str(bin_path)
    for case_name, (plan, _expected) in sorted(EDGE_CASES.items()):
        py_res = reference_kahn_dag_s0(plan)
        blood_res = _invoke_blood_binary(bin_str, plan)
        assert blood_res == py_res, f"parity mismatch on {case_name}: {blood_res} != {py_res}"

    plan_50 = _build_layered_dag(layers=10, width=5)
    t_py = time.perf_counter()
    py_50 = reference_kahn_dag_s0(plan_50)
    py_ms = (time.perf_counter() - t_py) * 1000.0

    t_blood = time.perf_counter()
    blood_50 = _invoke_blood_binary(bin_str, plan_50)
    blood_ms = (time.perf_counter() - t_blood) * 1000.0

    assert blood_50 == py_50
    print(
        f"\n[bench] 50-node layered DAG — python: {py_ms:.3f} ms, blood: {blood_ms:.3f} ms"
    )
