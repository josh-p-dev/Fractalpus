"""Adversarial & parity tests for BH-19C Strangler-Fig decomposition of dag_executor."""

from __future__ import annotations

import pathlib
import subprocess
import sys

import pytest

from fractalpus.smartscripts import dag_executor
from fractalpus.smartscripts.dag import DagNode, DagPlan, DagValidationError, lift_plan
from fractalpus.smartscripts.dag_cells import (
    dag_graph_planner,
    dag_node_runner,
    dag_receipt_builder,
)


def _repo_root() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[1]


def test_dag_executor_loc_reduced_under_ceiling() -> None:
    src = (_repo_root() / "fractalpus" / "smartscripts" / "dag_executor.py").read_text(encoding="utf-8")
    loc = len(src.splitlines())
    assert loc <= 1750, f"Expected dag_executor.py <= 1750 LOC, got {loc}"


@pytest.mark.parametrize(
    "module_name",
    [
        "fractalpus.smartscripts.dag_cells.dag_graph_planner",
        "fractalpus.smartscripts.dag_cells.dag_receipt_builder",
        "fractalpus.smartscripts.dag_cells.dag_node_runner",
        "fractalpus.smartscripts.dag_executor",
    ],
)
def test_isolated_subprocess_import_no_circular(module_name: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Failed importing {module_name}: {proc.stderr}"


def test_reexport_identity_and_cycle_detection_parity() -> None:
    assert dag_executor.compute_execution_waves is dag_graph_planner.compute_execution_waves
    assert dag_executor.NodeExecutionReceipt is dag_receipt_builder.NodeExecutionReceipt
    assert dag_executor.SmartScriptDagReceipt is dag_receipt_builder.SmartScriptDagReceipt
    assert (
        dag_executor.execute_dag_wave_with_backpressure
        is dag_node_runner.execute_dag_wave_with_backpressure
    )

    cyclic = DagPlan(
        plan_id="cycle-test",
        nodes=(
            DagNode(id="a", kind="det", depends_on=("b",), spec={"ref": "noop_a"}),
            DagNode(id="b", kind="det", depends_on=("a",), spec={"ref": "noop_b"}),
        ),
        topo_order=("a", "b"),
    )
    with pytest.raises(DagValidationError):
        dag_executor.compute_execution_waves(cyclic)
    with pytest.raises(DagValidationError):
        dag_graph_planner.compute_execution_waves(cyclic)


def test_topological_waves_parallel_dispatch_and_error_propagation() -> None:
    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "bh19c-waves",
            "nodes": [
                {"id": "a", "kind": "det", "depends_on": [], "spec": {"callable": "fn_a"}},
                {"id": "b", "kind": "det", "depends_on": [], "spec": {"callable": "fn_b"}},
                {"id": "c", "kind": "det", "depends_on": ["a", "b"], "spec": {"callable": "fn_c"}},
            ],
        }
    )
    waves_facade = dag_executor.compute_execution_waves(plan)
    waves_cell = dag_graph_planner.compute_execution_waves(plan)
    assert [[n.id for n in w] for w in waves_facade] == [["a", "b"], ["c"]]
    assert [[n.id for n in w] for w in waves_cell] == [["a", "b"], ["c"]]

    def _boom() -> None:
        raise RuntimeError("boom-c")

    receipt = dag_executor.HybridDagExecutor(
        callables={"fn_a": lambda: {"ok": True}, "fn_b": lambda: {"ok": True}, "fn_c": _boom},
        prefer_native=False,
    ).execute(plan)
    assert receipt.wave_count == 2
    assert receipt.status == "error"
    by_id = {r.node_id: r for r in receipt.node_receipts}
    assert by_id["a"].status == "ok"
    assert by_id["b"].status == "ok"
    assert by_id["c"].status == "error"
    assert "boom-c" in (by_id["c"].error or "")


def test_receipt_jsonl_roundtrip_and_hygiene() -> None:
    rec = dag_receipt_builder.SmartScriptDagReceipt(
        plan_id="bh19c-receipt",
        plan_hash="a" * 64,
        status="ok",
        started_at_utc="2027-01-01T00:00:00Z",
        finished_at_utc="2027-01-01T00:00:01Z",
        total_latency_ms=12.5,
        adaptive_concurrency={"width": 2},
        wave_count=1,
        node_receipts=[],
        breaker_results=[],
    )
    line = rec.to_jsonl_line()
    assert '"plan_id":"bh19c-receipt"' in line

    cell_dir = _repo_root() / "fractalpus" / "smartscripts" / "dag_cells"
    for py_file in sorted(cell_dir.glob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        assert "INVENTED_CAP" not in text
        assert "HARD_CAP_" not in text
        assert "MAX_WORKERS" not in text
        assert "MAX_TABS" not in text
