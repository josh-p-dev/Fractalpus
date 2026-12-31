"""Hardening tests for fractalpus.rsi.experiment and fractalpus.rsi.capability_proof."""

from __future__ import annotations

import math

import pytest

from fractalpus.rsi.capability_proof import (
    CERTIFICATE_SCHEMA_VERSION,
    CERTIFICATE_TYPE,
    compute_certificate_sha256,
    issue_capability_certificate,
    verify_capability_certificate,
)
from fractalpus.rsi.experiment import (
    AnytimeConfig,
    AnytimeScientist,
    BettingEProcess,
    ExperimentReceipt,
    ExperimentScientist,
    PreRegisteredHypothesis,
    _default_score,
)


def _valid_receipt_dict(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "hypothesis_id": "hyp-valid-1",
        "hypothesis_hash": "a" * 64,
        "pre_registered_utc": "2026-01-01T00:00:00Z",
        "evaluated_utc": "2026-01-01T00:01:00Z",
        "seed": 42,
        "num_pairs": 10,
        "wins": 7,
        "losses": 2,
        "ties": 1,
        "betting_martingale_trajectory": [1.0, 1.2, 1.5],
        "final_e_value": 1.5,
        "demotion_e_value": 0.4,
        "p_anytime": 0.66,
        "effect_size": 0.5,
        "ci_95": [0.1, 0.9],
        "verdict": "INCONCLUSIVE",
        "sanitized": True,
        "notes": "",
    }
    payload.update(overrides)
    return payload


def _valid_hypothesis(**overrides: object) -> PreRegisteredHypothesis:
    kwargs: dict[str, object] = {
        "hypothesis_id": "hyp-1",
        "title": "Test Hypothesis",
        "null_hypothesis": "H0",
        "alternative_hypothesis": "H1",
        "alpha": 0.05,
        "p1": 0.75,
        "seed": 42,
        "pre_registered_utc": "2026-01-01T00:00:00Z",
    }
    kwargs.update(overrides)
    return PreRegisteredHypothesis(**kwargs)  # type: ignore[arg-type]


_PURE_SOURCE = """
# EVOLVE-BLOCK-START
def add_one(x: int) -> int:
    return x + 1
# EVOLVE-BLOCK-END
"""


def test_valid_paths_round_trip() -> None:
    cfg = AnytimeConfig()
    proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0), eta=0.5)
    assert proc.step(0.5) == 1.0
    assert proc.step(0.5) > 1.0

    sci = AnytimeScientist(config=cfg)
    stream_receipt = sci.evaluate_stream("hyp-pos", [0.4] * 60, ess=80.0, clipping_rate=0.05)
    assert stream_receipt.verdict in {"CONFIRMED", "INCONCLUSIVE"}

    hyp = _valid_hypothesis()
    hyp_rt = PreRegisteredHypothesis.from_dict(hyp.to_dict())
    assert hyp_rt.hypothesis_hash == hyp.hypothesis_hash

    receipt = ExperimentReceipt.from_dict(_valid_receipt_dict())
    assert receipt.num_pairs == 10
    assert ExperimentReceipt.from_dict(receipt.to_dict()).provenance_sha256 == receipt.provenance_sha256

    exp_sci = ExperimentScientist()
    eval_receipt = exp_sci.evaluate_paired_blind(
        hyp,
        [1.0, 2.0, 3.0, 4.0],
        [2.0, 3.0, 4.0, 5.0],
        evaluated_utc="2026-01-01T00:02:00Z",
    )
    assert eval_receipt.wins == 4
    assert eval_receipt.losses == 0
    assert eval_receipt.ties == 0

    cert = issue_capability_certificate(_PURE_SOURCE, target="sample.py")
    assert cert.verified is True
    ok, fresh, reasons = verify_capability_certificate(_PURE_SOURCE, cert, target="sample.py")
    assert ok is True
    assert reasons == []
    assert fresh.certificate_sha256 == cert.certificate_sha256


@pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf, True, False])
def test_anytime_config_rejects_non_finite_and_bool(bad_num: object) -> None:
    with pytest.raises(ValueError):
        AnytimeConfig(alpha=bad_num)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AnytimeConfig(fdr_alpha=bad_num)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AnytimeConfig(min_ess=bad_num)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AnytimeConfig(max_clipping_rate=bad_num)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AnytimeConfig(ons_eta=bad_num)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AnytimeConfig(value_bounds=(bad_num, 1.0))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AnytimeConfig(value_bounds=(-1.0, bad_num))  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_int", [True, False, 0, -1, 1.5])
def test_anytime_config_rejects_invalid_ints(bad_int: object) -> None:
    with pytest.raises(ValueError):
        AnytimeConfig(ceiling_window=bad_int)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AnytimeConfig(max_steps=bad_int)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, True, False])
def test_default_score_rejects_non_finite_and_bool(bad_val: object) -> None:
    with pytest.raises(ValueError):
        _default_score(bad_val)
    with pytest.raises(ValueError):
        _default_score({"score": bad_val})


@pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf, True, False])
def test_hypothesis_and_receipt_reject_non_finite_and_bool(bad_num: object) -> None:
    with pytest.raises(ValueError):
        _valid_hypothesis(alpha=bad_num)
    with pytest.raises(ValueError):
        _valid_hypothesis(p1=bad_num)
    with pytest.raises(ValueError):
        _valid_hypothesis(seed=True)

    for field_name in ("final_e_value", "demotion_e_value", "p_anytime", "effect_size"):
        with pytest.raises(ValueError):
            ExperimentReceipt.from_dict(_valid_receipt_dict(**{field_name: bad_num}))
    with pytest.raises(ValueError):
        ExperimentReceipt.from_dict(_valid_receipt_dict(ci_95=[bad_num, 1.0]))
    with pytest.raises(ValueError):
        ExperimentReceipt.from_dict(_valid_receipt_dict(betting_martingale_trajectory=[1.0, bad_num]))


def test_from_dict_rejects_malformed_schema() -> None:
    with pytest.raises(ValueError):
        PreRegisteredHypothesis.from_dict("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        PreRegisteredHypothesis.from_dict({**_valid_hypothesis().to_dict(), "sanitized": False})

    with pytest.raises(ValueError):
        ExperimentReceipt.from_dict("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ExperimentReceipt.from_dict(_valid_receipt_dict(ci_95="01"))
    with pytest.raises(ValueError):
        ExperimentReceipt.from_dict(_valid_receipt_dict(betting_martingale_trajectory="123"))
    with pytest.raises(ValueError):
        ExperimentReceipt.from_dict(_valid_receipt_dict(wins=5, losses=2, ties=1, num_pairs=10))
    with pytest.raises(ValueError):
        ExperimentReceipt.from_dict(
            _valid_receipt_dict(num_pairs=0, wins=0, losses=0, ties=0, verdict="PROMOTE")
        )


def test_evaluate_stream_and_paired_blind_reject_bad_numbers() -> None:
    sci = AnytimeScientist()
    for bad in (math.nan, math.inf, -math.inf, True, -0.1):
        with pytest.raises(ValueError):
            sci.evaluate_stream("h", [0.1], ess=bad)  # type: ignore[arg-type]
    for bad in (math.nan, math.inf, -math.inf, True, -0.1, 1.1):
        with pytest.raises(ValueError):
            sci.evaluate_stream("h", [0.1], clipping_rate=bad)  # type: ignore[arg-type]

    exp_sci = ExperimentScientist()
    hyp = _valid_hypothesis()
    with pytest.raises(ValueError):
        exp_sci.evaluate_paired_blind(hyp, [1.0], [2.0], scorer=lambda _x: math.nan)


def test_verify_capability_certificate_fail_closed() -> None:
    cert = issue_capability_certificate(_PURE_SOURCE, target="sample.py")

    ok, _fresh, reasons = verify_capability_certificate(_PURE_SOURCE, "not-a-cert", target="sample.py")  # type: ignore[arg-type]
    assert ok is False
    assert any("[PC2-CERT-05]" in r for r in reasons)

    bad_cases = [
        {"schema_version": "0.0"},
        {"certificate_type": "WRONG"},
        {"block_count": True},
        {"block_count": -1},
        {"exit_code": False},
        {"exit_code": 1},
        {"violations": "not-a-list"},
        {"violations": [{"code": "X", "category": "Y", "message": "Z"}]},
        {"verified": False},
    ]
    for patch in bad_cases:
        tampered = dict(cert.to_dict())
        tampered.update(patch)
        tampered["certificate_sha256"] = compute_certificate_sha256(tampered)
        ok, _fresh, reasons = verify_capability_certificate(_PURE_SOURCE, tampered, target="sample.py")
        assert ok is False, f"expected rejection for patch={patch}"
        assert len(reasons) > 0

    tampered_sha = dict(cert.to_dict())
    tampered_sha["certificate_sha256"] = "0" * 64
    ok, _fresh, reasons = verify_capability_certificate(_PURE_SOURCE, tampered_sha, target="sample.py")
    assert ok is False
    assert any("[PC2-CERT-01]" in r for r in reasons)

    assert cert.schema_version == CERTIFICATE_SCHEMA_VERSION
    assert cert.certificate_type == CERTIFICATE_TYPE


def test_determinism_repeated_runs() -> None:
    hyp = _valid_hypothesis()
    exp_sci = ExperimentScientist()
    r1 = exp_sci.evaluate_paired_blind(
        hyp,
        [1.0, 2.0, 3.0, 4.0],
        [2.0, 1.0, 4.0, 5.0],
        evaluated_utc="2026-01-01T00:02:00Z",
    )
    r2 = exp_sci.evaluate_paired_blind(
        hyp,
        [1.0, 2.0, 3.0, 4.0],
        [2.0, 1.0, 4.0, 5.0],
        evaluated_utc="2026-01-01T00:02:00Z",
    )
    assert r1.provenance_sha256 == r2.provenance_sha256

    c1 = issue_capability_certificate(_PURE_SOURCE, target="sample.py")
    c2 = issue_capability_certificate(_PURE_SOURCE, target="sample.py")
    assert c1.certificate_sha256 == c2.certificate_sha256
