"""Real behavioral edge tests for fractalpus.rsi.anomaly_and_synthesis and fractalpus.rsi.experiment."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

import pytest

from fractalpus.rsi.anomaly_and_synthesis import (
    AdaptiveAnomalyDetector,
    ProposalSynthesizer,
    validate_identifier,
)
from fractalpus.rsi.experiment import (
    AnytimeConfig,
    AnytimeScientist,
    BettingEProcess,
    ExperimentReceipt,
    ExperimentScientist,
    _default_score,
    _require_finite_float,
)


def test_detector_rejects_bool_and_non_finite_config() -> None:
    with pytest.raises(ValueError, match="warmup_min_samples"):
        AdaptiveAnomalyDetector(warmup_min_samples=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="min_count_floor"):
        AdaptiveAnomalyDetector(min_count_floor=False)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="fallback_rate_threshold"):
        AdaptiveAnomalyDetector(fallback_rate_threshold=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="window_seconds"):
        AdaptiveAnomalyDetector(window_seconds=float("nan"))
    with pytest.raises(ValueError, match="cooldown_seconds"):
        AdaptiveAnomalyDetector(cooldown_seconds=float("inf"))
    with pytest.raises(ValueError, match="adaptive_z_threshold"):
        AdaptiveAnomalyDetector(adaptive_z_threshold=float("-inf"))


def test_detector_rejects_bad_samples_and_bucket_overflow() -> None:
    det = AdaptiveAnomalyDetector(clock=lambda: 100.0)
    with pytest.raises(ValueError, match="window_count"):
        det.record_baseline_sample("err_rate", True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="window_count"):
        det.record_baseline_sample("err_rate", float("nan"))
    with pytest.raises(ValueError, match="timestamp"):
        det.observe("err_rate", timestamp=float("inf"))
    with pytest.raises(ValueError, match="value"):
        det.observe("err_rate", timestamp=100.0, value=float("nan"))

    det.observe("big_event", timestamp=100.0, value=1e308)
    with pytest.raises(ValueError, match="finite"):
        det.observe("big_event", timestamp=100.5, value=1e308)


def test_detector_fallback_trigger_and_cooldown() -> None:
    now = [1000.0]
    det = AdaptiveAnomalyDetector(
        warmup_min_samples=10,
        min_count_floor=2,
        fallback_rate_threshold=3,
        window_seconds=60.0,
        cooldown_seconds=30.0,
        clock=lambda: now[0],
    )
    assert det.observe("tool_fail", timestamp=1000.0) is None
    assert det.observe("tool_fail", timestamp=1001.0) is None
    ev = det.observe("tool_fail", timestamp=1002.0)
    assert ev is not None
    assert ev.baseline_mode == "fallback"
    assert math.isfinite(ev.score)

    # Inside cooldown: suppressed
    assert det.observe("tool_fail", timestamp=1010.0) is None
    # Past cooldown: fires again
    ev2 = det.observe("tool_fail", timestamp=1035.0)
    assert ev2 is not None


def test_synthesizer_validation_dedup_and_prune(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Invalid identifier"):
        validate_identifier("../escape")

    synth = ProposalSynthesizer(repo_root=tmp_path, ops_dir=tmp_path / ".ops", ttl_seconds=60.0)
    anomaly = {"event_type": "tool_fail", "baseline_mode": "fallback", "score": 5.0}

    with pytest.raises(ValueError, match="ttl_seconds"):
        synth.synthesize("rsi_check", anomaly, ttl_seconds=float("nan"))
    with pytest.raises(ValueError, match="ttl_seconds"):
        synth.synthesize("rsi_check", anomaly, ttl_seconds=float("inf"))
    with pytest.raises(ValueError, match="ttl_seconds"):
        synth.synthesize("rsi_check", anomaly, ttl_seconds=-1.0)

    p1 = synth.synthesize("rsi_check", anomaly, recommendation="add guard")
    p2 = synth.synthesize("rsi_check", anomaly, recommendation="add guard")
    assert p1 == p2
    assert p1.exists()

    with pytest.raises(ValueError, match="now"):
        synth.prune_expired(now=float("nan"))

    assert synth.prune_expired(now=time.time() + 120.0) == 1
    assert not p1.exists()


def test_require_finite_float_and_default_score_fail_closed() -> None:
    for bad in (None, True, False, "1.0", float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            _require_finite_float(bad, field_name="x")

    assert _default_score({"pr_merged": True, "ci_passed": 2, "stall_seconds": 0.0}) == 120.0
    for bad_map in (
        {"ci_passed": True},
        {"ci_failed": float("nan")},
        {"retry_count": float("inf")},
        {"stall_seconds": float("-inf")},
    ):
        with pytest.raises(ValueError):
            _default_score(bad_map)


def test_anytime_config_and_betting_process_edges() -> None:
    with pytest.raises(ValueError):
        AnytimeConfig(alpha=0.0)
    with pytest.raises(ValueError):
        AnytimeConfig(value_bounds=(5.0, 5.0))
    with pytest.raises(ValueError):
        AnytimeConfig(ceiling_window=True)  # type: ignore[arg-type]

    proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0))
    with pytest.raises(ValueError):
        proc.step(float("nan"))
    for _ in range(10):
        proc.step(0.5)
    assert math.isfinite(proc.e_value)
    lo, hi = proc.confidence_sequence(alpha=0.05)
    assert math.isfinite(lo) and math.isfinite(hi) and lo <= hi


def test_experiment_receipt_validation_and_roundtrip(tmp_path: Path) -> None:
    sci = ExperimentScientist()
    hyp = sci.pre_register(
        hypothesis_id="hyp-edges",
        title="Edge Test",
        null_hypothesis="p <= 0.5",
        alternative_hypothesis="p > 0.5",
    )
    receipt = sci.evaluate_paired_blind(hyp, [1.0, 2.0, 3.0], [2.0, 3.0, 4.0])
    out = sci.emit_receipt(receipt, tmp_path / "receipt.json")
    loaded = ExperimentReceipt.from_dict(json.loads(out.read_text(encoding="utf-8")))
    assert loaded.provenance_sha256 == receipt.provenance_sha256

    bad_payload = receipt.to_dict()
    bad_payload["wins"] = bad_payload["num_pairs"] + 1
    with pytest.raises(ValueError, match="num_pairs"):
        ExperimentReceipt.from_dict(bad_payload)

    bad_zero = receipt.to_dict()
    bad_zero.update({"num_pairs": 0, "wins": 0, "losses": 0, "ties": 0, "verdict": "PROMOTE"})
    with pytest.raises(ValueError, match="PROMOTE"):
        ExperimentReceipt.from_dict(bad_zero)


def test_anytime_scientist_self_check() -> None:
    sci = AnytimeScientist(config=AnytimeConfig(alpha=0.05, ceiling_window=5, value_bounds=(-1.0, 1.0)))
    res = sci.evaluate_stream("hyp-pos", [0.4] * 40, ess=50.0, clipping_rate=0.0)
    assert res.verdict in {"CONFIRMED", "INCONCLUSIVE"}
    assert math.isfinite(res.e_value)
