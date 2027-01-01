"""Behavioral tests for WV-2 (#7311): repel-to-fix conversion, decay stability, and 3-gear triage."""

from __future__ import annotations

import math

import pytest

from fractalpus.stigmergic_board.pheromone import (
    Pheromone,
    _compute_decay_python,
    compute_decay_s0,
    convert_repel_to_fix,
    triage_repel_pheromone,
)


def _make_repel(**overrides: object) -> Pheromone:
    kwargs: dict[str, object] = {
        "kind": "repel",
        "scope": "repo/ci/lint",
        "summary": "ruff failed on unused import",
        "evidence": "run:123",
        "author_cid": "cid-author",
        "worktree_id": "wt-1",
        "created_at": 1000.0,
        "ttl_seconds": 3600.0,
        "strength": 0.9,
        "tags": ("ci", "lint"),
        "pheromone_id": "ph-repel-1",
    }
    kwargs.update(overrides)
    return Pheromone.create(**kwargs)  # type: ignore[arg-type]


class TestRepelToFixConversion:
    def test_converts_repel_and_preserves_provenance(self) -> None:
        repel = _make_repel()
        superseded, fix = repel.convert_repel_to_fix(
            fix_summary="Removed unused import and verified ruff green",
            evidence="pr:999",
            created_at=1200.0,
            pheromone_id="ph-fix-1",
        )
        assert superseded.pheromone_id == repel.pheromone_id
        assert superseded.superseded_by == "ph-fix-1"
        assert superseded.effective_strength(1200.0) == 0.0

        assert fix.kind == "attract"
        assert fix.scope == repel.scope
        assert fix.worktree_id == repel.worktree_id
        assert fix.author_cid == repel.author_cid
        assert "resolved-repel" in fix.tags
        assert f"fixes:{repel.pheromone_id}" in fix.tags
        assert f"resolved_from:{repel.pheromone_id}" in (fix.evidence or "")
        assert "pr:999" in (fix.evidence or "")

    def test_module_level_wrapper_matches_method(self) -> None:
        repel = _make_repel()
        sup, fix = convert_repel_to_fix(
            repel,
            fix_summary="Fixed root cause",
            created_at=1300.0,
            pheromone_id="ph-fix-2",
        )
        assert sup.superseded_by == "ph-fix-2"
        assert fix.kind == "attract"

    def test_rejects_non_repel_kind(self) -> None:
        attract = Pheromone.create(
            kind="attract",
            scope="repo/ci",
            summary="already an attract",
            created_at=1000.0,
        )
        with pytest.raises(ValueError, match="kind='repel'"):
            attract.convert_repel_to_fix(fix_summary="should fail")

    def test_rejects_already_superseded_repel(self) -> None:
        repel = _make_repel().supersede("ph-existing")
        with pytest.raises(ValueError, match="already superseded"):
            repel.convert_repel_to_fix(fix_summary="double convert")

    def test_rejects_blank_fix_summary(self) -> None:
        repel = _make_repel()
        with pytest.raises(ValueError, match="fix_summary"):
            repel.convert_repel_to_fix(fix_summary="   ")


class TestDecayAndReinforceStability:
    def test_negative_dt_is_safe_and_bounded(self) -> None:
        eff, reason = _compute_decay_python(
            strength=0.8,
            created_at=2000.0,
            ttl_seconds=3600.0,
            access_count=0,
            now=1500.0,
        )
        assert eff == 0.8
        assert reason == "zero_dt"

    def test_extreme_exponent_underflows_to_zero_without_nan(self) -> None:
        eff, reason = _compute_decay_python(
            strength=1.0,
            created_at=0.0,
            ttl_seconds=1e12,
            access_count=0,
            now=1e9,
            decay_lambda=10.0,
        )
        assert eff == 0.0
        assert reason == "decayed"
        assert math.isfinite(eff)

    def test_large_access_count_stays_finite(self) -> None:
        eff, reason, _engine = compute_decay_s0(
            strength=0.9,
            created_at=1000.0,
            ttl_seconds=3600.0,
            access_count=10**18,
            now=2000.0,
        )
        assert 0.0 <= eff <= 0.9
        assert math.isfinite(eff)
        assert reason == "decayed"

    def test_superseded_and_expired_always_zero(self) -> None:
        repel = _make_repel()
        sup = repel.supersede("ph-next")
        assert sup.effective_strength(1000.0) == 0.0
        assert repel.effective_strength(1000.0 + 3600.0) == 0.0

    def test_non_finite_now_rejected(self) -> None:
        repel = _make_repel()
        with pytest.raises(ValueError, match="finite"):
            repel.effective_strength(float("nan"))
        with pytest.raises(ValueError, match="finite"):
            repel.is_expired(float("inf"))

    def test_reinforce_rejects_superseded_pheromone(self) -> None:
        sup = _make_repel().supersede("ph-fix")
        with pytest.raises(ValueError, match="superseded"):
            sup.reinforce(now=1100.0)


class TestThreeGearTriage:
    def test_s0_decays_expired_and_superseded(self) -> None:
        repel = _make_repel()
        expired_res = triage_repel_pheromone(repel, now=5000.0)
        assert expired_res.gear_used == "S0"
        assert expired_res.action == "decay"
        assert expired_res.reason == "expired"

        sup_res = triage_repel_pheromone(repel.supersede("ph-x"), now=1200.0)
        assert sup_res.gear_used == "S0"
        assert sup_res.action == "decay"
        assert sup_res.reason == "already_superseded"

    def test_s1_high_confidence_converts_to_fix(self) -> None:
        repel = _make_repel()
        res = triage_repel_pheromone(
            repel,
            now=1200.0,
            s1_gate=lambda ph, ctx: {
                "action": "convert_to_fix",
                "confidence": 0.92,
                "reason": "verified_fix",
                "fix_summary": "Applied lint fix",
                "evidence": "ci:green",
            },
        )
        assert res.gear_used == "S1"
        assert res.action == "convert_to_fix"
        assert res.superseded_repel is not None
        assert res.fix_pheromone is not None
        assert res.fix_pheromone.kind == "attract"

    def test_s1_low_confidence_escalates_to_s2(self) -> None:
        repel = _make_repel()
        res = triage_repel_pheromone(
            repel,
            now=1200.0,
            s1_gate=lambda ph, ctx: {
                "action": "escalate",
                "confidence": 0.4,
                "reason": "ambiguous",
            },
            s2_reasoner=lambda ph, ctx: {
                "action": "convert_to_fix",
                "confidence": 0.88,
                "reason": "s2_root_cause_fixed",
                "fix_summary": "Root cause patched",
            },
            s1_confidence_threshold=0.75,
        )
        assert res.gear_used == "S2"
        assert res.action == "convert_to_fix"
        assert res.fix_pheromone is not None

    def test_no_hooks_escalates_instead_of_flattening_to_s0(self) -> None:
        repel = _make_repel()
        res = triage_repel_pheromone(repel, now=1200.0)
        assert res.gear_used == "S0"
        assert res.action == "escalate"
        assert res.reason == "requires_s1_s2_triage"
