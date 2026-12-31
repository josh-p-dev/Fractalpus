"""Fail-closed behavioral edge tests for rsi_propose_cells pathology_detector and guard_compiler."""
from __future__ import annotations

import math

import pytest

from fractalpus.rsi_propose_cells.guard_compiler import (
    _finding_freq,
    _parse_valid_e_value,
    guard_l3_atomic_fanout,
    guard_min_fanout_or_sniper,
    guard_no_coordinator_serial_churn,
    run_guarded_shadow_rsi_cycle,
)
from fractalpus.rsi_propose_cells.pathology_detector import (
    _check_missing_metadata,
    _check_step_blowup,
    _detect_hollow_chains,
    _finding_rank_key,
    classify_findings,
)


def test_classify_findings_empty_and_malformed_inputs() -> None:
    for bad in ({}, {"events": []}, {"events": None}, {"events": "not-a-list"}, {"events": [None, 123, "bad"]}):
        res = classify_findings(bad)  # type: ignore[arg-type]
        assert res["total_raw_events"] == 0
        assert res["total_raw_findings"] == 0
        assert res["findings"] == []


def test_classify_findings_sanitizes_non_finite_wall_sec_and_min_freq() -> None:
    mined = {
        "events": [
            {"category": "STALL_OR_REPEATED_ERROR", "mast_code": "FM-1.1", "signature": "sig-a", "wall_sec_wasted": float("nan")},
            {"category": "STALL_OR_REPEATED_ERROR", "mast_code": "FM-1.1", "signature": "sig-a", "wall_sec_wasted": float("inf")},
            {"category": "STALL_OR_REPEATED_ERROR", "mast_code": "FM-1.1", "signature": "sig-a", "wall_sec_wasted": -5.0},
            {"category": "STALL_OR_REPEATED_ERROR", "mast_code": "FM-1.1", "signature": "sig-a", "wall_sec_wasted": 12.5},
        ]
    }
    res = classify_findings(mined, min_frequency=float("nan"))  # type: ignore[arg-type]
    assert res["min_frequency"] == 1
    assert len(res["findings"]) == 1
    f = res["findings"][0]
    assert f["frequency"] == 4
    assert f["wall_sec_wasted"] == 12.5
    assert math.isfinite(f["wall_sec_wasted"])


def test_finding_rank_key_handles_non_dict_and_non_finite_wall() -> None:
    assert _finding_rank_key("not-a-dict") == (3, 0.0, 0, "")  # type: ignore[arg-type]
    nan_key = _finding_rank_key({"mast_code": "FM-1.1", "wall_sec_wasted": float("nan"), "frequency": 2, "signature": "s"})
    inf_key = _finding_rank_key({"mast_code": "FM-1.1", "wall_sec_wasted": float("inf"), "frequency": 2, "signature": "s"})
    assert nan_key[1] == 0.0
    assert inf_key[1] == 0.0


def test_check_missing_metadata_and_step_blowup_ignore_malformed_and_non_finite() -> None:
    events: list[dict[str, object]] = []
    _check_missing_metadata("bad", "x.json", "pcp_card", events)  # type: ignore[arg-type]
    _check_step_blowup("bad", "x.json", events)  # type: ignore[arg-type]
    _check_step_blowup({"level": "L0", "steps": float("nan"), "turns": float("inf")}, "x.json", events)
    assert events == []


def test_detect_hollow_chains_sanitizes_non_finite_wall_sec() -> None:
    records = [{"cid": "c1", "level": "L1", "hollow_chain": True, "wall_sec_wasted": float("inf")}]
    hits = _detect_hollow_chains(records, {})
    assert len(hits) == 1
    assert hits[0]["wall_sec_wasted"] == 180.0


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), -1, True])
def test_guard_no_coordinator_serial_churn_fails_closed_on_invalid_thresholds(bad_val: object) -> None:
    res1 = guard_no_coordinator_serial_churn([], step_threshold=bad_val)  # type: ignore[arg-type]
    assert res1["passed"] is False
    assert "Invalid threshold" in res1["reason"]

    res2 = guard_no_coordinator_serial_churn([], max_children=bad_val)  # type: ignore[arg-type]
    assert res2["passed"] is False
    assert "Invalid threshold" in res2["reason"]


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), -1.0, True])
def test_guard_min_fanout_or_sniper_fails_closed_on_invalid_spread(bad_val: object) -> None:
    res = guard_min_fanout_or_sniper([], max_launch_spread_sec=bad_val)  # type: ignore[arg-type]
    assert res["passed"] is False
    assert "Invalid max_launch_spread_sec" in res["reason"]


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), 0, -2, True])
def test_guard_l3_atomic_fanout_fails_closed_on_invalid_min_files(bad_val: object) -> None:
    res = guard_l3_atomic_fanout([], min_files=bad_val)  # type: ignore[arg-type]
    assert res["passed"] is False
    assert "Invalid min_files" in res["reason"]


def test_parse_valid_e_value_and_finding_freq_edge_cases() -> None:
    assert _parse_valid_e_value(None) is None
    assert _parse_valid_e_value(True) is None
    assert _parse_valid_e_value(float("nan")) is None
    assert _parse_valid_e_value(float("inf")) is None
    assert _parse_valid_e_value(0.0) is None
    assert _parse_valid_e_value(-1.0) is None
    assert _parse_valid_e_value("abc") is None
    assert _parse_valid_e_value(2.5) == 2.5

    assert _finding_freq({"frequency": 0}) == 0
    assert _finding_freq({"frequency": None}) == 1
    assert _finding_freq({"frequency": True}) == 1
    assert _finding_freq({"frequency": float("nan")}) == 1
    assert _finding_freq({"frequency": "bad"}) == 1
    assert _finding_freq({"frequency": 3}) == 3


@pytest.mark.parametrize("bad_alpha", [0.0, 1.0, -0.1, float("nan"), float("inf"), True])
def test_run_guarded_shadow_rsi_cycle_rejects_invalid_alpha(bad_alpha: object) -> None:
    res = run_guarded_shadow_rsi_cycle(alpha=bad_alpha)  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["status"] == "error"
    assert "invalid_alpha" in str(res["error"])
