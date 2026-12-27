"""Exercise calibration and pre-dispatch decisions through their public consumers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.calibration import (
    DualBladeVerdict,
    evaluate_dual_blade,
    load_outcomes,
    record_causal_blame_outcome,
)
from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.octopus_ledger.emitter import LEDGER_FILENAME
from fractalpus.routing import ContextualThompsonBandit, select_transmission_gear_and_model


def events(ops: Path, event: str) -> list[dict[str, Any]]:
    rows = (ops / LEDGER_FILENAME).read_text(encoding="utf-8").splitlines()
    return [row for row in map(json.loads, rows) if row["detail"].get("event") == event]


def verified_pair(rows: list[dict[str, Any]], producer: str) -> dict[str, Any]:
    invoked, effective = rows
    assert invoked["event_type"] == "invoked"
    assert invoked["detail"]["operational_credit"] == 0
    assert effective["event_type"] == "effective"
    assert invoked["execution_id"] == effective["execution_id"]
    assert invoked["event_id"] != effective["event_id"]
    assert invoked["organ_id"] == effective["organ_id"] == producer
    detail = effective["detail"]
    assert detail["decision_effect"]["schema_version"] == "DecisionEffectV1"
    gates = evaluate_decision_effect_gates(effective)
    assert gates["effective_state"] == "EFFECTIVE", gates["gate_failures"]
    assert all(gates["gates"].values())
    assert detail["operational_credit"] == gates["operational_credit"] > 0
    return detail["decision_effect"]["behavioral_delta"]


def invoked_only(rows: list[dict[str, Any]]) -> None:
    (invocation,) = rows
    assert invocation["event_type"] == "invoked"
    assert invocation["detail"]["operational_credit"] == 0
    assert evaluate_decision_effect_gates(invocation)["effective_state"] == "INVOKED"


@pytest.mark.parametrize("rejected", [{"retirement_only": True}, {"predicted_prob": None}])
def test_retire_only_credits_a_persisted_forecast(tmp_path: Path, rejected: dict) -> None:
    store = tmp_path / "calibration_outcomes.jsonl"
    record = {
        "outcome_verified": True,
        "predicted_prob": 0.9,
        "verified_pass": False,
        "blame_id": "failed-build",
    }
    assert record_causal_blame_outcome(record | rejected, outcomes_path=store) is None
    assert not store.exists()
    invoked_only(events(tmp_path, "calibration_outcome_appended"))

    outcome = record_causal_blame_outcome(record, outcomes_path=store)
    assert outcome is not None and outcome.actual_defect
    assert load_outcomes(store) == ([outcome], [])
    ignored, *accepted = events(tmp_path, "calibration_outcome_appended")
    delta = verified_pair(accepted, record_causal_blame_outcome.__module__)
    assert ignored["execution_id"] != accepted[0]["execution_id"]
    assert delta["before"] is False and delta["after"] is True


def test_bad_forecast_changes_consensus_without_suppressing_review_warning(tmp_path: Path) -> None:
    store = tmp_path / "calibration_outcomes.jsonl"
    plan, review = "Check the full patch.", "LGTM"
    prior = evaluate_dual_blade(plan, review, outcomes_path=store)
    assert prior.colmad["consensus"]["verdict"] == "block"
    invoked_only(events(tmp_path, "colmad_verdict_calibrated"))

    record_causal_blame_outcome(
        {
            "persona": "colmad_verifier",
            "predicted_prob": 1.0,
            "verifier_verdict": "PASS",
            "outcome_verified": True,
        },
        outcomes_path=store,
    )
    report = evaluate_dual_blade(plan, review, outcomes_path=store)
    assert report.colmad["consensus"]["verdict"] == "pass"
    assert report.verdict == prior.verdict == DualBladeVerdict.FLAG_RUBBER_STAMP
    _, *weighted = events(tmp_path, "colmad_verdict_calibrated")
    delta = verified_pair(weighted, record_causal_blame_outcome.__module__)
    assert delta["before"] == prior.colmad["consensus"]["verdict"]
    assert delta["after"] == report.colmad["consensus"]["verdict"]
    warnings = events(tmp_path, "dual_blade_verdict")
    assert verified_pair(warnings[-2:], evaluate_dual_blade.__module__)["after"] == report.verdict.value


def test_clean_review_does_not_claim_warning(tmp_path: Path) -> None:
    report = evaluate_dual_blade(
        "Verify persisted outcomes.",
        "Checked storage_io.py:244 for the write lock invariant. Ran pytest -q (exit 0).",
        outcomes_path=tmp_path / "calibration_outcomes.jsonl",
    )
    assert report.verdict is DualBladeVerdict.PASS
    invoked_only(events(tmp_path, "dual_blade_verdict"))


def test_bus_consumes_calibration_and_ignores_prior_only_draw(tmp_path: Path) -> None:
    config = Path(__file__).resolve().parents[1] / "fractalpus.config.json"
    request = dict(
        cfg=json.loads(config.read_text(encoding="utf-8")),
        level="worker",
        role="builder",
        title="Update readme",
        ops_dir=tmp_path,
        cwd=tmp_path,
        bandit_seed=42,
        use_jev=False,
    )
    prior = select_transmission_gear_and_model(**request)
    invoked_only(events(tmp_path, "gear_route_selected"))
    assert prior.epistemic_uncertainty is None
    for blame_id in ("bad-forecast", "repeat-miss"):
        record_causal_blame_outcome(
            {
                "blame_id": blame_id,
                "outcome_verified": True,
                "predicted_prob": 0.0,
                "verified_pass": False,
            },
            outcomes_path=tmp_path / "calibration_outcomes.jsonl",
        )
    decision = select_transmission_gear_and_model(**request)
    assert decision.epistemic_uncertainty is not None
    assert decision.gear != prior.gear
    ignored, *routed = events(tmp_path, "gear_route_selected")
    delta = verified_pair(routed, ContextualThompsonBandit.__module__)
    assert delta["before"] == ignored["detail"]["selected_gear"]
    assert delta["after"] == decision.gear
    assert routed[-1]["phase"] == routed[-1]["detail"]["surface"] == "bus_pre_dispatch"


def test_verified_history_promotes_a_route_without_double_emission(tmp_path: Path) -> None:
    history = tmp_path / "tier_outcomes.jsonl"
    row = {
        "active_gear": "eco",
        "outcome_verified": True,
        "verified_non_pr_outcome": True,
        "verifier_verdict": "PASS",
        "complexity_bucket": "medium",
    }
    history.write_text(json.dumps(row), encoding="utf-8")
    bandit = ContextualThompsonBandit.from_ops_dir(tmp_path)
    selection = bandit.recommend_calibrated_gear(level="worker", role="worker", seed=42)
    assert selection.has_empirical_evidence and not selection.shifted_for_uncertainty
    delta = verified_pair(events(tmp_path, "gear_route_selected"), type(bandit).__module__)
    assert delta["after"] == selection.selected_gear


def test_dry_run_cannot_earn_credit_even_when_gear_shifts(tmp_path: Path) -> None:
    bandit = ContextualThompsonBandit(ops_dir=tmp_path)
    selection = bandit.recommend_calibrated_gear(
        level="worker", role="builder", seed=42, epistemic_uncertainty=1.0,
        task_spec={"dry_run": True, "title": "private task text"},
    )
    assert selection.shifted_for_uncertainty
    rows = events(tmp_path, "gear_route_selected")
    invoked_only(rows)
    assert rows[0]["provenance"] == "dry_run"
    assert "private task text" not in json.dumps(rows)
