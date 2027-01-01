"""Adversarial falsification tests for autonomous faculty formation (CT-2 #8382)."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.faculty_formation import (
    FrictionEpisode,
    UpliftReceipt,
    cluster_friction_episodes,
    evaluate_and_persist_faculty,
    load_faculty_registry,
    normalize_signature,
    propose_faculty,
    save_faculty_registry,
    validate_faculty_firewall,
    verify_independent_uplift,
)

_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _ep(
    episode_id: str,
    signature: str = "ci flake timeout",
    *,
    domain: str = "ci_ops",
    verified: bool = True,
    wave_id: str = "w1",
) -> FrictionEpisode:
    return FrictionEpisode(
        episode_id=episode_id,
        signature=signature,
        domain=domain,
        summary=f"Recurring {signature}",
        verified=verified,
        wave_id=wave_id,
        evidence_ref=f"ref://{episode_id}",
        timestamp_utc="2027-01-01T10:00:00Z",
    )


def _receipt(
    faculty_id: str,
    *,
    baseline: float = 0.70,
    candidate: float = 0.85,
    delta: float | None = None,
    verifier_id: str = "independent-auditor",
    sample_size: int = 12,
    independent: bool = True,
) -> UpliftReceipt:
    return UpliftReceipt(
        faculty_id=faculty_id,
        baseline_score=baseline,
        candidate_score=candidate,
        uplift_delta=(candidate - baseline) if delta is None else delta,
        verifier_id=verifier_id,
        sample_size=sample_size,
        independent=independent,
        verified_utc="2027-01-01T12:05:00Z",
        evidence_ref="eval://run-1",
    )


def test_normalize_signature_collapses_variants() -> None:
    assert normalize_signature("  CI_Flake--Timeout / job  ") == "ci flake timeout job"


def test_insufficient_duplicate_and_unverified_episodes_form_no_faculty() -> None:
    # 1-off episode
    assert propose_faculty([_ep("e1")], now_utc=_NOW).status == "no_faculty_formed"
    # 2 distinct verified episodes
    assert propose_faculty([_ep("e1"), _ep("e2")], now_utc=_NOW).status == "no_faculty_formed"
    # Duplicate episode_id must not inflate count
    dups = [_ep("e1"), _ep("e1"), _ep("e1"), _ep("e2")]
    res_dups = propose_faculty(dups, now_utc=_NOW)
    assert res_dups.status == "no_faculty_formed"
    assert res_dups.faculty is None
    assert res_dups.episode_count == 2
    # Unverified episodes must be ignored
    unverified = [_ep("e1", verified=True), _ep("e2", verified=True), _ep("e3", verified=False)]
    assert propose_faculty(unverified, now_utc=_NOW).status == "no_faculty_formed"


def test_three_distinct_verified_episodes_propose_valid_faculty() -> None:
    episodes = [
        _ep("e1", "CI_Flake-Timeout", wave_id="w1"),
        _ep("e2", "ci flake timeout", wave_id="w2"),
        _ep("e3", "ci / flake : timeout", wave_id="w3"),
    ]
    clusters = cluster_friction_episodes(episodes, min_episodes=3)
    assert len(clusters) == 1
    assert clusters[0].distinct_count == 3
    assert clusters[0].is_verified is True

    result = propose_faculty(episodes, ttl_days=14, now_utc=_NOW)
    assert result.status == "faculty_proposed"
    spec = result.faculty
    assert spec is not None
    assert spec.firewall_valid is True
    assert spec.firewall_violations == ()
    assert spec.status == "proposed"
    assert spec.reason.strip()
    assert spec.role_name.strip()
    assert spec.verifier_name.strip()
    assert len(spec.smartscript_bundle) >= 1
    assert spec.expiry_utc == "2027-01-15T12:00:00Z"


def test_firewall_rejects_blank_reason_expired_ttl_and_unsafe_tokens() -> None:
    episodes = [_ep("e1"), _ep("e2"), _ep("e3")]
    base = propose_faculty(episodes, now_utc=_NOW).faculty
    assert base is not None

    blank_reason = replace(base, reason="   ")
    ok, violations = validate_faculty_firewall(blank_reason)
    assert not ok
    assert "missing_reason" in violations

    expired = replace(base, expiry_utc="2026-12-31T00:00:00Z")
    ok, violations = validate_faculty_firewall(expired)
    assert not ok
    assert "expiry_not_in_future" in violations

    traversal = replace(base, smartscript_bundle=("bundle/../../etc/passwd",))
    ok, violations = validate_faculty_firewall(traversal)
    assert not ok
    assert any("forbidden_pattern" in v for v in violations)

    escalation = replace(base, reason="allow bypass_firewall for speed")
    ok, violations = validate_faculty_firewall(escalation)
    assert not ok
    assert any("bypass_firewall" in v for v in violations)


def test_uplift_gate_activates_only_on_independent_positive_uplift() -> None:
    spec = propose_faculty([_ep("e1"), _ep("e2"), _ep("e3")], now_utc=_NOW).faculty
    assert spec is not None

    good = _receipt(spec.faculty_id, baseline=0.60, candidate=0.75)
    decision = verify_independent_uplift(spec, good)
    assert decision.status == "activated"
    assert decision.activated is True
    assert decision.faculty is not None
    assert decision.faculty.status == "active"
    assert math.isclose(decision.uplift_delta, 0.15, abs_tol=1e-9)


def test_uplift_gate_rejects_zero_negative_self_missing_and_nonfinite() -> None:
    spec = propose_faculty([_ep("e1"), _ep("e2"), _ep("e3")], now_utc=_NOW).faculty
    assert spec is not None

    # Zero uplift
    assert not verify_independent_uplift(spec, _receipt(spec.faculty_id, baseline=0.8, candidate=0.8)).activated
    # Negative uplift
    assert not verify_independent_uplift(spec, _receipt(spec.faculty_id, baseline=0.8, candidate=0.7)).activated
    # Non-independent receipt
    assert not verify_independent_uplift(spec, _receipt(spec.faculty_id, independent=False)).activated
    # Self-verification
    assert not verify_independent_uplift(spec, _receipt(spec.faculty_id, verifier_id=spec.role_name)).activated
    # Missing receipt
    assert not verify_independent_uplift(spec, None).activated
    # Sample size <= 0
    assert not verify_independent_uplift(spec, _receipt(spec.faculty_id, sample_size=0)).activated
    # NaN / Inf
    assert not verify_independent_uplift(spec, _receipt(spec.faculty_id, candidate=float("nan"))).activated
    assert not verify_independent_uplift(spec, _receipt(spec.faculty_id, candidate=float("inf"))).activated
    # Mismatched faculty_id
    assert not verify_independent_uplift(spec, _receipt("other-id")).activated


def test_atomic_registry_persistence_roundtrip(tmp_path: Path) -> None:
    registry_path = tmp_path / "faculty_registry.json"
    episodes = [_ep("e1"), _ep("e2"), _ep("e3")]

    decision = evaluate_and_persist_faculty(
        episodes,
        lambda spec: _receipt(spec.faculty_id, baseline=0.5, candidate=0.8),
        registry_path,
        now_utc=_NOW,
    )
    assert decision.status == "activated"
    assert decision.faculty is not None

    loaded = load_faculty_registry(registry_path)
    assert decision.faculty.faculty_id in loaded
    assert loaded[decision.faculty.faculty_id].status == "active"

    # Re-save directly and confirm clean JSON with no leftover .tmp or .lock.lock files
    save_faculty_registry(registry_path, loaded)
    parsed = json.loads(registry_path.read_text(encoding="utf-8"))
    assert "faculties" in parsed
    names = [p.name for p in tmp_path.iterdir()]
    assert not any(n.endswith(".tmp") for n in names)
    assert not any(n.endswith(".lock.lock") for n in names)
