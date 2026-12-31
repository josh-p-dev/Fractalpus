"""Behavioral edge tests for belief_pr_gate and cross_project_transfer."""

from __future__ import annotations

import math
from typing import Any

import pytest

from fractalpus.consolidation.belief_pr_gate import (
    ZombieBeliefRecord,
    evaluate_zombie_belief_gate,
)
from fractalpus.consolidation.cross_project_transfer import (
    AirlockPrivacyError,
    CrossProjectKnowledgeCapsuleV1,
    PrivacyBudgetExceededError,
    PrivacyBudgetLedger,
    _compute_capsule_sha256,
    export_knowledge_capsule,
    import_knowledge_capsule,
)


def _signed_capsule_dict(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": "CrossProjectKnowledgeCapsuleV1",
        "source_project_hash": "a" * 24,
        "airlock_mode": "closed",
        "k_anonymity": 5,
        "epsilon_count": 1.0,
        "epsilon_mean": 1.0,
        "epsilon_spent": 2.0,
        "suppressed_count": 0,
        "patterns": [],
        "factor_priors": {},
        "calibration_priors": {},
        "created_at_utc": "2026-01-01T00:00:00Z",
    }
    base.update(overrides)
    base["capsule_sha256"] = _compute_capsule_sha256(base)
    return base


def _sample_records(count: int = 6) -> list[dict[str, Any]]:
    return [
        {
            "pattern_key": "retry_with_backoff",
            "kind": "resilience",
            "score": 0.85,
            "factor_key": "cache_hit",
            "prior_prob": 0.7,
            "calibration_key": "brier_bin_0",
            "calibration_value": 0.65,
        }
        for _ in range(count)
    ]


# ---------------------------------------------------------------------------
# belief_pr_gate edge tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_threshold",
    [
        math.nan,
        math.inf,
        -math.inf,
        True,
        False,
        -0.1,
        1.1,
    ],
)
def test_belief_pr_gate_invalid_semantic_threshold_fails_closed(bad_threshold: Any) -> None:
    report = evaluate_zombie_belief_gate(
        registry=[],
        file_contents={"docs/guide.md": "hello world\n"},
        semantic_threshold=bad_threshold,
    )
    assert report.ok is False
    assert report.error is not None
    assert len(report.error) > 0
    assert report.report_hash


def test_belief_pr_gate_invalid_diff_text_fails_closed() -> None:
    report = evaluate_zombie_belief_gate(
        registry=[],
        diff_text=123,  # type: ignore[arg-type]
    )
    assert report.ok is False
    assert report.error is not None
    assert "diff_text" in report.error


@pytest.mark.parametrize(
    "bad_file_contents",
    [
        "str",
        {1: "a"},
        {"a": 1},
    ],
)
def test_belief_pr_gate_invalid_file_contents_fails_closed(bad_file_contents: Any) -> None:
    report = evaluate_zombie_belief_gate(
        registry=[],
        file_contents=bad_file_contents,
    )
    assert report.ok is False
    assert report.error is not None
    assert "file_contents" in report.error


@pytest.mark.parametrize(
    "bad_registry",
    [
        "not-a-sequence",
        {"claim_id": "CLM-1"},
        [{"statement": "missing claim id", "status": "expired"}],
        [{"claim_id": "CLM-2", "statement": "bad status", "status": "unknown"}],
    ],
)
def test_belief_pr_gate_malformed_registry_fails_closed(bad_registry: Any) -> None:
    report = evaluate_zombie_belief_gate(
        registry=bad_registry,
        file_contents={"docs/a.md": "some line\n"},
    )
    assert report.ok is False
    assert report.error is not None
    assert "Malformed" in report.error


def test_belief_pr_gate_claim_id_reference_with_replacement() -> None:
    rec = ZombieBeliefRecord(
        claim_id="CLM-ZOMBIE-01",
        statement="Always disable retries in production",
        status="retracted",
        replacement_claim_id="CLM-LIVE-02",
        replacement_statement="Use bounded exponential backoff retries in production",
    )
    diff = (
        "--- a/docs/ops.md\n"
        "+++ b/docs/ops.md\n"
        "@@ -1,1 +1,2 @@\n"
        " keep this\n"
        "+See CLM-ZOMBIE-01 for guidance\n"
    )
    report = evaluate_zombie_belief_gate(registry=[rec], diff_text=diff)
    assert report.ok is False
    assert report.error is None
    assert len(report.violations) == 1
    v = report.violations[0]
    assert v.match_reason == "claim_id_reference"
    assert v.line_number == 2
    assert v.replacement_claim_id == "CLM-LIVE-02"
    assert "@@ -2,1 +2,1 @@" in v.remediation_diff
    assert "-See CLM-ZOMBIE-01 for guidance" in v.remediation_diff
    assert "+Use bounded exponential backoff retries in production" in v.remediation_diff


def test_belief_pr_gate_exact_statement_match_without_replacement() -> None:
    rec = ZombieBeliefRecord(
        claim_id="CLM-EXP-02",
        statement="Use deprecated polling loop forever",
        status="expired",
        replacement_statement=None,
    )
    report = evaluate_zombie_belief_gate(
        registry=[rec],
        file_contents={"rules/agent.md": "Note: use   deprecated polling loop forever.\n"},
    )
    assert report.ok is False
    assert len(report.violations) == 1
    v = report.violations[0]
    assert v.match_reason == "exact_statement_match"
    assert "@@ -1,1 +1,0 @@" in v.remediation_diff
    assert "-Note: use   deprecated polling loop forever." in v.remediation_diff
    assert v.remediation_diff.count("\n+") == 1  # only '+++ b/...' header, no replacement line


def test_belief_pr_gate_semantic_concept_match() -> None:
    rec = ZombieBeliefRecord(
        claim_id="CLM-SUP-03",
        statement="Cache invalidation timeout bypass",
        status="superseded",
        replacement_statement="Enforce strict cache invalidation TTL",
        concepts=("cache", "invalidation", "timeout", "bypass"),
    )
    report = evaluate_zombie_belief_gate(
        registry=[rec],
        file_contents={"docs/cache.md": "We bypass cache invalidation timeout checks\n"},
        semantic_threshold=0.65,
    )
    assert report.ok is False
    assert len(report.violations) == 1
    v = report.violations[0]
    assert v.match_reason == "semantic_concept_match"
    assert "+Enforce strict cache invalidation TTL" in v.remediation_diff


# ---------------------------------------------------------------------------
# cross_project_transfer edge tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_threshold",
    [
        math.nan,
        math.inf,
        -math.inf,
        True,
        False,
        -0.1,
        1.1,
    ],
)
def test_import_rejects_invalid_low_confidence_threshold(bad_threshold: Any) -> None:
    cap = _signed_capsule_dict()
    with pytest.raises(ValueError, match="low_confidence_threshold"):
        import_knowledge_capsule(cap, low_confidence_threshold=bad_threshold)


def test_import_rejects_tampered_digest() -> None:
    cap = _signed_capsule_dict()
    cap["source_project_hash"] = "b" * 24  # mutate after signing
    with pytest.raises(AirlockPrivacyError, match="Tampered capsule digest"):
        import_knowledge_capsule(cap)


def test_export_closed_airlock_noninterference() -> None:
    class _ForbiddenIterable:
        def __iter__(self) -> Any:
            raise AssertionError("project_b_records must not be touched when airlock_open=False")

        def __len__(self) -> int:
            raise AssertionError("project_b_records length must not be read when airlock_open=False")

    cap = export_knowledge_capsule(
        _sample_records(6),
        project_b_records=_ForbiddenIterable(),  # type: ignore[arg-type]
        airlock_open=False,
        k_anonymity=5,
        seed=7,
    )
    assert cap.airlock_mode == "closed"
    assert cap.verify_digest() is True


def test_export_rejects_local_paths_and_secrets() -> None:
    win_drive_path = "C" + ":" + "\\Users\\" + "synthetic" + "\\secret.txt"
    posix_home_path = "/" + "home" + "/" + "synthetic" + "/key.pem"
    fake_secret = "gh" + "p_" + "A" * 36

    for bad_key in (win_drive_path, posix_home_path, fake_secret):
        records = [{"pattern_key": bad_key, "kind": "note", "score": 0.5} for _ in range(5)]
        with pytest.raises(AirlockPrivacyError):
            export_knowledge_capsule(records, k_anonymity=5)


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, True, False])
@pytest.mark.parametrize(
    "field_name",
    ["epsilon_count", "epsilon_mean", "epsilon_spent"],
)
def test_capsule_from_dict_rejects_bad_epsilon_fields(field_name: str, bad_val: Any) -> None:
    payload = _signed_capsule_dict()
    payload[field_name] = bad_val
    with pytest.raises(ValueError, match=field_name):
        CrossProjectKnowledgeCapsuleV1.from_dict(payload)


@pytest.mark.parametrize("bad_val", [True, False, 1.5, "5"])
@pytest.mark.parametrize("field_name", ["k_anonymity", "suppressed_count"])
def test_capsule_from_dict_rejects_bad_int_fields(field_name: str, bad_val: Any) -> None:
    payload = _signed_capsule_dict()
    payload[field_name] = bad_val
    with pytest.raises(ValueError, match=field_name):
        CrossProjectKnowledgeCapsuleV1.from_dict(payload)


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, True, False])
def test_capsule_from_dict_rejects_bad_factor_and_calibration_priors(bad_val: Any) -> None:
    p_factor = _signed_capsule_dict()
    p_factor["factor_priors"] = {"f1": [0.5, bad_val]}
    with pytest.raises(ValueError, match="factor_priors"):
        CrossProjectKnowledgeCapsuleV1.from_dict(p_factor)

    p_cal = _signed_capsule_dict()
    p_cal["calibration_priors"] = {"c1": bad_val}
    with pytest.raises(ValueError, match="calibration_priors"):
        CrossProjectKnowledgeCapsuleV1.from_dict(p_cal)


@pytest.mark.parametrize("bad_mean", [math.nan, math.inf, -math.inf, True, False])
def test_import_rejects_bad_pattern_mean_score(bad_mean: Any) -> None:
    cap_obj = CrossProjectKnowledgeCapsuleV1(
        source_project_hash="a" * 24,
        patterns=[{"pattern_key": "p1", "kind": "k", "mean_score": bad_mean}],
    )
    # Use a real capsule signed via dict where JSON allows NaN/Inf in Python.
    raw = cap_obj.to_dict()
    raw["capsule_sha256"] = _compute_capsule_sha256(raw)
    with pytest.raises(ValueError, match="mean_score"):
        import_knowledge_capsule(raw)


@pytest.mark.parametrize("bad_prior", [0.0, -0.5])
def test_import_rejects_non_positive_factor_prior(bad_prior: float) -> None:
    cap = _signed_capsule_dict(factor_priors={"f1": [0.7, bad_prior]})
    with pytest.raises(ValueError, match="factor_priors"):
        import_knowledge_capsule(cap)


def test_privacy_budget_ledger_exhaustion() -> None:
    ledger = PrivacyBudgetLedger(max_epsilon=2.5)
    cap1 = export_knowledge_capsule(
        _sample_records(6),
        k_anonymity=5,
        epsilon_count=1.0,
        epsilon_mean=1.0,
        budget_ledger=ledger,
        seed=1,
    )
    assert cap1.verify_digest() is True
    assert ledger.remaining() == pytest.approx(0.5)

    with pytest.raises(PrivacyBudgetExceededError):
        export_knowledge_capsule(
            _sample_records(6),
            k_anonymity=5,
            epsilon_count=0.5,
            epsilon_mean=0.5,
            budget_ledger=ledger,
            seed=2,
        )
    # Failed consume must leave spent_epsilon unchanged.
    assert ledger.spent_epsilon == pytest.approx(2.0)
