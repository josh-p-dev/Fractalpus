"""Behavioral numeric integrity hardening tests for pareto_evolver and wave_scorecard."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.rsi import pareto_evolver, wave_scorecard


def _make_bundle(tmp_path: Path) -> pareto_evolver.TraceReflectionBundle:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    return pareto_evolver.harvest_execution_traces(tmp_path, ops_dir=ops_dir)


# ---------------------------------------------------------------------------
# pareto_evolver hardening tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_tail", [True, False, -1, 1.5, float("nan"), float("inf")])
def test_harvest_rejects_invalid_max_tail_bytes(tmp_path: Path, bad_tail: object) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError):
        pareto_evolver.harvest_execution_traces(
            tmp_path,
            ops_dir=ops_dir,
            max_tail_bytes=bad_tail,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("bad_budget", [True, False, -1, -100, 1.5])
def test_firewall_rejects_invalid_max_char_budget(bad_budget: object) -> None:
    with pytest.raises(ValueError):
        pareto_evolver.enforce_mutation_firewall(
            "prompts/sample.md",
            before_text="a",
            after_text="ab",
            max_char_budget=bad_budget,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("bad_timeout", [True, False, 0.0, -1.0, float("nan"), float("inf"), float("-inf")])
def test_reflect_with_jev_rejects_invalid_timeout(tmp_path: Path, bad_timeout: object) -> None:
    bundle = _make_bundle(tmp_path)
    with pytest.raises(ValueError):
        pareto_evolver.reflect_with_jev(
            bundle,
            no_jev=True,
            timeout_s=bad_timeout,  # type: ignore[arg-type]
        )


def test_reflect_with_jev_sanitizes_malformed_decision_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _make_bundle(tmp_path)

    fake_decision = SimpleNamespace(
        call_id="call-123",
        status="ok",
        answered_model="jev-1.16.0",
        requested_model="jev-1.16.0",
        input_tokens=True,
        output_tokens=-5,
        latency_ms=float("nan"),
        answer={"recommended_axis": "accuracy", "recommended_action": "tighten_constraints"},
    )
    monkeypatch.setattr(pareto_evolver, "ask_pack", lambda *a, **kw: fake_decision)
    monkeypatch.setattr(pareto_evolver, "estimate_hosted_jev_cost_usd", lambda *a, **kw: float("inf"))

    res = pareto_evolver.reflect_with_jev(bundle, live_jev=True, no_jev=False)
    assert res.input_tokens is None
    assert res.output_tokens is None
    assert res.latency_ms == 0.0
    assert math.isfinite(res.latency_ms)
    assert res.est_cost_usd is None


def test_reflect_with_jev_sanitizes_negative_and_inf_latency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _make_bundle(tmp_path)
    for bad_lat in (-42.0, float("inf"), float("-inf"), True):
        fake_decision = SimpleNamespace(
            call_id="call-456",
            status="ok",
            answered_model="jev-1.16.0",
            requested_model="jev-1.16.0",
            input_tokens=10,
            output_tokens=20,
            latency_ms=bad_lat,
            answer={"recommended_axis": "latency"},
        )
        monkeypatch.setattr(pareto_evolver, "ask_pack", lambda *a, _d=fake_decision, **kw: _d)
        monkeypatch.setattr(pareto_evolver, "estimate_hosted_jev_cost_usd", lambda *a, **kw: -0.01)
        res = pareto_evolver.reflect_with_jev(bundle, live_jev=True, no_jev=False)
        assert res.latency_ms == 0.0
        assert res.input_tokens == 10
        assert res.output_tokens == 20
        assert res.est_cost_usd is None


# ---------------------------------------------------------------------------
# wave_scorecard hardening tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, None),
        (False, None),
        (None, None),
        (float("nan"), None),
        (float("inf"), None),
        (float("-inf"), None),
        (3.7, None),
        (3.0, 3),
        (3, 3),
        ("4", 4),
        ("not-a-number", None),
    ],
)
def test_as_int_hardening(raw: object, expected: int | None) -> None:
    assert wave_scorecard._as_int(raw, default=None) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, None),
        (False, None),
        (None, None),
        (float("nan"), None),
        (float("inf"), None),
        (float("-inf"), None),
        (2.5, 2.5),
        (3, 3.0),
        ("1.25", 1.25),
        ("nan", None),
        ("inf", None),
    ],
)
def test_as_float_hardening(raw: object, expected: float | None) -> None:
    assert wave_scorecard._as_float(raw, default=None) == expected


def test_pr_merge_kpi_ignores_negative_durations() -> None:
    prs = [
        {
            "createdAt": "2026-01-02T00:00:00Z",
            "mergedAt": "2026-01-01T00:00:00Z",  # negative
        },
        {
            "createdAt": "2026-01-01T00:00:00Z",
            "mergedAt": "2026-01-01T00:30:00Z",
            "firstCommitAt": "2026-01-01T00:10:00Z",
        },
    ]
    res = wave_scorecard._compute_pr_merge_kpi(prs)
    assert res["merged_pr_count"] == 1
    assert res["median_pr_open_to_merge_min"] == 30.0
    assert res["first_commit_to_merge_min"] == 20.0


def test_host_upgrade_lag_kpi_rejects_bad_lags() -> None:
    receipts = [
        {"canary_5of5_ok": True, "lag_min": float("nan")},
        {"canary_5of5_ok": True, "lag_min": float("inf")},
        {"canary_5of5_ok": True, "lag_min": -5.0},
        {"canary_5of5_ok": True, "lag_min": True},
        {"canary_5of5_ok": True, "lag_min": 12.5},
    ]
    res = wave_scorecard._compute_host_upgrade_lag_kpi(receipts)
    assert res["verified_host_upgrades_count"] == 1
    assert res["host_self_upgrade_lag_min"] == 12.5


def test_reap_false_positive_kpi_handles_malformed_rc() -> None:
    events = [
        {"rescue_rc": 0},
        {"rescue_rc": None},
        {"rescue_rc": True},
        {"rescue_rc": float("inf")},
        {"rescue_rc": "corrupt"},
        {"rescue_rc": 1},
    ]
    res = wave_scorecard._compute_reap_false_positive_kpi(events)
    assert res["autonomous_reap_total_count"] == 6
    assert res["autonomous_reap_false_positive_count"] == 1


def test_foom_dimensions_reject_negative_values(tmp_path: Path) -> None:
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir(parents=True, exist_ok=True)
    (eval_dir / "e_value_receipts.jsonl").write_text(
        json.dumps({"e_value": -3.5}) + "\n" + json.dumps({"e_value": 2.25}) + "\n",
        encoding="utf-8",
    )
    (eval_dir / "perturbation_receipts.jsonl").write_text(
        json.dumps({"passed": True}) + "\n" + json.dumps({"passed": False}) + "\n",
        encoding="utf-8",
    )
    dims = wave_scorecard._compute_foom_dimensions([], tmp_path)
    assert dims["generational_e_value"] == 2.25
    assert dims["perturbation_pass_rate"] == 0.5


def test_compute_wave_scorecard_json_safe(tmp_path: Path) -> None:
    scorecard = wave_scorecard.compute_wave_scorecard(
        tmp_path,
        wave_id="wave-hardening-test",
        ops_dir=tmp_path / ".ops",
        astra_receipts=[],
        merged_prs=[],
        ledger_events=[],
        host_upgrade_receipts=[],
        reap_events=[],
        smartscript_receipts=[],
        mechanical_ops_receipts=[],
    )
    serialized = json.dumps(scorecard, allow_nan=False)
    assert "wave-hardening-test" in serialized
