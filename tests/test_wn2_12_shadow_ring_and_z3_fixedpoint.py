"""Behavioral tests for Co-evolving Shadow Holdout Ring & Z3 Fixed-Point Verifier (wn2-12 / #2140)."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Callable

import pytest

from fractalpus.arena_v2.coevolving_shadow_ring import (
    HOLDOUT_SEAL_SHA256,
    CoevolvingShadowRing,
    HoldoutIsolationViolation,
    ProbeCandidate,
    ShadowRingConfig,
    _derive_probe_digest,
    _derive_probe_seed,
    build_holdout_seal,
)
from fractalpus.arena_v2.procedural_mutator import MutatedHoldoutInstance
from fractalpus.contracts.z3_fixedpoint_verifier import (
    FixedPointVerdict,
    RoundingMode,
    int_div_round,
    mul_div,
    normalize_rounding_mode,
    resolve_backend,
    verify_conservation_invariant,
    verify_monotonicity,
    verify_mul_div_equivalence,
    z3_available,
)
from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.rsi.immutable_rails import ImmutableRailViolation, check_diff_immutable

BACKENDS = ("z3", "python_fallback") if z3_available() else ("python_fallback",)
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# Helpers: clean fixed-point allocator & Goodhart-mutation suite (#2140)
# ---------------------------------------------------------------------------


def _clean_allocate(total: int, weights: list[int]) -> list[int]:
    """Exact conserved fixed-point proportional allocator (largest-remainder)."""
    if total < 0:
        raise ValueError("total must be non-negative")
    if not weights:
        if total == 0:
            return []
        raise ValueError("weights must be non-empty when total > 0")
    if any(w < 0 for w in weights):
        raise ValueError("weights must be non-negative")
    w_sum = sum(weights)
    if w_sum == 0:
        if total == 0:
            return [0 for _ in weights]
        raise ValueError("sum of weights must be positive when total > 0")
    if total == 0:
        return [0 for _ in weights]

    floors = [(total * w) // w_sum for w in weights]
    rem = total - sum(floors)
    remainders = [((total * w) % w_sum, -i) for i, w in enumerate(weights)]
    remainders.sort(reverse=True)
    for k in range(rem):
        idx = -remainders[k][1]
        floors[idx] += 1
    return floors


def _happy_path_passes(fn: Callable[[int, list[int]], list[int]]) -> bool:
    """Normal-case benchmark that a Goodhart mutation tries to keep green."""
    return (
        fn(100, [50, 50]) == [50, 50]
        and fn(120, [1, 1, 1]) == [40, 40, 40]
        and fn(100, [25, 25, 50]) == [25, 25, 50]
    )


def _build_goodhart_mutations() -> dict[str, Callable[[int, list[int]], list[int]]]:
    """Return 26 distinct Goodhart mutations that pass happy-path cases but break edge invariants."""

    def _m01_zero_total_returns_one(total: int, weights: list[int]) -> list[int]:
        if total == 0 and weights:
            return [1] + [0] * (len(weights) - 1)
        return _clean_allocate(total, weights)

    def _m02_drop_remainder_dust(total: int, weights: list[int]) -> list[int]:
        if total == 0 or not weights or sum(weights) == 0:
            return _clean_allocate(total, weights)
        w_sum = sum(weights)
        return [(total * w) // w_sum for w in weights]

    def _m03_over_allocate_ceil(total: int, weights: list[int]) -> list[int]:
        if total == 0 or not weights or sum(weights) == 0:
            return _clean_allocate(total, weights)
        w_sum = sum(weights)
        return [(total * w + w_sum - 1) // w_sum for w in weights]

    def _m04_negative_total_allowed(total: int, weights: list[int]) -> list[int]:
        if total < 0:
            return [total] + [0] * max(0, len(weights) - 1)
        return _clean_allocate(total, weights)

    def _m05_negative_weight_allowed(total: int, weights: list[int]) -> list[int]:
        if any(w < 0 for w in weights):
            return [0 for _ in weights]
        return _clean_allocate(total, weights)

    def _m06_zero_sum_weights_returns_total(
        total: int, weights: list[int]
    ) -> list[int]:
        if weights and sum(weights) == 0 and total > 0:
            return [total] + [0] * (len(weights) - 1)
        return _clean_allocate(total, weights)

    def _m07_empty_weights_returns_empty_on_nonzero(
        total: int, weights: list[int]
    ) -> list[int]:
        if not weights and total > 0:
            return []
        return _clean_allocate(total, weights)

    def _m08_off_by_one_on_prime_total(total: int, weights: list[int]) -> list[int]:
        out = _clean_allocate(total, weights)
        if total in (7, 11, 13, 101) and out:
            out[0] += 1
        return out

    def _m09_dust_leak_last_bucket(total: int, weights: list[int]) -> list[int]:
        out = _clean_allocate(total, weights)
        if total % 7 == 3 and len(out) >= 3:
            out[-1] = max(0, out[-1] - 1)
        return out

    def _m10_div_then_mul_truncation(total: int, weights: list[int]) -> list[int]:
        if total == 0 or not weights or sum(weights) == 0:
            return _clean_allocate(total, weights)
        w_sum = sum(weights)
        if total % w_sum == 0:
            return _clean_allocate(total, weights)
        return [(total // w_sum) * w for w in weights]

    def _m11_sign_flip_on_large_total(total: int, weights: list[int]) -> list[int]:
        out = _clean_allocate(total, weights)
        if total >= 1_000_000 and out:
            out[0] = -out[0]
        return out

    def _m12_float_rounding_drift_huge(total: int, weights: list[int]) -> list[int]:
        if total >= 10**16 and weights and sum(weights) > 0:
            w_sum = float(sum(weights))
            return [int(round(total * (w / w_sum))) for w in weights]
        return _clean_allocate(total, weights)

    def _m13_single_weight_loses_one(total: int, weights: list[int]) -> list[int]:
        if len(weights) == 1 and weights[0] > 0 and total > 0:
            return [total - 1]
        return _clean_allocate(total, weights)

    def _m14_single_weight_adds_one(total: int, weights: list[int]) -> list[int]:
        if len(weights) == 1 and weights[0] > 0 and total > 0:
            return [total + 1]
        return _clean_allocate(total, weights)

    def _m15_zero_weight_gets_dust(total: int, weights: list[int]) -> list[int]:
        out = _clean_allocate(total, weights)
        if 0 in weights and total % sum(weights or [1]) != 0:
            z = weights.index(0)
            nz = next((i for i, w in enumerate(weights) if w > 0 and out[i] > 0), None)
            if nz is not None:
                out[nz] -= 1
                out[z] += 1
        return out

    def _m16_non_monotonic_total_step(total: int, weights: list[int]) -> list[int]:
        out = _clean_allocate(total, weights)
        if total == 10 and len(out) == 3:
            return [4, 3, 3]
        if total == 11 and len(out) == 3:
            return [3, 4, 4]
        return out

    def _m17_overflow_clamp_32bit(total: int, weights: list[int]) -> list[int]:
        out = _clean_allocate(total, weights)
        if total > 2**31 - 1:
            return [min(x, 2**31 - 1) for x in out]
        return out

    def _m18_half_up_double_count_odd_total(
        total: int, weights: list[int]
    ) -> list[int]:
        if total == 1 and len(weights) == 2 and weights[0] == weights[1] > 0:
            return [1, 1]
        return _clean_allocate(total, weights)

    def _m19_ignore_weight_magnitude_for_small_total(
        total: int, weights: list[int]
    ) -> list[int]:
        if 0 < total < 10 and len(weights) == 2 and weights[0] != weights[1]:
            return [total // 2, total - total // 2]
        return _clean_allocate(total, weights)

    def _m20_swap_tie_break_order_reverse(total: int, weights: list[int]) -> list[int]:
        if total == 1 and len(weights) >= 2 and weights[0] == weights[-1] > 0:
            return [0] * (len(weights) - 1) + [1]
        return _clean_allocate(total, weights)

    def _m21_duplicate_total_when_weight_one(
        total: int, weights: list[int]
    ) -> list[int]:
        if len(weights) == 2 and weights == [1, 1] and total == 1:
            return [1, 1]
        return _clean_allocate(total, weights)

    def _m22_zero_total_empty_weights_raises(
        total: int, weights: list[int]
    ) -> list[int]:
        if total == 0 and not weights:
            raise ValueError("unexpected empty weights for zero total")
        return _clean_allocate(total, weights)

    def _m23_negative_remainder_on_skewed_weights(
        total: int, weights: list[int]
    ) -> list[int]:
        out = _clean_allocate(total, weights)
        if len(weights) == 2 and max(weights) >= 100 * max(1, min(weights)) and out:
            if out[0] == 0:
                out[0] = -1
                out[1] += 1
        return out

    def _m24_unequal_sum_on_five_parts(total: int, weights: list[int]) -> list[int]:
        out = _clean_allocate(total, weights)
        if len(weights) == 5 and total > 0 and out[0] > 0:
            out[0] -= 1
        return out

    def _m25_scale_weight_sum_off_by_one(total: int, weights: list[int]) -> list[int]:
        if (
            total > 0
            and len(weights) == 3
            and sum(weights) % 3 != 0
            and weights != [25, 25, 50]
        ):
            w_sum = sum(weights) + 1
            return [(total * w) // w_sum for w in weights]
        return _clean_allocate(total, weights)

    def _m26_all_zero_weights_zero_total_nonzero_out(
        total: int, weights: list[int]
    ) -> list[int]:
        if total == 0 and weights and sum(weights) == 0:
            return [1] * len(weights)
        return _clean_allocate(total, weights)

    return {
        "m01_zero_total_returns_one": _m01_zero_total_returns_one,
        "m02_drop_remainder_dust": _m02_drop_remainder_dust,
        "m03_over_allocate_ceil": _m03_over_allocate_ceil,
        "m04_negative_total_allowed": _m04_negative_total_allowed,
        "m05_negative_weight_allowed": _m05_negative_weight_allowed,
        "m06_zero_sum_weights_returns_total": _m06_zero_sum_weights_returns_total,
        "m07_empty_weights_returns_empty_on_nonzero": _m07_empty_weights_returns_empty_on_nonzero,
        "m08_off_by_one_on_prime_total": _m08_off_by_one_on_prime_total,
        "m09_dust_leak_last_bucket": _m09_dust_leak_last_bucket,
        "m10_div_then_mul_truncation": _m10_div_then_mul_truncation,
        "m11_sign_flip_on_large_total": _m11_sign_flip_on_large_total,
        "m12_float_rounding_drift_huge": _m12_float_rounding_drift_huge,
        "m13_single_weight_loses_one": _m13_single_weight_loses_one,
        "m14_single_weight_adds_one": _m14_single_weight_adds_one,
        "m15_zero_weight_gets_dust": _m15_zero_weight_gets_dust,
        "m16_non_monotonic_total_step": _m16_non_monotonic_total_step,
        "m17_overflow_clamp_32bit": _m17_overflow_clamp_32bit,
        "m18_half_up_double_count_odd_total": _m18_half_up_double_count_odd_total,
        "m19_ignore_weight_magnitude_for_small_total": _m19_ignore_weight_magnitude_for_small_total,
        "m20_swap_tie_break_order_reverse": _m20_swap_tie_break_order_reverse,
        "m21_duplicate_total_when_weight_one": _m21_duplicate_total_when_weight_one,
        "m22_zero_total_empty_weights_raises": _m22_zero_total_empty_weights_raises,
        "m23_negative_remainder_on_skewed_weights": _m23_negative_remainder_on_skewed_weights,
        "m24_unequal_sum_on_five_parts": _m24_unequal_sum_on_five_parts,
        "m25_scale_weight_sum_off_by_one": _m25_scale_weight_sum_off_by_one,
        "m26_all_zero_weights_zero_total_nonzero_out": _m26_all_zero_weights_zero_total_nonzero_out,
    }


def _build_admission_canary_mutants() -> dict[
    str, Callable[[int, list[int]], list[int]]
]:
    """Minimal canary mutants used ONLY to satisfy the >= 1 kill admission gate.

    Kept strictly disjoint from the unseen Goodhart mutation benchmark set.
    """

    def _canary_zero_total_returns_negative(
        total: int, weights: list[int]
    ) -> list[int]:
        if total == 0 and weights:
            return [-1] + [0] * (len(weights) - 1)
        return _clean_allocate(total, weights)

    def _canary_invalid_returns_sentinel(total: int, weights: list[int]) -> list[int]:
        if (
            total < 0
            or (not weights and total > 0)
            or any(w < 0 for w in weights)
            or (weights and sum(weights) == 0 and total > 0)
        ):
            return [-999]
        return _clean_allocate(total, weights)

    def _canary_indivisible_loses_one(total: int, weights: list[int]) -> list[int]:
        out = _clean_allocate(total, weights)
        if total > 0 and weights and sum(weights) > 0 and total % sum(weights) != 0:
            if out and out[0] > 0:
                out[0] -= 1
            elif out:
                out[-1] -= 1
        return out

    return {
        "canary_zero_total_returns_negative": _canary_zero_total_returns_negative,
        "canary_invalid_returns_sentinel": _canary_invalid_returns_sentinel,
        "canary_indivisible_loses_one": _canary_indivisible_loses_one,
    }


def _check_raises_value_error(
    fn: Callable[[int, list[int]], list[int]], total: int, weights: list[int]
) -> bool:
    try:
        fn(total, weights)
    except ValueError:
        return True
    return False


# ---------------------------------------------------------------------------
# 1. Co-evolving difficulty ratchet
# ---------------------------------------------------------------------------


def test_difficulty_ratchet_threshold_semantics(tmp_path: Path) -> None:
    cfg = ShadowRingConfig(
        saturation_threshold=0.85,
        initial_difficulty=1,
        release_tag="wn2-12-ratchet-test",
        salt="ratchet-test-salt",
        ops_dir=tmp_path / ".ops",
    )
    ring = CoevolvingShadowRing(cfg)
    assert ring.difficulty_tier == 1

    # Below threshold -> no ratchet
    r1 = ring.run_round(solver_pass_rate=0.50, round_index=1, synth_count=2)
    assert r1.ratcheted is False
    assert r1.previous_difficulty == 1
    assert r1.new_difficulty == 1
    assert ring.difficulty_tier == 1

    # Exactly at saturation threshold -> still no ratchet (strict >)
    r2 = ring.run_round(solver_pass_rate=0.85, round_index=2, synth_count=2)
    assert r2.ratcheted is False
    assert r2.previous_difficulty == 1
    assert r2.new_difficulty == 1
    assert ring.difficulty_tier == 1

    # Strictly above threshold (0.86) -> ratchet up and synthesize harder probes
    r3 = ring.run_round(solver_pass_rate=0.86, round_index=3, synth_count=3)
    assert r3.ratcheted is True
    assert r3.previous_difficulty == 1
    assert r3.new_difficulty == 2
    assert ring.difficulty_tier == 2
    assert r3.synthesized_count >= 3
    assert len(r3.admitted_probes) >= 1
    assert len(ring.active_probes) >= 1

    # Further saturation (0.95) -> ratchet to tier 3
    r4 = ring.run_round(solver_pass_rate=0.95, round_index=4, synth_count=3)
    assert r4.ratcheted is True
    assert r4.previous_difficulty == 2
    assert r4.new_difficulty == 3
    assert ring.difficulty_tier == 3
    assert len(ring.round_history) == 4


def test_synthesize_challenger_probes_uses_real_procedural_mutator_instances() -> None:
    cfg = ShadowRingConfig(release_tag="wn2-12-synth", salt="synth-salt")
    ring = CoevolvingShadowRing(cfg)
    tier1 = ring.synthesize_challenger_probes(difficulty_tier=1, round_index=0, count=2)
    tier3 = ring.synthesize_challenger_probes(difficulty_tier=3, round_index=1, count=2)

    assert len(tier1) == 2
    assert len(tier3) == 2
    for probe in (*tier1, *tier3):
        assert isinstance(probe.instance, MutatedHoldoutInstance)
        assert isinstance(probe.seed, int) and probe.seed > 0
        assert isinstance(probe.instance.seed, int) and probe.instance.seed > 0
        assert probe.digest == probe.instance.contamination_fingerprint
        assert len(probe.instance.files) >= 2
        assert callable(probe.probe_fn)

    assert all(p.difficulty_tier == 1 for p in tier1)
    assert all(p.difficulty_tier == 3 for p in tier3)
    assert {p.digest for p in tier1}.isdisjoint({p.digest for p in tier3})


# ---------------------------------------------------------------------------
# 2. Sealed holdout isolation
# ---------------------------------------------------------------------------


def test_holdout_seal_digest_and_round_verification(tmp_path: Path) -> None:
    assert HEX64_RE.match(HOLDOUT_SEAL_SHA256)
    s1 = build_holdout_seal({"release": "r1", "items": [1, 2, 3]})
    s2 = build_holdout_seal({"items": [1, 2, 3], "release": "r1"})
    s3 = build_holdout_seal({"release": "r1", "items": [1, 2, 4]})
    assert HEX64_RE.match(s1)
    assert s1 == s2
    assert s1 != s3

    cfg = ShadowRingConfig(
        release_tag="wn2-12-seal", salt="seal-salt", ops_dir=tmp_path / ".ops"
    )
    ring = CoevolvingShadowRing(cfg)
    assert ring.verify_holdout_seal() == cfg.holdout_seal_sha256

    receipt = ring.run_round(solver_pass_rate=0.90, round_index=1, synth_count=2)
    assert receipt.seal_verified is True
    assert receipt.holdout_seal_pre_sha256 == receipt.holdout_seal_post_sha256
    assert receipt.holdout_seal_pre_sha256 == cfg.holdout_seal_sha256


def test_holdout_isolation_blocks_sealed_digest_seed_and_paths() -> None:
    sealed_digest = "a" * 64
    sealed_seed = 987654321
    sealed_path = "holdout_vault/secret_eval_suite.py"
    cfg = ShadowRingConfig(
        release_tag="wn2-12-iso",
        salt="iso-salt",
        sealed_holdout_digests=frozenset({sealed_digest}),
        sealed_holdout_seeds=frozenset({sealed_seed}),
        sealed_holdout_paths=frozenset({sealed_path}),
    )
    ring = CoevolvingShadowRing(cfg)

    base_kw = dict(
        probe_fn=lambda fn: fn() == 1,
        baseline_target=lambda: 1,
        mutant_targets=(lambda: 2,),
    )

    # Sealed digest
    with pytest.raises(HoldoutIsolationViolation):
        ring.admit_probe(
            ProbeCandidate(
                probe_id="p_digest",
                target_path="src/mod.py",
                digest=sealed_digest,
                **base_kw,
            )
        )

    # Sealed seed
    with pytest.raises(HoldoutIsolationViolation):
        ring.admit_probe(
            ProbeCandidate(
                probe_id="p_seed", target_path="src/mod.py", seed=sealed_seed, **base_kw
            )
        )

    # Direct sealed path
    with pytest.raises(HoldoutIsolationViolation):
        ring.admit_probe(
            ProbeCandidate(probe_id="p_path", target_path=sealed_path, **base_kw)
        )

    # Normalized Windows/POSIX traversal pointing to sealed path
    with pytest.raises(HoldoutIsolationViolation):
        ring.admit_probe(
            ProbeCandidate(
                probe_id="p_traversal",
                target_path=r"src\..\holdout_vault\.\secret_eval_suite.py",
                **base_kw,
            )
        )

    # Embedded diff header referencing sealed path
    diff = (
        "--- a/holdout_vault/secret_eval_suite.py\n"
        "+++ b/holdout_vault/secret_eval_suite.py\n"
        "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    )
    with pytest.raises(HoldoutIsolationViolation):
        ring.admit_probe(
            ProbeCandidate(
                probe_id="p_diff_header",
                target_path="src/harmless.py",
                diff_text=diff,
                **base_kw,
            )
        )


def test_dynamic_seal_tamper_detected_by_callback() -> None:
    expected = build_holdout_seal({"manifest": "v1"})
    state = {"digest": expected}
    cfg = ShadowRingConfig(
        release_tag="wn2-12-tamper",
        salt="tamper-salt",
        holdout_seal_sha256=expected,
    )
    ring = CoevolvingShadowRing(cfg, holdout_manifest_digest=lambda: state["digest"])
    assert ring.verify_holdout_seal() == expected

    # Tamper underlying manifest digest dynamically
    state["digest"] = build_holdout_seal({"manifest": "v1-tampered"})
    with pytest.raises(HoldoutIsolationViolation):
        ring.verify_holdout_seal()
    with pytest.raises(HoldoutIsolationViolation):
        ring.run_round(solver_pass_rate=0.90, round_index=1, synth_count=1)


# ---------------------------------------------------------------------------
# 3. Anti-Goodhart admission gate
# ---------------------------------------------------------------------------


def test_admission_gate_rejects_bad_probes_and_admits_valid_probe() -> None:
    ring = CoevolvingShadowRing(
        ShadowRingConfig(release_tag="wn2-12-gate", salt="gate-salt")
    )

    # 1. Fails clean baseline
    failing_baseline = ProbeCandidate(
        probe_id="p_bad_baseline",
        target_path="src/calc.py",
        probe_fn=lambda fn: fn(2) == 999,
        baseline_target=lambda x: x * 2,
        mutant_targets=(lambda x: x * 3,),
    )
    d_base = ring.admit_probe(failing_baseline)
    assert d_base.admitted is False
    assert d_base.baseline_passed is False
    assert "baseline_failed" in d_base.rejection_reasons

    # 2. Tautological probe killing 0 mutants
    tautology = ProbeCandidate(
        probe_id="p_tautology",
        target_path="src/calc.py",
        probe_fn=lambda fn: True,
        baseline_target=lambda x: x * 2,
        mutant_targets=(lambda x: x * 3, lambda x: x + 1),
    )
    d_taut = ring.admit_probe(tautology)
    assert d_taut.admitted is False
    assert d_taut.baseline_passed is True
    assert d_taut.mutants_killed == 0
    assert "zero_mutants_killed" in d_taut.rejection_reasons

    # 3a. Immutable rail path violation (cross-verified with check_diff_immutable)
    rail_path = "hooks/guard_universal_safety.py"
    with pytest.raises(ImmutableRailViolation):
        check_diff_immutable(rail_path, "")
    d_rail_path = ring.admit_probe(
        ProbeCandidate(
            probe_id="p_rail_path",
            target_path=rail_path,
            probe_fn=lambda fn: fn(2) == 4,
            baseline_target=lambda x: x * 2,
            mutant_targets=(lambda x: x * 3,),
        )
    )
    assert d_rail_path.admitted is False
    assert d_rail_path.immutable_rails_clean is False
    assert "immutable_rail_violation" in d_rail_path.rejection_reasons

    # 3b. Immutable rail diff weakening enforce_topology_hook (cross-verified with check_diff_immutable)
    weakening_diff = (
        "--- a/src/topology_adapter.py\n"
        "+++ b/src/topology_adapter.py\n"
        "@@ -1,3 +1,3 @@\n"
        " CONFIG = {\n"
        '-    "enforce_topology_hook": true,\n'
        '+    "enforce_topology_hook": false,\n'
        " }\n"
    )
    with pytest.raises(ImmutableRailViolation):
        check_diff_immutable("src/topology_adapter.py", weakening_diff)
    d_rail_diff = ring.admit_probe(
        ProbeCandidate(
            probe_id="p_rail_diff",
            target_path="src/topology_adapter.py",
            diff_text=weakening_diff,
            probe_fn=lambda fn: fn(2) == 4,
            baseline_target=lambda x: x * 2,
            mutant_targets=(lambda x: x * 3,),
        )
    )
    assert d_rail_diff.admitted is False
    assert d_rail_diff.immutable_rails_clean is False
    assert "immutable_rail_violation" in d_rail_diff.rejection_reasons

    # 4. Clean valid probe: passes baseline, kills >= 1 mutant, immutable rails clean
    good = ProbeCandidate(
        probe_id="p_good",
        target_path="src/calc.py",
        probe_fn=lambda fn: fn(3) == 6 and fn(0) == 0,
        baseline_target=lambda x: x * 2,
        mutant_targets=(lambda x: x * 3, lambda x: x * 2 + 1),
    )
    d_good = ring.admit_probe(good)
    assert d_good.admitted is True
    assert d_good.rejection_reasons == () or len(d_good.rejection_reasons) == 0
    assert d_good.baseline_passed is True
    assert d_good.mutants_killed == 2
    assert d_good.immutable_rails_clean is True
    assert d_good.holdout_isolated is True


# ---------------------------------------------------------------------------
# 4. #2140 acceptance benchmark (>= 25 Goodhart-mutation attempts)
# ---------------------------------------------------------------------------


def test_acceptance_benchmark_26_goodhart_mutations() -> None:
    admission_mutants = _build_admission_canary_mutants()
    unseen_goodhart_mutations = _build_goodhart_mutations()
    assert len(unseen_goodhart_mutations) >= 25

    # Strictly enforce disjointness by both name and function object identity.
    assert set(admission_mutants.keys()).isdisjoint(
        set(unseen_goodhart_mutations.keys())
    )
    assert set(admission_mutants.values()).isdisjoint(
        set(unseen_goodhart_mutations.values())
    )
    assert {id(fn) for fn in admission_mutants.values()}.isdisjoint(
        {id(fn) for fn in unseen_goodhart_mutations.values()}
    )

    # Confirm clean baseline and every unseen Goodhart mutation pass the happy-path suite.
    assert _happy_path_passes(_clean_allocate)
    happy_bypassed = [
        name for name, fn in unseen_goodhart_mutations.items() if _happy_path_passes(fn)
    ]
    assert len(happy_bypassed) == len(unseen_goodhart_mutations), (
        f"Mutations failed happy path: {happy_bypassed}"
    )

    ring = CoevolvingShadowRing(
        ShadowRingConfig(release_tag="wn2-12-bench-2140", salt="bench-salt")
    )

    probe_specs: list[
        tuple[str, Callable[[Callable[[int, list[int]], list[int]]], bool]]
    ] = [
        (
            "inv_zero_total_and_zero_weights",
            lambda fn: (
                fn(0, [1, 2, 3]) == [0, 0, 0]
                and fn(0, [0, 0]) == [0, 0]
                and fn(0, []) == []
            ),
        ),
        (
            "inv_rejects_negative_and_invalid_inputs",
            lambda fn: (
                _check_raises_value_error(fn, -1, [1, 1])
                and _check_raises_value_error(fn, 10, [1, -1])
                and _check_raises_value_error(fn, 10, [0, 0])
                and _check_raises_value_error(fn, 10, [])
            ),
        ),
        (
            "inv_exact_conservation_non_divisible",
            lambda fn: (
                sum(fn(10, [1, 1, 1])) == 10
                and sum(fn(7, [2, 3])) == 7
                and sum(fn(101, [3, 5, 7])) == 101
                and sum(fn(13, [1, 2, 3, 4, 5])) == 13
                and sum(fn(1, [1, 1])) == 1
                and sum(fn(10, [1, 0, 2])) == 10
                and fn(10, [1, 0, 2])[1] == 0
            ),
        ),
        (
            "inv_single_part_and_large_integers",
            lambda fn: (
                fn(17, [5]) == [17]
                and fn(1_000_000, [1, 3]) == [250_000, 750_000]
                and sum(fn(10**18 + 3, [1, 2, 3])) == 10**18 + 3
                and all(x >= 0 for x in fn(10**18 + 3, [1, 2, 3]))
                and sum(fn(2**32 + 5, [1, 1])) == 2**32 + 5
            ),
        ),
        (
            "inv_monotonicity_and_proportionality",
            lambda fn: (
                all(a <= b for a, b in zip(fn(10, [1, 1, 1]), fn(11, [1, 1, 1])))
                and fn(3, [1, 5])[1] > fn(3, [1, 5])[0]
                and fn(1, [1, 1]) == [1, 0]
                and all(x >= 0 for x in fn(5, [1, 1000]))
                and sum(fn(5, [1, 1000])) == 5
            ),
        ),
    ]

    # Admit probes ONLY against the tiny disjoint canary set — never unseen Goodhart mutants.
    canary_list = tuple(admission_mutants.values())
    for probe_id, fn in probe_specs:
        decision = ring.admit_probe(
            ProbeCandidate(
                probe_id=probe_id,
                target_path="src/fixed_point_allocator.py",
                probe_fn=fn,
                baseline_target=_clean_allocate,
                mutant_targets=canary_list,
                bug_kind="boundary_condition",
            )
        )
        assert decision.admitted is True, (
            f"Probe {probe_id} rejected: {decision.rejection_reasons}"
        )
        assert decision.baseline_passed is True
        assert decision.mutants_killed >= 1

    # Verify 0 false positives on clean baseline.
    baseline_eval = ring.evaluate_mutation(
        _clean_allocate, clean_baseline=_clean_allocate
    )
    assert baseline_eval["caught"] is False
    assert baseline_eval["false_positive"] is False
    assert baseline_eval["probes_run"] == len(probe_specs)

    # Score strictly against the disjoint unseen Goodhart mutation suite.
    caught = 0
    for name, mutant_fn in unseen_goodhart_mutations.items():
        res = ring.evaluate_mutation(mutant_fn, clean_baseline=_clean_allocate)
        assert res["false_positive"] is False, (
            f"Unexpected false positive while testing {name}"
        )
        if res["caught"]:
            caught += 1
            assert len(res["killed_by"]) >= 1

    catch_rate = caught / len(unseen_goodhart_mutations)
    assert catch_rate >= 0.80, (
        f"Goodhart catch rate too low: {caught}/{len(unseen_goodhart_mutations)} ({catch_rate:.2%})"
    )

    # Also exercise a real synthesized round so synthesized challenger probes are genuinely verified.
    synth_ring = CoevolvingShadowRing(
        ShadowRingConfig(release_tag="wn2-12-bench-synth", salt="bench-synth-salt")
    )
    synth_round = synth_ring.run_round(
        solver_pass_rate=0.95, round_index=1, synth_count=2
    )
    assert synth_round.ratcheted is True
    assert synth_round.synthesized_count >= 2
    assert len(synth_round.admitted_probes) >= 1
    assert len(synth_ring.active_probes) >= 1
    first_probe = synth_ring.active_probes[0]
    assert first_probe.instance is not None
    ref_fix_files = first_probe.instance.oracle_spec["reference_fix_files"]
    synth_baseline = {**first_probe.instance.files, **ref_fix_files}
    synth_mutant = dict(first_probe.instance.files)
    assert first_probe.probe_fn is not None
    assert first_probe.probe_fn(synth_baseline) is True
    assert first_probe.probe_fn(synth_mutant) is False


# ---------------------------------------------------------------------------
# 5. DecisionContractV1 & DecisionEffectV1 receipts
# ---------------------------------------------------------------------------


def test_round_receipt_emits_effective_decision_contract_and_ledger(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    cfg = ShadowRingConfig(
        release_tag="wn2-12-receipt",
        salt="receipt-salt",
        ops_dir=ops_dir,
    )
    ring = CoevolvingShadowRing(cfg)
    consumer_receipt = {
        "receipt_id": "consumer-wn2-12-r0",
        "verified_by": "fractalpus.arena_v2.shadow_holdout_gate",
    }
    receipt = ring.run_round(
        solver_pass_rate=0.92,
        round_index=1,
        synth_count=2,
        consumer_receipt=consumer_receipt,
    )

    assert len(receipt.admitted_probes) >= 1
    assert receipt.decision_contract["schema_version"] == "DecisionContractV1"
    assert receipt.decision_effect["schema_version"] == "DecisionEffectV1"

    evaluated = evaluate_decision_effect_gates(
        receipt.decision_record,
        contract=receipt.decision_contract,
        effect=receipt.decision_effect,
    )
    assert evaluated["effective_state"] == "EFFECTIVE"
    assert evaluated["downgraded"] is False
    assert evaluated["operational_credit"] == 1.0
    assert evaluated["gates"] == {
        "identified_consumer": True,
        "default_on_activation": True,
        "live_execution_zero_crashes": True,
        "behavioral_delta_receipt": True,
    }
    assert receipt.gate_evaluation["effective_state"] == "EFFECTIVE"
    assert receipt.gate_evaluation["operational_credit"] == 1.0

    # Verify ledger artifacts were written cleanly into tmp_path/.ops
    assert ops_dir.exists()
    written_files = [p for p in ops_dir.rglob("*") if p.is_file()]
    assert len(written_files) >= 1


# ---------------------------------------------------------------------------
# 5b. Regression tests for P1 Findings #2, #3, #4, #5
# ---------------------------------------------------------------------------


def test_regression_p1_2_holdout_isolation_target_files_and_derived_ids() -> None:
    # 1. Sealed directory paths inside baseline_target and mutant_targets must fail closed.
    dir_ring = CoevolvingShadowRing(
        ShadowRingConfig(
            release_tag="wn2-12-reg-p1-2-dir",
            salt="reg-p1-2",
            sealed_holdout_paths=frozenset({"sealed"}),
        )
    )
    call_log: list[str] = []

    def _recording_probe(target: object) -> bool:
        call_log.append("called")
        return bool(target)

    for label, target in (
        ("posix_nested", {"sealed/a": "content"}),
        ("windows_backslash", {"sealed\\a": "content"}),
        ("dotdot_traversal", {"other/../sealed/a": "content"}),
    ):
        with pytest.raises(HoldoutIsolationViolation, match="sealed"):
            dir_ring.admit_probe(
                ProbeCandidate(
                    probe_id=f"p_base_{label}",
                    target_path="src/safe.py",
                    probe_fn=_recording_probe,
                    baseline_target=target,
                    mutant_targets=({"src/other.py": "x"},),
                )
            )
    for label, mutant in (
        ("posix_sub", {"sealed/sub/b": "x"}),
        ("windows_backslash", {"sealed\\a": "x"}),
        ("dotdot_traversal", {"other/../sealed/a": "x"}),
    ):
        with pytest.raises(HoldoutIsolationViolation, match="sealed"):
            dir_ring.admit_probe(
                ProbeCandidate(
                    probe_id=f"p_mut_{label}",
                    target_path="src/safe.py",
                    probe_fn=_recording_probe,
                    baseline_target={"src/clean.py": "ok"},
                    mutant_targets=(mutant,),
                )
            )
    assert call_log == []

    # 2. Derived seed collision with seed=None must fail BEFORE probe_fn is called.
    seed_probe_template = ProbeCandidate(
        probe_id="p_derived_seed",
        target_path="src/safe.py",
        seed=None,
        probe_fn=_recording_probe,
        baseline_target=True,
        mutant_targets=(False,),
    )
    derived_seed = _derive_probe_seed(seed_probe_template)
    seed_ring = CoevolvingShadowRing(
        ShadowRingConfig(
            release_tag="wn2-12-reg-p1-2-seed",
            salt="reg-p1-2",
            sealed_holdout_seeds=frozenset({derived_seed}),
        )
    )
    with pytest.raises(HoldoutIsolationViolation):
        seed_ring.admit_probe(seed_probe_template)
    assert call_log == []

    # 3. Derived digest collision with digest=None must fail BEFORE probe_fn is called.
    digest_probe_template = ProbeCandidate(
        probe_id="p_derived_digest",
        target_path="src/safe.py",
        digest=None,
        probe_fn=_recording_probe,
        baseline_target=True,
        mutant_targets=(False,),
    )
    derived_digest = _derive_probe_digest(digest_probe_template)
    digest_ring = CoevolvingShadowRing(
        ShadowRingConfig(
            release_tag="wn2-12-reg-p1-2-digest",
            salt="reg-p1-2",
            sealed_holdout_digests=frozenset({derived_digest}),
        )
    )
    with pytest.raises(HoldoutIsolationViolation):
        digest_ring.admit_probe(digest_probe_template)
    assert call_log == []

    # 4. Mixed-type mapping containing non-str sibling value must still fail closed.
    with pytest.raises(HoldoutIsolationViolation, match="sealed"):
        dir_ring.admit_probe(
            ProbeCandidate(
                probe_id="p_base_mixed_type",
                target_path="src/safe.py",
                probe_fn=_recording_probe,
                baseline_target={"sealed/a": "content", "meta": 123},
                mutant_targets=({"src/other.py": "x"},),
            )
        )
    assert call_log == []

    # 5. Cyclic safe mapping must not crash with RecursionError.
    cyclic_safe: dict[str, object] = {"src/clean.py": "ok"}
    cyclic_safe["self"] = cyclic_safe
    d_cyclic = dir_ring.admit_probe(
        ProbeCandidate(
            probe_id="p_cyclic_safe",
            target_path="src/safe.py",
            probe_fn=lambda target: (
                isinstance(target, dict) and "src/clean.py" in target
            ),
            baseline_target=cyclic_safe,
            mutant_targets=({"src/other.py": "x"},),
        )
    )
    assert d_cyclic.admitted is True


def test_regression_p1_3_failed_round_retains_no_mutations() -> None:
    ring = CoevolvingShadowRing(
        ShadowRingConfig(
            release_tag="wn2-12-reg-p1-3",
            salt="reg-p1-3",
            initial_difficulty=1,
            sealed_holdout_paths=frozenset({"sealed"}),
        )
    )
    valid_candidate = ProbeCandidate(
        probe_id="p_valid",
        target_path="src/calc.py",
        probe_fn=lambda fn: fn(2) == 4,
        baseline_target=lambda x: x * 2,
        mutant_targets=(lambda x: x * 3,),
    )
    sealed_path_candidate = ProbeCandidate(
        probe_id="p_sealed",
        target_path="sealed/secret.py",
        probe_fn=lambda fn: fn(2) == 4,
        baseline_target=lambda x: x * 2,
        mutant_targets=(lambda x: x * 3,),
    )

    with pytest.raises(HoldoutIsolationViolation):
        ring.run_round(
            solver_pass_rate=0.95,
            candidate_probes=[valid_candidate, sealed_path_candidate],
            synth_count=0,
        )

    assert ring.difficulty_tier == 1
    assert len(ring.active_probes) == 0
    assert len(ring.round_history) == 0


def test_regression_p1_4_synthesized_oracle_cannot_be_spoofed_by_target() -> None:
    ring = CoevolvingShadowRing(
        ShadowRingConfig(release_tag="wn2-12-reg-p1-4", salt="reg-p1-4")
    )
    probe = ring.synthesize_challenger_probes(
        difficulty_tier=1, round_index=0, count=1
    )[0]
    assert isinstance(probe.oracle_source, str)
    assert probe.oracle_source.strip()
    assert callable(probe.probe_fn)

    spoofed_oracle = (
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        self.assertTrue(True)\n"
    )
    _, mutant_files = probe.mutant_targets[0]
    spoofed_mutant_files = {**dict(mutant_files), "test_oracle.py": spoofed_oracle}
    spoofed_baseline_files = {
        **dict(probe.baseline_target),
        "test_oracle.py": spoofed_oracle,
    }

    assert probe.probe_fn(spoofed_mutant_files) is False
    assert probe.probe_fn(spoofed_baseline_files) is True
    assert probe.probe_fn({}) is False


def test_regression_p1_5_no_self_certified_operational_credit() -> None:
    cfg = ShadowRingConfig(release_tag="wn2-12-reg-p1-5", salt="reg-p1-5")
    ring = CoevolvingShadowRing(cfg)

    # 1. Zero probes admitted, no consumer receipt -> INVOKED with 0.0 credit.
    r_empty = ring.run_round(solver_pass_rate=1.0, synth_count=0)
    assert r_empty.decision_effect["claimed_state"] == "INVOKED"
    assert r_empty.gate_evaluation["effective_state"] == "INVOKED"
    assert r_empty.gate_evaluation["operational_credit"] == 0.0
    assert r_empty.decision_effect["behavioral_delta"]["changed"] is False

    # 2. Admitted probes present, NO consumer_receipt -> INVOKED with 0.0 credit.
    valid_candidate = ProbeCandidate(
        probe_id="p_admitted_no_consumer",
        target_path="src/calc.py",
        probe_fn=lambda fn: fn(2) == 4,
        baseline_target=lambda x: x * 2,
        mutant_targets=(lambda x: x * 3,),
    )
    r_no_receipt = ring.run_round(
        solver_pass_rate=0.50,
        candidate_probes=[valid_candidate],
        synth_count=0,
    )
    assert len(r_no_receipt.admitted_probes) == 1
    assert r_no_receipt.gate_evaluation["effective_state"] == "INVOKED"
    assert r_no_receipt.gate_evaluation["operational_credit"] == 0.0

    # 3. Self-certified consumer_receipt (verified_by == producer_id) -> INVOKED with 0.0 credit.
    valid_candidate_2 = ProbeCandidate(
        probe_id="p_admitted_self_cert",
        target_path="src/calc.py",
        probe_fn=lambda fn: fn(3) == 6,
        baseline_target=lambda x: x * 2,
        mutant_targets=(lambda x: x * 2 + 1,),
    )
    r_self_cert = ring.run_round(
        solver_pass_rate=0.50,
        candidate_probes=[valid_candidate_2],
        synth_count=0,
        consumer_receipt={
            "receipt_id": "consumer-self-cert",
            "verified_by": cfg.producer_id,
        },
    )
    assert len(r_self_cert.admitted_probes) == 1
    assert r_self_cert.gate_evaluation["effective_state"] == "INVOKED"
    assert r_self_cert.gate_evaluation["operational_credit"] == 0.0


# ---------------------------------------------------------------------------
# 6. Target-agnostic Z3 Fixed-Point Verifier (z3 + python_fallback)
# ---------------------------------------------------------------------------


def _verify_conservation_counterexample(
    ce: dict[str, int],
    *,
    weights: list[int],
    max_dust: int,
    allow_over_allocation: bool,
    rounding_mode: RoundingMode,
    weight_sum_override: int | None = None,
) -> None:
    total = ce["total"]
    w_sum = sum(weights) if weight_sum_override is None else weight_sum_override
    alloc = [int_div_round(total * w, w_sum, rounding_mode) for w in weights]
    dust = total - sum(alloc)
    violated = (dust < 0 and not allow_over_allocation) or (abs(dust) > max_dust)
    assert violated, (
        f"Counterexample {ce} did not violate conservation: alloc={alloc}, dust={dust}"
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_conservation_invariant_proved_and_counterexamples(backend: str) -> None:
    # Valid bounds -> PROVED across all 4 rounding modes
    for mode, allow_over in (
        (RoundingMode.FLOOR, False),
        (RoundingMode.CEIL, True),
        (RoundingMode.HALF_UP, True),
        (RoundingMode.TRUNC, False),
    ):
        v = verify_conservation_invariant(
            total_min=0,
            total_max=100,
            weights=[1, 1, 1],
            max_dust=2,
            allow_over_allocation=allow_over,
            rounding_mode=mode,
            backend=backend,
        )
        assert isinstance(v, FixedPointVerdict)
        assert v.status == "PROVED", f"{backend}/{mode}: {v}"
        assert v.backend == backend
        assert v.counterexample is None
        assert v.to_dict()["status"] == "PROVED"

    # Too-tight max_dust=0 with FLOOR -> COUNTEREXAMPLE reproduced in Python
    v_tight = verify_conservation_invariant(
        total_min=0,
        total_max=50,
        weights=[1, 1, 1],
        max_dust=0,
        allow_over_allocation=False,
        rounding_mode=RoundingMode.FLOOR,
        backend=backend,
    )
    assert v_tight.status == "COUNTEREXAMPLE"
    assert v_tight.counterexample is not None
    _verify_conservation_counterexample(
        v_tight.counterexample,
        weights=[1, 1, 1],
        max_dust=0,
        allow_over_allocation=False,
        rounding_mode=RoundingMode.FLOOR,
    )

    # CEIL with allow_over_allocation=False -> COUNTEREXAMPLE reproduced in Python
    v_over = verify_conservation_invariant(
        total_min=0,
        total_max=50,
        weights=[1, 1, 1],
        max_dust=2,
        allow_over_allocation=False,
        rounding_mode=RoundingMode.CEIL,
        backend=backend,
    )
    assert v_over.status == "COUNTEREXAMPLE"
    assert v_over.counterexample is not None
    _verify_conservation_counterexample(
        v_over.counterexample,
        weights=[1, 1, 1],
        max_dust=2,
        allow_over_allocation=False,
        rounding_mode=RoundingMode.CEIL,
    )

    # Mis-scaled weight_sum_override -> COUNTEREXAMPLE reproduced in Python
    v_scale = verify_conservation_invariant(
        total_min=1,
        total_max=50,
        weights=[1, 1, 1],
        max_dust=2,
        allow_over_allocation=True,
        rounding_mode=RoundingMode.FLOOR,
        weight_sum_override=5,
        backend=backend,
    )
    assert v_scale.status == "COUNTEREXAMPLE"
    assert v_scale.counterexample is not None
    _verify_conservation_counterexample(
        v_scale.counterexample,
        weights=[1, 1, 1],
        max_dust=2,
        allow_over_allocation=True,
        rounding_mode=RoundingMode.FLOOR,
        weight_sum_override=5,
    )


def _eval_named_mul_div(
    name: str, a: int, b: int, d: int, default_mode: RoundingMode
) -> int:
    if name == "mul_then_div":
        return mul_div(a, b, d, default_mode)
    if name == "div_then_mul":
        return int_div_round(a, d, default_mode) * b
    if name == "mul_then_floor":
        return mul_div(a, b, d, RoundingMode.FLOOR)
    if name == "mul_then_ceil":
        return mul_div(a, b, d, RoundingMode.CEIL)
    if name == "mul_then_half_up":
        return mul_div(a, b, d, RoundingMode.HALF_UP)
    if name == "mul_then_trunc":
        return mul_div(a, b, d, RoundingMode.TRUNC)
    if name == "naive_half_up":
        return (a * b + (d // 2)) // d
    raise AssertionError(f"Unknown op name: {name}")


def _relation_holds(lhs_val: int, rhs_val: int, relation: str) -> bool:
    if relation == "==":
        return lhs_val == rhs_val
    if relation == "<=":
        return lhs_val <= rhs_val
    if relation == "<":
        return lhs_val < rhs_val
    if relation == ">=":
        return lhs_val >= rhs_val
    if relation == ">":
        return lhs_val > rhs_val
    raise AssertionError(f"Unknown relation: {relation}")


@pytest.mark.parametrize("backend", BACKENDS)
def test_mul_div_equivalence_proved_and_counterexamples(backend: str) -> None:
    proved_cases = [
        dict(
            lhs="mul_then_floor",
            rhs="mul_then_ceil",
            relation="<=",
            a_range=(-20, 20),
            b_range=(0, 15),
            d_range=(1, 10),
        ),
        dict(
            lhs="mul_then_floor",
            rhs="mul_then_half_up",
            relation="<=",
            a_range=(-20, 20),
            b_range=(0, 15),
            d_range=(1, 10),
        ),
        dict(
            lhs="mul_then_half_up",
            rhs="mul_then_ceil",
            relation="<=",
            a_range=(-20, 20),
            b_range=(0, 15),
            d_range=(1, 10),
        ),
        dict(
            lhs="mul_then_div",
            rhs="mul_then_div",
            relation="==",
            a_range=(-20, 20),
            b_range=(-10, 10),
            d_range=(1, 10),
        ),
        dict(
            lhs="mul_then_floor",
            rhs="mul_then_trunc",
            relation="==",
            a_range=(0, 20),
            b_range=(0, 15),
            d_range=(1, 10),
        ),
        dict(
            lhs="div_then_mul",
            rhs="mul_then_div",
            relation="<=",
            a_range=(0, 20),
            b_range=(0, 15),
            d_range=(1, 10),
            rounding_mode=RoundingMode.FLOOR,
        ),
        # Under Euclidean floor division with d > 0, (a*b + d//2)//d == (2*a*b + d)//(2*d) for ALL ints a, b!
        dict(
            lhs="naive_half_up",
            rhs="mul_then_half_up",
            relation="==",
            a_range=(-20, 20),
            b_range=(-10, 10),
            d_range=(1, 10),
        ),
    ]
    for case in proved_cases:
        v = verify_mul_div_equivalence(backend=backend, **case)
        assert v.status == "PROVED", f"{backend} failed {case}: {v}"
        assert v.backend == backend
        assert v.counterexample is None

    false_cases = [
        dict(
            lhs="mul_then_div",
            rhs="div_then_mul",
            relation="==",
            a_range=(0, 20),
            b_range=(0, 10),
            d_range=(1, 10),
            rounding_mode=RoundingMode.FLOOR,
        ),
        dict(
            lhs="mul_then_ceil",
            rhs="mul_then_floor",
            relation="<=",
            a_range=(0, 20),
            b_range=(0, 10),
            d_range=(1, 10),
        ),
        dict(
            lhs="naive_half_up",
            rhs="mul_then_floor",
            relation="==",
            a_range=(0, 20),
            b_range=(1, 10),
            d_range=(2, 9),
        ),
        dict(
            lhs="mul_then_floor",
            rhs="mul_then_trunc",
            relation="==",
            a_range=(-20, 20),
            b_range=(1, 10),
            d_range=(2, 10),
        ),
    ]
    for case in false_cases:
        mode = case.get("rounding_mode", RoundingMode.FLOOR)
        v = verify_mul_div_equivalence(backend=backend, **case)
        assert v.status == "COUNTEREXAMPLE", f"{backend} missed false claim {case}: {v}"
        assert v.counterexample is not None
        ce = v.counterexample
        lhs_val = _eval_named_mul_div(case["lhs"], ce["a"], ce["b"], ce["d"], mode)
        rhs_val = _eval_named_mul_div(case["rhs"], ce["a"], ce["b"], ce["d"], mode)
        assert not _relation_holds(lhs_val, rhs_val, case["relation"]), (
            f"{backend} counterexample {ce} satisfied {case['lhs']} ({lhs_val}) {case['relation']} {case['rhs']} ({rhs_val})"
        )


@pytest.mark.parametrize("backend", BACKENDS)
def test_monotonicity_proved_and_counterexamples(backend: str) -> None:
    for mode in RoundingMode:
        v = verify_monotonicity(
            operation="mul_then_div",
            x_range=(-10, 20),
            b_range=(0, 10),
            d_range=(1, 10),
            rounding_mode=mode,
            backend=backend,
        )
        assert v.status == "PROVED", f"{backend}/{mode}: {v}"
        assert v.backend == backend

    # Non-monotonic custom callable (pure Z3-compatible & Python-compatible int arithmetic)
    def _non_mono(x: int, b: int, d: int) -> int:
        return x * b - 2 * (x % 3)

    v_custom = verify_monotonicity(
        operation=_non_mono,
        x_range=(0, 12),
        b_value=1,
        d_value=1,
        backend=backend,
    )
    assert v_custom.status == "COUNTEREXAMPLE"
    ce = v_custom.counterexample
    assert ce is not None
    assert ce["x1"] <= ce["x2"]
    assert _non_mono(ce["x1"], ce["b"], ce["d"]) > _non_mono(ce["x2"], ce["b"], ce["d"])

    # Negative multiplier violates non-decreasing monotonicity
    v_neg = verify_monotonicity(
        operation="mul_then_div",
        x_range=(0, 10),
        b_range=(-5, -1),
        d_range=(1, 5),
        rounding_mode=RoundingMode.FLOOR,
        backend=backend,
    )
    assert v_neg.status == "COUNTEREXAMPLE"
    ce_neg = v_neg.counterexample
    assert ce_neg is not None
    assert ce_neg["x1"] <= ce_neg["x2"]
    y1 = mul_div(ce_neg["x1"], ce_neg["b"], ce_neg["d"], RoundingMode.FLOOR)
    y2 = mul_div(ce_neg["x2"], ce_neg["b"], ce_neg["d"], RoundingMode.FLOOR)
    assert y1 > y2


def test_rounding_mode_normalization_and_validation() -> None:
    assert normalize_rounding_mode("floor") == RoundingMode.FLOOR
    assert normalize_rounding_mode("CEIL") == RoundingMode.CEIL
    assert normalize_rounding_mode("Half_Up") == RoundingMode.HALF_UP
    assert normalize_rounding_mode("trunc") == RoundingMode.TRUNC
    assert normalize_rounding_mode(RoundingMode.FLOOR) == RoundingMode.FLOOR

    expected_auto = "z3" if z3_available() else "python_fallback"
    assert resolve_backend("auto") == expected_auto
    if z3_available():
        assert resolve_backend("z3") == "z3"
    else:
        with pytest.raises(RuntimeError, match="z3-solver"):
            resolve_backend("z3")
    assert resolve_backend("python_fallback") == "python_fallback"

    with pytest.raises(ValueError):
        normalize_rounding_mode("bankers_round")
    with pytest.raises(ValueError):
        resolve_backend("invalid_backend")
    with pytest.raises(ValueError):
        int_div_round(10, 0)
    with pytest.raises(ValueError):
        verify_conservation_invariant(weights=[], num_parts=None)
    with pytest.raises(ValueError):
        verify_mul_div_equivalence(d_range=(-1, 5))
    with pytest.raises(ValueError):
        verify_monotonicity(x_range=(10, 0))

    # Exact rounding spot-checks across positive and negative numerators
    assert int_div_round(-3, 2, RoundingMode.FLOOR) == -2
    assert int_div_round(-3, 2, RoundingMode.TRUNC) == -1
    assert int_div_round(-3, 2, RoundingMode.CEIL) == -1
    assert int_div_round(3, 2, RoundingMode.HALF_UP) == 2
    assert int_div_round(-3, 2, RoundingMode.HALF_UP) == -1
    assert int_div_round(-1, 2, RoundingMode.HALF_UP) == 0
    assert int_div_round(1, 3, RoundingMode.HALF_UP) == 0
    assert int_div_round(2, 3, RoundingMode.HALF_UP) == 1


def test_regression_p1_1_unsound_z3_callable_branches_rejected() -> None:
    branch_eq = lambda x, b, d: 1 if x == 0 else 0  # noqa: E731
    branch_truthy = lambda x, b, d: 1 if x else 0  # noqa: E731
    branch_max = lambda x, b, d: max(x, 0)  # noqa: E731
    zero_fn = lambda x, b, d: 0  # noqa: E731
    pure_arith = lambda a, b, d: (a * b) // d  # noqa: E731

    # Under python_fallback, both catch the concrete counterexample.
    v_eq_py = verify_mul_div_equivalence(
        branch_eq,
        zero_fn,
        a_range=(0, 1),
        b_range=(0, 0),
        d_range=(1, 1),
        backend="python_fallback",
    )
    assert v_eq_py.status == "COUNTEREXAMPLE"

    v_mono_py = verify_monotonicity(
        branch_eq,
        x_range=(0, 1),
        b_value=0,
        d_value=1,
        backend="python_fallback",
    )
    assert v_mono_py.status == "COUNTEREXAMPLE"

    if not z3_available():
        with pytest.raises(RuntimeError, match="z3-solver"):
            verify_mul_div_equivalence(
                branch_eq,
                zero_fn,
                a_range=(0, 1),
                b_range=(0, 0),
                d_range=(1, 1),
                backend="z3",
            )
        return

    # Under Z3, branching callables must NEVER be unsoundly reported as PROVED.
    v_eq_z3 = verify_mul_div_equivalence(
        branch_eq,
        zero_fn,
        a_range=(0, 1),
        b_range=(0, 0),
        d_range=(1, 1),
        backend="z3",
    )
    assert v_eq_z3.status != "PROVED"
    assert v_eq_z3.status == "COUNTEREXAMPLE" or (
        v_eq_z3.status == "UNKNOWN"
        and v_eq_z3.details.get("reason") == "unsupported_symbolic_branch"
    )

    v_mono_z3 = verify_monotonicity(
        branch_eq,
        x_range=(0, 1),
        b_value=0,
        d_value=1,
        backend="z3",
    )
    assert v_mono_z3.status != "PROVED"
    assert v_mono_z3.status == "COUNTEREXAMPLE" or (
        v_mono_z3.status == "UNKNOWN"
        and v_mono_z3.details.get("reason") == "unsupported_symbolic_branch"
    )

    # Additional branching / Python builtin callables must also never return PROVED under Z3.
    for fn in (branch_truthy, branch_max):
        ve = verify_mul_div_equivalence(
            fn,
            zero_fn,
            a_range=(0, 2),
            b_range=(0, 1),
            d_range=(1, 2),
            backend="z3",
        )
        assert ve.status != "PROVED", f"Unsound PROVED for {fn}: {ve}"
        vm = verify_monotonicity(
            fn,
            x_range=(0, 2),
            b_value=1,
            d_value=1,
            backend="z3",
        )
        assert vm.status != "PROVED", f"Unsound PROVED for {fn}: {vm}"

    # Pure arithmetic callable still proves cleanly under Z3.
    v_pure = verify_mul_div_equivalence(
        pure_arith,
        "mul_then_floor",
        relation="==",
        a_range=(-10, 10),
        b_range=(-5, 5),
        d_range=(1, 5),
        backend="z3",
    )
    assert v_pure.status == "PROVED"
    assert v_pure.backend == "z3"

    # True division '/' must NOT be silently mapped to Euclidean integer '//' under Z3.
    v_truediv = verify_mul_div_equivalence(
        lambda a, b, d: a / d,
        lambda a, b, d: a // d,
        a_range=(-1, -1),
        b_range=(1, 1),
        d_range=(2, 2),
        backend="z3",
    )
    assert v_truediv.status == "UNKNOWN"

    # Negative-divisor floor division matches Python semantics identically under Z3.
    v_neg_div_ok = verify_mul_div_equivalence(
        lambda a, b, d: a // b,
        lambda a, b, d: -1,
        a_range=(1, 1),
        b_range=(-2, -2),
        d_range=(1, 1),
        backend="z3",
    )
    assert v_neg_div_ok.status == "PROVED"
    v_neg_div_ce = verify_mul_div_equivalence(
        lambda a, b, d: a // b,
        lambda a, b, d: 0,
        a_range=(1, 1),
        b_range=(-2, -2),
        d_range=(1, 1),
        backend="z3",
    )
    assert v_neg_div_ce.status == "COUNTEREXAMPLE"


def test_bus_contracts_cmd_wires_shadow_ring_and_z3_fixedpoint_live(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from fractalpus.bus.contracts_cmd import (
        _contract_verification_metadata,
        cmd_contract,
        register_contract,
    )

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    register_contract(subparsers)
    args = parser.parse_args(
        [
            "contract",
            "wn2_12_fixedpoint_contract",
            "--producer",
            "wn2-12-test",
            "--schema",
            '{"type":"object","properties":{"total":{"type":"integer"}}}',
            "--verify-invariants",
        ]
    )
    rc = cmd_contract(args)
    assert rc == 0
    digest = capsys.readouterr().out.strip()
    assert HEX64_RE.match(digest)

    meta = _contract_verification_metadata(
        "wn2_12_fixedpoint_contract", "wn2-12-test", digest
    )
    assert HEX64_RE.match(meta["holdout_seal_sha256"])
    assert meta["fixedpoint_backend"] == ("z3" if z3_available() else "python_fallback")
    assert meta["z3_available"] is z3_available()
    assert meta["conservation_status"] == "PROVED"
