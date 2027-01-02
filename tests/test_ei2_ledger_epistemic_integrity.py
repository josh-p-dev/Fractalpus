"""EI-2 epistemic integrity tests for capability ledger, savings gate, census, and ROI feedback."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.capability_discovery_cells.action_index import (
    build_action_time_capability_index,
)
from fractalpus.octopus_ledger.census import run_organ_census
from fractalpus.roles.smartscript_roi_feedback import (
    compute_smartscript_roi_metrics,
    render_roi_smartscript_recommendations,
)
from fractalpus.smartscripts.ledger_bridge import (
    DEFAULT_BASELINE_LATENCY_MS,
    PROVENANCE_UNKNOWN,
    _compute_savings,
    _is_receipt_verified,
    _normalize_provenance,
    _receipt_states,
    record_execution_outcome,
    summarize_capability_ledger,
)
from fractalpus.smartscripts.receipt_attribution_gate import (
    compute_savings_attribution,
    evaluate_receipt_attribution,
)


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )


def test_exit_code_zero_without_verifier_is_not_verified_or_effective(tmp_path: Path) -> None:
    rec = {
        "skill_id": "demo-skill",
        "receipt_id": "rcpt-exit0-unverified",
        "execution_id": "exec-exit0-unverified",
        "execution_mode": "live",
        "provenance": "live_execution",
        "success": True,
        "latency_ms": 250.0,
        "step_outputs": [{"step_id": "s1", "exit_code": 0, "skipped": False}],
    }
    assert (
        _is_receipt_verified(
            rec,
            execution_mode="live",
            provenance="live_execution",
            is_effective=True,
        )
        is False
    )
    states = _receipt_states(rec)
    assert "invoked" in states
    assert "executed" in states
    assert "effective" not in states
    assert "verified" not in states

    out = record_execution_outcome(tmp_path, rec)
    assert "effective" not in out["emitted_states"]
    assert "verified" not in out["emitted_states"]
    assert out["savings"]["ms_saved"] == 0.0
    assert out["savings"]["savings_basis"] == "unmeasured"
    assert out["epistemic_flags"]["operational_ok"] is True
    assert out["epistemic_flags"]["verified_outcome"] is False
    assert out["epistemic_flags"]["measured_benefit"] is False


def test_missing_or_unfamiliar_provenance_fails_closed(tmp_path: Path) -> None:
    assert _normalize_provenance(None) == PROVENANCE_UNKNOWN
    assert _normalize_provenance("") == PROVENANCE_UNKNOWN
    assert _normalize_provenance("   ") == PROVENANCE_UNKNOWN
    assert _normalize_provenance("garbage_prov") == PROVENANCE_UNKNOWN
    assert _normalize_provenance("synthetic_custom") == "synthetic_test"
    assert _normalize_provenance("live_execution") == "live_execution"

    for bad_prov in (None, "", "garbage_prov"):
        rec = {
            "skill_id": "prov-skill",
            "receipt_id": f"rcpt-{bad_prov}",
            "execution_id": f"exec-{bad_prov}",
            "execution_mode": "live",
            "provenance": bad_prov,
            "success": True,
            "post_condition_passed": True,
            "step_outputs": [{"exit_code": 0, "skipped": False}],
        }
        assert _receipt_states(rec) == ["invoked"]
        out = record_execution_outcome(tmp_path, rec)
        assert out["emitted_states"] == []
        assert out["skipped_states"] == ["unknown_provenance"]
        assert out["savings"]["tokens_saved"] == 0
        assert out["savings"]["ms_saved"] == 0.0
        assert out["savings"]["usd_saved"] == 0.0
        assert out["savings"]["savings_basis"] == "unmeasured"


def test_failed_postcondition_never_emits_effective_or_verified(tmp_path: Path) -> None:
    for override in (
        {"post_condition_passed": False},
        {"verification_status": "failed"},
        {"verification_status": "error"},
        {"outcome_verified": False},
    ):
        rec = {
            "skill_id": "fail-postcond-skill",
            "receipt_id": f"rcpt-fp-{next(iter(override.keys()))}-{next(iter(override.values()))}",
            "execution_id": f"exec-fp-{next(iter(override.keys()))}-{next(iter(override.values()))}",
            "execution_mode": "live",
            "provenance": "live_execution",
            "success": True,
            "baseline_latency_ms": 5000.0,
            "latency_ms": 100.0,
            "tokens_saved": 500,
            "step_outputs": [{"exit_code": 0, "skipped": False}],
            **override,
        }
        states = _receipt_states(rec)
        assert "effective" not in states
        assert "verified" not in states
        out = record_execution_outcome(tmp_path, rec)
        assert "effective" not in out["emitted_states"]
        assert "verified" not in out["emitted_states"]
        assert out["savings"]["tokens_saved"] == 0
        assert out["savings"]["ms_saved"] == 0.0
        assert out["savings"]["usd_saved"] == 0.0


def test_no_fabricated_baseline_latency_savings() -> None:
    assert DEFAULT_BASELINE_LATENCY_MS == 0.0
    rec = {
        "skill_id": "no-baseline",
        "execution_mode": "live",
        "provenance": "live_execution",
        "success": True,
        "latency_ms": 300.0,
    }
    savings = _compute_savings(
        rec,
        success=True,
        execution_mode="live",
        provenance="live_execution",
    )
    assert savings["baseline_ms"] == 0.0
    assert savings["ms_saved"] == 0.0
    assert savings["tokens_saved"] == 0
    assert savings["usd_saved"] == 0.0
    assert savings["savings_basis"] == "unmeasured"

    measured_rec = {
        **rec,
        "baseline_latency_ms": 2000.0,
        "measured_baseline_tokens": 1000,
        "tokens_used": 250,
    }
    measured = _compute_savings(
        measured_rec,
        success=True,
        execution_mode="live",
        provenance="live_execution",
    )
    assert measured["ms_saved"] == 1700.0
    assert measured["tokens_saved"] == 750
    assert measured["savings_basis"] == "measured_baseline"


def test_receipt_attribution_gate_accepts_honest_unmeasured_savings() -> None:
    receipt = {
        "skill_id": "honest-skill",
        "provenance": "live_execution",
        "execution_mode": "live",
        "success": True,
        "step_outputs": [{"exit_code": 0, "skipped": False}],
        "latency_ms": 400.0,
    }
    tokens, lat_ms, basis, steps = compute_savings_attribution(receipt, allow_estimate=True)
    assert tokens == 0
    assert lat_ms == 0.0
    assert basis == "unmeasured"
    assert steps == 1

    verdict = evaluate_receipt_attribution(receipt, allow_estimate=True)
    assert verdict.passed is True
    assert verdict.tokens_saved_est == 0
    assert verdict.latency_saved_ms == 0.0
    assert verdict.savings_basis == "unmeasured"


def test_verified_event_not_double_counted(tmp_path: Path) -> None:
    rec = {
        "skill_id": "verified-once",
        "receipt_id": "rcpt-v1",
        "execution_id": "exec-v1",
        "execution_mode": "live",
        "provenance": "live_execution",
        "success": True,
        "post_condition_passed": True,
        "baseline_latency_ms": 1500.0,
        "latency_ms": 500.0,
        "step_outputs": [{"exit_code": 0, "skipped": False}],
    }
    first = record_execution_outcome(tmp_path, rec)
    second = record_execution_outcome(tmp_path, rec)
    assert first["emitted_states"].count("verified") == 1
    assert "verified" not in second["emitted_states"]

    summary = summarize_capability_ledger(tmp_path)
    assert summary["counts"]["verified"] == 1
    assert summary["epistemic_counts"]["verified_outcome"] == 1
    assert summary["epistemic_counts"]["measured_benefit"] == 1


def test_historical_corrupt_ledger_entries_quarantined_without_deletion(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    corrupt_rows = [
        {
            "capability_id": "bad-missing-prov",
            "state": "effective",
            "execution_id": "e1",
            "detail": {"tokens_saved": 999, "ms_saved": 4000.0},
        },
        {
            "capability_id": "bad-unknown-prov",
            "state": "effective",
            "provenance": "mystery_source",
            "execution_id": "e2",
            "detail": {"tokens_saved": 500, "ms_saved": 4000.0},
        },
        {
            "capability_id": "bad-failed-postcond",
            "state": "effective",
            "provenance": "live_execution",
            "execution_id": "e3",
            "detail": {"post_condition_passed": False, "tokens_saved": 300, "ms_saved": 2000.0},
        },
        {
            "capability_id": "bad-unverified-eff",
            "state": "effective",
            "provenance": "live_execution",
            "execution_id": "e4",
            "detail": {"tokens_saved": 200, "ms_saved": 1000.0},
        },
    ]
    _write_jsonl(ledger, corrupt_rows)

    summary = summarize_capability_ledger(tmp_path, ledger_path=ledger)
    # Raw ledger rows remain untouched on disk.
    raw_lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(raw_lines) == 4
    # Corrupt rows are quarantined from effective/verified/savings.
    assert summary["counts"]["effective"] == 0
    assert summary["counts"]["verified"] == 0
    assert summary["savings"]["tokens_saved"] == 0
    assert summary["savings"]["ms_saved"] == 0.0
    assert summary["savings"]["savings_basis"] == "unmeasured"
    assert summary["quarantined_entries"] == 4

    # ROI recommendations never surface quarantined skills.
    roi = compute_smartscript_roi_metrics(tmp_path, ledger_path=ledger)
    assert roi["recommended_smartscripts"] == []
    assert render_roi_smartscript_recommendations(roi["recommended_smartscripts"]) == ""

    # Census quarantines missing provenance & failed postcondition events.
    census = run_organ_census(tmp_path, ledger_path=ledger, persist_backlog=False)
    assert census["ledger_summary"]["effective_events"] == 0
    assert census["ledger_summary"]["quarantined_events"] >= 3


def test_diagnostic_discovery_gets_operational_credit_not_healthy_effective(tmp_path: Path) -> None:
    rec = {
        "skill_id": "diag-probe",
        "receipt_id": "rcpt-diag-1",
        "execution_id": "exec-diag-1",
        "execution_mode": "live",
        "provenance": "live_execution",
        "success": True,
        "diagnostic": True,
        "discovered_failure": True,
        "post_condition_passed": False,
        "step_outputs": [{"exit_code": 0, "skipped": False}],
    }
    out = record_execution_outcome(tmp_path, rec)
    assert "executed" in out["emitted_states"]
    assert "effective" not in out["emitted_states"]
    assert "verified" not in out["emitted_states"]
    assert out["epistemic_flags"]["operational_ok"] is True
    assert out["epistemic_flags"]["observed"] is True
    assert out["epistemic_flags"]["verified_outcome"] is False

    summary = summarize_capability_ledger(tmp_path)
    assert summary["epistemic_counts"]["operational_ok"] >= 1
    assert summary["epistemic_counts"]["observed"] >= 1
    assert summary["counts"]["effective"] == 0


def test_action_index_reports_unmeasured_savings_honestly(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    _write_jsonl(
        ledger,
        [
            {
                "capability_id": "verified-unmeasured",
                "state": "verified",
                "provenance": "live_execution",
                "execution_id": "ev-1",
                "detail": {"verified": True, "receipt_id": "rc-1"},
            },
            {
                "capability_id": "verified-unmeasured",
                "state": "effective",
                "provenance": "live_execution",
                "execution_id": "ev-1",
                "detail": {"verified": True, "receipt_id": "rc-1"},
            },
        ],
    )

    from fractalpus import capability_discovery as real_facade

    idx = build_action_time_capability_index(
        tmp_path,
        facade=real_facade,
    )
    hints = " ".join(idx.get("decision_hints") or [])
    if "Capability ledger:" in hints:
        assert "savings: unmeasured" in hints
        assert "saved ~" not in hints
