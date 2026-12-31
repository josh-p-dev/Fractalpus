"""Behavioral tests for adaptive width-1 topology right-sizing (#6060)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.topology_ledger import (
    LeakageError,
    read_right_sizing_decisions,
    record_right_sizing_decision,
)
from fractalpus.topology_router import right_size_topology


def test_width1_disjoint_low_risk_collapses_to_sniper() -> None:
    decision = right_size_topology(
        "heterogeneous_4tier",
        width=1,
        shared_contracts=0,
        risk="low",
        coupling_score=0.05,
        disjoint=True,
    )
    assert decision["original_topology"] == "heterogeneous_4tier"
    assert decision["right_sized_topology"] == "1hop_sniper"
    assert decision["hollow_wrapper_eliminated"] is True
    assert decision["reason"] == "width1_disjoint_low_risk_sniper"


def test_width1_disjoint_medium_risk_collapses_to_l1_to_l3() -> None:
    decision = right_size_topology(
        "fractalpus_4tier",
        width=1,
        shared_contracts=0,
        risk="medium",
        coupling_score=0.25,
        disjoint=True,
    )
    assert decision["original_topology"] == "fractalpus_4tier"
    assert decision["right_sized_topology"] == "l1_to_l3"
    assert decision["hollow_wrapper_eliminated"] is True
    assert decision["reason"] == "width1_disjoint_collapse_l2_wrapper"


def test_coupled_or_high_risk_preserves_4tier() -> None:
    for kwargs, expected_reason in [
        ({"shared_contracts": 1, "risk": "low"}, "shared_contracts_preserve_topology"),
        ({"shared_contracts": 0, "risk": "high"}, "high_risk_preserve_topology"),
        ({"shared_contracts": 0, "risk": "low", "cross_subsystem": True}, "cross_subsystem_preserve_topology"),
        ({"shared_contracts": 0, "risk": "low", "has_cross_module_edges": True}, "cross_module_edges_preserve_topology"),
        ({"shared_contracts": 0, "risk": "low", "disjoint": False}, "non_disjoint_preserve_topology"),
        ({"shared_contracts": 0, "risk": "low", "coupling_score": 0.7}, "high_coupling_preserve_topology"),
        ({"shared_contracts": 0, "risk": "low", "width": 3}, "multi_slice_fanout_preserve"),
    ]:
        decision = right_size_topology("heterogeneous_4tier", **kwargs)
        assert decision["right_sized_topology"] == "heterogeneous_4tier"
        assert decision["hollow_wrapper_eliminated"] is False
        assert decision["reason"] == expected_reason


def test_no_file_count_threshold_coupling_and_risk_only() -> None:
    # Even a low-risk disjoint codemod (e.g. touching 200 files) has zero coupling/risk
    # and does not accept or depend on any file_count cap.
    sniper_decision = right_size_topology(
        "heterogeneous_4tier",
        width=1,
        shared_contracts=0,
        risk="low",
        coupling_score=0.0,
        disjoint=True,
    )
    assert sniper_decision["right_sized_topology"] == "1hop_sniper"
    assert sniper_decision["hollow_wrapper_eliminated"] is True

    # Conversely, a tiny tightly-coupled high-risk slice preserves 4-tier.
    preserved = right_size_topology(
        "fractalpus_4tier",
        width=1,
        shared_contracts=2,
        risk="high",
        coupling_score=0.9,
        cross_subsystem=True,
    )
    assert preserved["right_sized_topology"] == "fractalpus_4tier"
    assert preserved["hollow_wrapper_eliminated"] is False


def test_invalid_risk_raises_value_error() -> None:
    with pytest.raises(ValueError, match="risk must be one of"):
        right_size_topology("heterogeneous_4tier", risk="extreme")


def test_already_lean_topology_preserved() -> None:
    decision = right_size_topology(
        "flat_dag_successor",
        width=1,
        shared_contracts=0,
        risk="low",
        disjoint=True,
    )
    assert decision["right_sized_topology"] == "flat_dag_successor"
    assert decision["hollow_wrapper_eliminated"] is False
    assert decision["reason"] == "already_lean_topology"


def test_ledger_record_and_readback_zero_leakage(tmp_path: Path) -> None:
    ledger = tmp_path / "topology_right_sizing.jsonl"
    decision = right_size_topology(
        "heterogeneous_4tier",
        width=1,
        shared_contracts=0,
        risk="medium",
        coupling_score=0.2,
    )
    written = record_right_sizing_decision(
        ledger,
        decision,
        task_id="tr-1-6060",
        notes="collapsed hollow width-1 L2->L3 wrapper",
    )
    assert written["record_type"] == "topology_right_sizing"
    assert written["hollow_wrapper_eliminated"] is True

    records = read_right_sizing_decisions(ledger)
    assert len(records) == 1
    assert records[0]["task_id"] == "tr-1-6060"
    assert records[0]["right_sized_topology"] == "l1_to_l3"
    assert records[0]["signals"]["risk"] == "medium"

    leaked = dict(decision)
    leaked["winner"] = "l1_to_l3"
    with pytest.raises(LeakageError):
        record_right_sizing_decision(ledger, leaked, task_id="bad")
