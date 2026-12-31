"""Real behavioral hardening tests for RSI causal-chain collector & anomaly synthesis (#6327)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi.anomaly_and_synthesis import (
    AdaptiveAnomalyDetector,
    ProposalSynthesizer,
)
from fractalpus.rsi.causal_chain_collector import (
    CAUSAL_CHAINS_REL_PATH,
    _load_json_dict,
    _load_jsonl_records,
    collect_real_scar_causal_chains,
    record_real_causal_chain_receipt,
)


def _valid_chain_kwargs(evidence_id: str, root_cause: str) -> dict:
    return {
        "evidence_id": evidence_id,
        "normalized_root_cause": root_cause,
        "pre_fix_baseline": {
            "passed": False,
            "command": "pytest -q tests/test_example.py",
        },
        "disjoint_fix_pr": {
            "pr_number": 123,
            "commit_sha": "abc1234",
            "permanent_gate_added": True,
            "permanent_gate_files": ["tests/test_example.py"],
            "files": ["a.py"],
        },
        "ci_green": True,
        "post_fix_replay": {
            "passed": True,
            "command": "pytest -q tests/test_example.py",
        },
        "independent_regression_check": {"passed": True},
    }


def test_detector_rejects_non_finite_init_params() -> None:
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="warmup_min_seconds"):
            AdaptiveAnomalyDetector(warmup_min_seconds=bad)
        with pytest.raises(ValueError, match="window_seconds"):
            AdaptiveAnomalyDetector(window_seconds=bad)
        with pytest.raises(ValueError, match="cooldown_seconds"):
            AdaptiveAnomalyDetector(cooldown_seconds=bad)
        with pytest.raises(ValueError, match="adaptive_z_threshold"):
            AdaptiveAnomalyDetector(adaptive_z_threshold=bad)


def test_detector_rejects_non_finite_or_negative_baseline_sample() -> None:
    det = AdaptiveAnomalyDetector()
    for bad in (float("nan"), float("inf"), float("-inf"), -1.0):
        with pytest.raises(ValueError, match="window_count"):
            det.record_baseline_sample("err_rate", bad)


def test_detector_rejects_non_finite_observe_inputs() -> None:
    det = AdaptiveAnomalyDetector()
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="timestamp"):
            det.observe("err_rate", timestamp=bad)
        with pytest.raises(ValueError, match="value"):
            det.observe("err_rate", timestamp=100.0, value=bad)


def test_detector_status_guards_non_finite_cooldowns_and_elapsed() -> None:
    now = [1000.0]
    det = AdaptiveAnomalyDetector(clock=lambda: now[0])
    det._cooldowns["bad_nan"] = float("nan")
    det._cooldowns["bad_inf"] = float("inf")
    det._cooldowns["good"] = 1050.0
    st = det.status()
    assert math.isfinite(st["elapsed_s"])
    assert "bad_nan" not in st["active_cooldowns"]
    assert "bad_inf" not in st["active_cooldowns"]
    assert st["active_cooldowns"]["good"] == 50.0


def test_proposal_synthesizer_rejects_non_finite_ttl_and_payload(tmp_path: Path) -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), -5.0):
        with pytest.raises(ValueError, match="ttl_seconds"):
            ProposalSynthesizer(tmp_path, ttl_seconds=bad)

    synth = ProposalSynthesizer(tmp_path)
    for bad in (float("nan"), float("inf"), float("-inf"), -1.0):
        with pytest.raises(ValueError, match="ttl_seconds"):
            synth.synthesize("test_sym", {"event_type": "x"}, ttl_seconds=bad)

    with pytest.raises(ValueError):
        synth.synthesize(
            "test_sym",
            {"event_type": "x", "score": float("nan")},
            recommendation="fix it",
        )


def test_proposal_synthesizer_deterministic_and_finite_guards(tmp_path: Path) -> None:
    synth = ProposalSynthesizer(tmp_path)
    p1 = synth.synthesize(
        "test_sym",
        {"event_type": "x", "baseline_mode": "fallback", "score": 5.0},
        recommendation="fix it",
    )
    p2 = synth.synthesize(
        "test_sym",
        {"event_type": "x", "baseline_mode": "fallback", "score": 5.0},
        recommendation="fix it",
    )
    assert p1 == p2
    assert len(synth.list_proposals()) == 1


def test_causal_chain_loader_rejects_non_finite_json_constants(tmp_path: Path) -> None:
    json_path = tmp_path / "bad.json"
    json_path.write_text('{"x": NaN}', encoding="utf-8")
    data, err = _load_json_dict(json_path)
    assert data is None
    assert err is not None and err.startswith("read_error:")

    jsonl_path = tmp_path / "bad.jsonl"
    jsonl_path.write_text(
        '{"ok": 1}\n{"bad": Infinity}\n{"bad2": -Infinity}\n{"bad3": NaN}\nnot json\n',
        encoding="utf-8",
    )
    records, malformed, jerr = _load_jsonl_records(jsonl_path)
    assert jerr is None
    assert records == [{"ok": 1}]
    assert malformed == 4


def test_record_real_causal_chain_receipt_rejects_nan(tmp_path: Path) -> None:
    kwargs = _valid_chain_kwargs("ev-1", "root cause alpha")
    kwargs["pre_fix_baseline"] = {"status": "failing", "rate": float("nan")}
    with pytest.raises(ValueError):
        record_real_causal_chain_receipt(tmp_path, **kwargs)


def test_collect_deduplicates_whitespace_case_and_evidence_id(tmp_path: Path) -> None:
    record_real_causal_chain_receipt(
        tmp_path, **_valid_chain_kwargs("ev-1", "  Root   Cause\tAlpha  ")
    )
    record_real_causal_chain_receipt(
        tmp_path, **_valid_chain_kwargs("ev-2", "root cause alpha")
    )
    record_real_causal_chain_receipt(
        tmp_path, **_valid_chain_kwargs("ev-1", "distinct root cause beta")
    )

    result = collect_real_scar_causal_chains(tmp_path)
    assert len(result["scars"]) == 1
    assert result["scars"][0]["evidence_id"] == "ev-1"
    reasons = {r["reason"] for r in result["excluded"]}
    assert "duplicate_normalized_root_cause" in reasons
    assert "duplicate_evidence_id" in reasons


def test_collect_empty_and_malformed_resilience(tmp_path: Path) -> None:
    result_empty = collect_real_scar_causal_chains(tmp_path)
    assert result_empty["scars"] == []

    chains_path = tmp_path / CAUSAL_CHAINS_REL_PATH
    chains_path.parent.mkdir(parents=True, exist_ok=True)
    chains_path.write_text(
        json.dumps({"evidence_id": "bad"}) + "\n{broken\n",
        encoding="utf-8",
    )
    result = collect_real_scar_causal_chains(tmp_path)
    assert result["scars"] == []
    assert result["sources_inspected"]["causal_chains"]["malformed"] == 1
