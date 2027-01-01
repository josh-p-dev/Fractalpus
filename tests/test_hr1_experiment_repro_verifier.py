"""Tests for fractalpus.rsi.experiment_repro_verifier (HR-1 #9351)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.rsi.experiment import ExperimentScientist
from fractalpus.rsi.experiment_repro_verifier import (
    REPRO_RECEIPT_SCHEMA_VERSION,
    SHA384_HEX_LEN,
    ExperimentReproReceipt,
    build_repro_receipt,
    canonical_json_bytes,
    compute_sha384,
    main,
    require_finite_float,
    verify_experiment_reproducibility,
    verify_receipt_binding,
)


def _sample_experiment() -> tuple[Any, list[dict[str, float]], list[dict[str, float]], Any]:
    sci = ExperimentScientist()
    hyp = sci.pre_register(
        hypothesis_id="hyp-hr1-001",
        title="Candidate beats baseline",
        null_hypothesis="Candidate win-rate <= 0.50",
        alternative_hypothesis="Candidate win-rate >= 0.75",
        alpha=0.05,
        p1=0.75,
        seed=42,
        pre_registered_utc="2027-01-01T00:00:00Z",
    )
    baseline = [{"score": float(i)} for i in range(10)]
    candidate = [{"score": float(i + 1)} for i in range(10)]
    receipt = sci.evaluate_paired_blind(
        hyp,
        baseline,
        candidate,
        evaluated_utc="2027-01-01T00:01:00Z",
    )
    return hyp, baseline, candidate, receipt


def test_valid_binding_and_deterministic_replay() -> None:
    hyp, baseline, candidate, receipt = _sample_experiment()
    repro = build_repro_receipt(hyp, baseline, candidate, receipt, config={"mode": "blind"})
    assert len(repro.inputs_digest_sha384) == SHA384_HEX_LEN
    assert len(repro.binding_sha384) == SHA384_HEX_LEN

    binding_report = verify_receipt_binding(repro)
    assert binding_report.passed is True
    assert binding_report.findings == ()

    replay_report = verify_experiment_reproducibility(
        hyp,
        baseline,
        candidate,
        receipt,
        config={"mode": "blind"},
        repro_receipt=repro,
    )
    assert replay_report.passed is True
    assert replay_report.replay_matches is True
    assert replay_report.findings == ()


def test_canonical_json_key_order_invariance() -> None:
    a = {"b": 1, "a": {"y": 2.0, "x": 3}}
    b = {"a": {"x": 3, "y": 2.0}, "b": 1}
    assert canonical_json_bytes(a) == canonical_json_bytes(b)
    assert compute_sha384(a) == compute_sha384(b)


def test_tampered_receipt_output_and_binding_digest_detected() -> None:
    hyp, baseline, candidate, receipt = _sample_experiment()
    repro = build_repro_receipt(hyp, baseline, candidate, receipt)
    tampered_dict = repro.to_dict()
    tampered_dict["receipt"] = dict(tampered_dict["receipt"])
    tampered_dict["receipt"]["wins"] = tampered_dict["receipt"]["wins"] - 1
    tampered_dict["receipt"]["losses"] = tampered_dict["receipt"]["losses"] + 1

    report = verify_receipt_binding(tampered_dict)
    assert report.passed is False
    codes = {f.code for f in report.findings}
    assert "RECEIPT_PROVENANCE_MISMATCH" in codes
    assert "BINDING_SHA384_MISMATCH" in codes


def test_tampered_inputs_detected_on_replay() -> None:
    hyp, baseline, candidate, receipt = _sample_experiment()
    repro = build_repro_receipt(hyp, baseline, candidate, receipt)
    tampered_candidate = [{"score": 0.0} for _ in range(10)]

    report = verify_experiment_reproducibility(
        hyp,
        baseline,
        tampered_candidate,
        receipt,
        repro_receipt=repro,
    )
    assert report.passed is False
    assert report.replay_matches is False
    codes = {f.code for f in report.findings}
    assert "INPUTS_SHA384_MISMATCH" in codes


@pytest.mark.parametrize(
    "bad_val",
    [math.nan, math.inf, -math.inf, None, True, False, "1.0"],
)
def test_non_finite_or_invalid_number_rejected(bad_val: Any) -> None:
    with pytest.raises(ValueError):
        require_finite_float(bad_val, field_name="metric")


def test_missing_fields_and_invalid_schema_version() -> None:
    report = verify_receipt_binding({"schema_version": "WrongSchemaV0"})
    assert report.passed is False
    codes = {f.code for f in report.findings}
    assert "INVALID_SCHEMA_VERSION" in codes
    assert "MISSING_FIELD" in codes


def test_experiment_scientist_verify_reproducibility_hook() -> None:
    hyp, baseline, candidate, receipt = _sample_experiment()
    repro = build_repro_receipt(hyp, baseline, candidate, receipt)
    sci = ExperimentScientist()
    report = sci.verify_reproducibility(hyp, baseline, candidate, receipt, repro_receipt=repro)
    assert report.passed is True
    assert report.replay_matches is True


def test_roundtrip_and_cli_binding_and_replay(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    hyp, baseline, candidate, receipt = _sample_experiment()
    repro = build_repro_receipt(hyp, baseline, candidate, receipt)
    rebuilt = ExperimentReproReceipt.from_dict(repro.to_dict())
    assert rebuilt == repro
    assert rebuilt.schema_version == REPRO_RECEIPT_SCHEMA_VERSION

    repro_path = tmp_path / "repro.json"
    base_path = tmp_path / "baseline.json"
    cand_path = tmp_path / "candidate.json"
    repro_path.write_text(json.dumps(repro.to_dict()), encoding="utf-8")
    base_path.write_text(json.dumps(baseline), encoding="utf-8")
    cand_path.write_text(json.dumps(candidate), encoding="utf-8")

    # Binding-only CLI check
    assert main(["--repro-receipt", str(repro_path)]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["passed"] is True
    assert out1["replay_matches"] is None

    # Full replay CLI check
    assert (
        main(
            [
                "--repro-receipt",
                str(repro_path),
                "--baseline",
                str(base_path),
                "--candidate",
                str(cand_path),
            ]
        )
        == 0
    )
    out2 = json.loads(capsys.readouterr().out)
    assert out2["passed"] is True
    assert out2["replay_matches"] is True
