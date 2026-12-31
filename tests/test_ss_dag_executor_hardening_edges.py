"""Behavioral edge tests for fail-closed hardening in ``fractalpus.smartscripts.dag_executor``."""

from __future__ import annotations

import math
from typing import Any

import pytest

from fractalpus.smartscripts.dag import DagNode, DagPlan, DagValidationError, lift_plan
from fractalpus.smartscripts.dag_executor import (
    HybridDagExecutor,
    compute_execution_waves,
    run_speculative_pair,
    run_speculative_race,
)


def _make_plan(nodes: list[DagNode], plan_id: str = "edge-plan") -> DagPlan:
    return DagPlan(
        schema_version="smartscript.v2",
        plan_id=plan_id,
        nodes=tuple(nodes),
        topo_order=tuple(n.id for n in nodes),
        metadata={},
    )


# ---------------------------------------------------------------------------
# 1. Invalid DAG specs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_plan", [None, "not-a-plan", 42, ["n1"], object()])
def test_invalid_non_mapping_plan_rejected(bad_plan: Any) -> None:
    with pytest.raises((DagValidationError, TypeError, ValueError)):
        HybridDagExecutor().execute(bad_plan)  # type: ignore[arg-type]


def test_duplicate_node_ids_rejected() -> None:
    plan = _make_plan(
        [
            DagNode(id="dup", kind="det", depends_on=(), spec={"callable": "noop"}),
            DagNode(id="dup", kind="det", depends_on=(), spec={"callable": "noop"}),
        ]
    )
    with pytest.raises(DagValidationError, match="[Dd]uplicate"):
        compute_execution_waves(plan)


@pytest.mark.parametrize("bad_id", ["", "   ", "\t\n"])
def test_empty_or_whitespace_node_id_rejected(bad_id: str) -> None:
    with pytest.raises(DagValidationError):
        plan = _make_plan([DagNode(id=bad_id, kind="det", depends_on=(), spec={})])
        compute_execution_waves(plan)


@pytest.mark.parametrize("bad_id", [None, 123, 3.14, True, ["a"], {"id": "a"}])
def test_non_string_node_id_rejected(bad_id: Any) -> None:
    with pytest.raises(DagValidationError):
        plan = _make_plan([DagNode(id=bad_id, kind="det", depends_on=(), spec={})])  # type: ignore[arg-type]
        compute_execution_waves(plan)


@pytest.mark.parametrize("bad_kind", ["", "   ", None, 99, "not_a_real_kind"])
def test_invalid_node_kind_rejected(bad_kind: Any) -> None:
    with pytest.raises(DagValidationError):
        plan = _make_plan([DagNode(id="n1", kind=bad_kind, depends_on=(), spec={})])  # type: ignore[arg-type]
        compute_execution_waves(plan)


# ---------------------------------------------------------------------------
# 2. Missing dependency references & cycles
# ---------------------------------------------------------------------------


def test_missing_dependency_reference_rejected() -> None:
    plan = _make_plan(
        [
            DagNode(id="a", kind="det", depends_on=("ghost_node",), spec={"callable": "noop"}),
        ]
    )
    with pytest.raises(DagValidationError, match="ghost_node|missing|unknown"):
        compute_execution_waves(plan)


def test_self_dependency_rejected() -> None:
    with pytest.raises(DagValidationError):
        plan = _make_plan(
            [
                DagNode(id="self_loop", kind="det", depends_on=("self_loop",), spec={"callable": "noop"}),
            ]
        )
        compute_execution_waves(plan)


def test_two_node_cycle_rejected() -> None:
    plan = _make_plan(
        [
            DagNode(id="a", kind="det", depends_on=("b",), spec={"callable": "noop"}),
            DagNode(id="b", kind="det", depends_on=("a",), spec={"callable": "noop"}),
        ]
    )
    with pytest.raises(DagValidationError, match="[Cc]ycle"):
        compute_execution_waves(plan)


def test_three_node_cycle_rejected() -> None:
    plan = _make_plan(
        [
            DagNode(id="a", kind="det", depends_on=("c",), spec={"callable": "noop"}),
            DagNode(id="b", kind="det", depends_on=("a",), spec={"callable": "noop"}),
            DagNode(id="c", kind="det", depends_on=("b",), spec={"callable": "noop"}),
        ]
    )
    with pytest.raises(DagValidationError, match="[Cc]ycle"):
        compute_execution_waves(plan)


# ---------------------------------------------------------------------------
# 3. Non-finite / negative / bool timeouts & retries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_timeout",
    [math.nan, math.inf, -math.inf, -0.1, -1, "1.5", True, False],
)
def test_run_speculative_race_rejects_bad_timeout_s(bad_timeout: Any) -> None:
    with pytest.raises((DagValidationError, ValueError, TypeError)):
        run_speculative_race({"a": lambda _x: 1}, payload={}, timeout_s=bad_timeout)


@pytest.mark.parametrize(
    "bad_timeout",
    [math.nan, math.inf, -math.inf, -0.5, -10, "fast", True, False],
)
def test_run_speculative_pair_rejects_bad_timeout_s(bad_timeout: Any) -> None:
    with pytest.raises((DagValidationError, ValueError, TypeError)):
        run_speculative_pair(
            lambda _x: 1,
            lambda _x: 2,
            payload={},
            timeout_s=bad_timeout,
        )


@pytest.mark.parametrize(
    "bad_timeout",
    [math.nan, math.inf, -math.inf, -1.0, "30", True, False],
)
def test_dag_node_spec_rejects_bad_timeout_s(bad_timeout: Any) -> None:
    plan = _make_plan(
        [DagNode(id="n1", kind="det", depends_on=(), spec={"callable": "ok", "timeout_s": bad_timeout})]
    )
    with pytest.raises((DagValidationError, ValueError, TypeError)):
        HybridDagExecutor(callables={"ok": lambda: {"v": 1}}).execute(plan)


@pytest.mark.parametrize(
    "bad_retries",
    [-1, -5, 1.5, math.nan, math.inf, "2", True, False],
)
def test_dag_node_spec_rejects_bad_max_retries(bad_retries: Any) -> None:
    plan = _make_plan(
        [DagNode(id="n1", kind="det", depends_on=(), spec={"callable": "ok", "max_retries": bad_retries})]
    )
    with pytest.raises((DagValidationError, ValueError, TypeError)):
        HybridDagExecutor(callables={"ok": lambda: {"v": 1}}).execute(plan)


# ---------------------------------------------------------------------------
# 4. Malformed node outputs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_output",
    [
        math.nan,
        math.inf,
        -math.inf,
        {"score": math.nan},
        {"nested": {"items": [1, math.inf]}},
        [{"val": -math.inf}],
    ],
)
def test_non_finite_node_output_fails_closed(bad_output: Any) -> None:
    plan = _make_plan(
        [DagNode(id="bad_out", kind="det", depends_on=(), spec={"callable": "emit_bad"})]
    )
    receipt = HybridDagExecutor(callables={"emit_bad": lambda: bad_output}).execute(plan)
    assert receipt.status in {"error", "blocked"}
    assert receipt.node_receipts[0].status in {"error", "blocked"}


# ---------------------------------------------------------------------------
# 5. Valid multi-wave baseline
# ---------------------------------------------------------------------------


def test_valid_multi_wave_dag_baseline_ok() -> None:
    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "valid-hardening-baseline",
            "nodes": [
                {"id": "det_a", "kind": "det", "depends_on": [], "spec": {"callable": "fn_a", "timeout_s": 5.0}},
                {"id": "det_b", "kind": "det", "depends_on": [], "spec": {"callable": "fn_b", "max_retries": 1}},
                {
                    "id": "router",
                    "kind": "branch",
                    "depends_on": ["det_a", "det_b"],
                    "spec": {
                        "condition": "route_key",
                        "routes": {"left": "target_left", "right": "target_right"},
                    },
                },
                {"id": "target_left", "kind": "det", "depends_on": ["router"], "spec": {"callable": "left_fn"}},
                {"id": "target_right", "kind": "det", "depends_on": ["router"], "spec": {"callable": "right_fn"}},
                {"id": "mapper", "kind": "map", "depends_on": ["det_a"], "spec": {"items_key": "numbers", "callable": "double"}},
                {"id": "resilient", "kind": "try_fallback", "depends_on": ["det_b"], "spec": {"primary": "boom", "fallback": "recover"}},
            ],
        }
    )

    waves = compute_execution_waves(plan)
    assert len(waves) >= 3
    assert {n.id for n in waves[0]} == {"det_a", "det_b"}

    def _boom() -> Any:
        raise RuntimeError("primary failed")

    executor = HybridDagExecutor(
        callables={
            "fn_a": lambda: {"v": 1},
            "fn_b": lambda: {"v": 2},
            "left_fn": lambda: {"side": "left"},
            "right_fn": lambda: {"side": "right"},
            "double": lambda x: x * 2,
            "boom": _boom,
            "recover": lambda: "recovered",
        }
    )
    receipt = executor.execute(plan, context={"route_key": "left", "numbers": [1, 2, 3]})
    assert receipt.status == "ok"
    by_id = {r.node_id: r for r in receipt.node_receipts}
    assert by_id["target_left"].status == "ok"
    assert by_id["target_right"].status == "skipped"
    assert by_id["mapper"].output["items"] == [2, 4, 6]
    assert by_id["resilient"].output["branch"] == "fallback"
