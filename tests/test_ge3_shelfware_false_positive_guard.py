"""Tests for GE-3 #9093 degraded-organ false-positive guard."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.vitals.degraded_organ_reconciler import (
    DEGRADED_ORGANS_LOG,
    audit_degraded_organ_false_positives,
)
from fractalpus.vitals.shelfware_false_positive_guard import (
    CLASSIFICATION_CONFIRMED_DEGRADED,
    CLASSIFICATION_FALSE_POSITIVE_CLEARED,
    OrganProbeEvidence,
    evaluate_degraded_organ_false_positives,
    probe_organ_live,
)


def test_recovered_organ_passing_live_probe_is_cleared() -> None:
    alerts = [
        {
            "organ_id": "vitals.sample",
            "module_path": "json",
            "callable_name": "loads",
            "reported_reason": "No module named 'json'",
        }
    ]
    evidence = {
        "vitals.sample": OrganProbeEvidence(
            organ_id="vitals.sample",
            module_path="json",
            callable_name="loads",
            import_ok=True,
            callable_ok=True,
            probe_error=None,
            reported_degraded=True,
            reported_reason="No module named 'json'",
            probed_at="2027-01-01T12:00:00Z",
        )
    }

    report = evaluate_degraded_organ_false_positives(alerts, evidence)

    assert report.all_clear is True
    assert report.false_positive_cleared == ["vitals.sample"]
    assert report.confirmed_degraded == []
    assert report.created_at.endswith("Z")
    assert len(report.decisions) == 1
    decision = report.decisions[0]
    assert decision.classification == CLASSIFICATION_FALSE_POSITIVE_CLEARED
    assert decision.import_ok is True
    assert decision.callable_ok is True
    assert decision.probe_error is None
    assert decision.to_dict()["classification"] == CLASSIFICATION_FALSE_POSITIVE_CLEARED


def test_broken_organ_errors_stay_confirmed_degraded() -> None:
    alerts = [
        {"organ_id": "broken.import", "module_path": "nonexistent.mod"},
        {
            "organ_id": "broken.callable",
            "module_path": "json",
            "callable_name": "missing_fn",
        },
        {"organ_id": "broken.error", "module_path": "json", "callable_name": "loads"},
    ]
    evidence = {
        "broken.import": OrganProbeEvidence(
            organ_id="broken.import",
            module_path="nonexistent.mod",
            import_ok=False,
            callable_ok=False,
            probe_error="ModuleNotFoundError: No module named 'nonexistent'",
            probed_at="2027-01-01T12:00:00Z",
        ),
        "broken.callable": OrganProbeEvidence(
            organ_id="broken.callable",
            module_path="json",
            callable_name="missing_fn",
            import_ok=True,
            callable_ok=False,
            probe_error=None,
            probed_at="2027-01-01T12:00:00Z",
        ),
        "broken.error": OrganProbeEvidence(
            organ_id="broken.error",
            module_path="json",
            callable_name="loads",
            import_ok=True,
            callable_ok=True,
            probe_error="RuntimeError: smoke invocation failed",
            probed_at="2027-01-01T12:00:00Z",
        ),
    }

    report = evaluate_degraded_organ_false_positives(alerts, evidence)

    assert report.all_clear is False
    assert report.false_positive_cleared == []
    assert report.confirmed_degraded == [
        "broken.import",
        "broken.callable",
        "broken.error",
    ]
    by_id = {d.organ_id: d for d in report.decisions}
    assert by_id["broken.import"].classification == CLASSIFICATION_CONFIRMED_DEGRADED
    assert "ModuleNotFoundError" in by_id["broken.import"].diagnostic
    assert "callable_check_failed" in by_id["broken.callable"].diagnostic
    assert "RuntimeError: smoke invocation failed" in by_id["broken.error"].diagnostic


def test_missing_or_uncorroborated_probe_is_fail_closed() -> None:
    alerts = [
        {"organ_id": "missing.evidence", "module_path": "json"},
        {"organ_id": "missing.timestamp", "module_path": "json"},
    ]
    evidence = [
        OrganProbeEvidence(
            organ_id="missing.timestamp",
            module_path="json",
            import_ok=True,
            callable_ok=True,
            probe_error=None,
            probed_at="",
        )
    ]

    report = evaluate_degraded_organ_false_positives(alerts, evidence)

    assert report.all_clear is False
    assert report.false_positive_cleared == []
    assert report.confirmed_degraded == ["missing.evidence", "missing.timestamp"]
    by_id = {d.organ_id: d for d in report.decisions}
    assert "missing_probe_evidence" in by_id["missing.evidence"].diagnostic
    assert "uncorroborated_probe" in by_id["missing.timestamp"].diagnostic


def test_mixed_batch_separates_cleared_and_confirmed() -> None:
    alerts = [
        {"organ_id": "ok.organ", "module_path": "pathlib", "callable_name": "Path"},
        {"organ_id": "bad.organ", "module_path": "fractalpus.does_not_exist_ge3"},
    ]

    report = evaluate_degraded_organ_false_positives(alerts, run_live_probe=True)

    assert report.all_clear is False
    assert report.false_positive_cleared == ["ok.organ"]
    assert report.confirmed_degraded == ["bad.organ"]
    payload = report.to_dict()
    assert payload["false_positive_cleared"] == ["ok.organ"]
    assert payload["confirmed_degraded"] == ["bad.organ"]
    assert len(payload["decisions"]) == 2


def test_probe_organ_live_real_and_missing_modules() -> None:
    ok_ev = probe_organ_live("ok.json", "json", callable_name="dumps")
    assert ok_ev.import_ok is True
    assert ok_ev.callable_ok is True
    assert ok_ev.probe_error is None
    assert ok_ev.probed_at.endswith("Z")

    missing_attr_ev = probe_organ_live(
        "bad.attr", "json", callable_name="definitely_missing_callable_ge3"
    )
    assert missing_attr_ev.import_ok is True
    assert missing_attr_ev.callable_ok is False
    assert missing_attr_ev.probe_error is not None
    assert "AttributeError" in missing_attr_ev.probe_error

    non_callable_ev = probe_organ_live("bad.noncallable", "json", callable_name="__name__")
    assert non_callable_ev.import_ok is True
    assert non_callable_ev.callable_ok is False
    assert non_callable_ev.probe_error is not None
    assert "TypeError" in non_callable_ev.probe_error

    missing_mod_ev = probe_organ_live(
        "bad.mod", "fractalpus.nonexistent_module_ge3_9093"
    )
    assert missing_mod_ev.import_ok is False
    assert missing_mod_ev.callable_ok is False
    assert missing_mod_ev.probe_error is not None
    assert "ModuleNotFoundError" in missing_mod_ev.probe_error


def test_degraded_organ_reconciler_integration(tmp_path: Path) -> None:
    log_path = tmp_path / DEGRADED_ORGANS_LOG
    rows = [
        {"organ_id": "recovered.json", "error": "No module named 'json'"},
        {
            "organ_id": "missing.mod",
            "error": "No module named 'fractalpus.definitely_missing_ge3'",
        },
        "not-valid-json",
    ]
    log_path.write_text(
        "\n".join(json.dumps(r) if isinstance(r, dict) else r for r in rows) + "\n",
        encoding="utf-8",
    )

    report = audit_degraded_organ_false_positives(tmp_path, run_live_probe=True)

    assert report.all_clear is False
    assert report.false_positive_cleared == ["recovered.json"]
    assert report.confirmed_degraded == ["missing.mod"]
    by_id = {d.organ_id: d for d in report.decisions}
    assert by_id["recovered.json"].classification == CLASSIFICATION_FALSE_POSITIVE_CLEARED
    assert by_id["missing.mod"].classification == CLASSIFICATION_CONFIRMED_DEGRADED
    assert by_id["missing.mod"].probe_error is not None
    assert "ModuleNotFoundError" in by_id["missing.mod"].probe_error
