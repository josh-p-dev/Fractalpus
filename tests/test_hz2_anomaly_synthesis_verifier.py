"""Behavioral tests for RSI Anomaly & Synthesis Determinism Verifier (HZ-2 #9408)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi.anomaly_and_synthesis import (
    AdaptiveAnomalyDetector,
    AnomalyEvent,
    ProposalSynthesizer,
)
from fractalpus.rsi.anomaly_synthesis_verifier import (
    SHA384_HEX_LEN,
    SYNTHESIS_RECEIPT_SCHEMA_VERSION,
    VALID_SEVERITIES,
    SynthesisReceipt,
    build_synthesis_receipt,
    canonical_json_bytes,
    classify_anomaly_severity,
    compute_inputs_sha384,
    compute_sha384,
    main,
    verify_digest_sha384,
    verify_synthesis_determinism,
    verify_synthesis_receipt,
)


def _sample_anomaly(
    *,
    score: float = 10.0,
    threshold: float = 5.0,
    event_type: str = "tool_fail",
    baseline_mode: str = "fallback",
) -> AnomalyEvent:
    return AnomalyEvent(
        event_type=event_type,
        count=10,
        window_s=60.0,
        baseline_mode=baseline_mode,
        score=score,
        threshold=threshold,
        timestamp=1700000000.0,
        message=f"spike detected for {event_type}",
    )


def test_canonical_json_and_sha384_key_order_independence() -> None:
    nested_a = {"z": 1, "a": {"d": [1, 2, 3], "c": True, "b": "x"}}
    nested_b = {"a": {"b": "x", "c": True, "d": [1, 2, 3]}, "z": 1}

    assert canonical_json_bytes(nested_a) == canonical_json_bytes(nested_b)
    digest_a = compute_sha384(nested_a)
    digest_b = compute_sha384(nested_b)
    assert digest_a == digest_b
    assert len(digest_a) == SHA384_HEX_LEN
    assert digest_a == digest_a.lower()
    assert verify_digest_sha384(digest_a, digest_b.upper()) is True

    d1 = compute_inputs_sha384(
        "rsi_guard",
        {"threshold": 5.0, "score": 10.0, "event_type": "tool_fail", "baseline_mode": "fallback"},
        provenance={"b": 2, "a": 1},
        smartscript_gate={"s2": {"role": "synth"}, "s0": {"check": "ok"}},
    )
    d2 = compute_inputs_sha384(
        "rsi_guard",
        {"baseline_mode": "fallback", "event_type": "tool_fail", "score": 10.0, "threshold": 5.0},
        provenance={"a": 1, "b": 2},
        smartscript_gate={"s0": {"check": "ok"}, "s2": {"role": "synth"}},
    )
    assert d1 == d2


def test_classify_anomaly_severity_deterministic_and_validated() -> None:
    assert classify_anomaly_severity({"score": 5.0, "threshold": 5.0}) == "low"
    assert classify_anomaly_severity({"score": 6.5, "threshold": 5.0}) == "medium"
    assert classify_anomaly_severity({"score": 10.0, "threshold": 5.0}) == "high"
    assert classify_anomaly_severity({"score": 15.0, "threshold": 5.0}) == "critical"

    for sev in VALID_SEVERITIES:
        assert isinstance(sev, str)

    with pytest.raises(ValueError, match="score"):
        classify_anomaly_severity({"threshold": 5.0})
    with pytest.raises(ValueError, match="threshold"):
        classify_anomaly_severity({"score": 5.0})
    with pytest.raises(ValueError, match="threshold"):
        classify_anomaly_severity({"score": 5.0, "threshold": 0.0})
    with pytest.raises(ValueError, match="score"):
        classify_anomaly_severity({"score": -1.0, "threshold": 5.0})
    with pytest.raises(ValueError, match="finite"):
        classify_anomaly_severity({"score": float("nan"), "threshold": 5.0})
    with pytest.raises(ValueError, match="finite"):
        classify_anomaly_severity({"score": 5.0, "threshold": float("inf")})
    with pytest.raises(ValueError, match="finite number"):
        classify_anomaly_severity({"score": True, "threshold": 5.0})


def test_build_synthesis_receipt_deterministic_and_roundtrip() -> None:
    anomaly = _sample_anomaly(score=12.0, threshold=5.0)
    r1 = build_synthesis_receipt(
        "rsi_guard",
        anomaly,
        recommendation="add retry guard",
        reason="repeated timeout",
        verified_utc="2027-01-01T00:00:00Z",
    )
    r2 = build_synthesis_receipt(
        "rsi_guard",
        anomaly,
        recommendation="add retry guard",
        reason="repeated timeout",
        verified_utc="2027-01-01T00:05:00Z",
    )

    assert r1.schema_version == SYNTHESIS_RECEIPT_SCHEMA_VERSION
    assert r1.inputs_sha384 == r2.inputs_sha384
    assert r1.synthesis_sha384 == r2.synthesis_sha384
    assert r1.severity == r2.severity == "high"

    loaded = SynthesisReceipt.from_dict(r1.to_dict())
    assert loaded == r1

    report = verify_synthesis_receipt(loaded)
    assert report.ok is True
    assert report.findings == ()
    assert report.actual_sha384 == r1.synthesis_sha384


def test_verify_synthesis_receipt_detects_tampering() -> None:
    receipt = build_synthesis_receipt(
        "rsi_guard",
        _sample_anomaly(score=10.0, threshold=5.0),
        recommendation="add retry guard",
        reason="repeated timeout",
        verified_utc="2027-01-01T00:00:00Z",
    )
    base = receipt.to_dict()

    for field_name, bad_val, expected_code in (
        ("reason", "tampered reason", "SYNTHESIS_SHA384_MISMATCH"),
        ("recommendation", "tampered rec", "SYNTHESIS_SHA384_MISMATCH"),
        ("severity", "critical", "SYNTHESIS_SHA384_MISMATCH"),
        ("symbol", "other_sym", "SYNTHESIS_SHA384_MISMATCH"),
        ("schema_version", "WrongV99", "INVALID_SCHEMA_VERSION"),
        ("inputs_sha384", "0" * SHA384_HEX_LEN, "SYNTHESIS_SHA384_MISMATCH"),
        ("synthesis_sha384", "not-a-digest", "INVALID_DIGEST_FORMAT"),
    ):
        tampered = dict(base)
        tampered[field_name] = bad_val
        report = verify_synthesis_receipt(tampered)
        assert report.ok is False, f"expected tamper failure on {field_name}"
        codes = {f.code for f in report.findings}
        assert expected_code in codes, f"{expected_code} not in {codes} for {field_name}"


def test_verify_synthesis_receipt_expected_inputs_and_digest_mismatch() -> None:
    anomaly = _sample_anomaly(score=10.0, threshold=5.0)
    receipt = build_synthesis_receipt(
        "rsi_guard",
        anomaly,
        recommendation="add retry guard",
        reason="repeated timeout",
    )

    rep_ok = verify_synthesis_receipt(
        receipt,
        expected_inputs={
            "symbol": "rsi_guard",
            "anomaly": anomaly.to_dict(),
            "recommendation": "add retry guard",
            "reason": "repeated timeout",
        },
        expected_synthesis_sha384=receipt.synthesis_sha384,
    )
    assert rep_ok.ok is True

    rep_bad_inputs = verify_synthesis_receipt(
        receipt,
        expected_inputs={
            "symbol": "rsi_guard",
            "anomaly": _sample_anomaly(score=99.0, threshold=5.0).to_dict(),
            "recommendation": "add retry guard",
            "reason": "repeated timeout",
        },
    )
    assert rep_bad_inputs.ok is False
    assert "INPUTS_SHA384_MISMATCH" in {f.code for f in rep_bad_inputs.findings}

    rep_bad_expected = verify_synthesis_receipt(
        receipt,
        expected_synthesis_sha384="a" * SHA384_HEX_LEN,
    )
    assert rep_bad_expected.ok is False
    assert "EXPECTED_SYNTHESIS_SHA384_MISMATCH" in {f.code for f in rep_bad_expected.findings}

    assert verify_digest_sha384("abc", "abc") is False
    assert verify_digest_sha384("g" * SHA384_HEX_LEN, "g" * SHA384_HEX_LEN) is False


def test_verify_synthesis_receipt_flags_missing_or_invalid_severity() -> None:
    receipt = build_synthesis_receipt(
        "rsi_guard",
        _sample_anomaly(score=10.0, threshold=5.0),
        recommendation="add guard",
    ).to_dict()

    missing = dict(receipt)
    missing.pop("severity")
    rep_missing = verify_synthesis_receipt(missing)
    assert rep_missing.ok is False
    assert "MISSING_SEVERITY" in {f.code for f in rep_missing.findings}

    invalid = dict(receipt)
    invalid["severity"] = "extreme"
    rep_invalid = verify_synthesis_receipt(invalid)
    assert rep_invalid.ok is False
    assert "INVALID_SEVERITY" in {f.code for f in rep_invalid.findings}

    with pytest.raises(ValueError, match="Invalid severity"):
        build_synthesis_receipt("rsi_guard", _sample_anomaly(), severity="extreme")


def test_non_finite_floats_rejected() -> None:
    for bad in (float("nan"), float("inf"), float("-inf")):
        assert not math.isfinite(bad)
        with pytest.raises(ValueError, match="finite"):
            canonical_json_bytes({"x": bad})
        with pytest.raises(ValueError, match="finite"):
            build_synthesis_receipt(
                "rsi_guard",
                {"event_type": "tool_fail", "score": bad, "threshold": 5.0},
            )

    tampered = build_synthesis_receipt("rsi_guard", _sample_anomaly()).to_dict()
    tampered["extra_metric"] = float("nan")
    rep = verify_synthesis_receipt(tampered)
    assert rep.ok is False
    assert "NON_FINITE_OR_INVALID_NUMBER" in {f.code for f in rep.findings}


def test_verify_synthesis_determinism_ignores_ephemeral_and_flags_drift() -> None:
    rep_short = verify_synthesis_determinism([build_synthesis_receipt("rsi_guard", _sample_anomaly())])
    assert rep_short.ok is False
    assert "INSUFFICIENT_RUNS" in {f.code for f in rep_short.findings}

    run_a = {
        "symbol": "rsi_guard",
        "anomaly": _sample_anomaly(score=10.0, threshold=5.0).to_dict(),
        "recommendation": "add guard",
        "reason": "spike",
        "created_at": 100.0,
        "expires_at": 200.0,
        "uuid": "aaa",
        "filename": "one.json",
    }
    run_b = {
        "symbol": "rsi_guard",
        "anomaly": _sample_anomaly(score=10.0, threshold=5.0).to_dict(),
        "recommendation": "add guard",
        "reason": "spike",
        "created_at": 999.0,
        "expires_at": 1999.0,
        "uuid": "bbb",
        "filename": "two.json",
    }
    assert verify_synthesis_determinism([run_a, run_b]).ok is True

    run_drift = dict(run_b)
    run_drift["anomaly"] = _sample_anomaly(score=25.0, threshold=5.0).to_dict()
    rep_drift = verify_synthesis_determinism([run_a, run_drift])
    assert rep_drift.ok is False
    codes = {f.code for f in rep_drift.findings}
    assert "INPUTS_DRIFT" in codes
    assert "SYNTHESIS_DRIFT" in codes
    assert "SEVERITY_DRIFT" in codes


def test_cli_verify_receipt_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    receipt = build_synthesis_receipt(
        "rsi_guard",
        _sample_anomaly(score=10.0, threshold=5.0),
        recommendation="add guard",
        verified_utc="2027-01-01T00:00:00Z",
    )
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt.to_dict()), encoding="utf-8")

    rc = main(["--receipt", str(receipt_path), "--verify"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["ok"] is True

    bad_path = tmp_path / "bad_receipt.json"
    bad_data = receipt.to_dict()
    bad_data["reason"] = "tampered"
    bad_path.write_text(json.dumps(bad_data), encoding="utf-8")

    rc_bad = main(["--receipt", str(bad_path), "--verify"])
    out_bad = json.loads(capsys.readouterr().out)
    assert rc_bad == 1
    assert out_bad["ok"] is False


def test_integration_with_detector_and_proposal_synthesizer(tmp_path: Path) -> None:
    det = AdaptiveAnomalyDetector(
        warmup_min_samples=10,
        min_count_floor=2,
        fallback_rate_threshold=3,
        window_seconds=60.0,
        cooldown_seconds=30.0,
        clock=lambda: 1000.0,
    )
    assert det.observe("tool_fail", timestamp=1000.0) is None
    assert det.observe("tool_fail", timestamp=1001.0) is None
    event = det.observe("tool_fail", timestamp=1002.0)
    assert event is not None

    synth = ProposalSynthesizer(repo_root=tmp_path, ops_dir=tmp_path / ".ops")
    proposal_path = synth.synthesize("rsi_guard", event, recommendation="add backoff")
    proposal_data = json.loads(proposal_path.read_text(encoding="utf-8"))

    r1 = synth.build_synthesis_receipt("rsi_guard", event, recommendation="add backoff")
    r2 = synth.build_synthesis_receipt("rsi_guard", event, recommendation="add backoff")
    assert r1.synthesis_sha384 == r2.synthesis_sha384

    rep = synth.verify_proposal_determinism([r1, r2])
    assert rep.ok is True

    proposal_copy = dict(proposal_data)
    proposal_copy["created_at"] = float(proposal_data["created_at"]) + 42.0
    proposal_copy["expires_at"] = float(proposal_data["expires_at"]) + 42.0
    rep_raw = synth.verify_proposal_determinism([proposal_data, proposal_copy])
    assert rep_raw.ok is True
