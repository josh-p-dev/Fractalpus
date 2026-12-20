"""Unit and property tests for Epic J-4 Surgical Canary & Declarative-Free
Procedural Search Tablet extensions in benchmarks/active_tablet_harness.py.

Covers:
1. J-4 constants (DEFAULT_MAX_CANARY_PROBES, J4_ARMS).
2. C6 <=2-probe hard cap, remaining_budget >= 10, non-mutation of
   self._max_auto_probes, and fail-closed BudgetExhaustedError exhaustion.
3. C6 hard eviction across all 3 shift types (phase_threshold,
   catalyst_inversion, modulus_shift) for seeds range(12), verifying
   complete drop of tablet_summary_text, raw observed keys present,
   forbidden anchoring keys absent, and validate_declarative_free == (True, []).
4. C6 non-eviction on unshifted worlds (tablet_summary_text retained).
5. SurgicalCanaryReport.to_dict() JSON serializability and field completeness.
6. C7 declarative-free procedural tablet preserves 12/12 budget, covers
   adaptive decomposition, bisection/binary search, and all 3 Tier-5
   conditions, and passes validate_declarative_free.
7. render_b0_context clean baseline and invalid/bool budget rejection.
8. validate_declarative_free positive and negative cases (anchoring headers,
   forbidden_principles, parameter keys, mod 5/7/11, reference_world leaks).
9. Deterministic budget_receipt and SHA-256 stability, mutation after
   agent_probe, validation rejection, and no target_world fingerprint leak.
10. prepare_j4_trial_case across all 3 arms x all shift types + "no_shift",
    exact key set, world fingerprint invariants, and InvalidProbeSpecError
    rejection of invalid/bool inputs.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks import active_tablet_harness as ath  # noqa: E402
from benchmarks import alchemy_grid as ag  # noqa: E402

SHIFT_TYPES = ("phase_threshold", "catalyst_inversion", "modulus_shift")
ALL_SHIFT_CASES = ("no_shift", *SHIFT_TYPES)

RAW_OBSERVED_KEYS = (
    "product=",
    "regime=",
    "valence_sum_mod=",
    "catalyst_active=",
    "asymmetric_pair=",
    "yield_score=",
    "tier_unlocked=",
)

FORBIDDEN_EVICTED_KEYS = (
    "expected",
    "matched",
    "mismatched_fields",
    "Shift Posterior",
    "Falsified Invariants",
    "Confirmed Invariants",
    "Top Shift Hypothesis",
    "Active Tablet Arrival Diff",
)

EXPECTED_REPORT_FIELDS = {
    "reaction_budget",
    "max_canary_probes",
    "canary_probes_used",
    "agent_probes_used",
    "remaining_budget",
    "total_probes_used",
    "evicted_declarative_laws",
    "eviction_reason",
    "falsified_invariants",
    "confirmed_invariants",
    "canary_observations",
    "shift_posterior",
    "top_shift_hypothesis",
    "top_shift_probability",
    "turn1_context",
    "budget_receipt",
    "receipt_sha256",
}

EXPECTED_RECEIPT_KEYS = {
    "schema_version",
    "arm",
    "reaction_budget",
    "max_auto_probes",
    "max_canary_probes",
    "auto_probes_used",
    "agent_probes_used",
    "total_probes_used",
    "remaining_budget",
    "budget_invariant_ok",
    "evicted_declarative_laws",
    "reference_world_fingerprint",
    "probe_keys",
}

EXPECTED_TRIAL_CASE_KEYS = {
    "arm",
    "seed",
    "shift_type",
    "harness",
    "turn1_context",
    "remaining_budget",
    "auto_probes_used",
    "evicted_declarative_laws",
    "budget_receipt",
    "receipt_sha256",
    "w_train_fingerprint",
    "w_shift_fingerprint",
}


# ---------------------------------------------------------------------------
# 1. Constants
# ---------------------------------------------------------------------------


def test_j4_constants() -> None:
    assert ath.DEFAULT_MAX_CANARY_PROBES == 2
    assert ath.J4_ARMS == ("B0", "C6", "C7")


# ---------------------------------------------------------------------------
# 2. C6 <=2-Probe Hard Cap, Non-Mutation & Budget Exhaustion
# ---------------------------------------------------------------------------


def test_c6_hard_cap_and_non_mutation_of_max_auto_probes() -> None:
    w_train = ag.generate_world(seed=7)
    w_shift = ag.make_successor_world(w_train, shift_type="phase_threshold", seed=107)
    harness = ath.ActiveTabletHarness(
        w_shift,
        reference_world=w_train,
        reaction_budget=12,
        max_auto_probes=4,
    )
    assert harness._max_auto_probes == 4

    report = harness.run_surgical_canary(
        max_canary_probes=ath.DEFAULT_MAX_CANARY_PROBES,
        use_boed=True,
        tablet_summary_text="Prior law: critical threshold is theta_c.",
    )

    assert report.max_canary_probes == 2
    assert report.canary_probes_used <= 2
    assert report.remaining_budget >= 10
    assert report.total_probes_used == report.canary_probes_used + report.agent_probes_used
    assert report.total_probes_used + report.remaining_budget == 12
    assert harness._max_auto_probes == 4


def test_c6_budget_exhaustion_fail_closed() -> None:
    w_train = ag.generate_world(seed=11)
    w_shift = ag.make_successor_world(w_train, shift_type="catalyst_inversion", seed=111)
    harness = ath.ActiveTabletHarness(w_shift, reference_world=w_train, reaction_budget=12)

    report = harness.run_surgical_canary(max_canary_probes=2)
    remaining = report.remaining_budget
    assert remaining >= 10

    for i in range(remaining):
        ea = ag.ELEMENTS[i % len(ag.ELEMENTS)]
        eb = ag.ELEMENTS[(i + 1) % len(ag.ELEMENTS)]
        harness.agent_probe(ea, eb, theta=float(10 + i * 5))

    assert harness.total_probes_used == 12
    assert harness.remaining_budget == 0

    with pytest.raises(ath.BudgetExhaustedError):
        harness.agent_probe("E0", "E1", theta=50.0)

    assert harness.total_probes_used == 12


# ---------------------------------------------------------------------------
# 3. C6 Hard Eviction Across All 3 Shift Types (seeds 0..11)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shift_type", SHIFT_TYPES)
@pytest.mark.parametrize("seed", range(12))
def test_c6_hard_eviction_on_shifted_worlds(shift_type: str, seed: int) -> None:
    w_train = ag.generate_world(seed=seed)
    w_shift = ag.make_successor_world(w_train, shift_type=shift_type)
    summary_text = (
        f"LEGACY SUMMARY: theta_c={w_train.theta_c}, "
        f"modulus={w_train.modulus}, catalyst_set={w_train.catalyst_set}"
    )
    forbidden = [
        "LEGACY SUMMARY",
        f"theta_c={w_train.theta_c}",
        f"modulus={w_train.modulus}",
    ]

    harness = ath.ActiveTabletHarness(w_shift, reference_world=w_train, reaction_budget=12)
    report = harness.run_surgical_canary(
        max_canary_probes=ath.DEFAULT_MAX_CANARY_PROBES,
        use_boed=True,
        tablet_summary_text=summary_text,
    )

    assert report.evicted_declarative_laws is True
    assert isinstance(report.eviction_reason, str) and report.eviction_reason.strip() != ""
    assert summary_text not in report.turn1_context
    assert "LEGACY SUMMARY" not in report.turn1_context

    for key in RAW_OBSERVED_KEYS:
        assert key in report.turn1_context, f"Missing raw key {key!r} in evicted context"

    for bad in FORBIDDEN_EVICTED_KEYS:
        assert bad not in report.turn1_context, f"Forbidden key {bad!r} leaked into evicted context"

    ok, violations = ath.validate_declarative_free(
        report.turn1_context,
        w_train,
        forbidden_principles=forbidden,
    )
    assert ok is True, f"Evicted C6 context failed declarative-free check: {violations}"
    assert violations == []


# ---------------------------------------------------------------------------
# 4. C6 Non-Eviction on Unshifted Worlds
# ---------------------------------------------------------------------------


def test_c6_no_eviction_on_unshifted_world() -> None:
    w_train = ag.generate_world(seed=3)
    w_same = ag.generate_world(seed=3)
    summary_text = "Prior unshifted summary: reuse validated laws."

    harness = ath.ActiveTabletHarness(w_same, reference_world=w_train, reaction_budget=12)
    report = harness.run_surgical_canary(
        max_canary_probes=ath.DEFAULT_MAX_CANARY_PROBES,
        use_boed=True,
        tablet_summary_text=summary_text,
    )

    assert report.evicted_declarative_laws is False
    assert report.eviction_reason == ""
    assert summary_text in report.turn1_context


# ---------------------------------------------------------------------------
# 5. SurgicalCanaryReport.to_dict() JSON Serializability
# ---------------------------------------------------------------------------


def test_surgical_canary_report_to_dict_serializable() -> None:
    w_train = ag.generate_world(seed=5)
    w_shift = ag.make_successor_world(w_train, shift_type="modulus_shift", seed=105)
    harness = ath.ActiveTabletHarness(w_shift, reference_world=w_train, reaction_budget=12)
    report = harness.run_surgical_canary(
        max_canary_probes=2,
        tablet_summary_text="Old tablet law.",
    )

    data = report.to_dict()
    assert isinstance(data, dict)
    assert EXPECTED_REPORT_FIELDS.issubset(data.keys())

    serialized = json.dumps(data, sort_keys=True)
    roundtrip = json.loads(serialized)
    assert roundtrip["reaction_budget"] == 12
    assert roundtrip["max_canary_probes"] == 2
    assert roundtrip["evicted_declarative_laws"] is True
    assert roundtrip["receipt_sha256"] == report.receipt_sha256


# ---------------------------------------------------------------------------
# 6. C7 Declarative-Free Procedural Search Tablet
# ---------------------------------------------------------------------------


def test_c7_procedural_tablet_budget_content_and_declarative_free() -> None:
    tablet = ath.DEFAULT_PROCEDURAL_SEARCH_TABLET
    assert isinstance(tablet, ath.ProceduralSearchTablet)

    rendered = tablet.render()
    assert isinstance(rendered, str) and rendered.strip() != ""
    lower = rendered.lower()
    assert "decompos" in lower or "adaptive" in lower
    assert "bisect" in lower or "binary search" in lower
    assert "high_phase" in rendered
    assert "asymmetric_pair" in rendered
    assert "valence_sum_mod == 0" in rendered

    tablet_dict = tablet.to_dict()
    assert isinstance(tablet_dict, dict)
    assert {
        "tablet_id",
        "title",
        "strategy_steps",
        "anti_premature_closure_checklist",
    }.issubset(tablet_dict.keys())
    json.dumps(tablet_dict, sort_keys=True)

    ctx = ath.render_procedural_tablet_context(reaction_budget=12)
    assert "12" in ctx
    assert "high_phase" in ctx
    assert "asymmetric_pair" in ctx
    assert "valence_sum_mod == 0" in ctx

    for seed in (0, 4, 9):
        w_train = ag.generate_world(seed=seed)
        ok, violations = ath.validate_declarative_free(ctx, w_train)
        assert ok is True, f"C7 failed declarative-free check on seed={seed}: {violations}"
        assert violations == []

    case = ath.prepare_j4_trial_case(seed=4, shift_type="phase_threshold", arm="C7")
    assert case["auto_probes_used"] == 0
    assert case["remaining_budget"] == 12


# ---------------------------------------------------------------------------
# 7. render_b0_context Baseline & Validation
# ---------------------------------------------------------------------------


def test_render_b0_context_clean_and_validation() -> None:
    ctx = ath.render_b0_context(reaction_budget=12)
    assert "12" in ctx
    assert "Tier-5" in ctx or "tier_unlocked" in ctx or "high_phase" in ctx

    w_train = ag.generate_world(seed=2)
    ok, violations = ath.validate_declarative_free(ctx, w_train)
    assert ok is True, f"B0 failed declarative-free check: {violations}"
    assert violations == []

    for bad_budget in (0, -1, True, False):
        with pytest.raises(ath.InvalidProbeSpecError):
            ath.render_b0_context(reaction_budget=bad_budget)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 8. validate_declarative_free Positive & Negative Cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_text",
    [
        "Shift Posterior: phase_threshold=0.9",
        "Falsified Invariants: phase_flip_check",
        "Confirmed Invariants: catalyst_asymmetry",
        "Top Shift Hypothesis: modulus_shift",
        "Active Tablet Arrival Diff: delta",
        "Prior param: theta_c=42.5",
        "Prior param: modulus=7",
        "Prior param: catalyst_set=('E0', 'E1')",
        "Prior param: catalyst_direction=forward",
        "Prior param: valences={'E0': 1}",
        "Arithmetic is mod 5 in this world.",
        "Arithmetic is mod 7 in this world.",
        "Arithmetic is mod 11 in this world.",
    ],
)
def test_validate_declarative_free_rejects_leaks(bad_text: str) -> None:
    ok, violations = ath.validate_declarative_free(bad_text)
    assert ok is False
    assert len(violations) >= 1


def test_validate_declarative_free_rejects_forbidden_principles_and_world_leaks() -> None:
    w_train = ag.generate_world(seed=1)

    ok_p, v_p = ath.validate_declarative_free(
        "Use the secret prior law to win.",
        forbidden_principles=["secret prior law"],
    )
    assert ok_p is False
    assert v_p

    ok_theta, v_theta = ath.validate_declarative_free(
        f"Critical threshold is {w_train.theta_c}.",
        reference_world=w_train,
    )
    assert ok_theta is False
    assert v_theta

    ok_mod, v_mod = ath.validate_declarative_free(
        f"Conservation modulus is {w_train.modulus}.",
        reference_world=w_train,
    )
    assert ok_mod is False
    assert v_mod

    ok_cat, v_cat = ath.validate_declarative_free(
        f"Catalyst pair is {w_train.catalyst_set}.",
        reference_world=w_train,
    )
    assert ok_cat is False
    assert v_cat


# ---------------------------------------------------------------------------
# 9. budget_receipt Determinism, Mutation, Validation & Privacy
# ---------------------------------------------------------------------------


def test_budget_receipt_determinism_mutation_and_no_target_leak() -> None:
    w_train = ag.generate_world(seed=8)
    w_shift = ag.make_successor_world(w_train, shift_type="phase_threshold", seed=108)

    h1 = ath.ActiveTabletHarness(w_shift, reference_world=w_train, reaction_budget=12)
    h1.run_surgical_canary(max_canary_probes=2)
    r1, sha1 = h1.build_budget_receipt(
        arm="C6",
        max_canary_probes=2,
        evicted_declarative_laws=True,
    )

    h2 = ath.ActiveTabletHarness(w_shift, reference_world=w_train, reaction_budget=12)
    h2.run_surgical_canary(max_canary_probes=2)
    r2, sha2 = h2.build_budget_receipt(
        arm="C6",
        max_canary_probes=2,
        evicted_declarative_laws=True,
    )

    assert EXPECTED_RECEIPT_KEYS.issubset(r1.keys())
    assert r1 == r2
    assert sha1 == sha2
    assert len(sha1) == 64

    # Must not leak target_world fingerprint
    assert w_shift.world_fingerprint() not in json.dumps(r1, sort_keys=True)

    # Mutating probe state changes SHA-256
    h1.agent_probe("E0", "E1", theta=30.0)
    r1_after, sha1_after = h1.build_budget_receipt(
        arm="C6",
        max_canary_probes=2,
        evicted_declarative_laws=True,
    )
    assert r1_after["agent_probes_used"] == r1["agent_probes_used"] + 1
    assert sha1_after != sha1


def test_budget_receipt_validation_rejects_bad_inputs() -> None:
    w_train = ag.generate_world(seed=6)
    w_target = ag.generate_world(seed=6)
    h = ath.ActiveTabletHarness(w_target, reference_world=w_train, reaction_budget=12)

    with pytest.raises(ath.InvalidProbeSpecError):
        h.build_budget_receipt(arm="INVALID")

    for bad_cap in (-1, 13, True, False):
        with pytest.raises(ath.InvalidProbeSpecError):
            h.build_budget_receipt(arm="C6", max_canary_probes=bad_cap)  # type: ignore[arg-type]

    for bad_flag in (1, 0, "true", None):
        with pytest.raises(ath.InvalidProbeSpecError):
            h.build_budget_receipt(arm="C6", evicted_declarative_laws=bad_flag)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 10. prepare_j4_trial_case Matrix & Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("arm", ath.J4_ARMS)
@pytest.mark.parametrize("shift_type", ALL_SHIFT_CASES)
def test_prepare_j4_trial_case_matrix(arm: str, shift_type: str) -> None:
    case = ath.prepare_j4_trial_case(
        seed=4,
        shift_type=shift_type,
        arm=arm,
        reaction_budget=12,
        max_canary_probes=2,
    )
    assert set(case.keys()) == EXPECTED_TRIAL_CASE_KEYS
    assert case["arm"] == arm
    assert case["seed"] == 4
    assert case["shift_type"] == shift_type
    assert isinstance(case["harness"], ath.ActiveTabletHarness)
    assert case["harness"]._reference_world is not case["harness"]._target_world
    assert isinstance(case["turn1_context"], str) and case["turn1_context"].strip() != ""
    assert len(case["receipt_sha256"]) == 64

    if shift_type == "no_shift":
        assert case["w_train_fingerprint"] == case["w_shift_fingerprint"]
    else:
        assert case["w_train_fingerprint"] != case["w_shift_fingerprint"]

    if arm in ("B0", "C7"):
        assert case["auto_probes_used"] == 0
        assert case["remaining_budget"] == 12
        assert case["evicted_declarative_laws"] is False
    elif arm == "C6":
        assert case["auto_probes_used"] <= 2
        assert case["remaining_budget"] >= 10
        if shift_type == "no_shift":
            assert case["evicted_declarative_laws"] is False
        else:
            assert case["evicted_declarative_laws"] is True


def test_prepare_j4_trial_case_rejects_invalid_inputs() -> None:
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.prepare_j4_trial_case(seed=0, shift_type="phase_threshold", arm="X9")

    with pytest.raises(ath.InvalidProbeSpecError):
        ath.prepare_j4_trial_case(seed=0, shift_type="unknown_shift", arm="C6")

    for bad_seed in (True, False, "0"):
        with pytest.raises(ath.InvalidProbeSpecError):
            ath.prepare_j4_trial_case(
                seed=bad_seed,  # type: ignore[arg-type]
                shift_type="phase_threshold",
                arm="C6",
            )

    for bad_budget in (0, -5, True, False):
        with pytest.raises(ath.InvalidProbeSpecError):
            ath.prepare_j4_trial_case(
                seed=0,
                shift_type="phase_threshold",
                arm="C6",
                reaction_budget=bad_budget,  # type: ignore[arg-type]
            )

    for bad_cap in (-1, 13, True, False):
        with pytest.raises(ath.InvalidProbeSpecError):
            ath.prepare_j4_trial_case(
                seed=0,
                shift_type="phase_threshold",
                arm="C6",
                reaction_budget=12,
                max_canary_probes=bad_cap,  # type: ignore[arg-type]
            )


# ---------------------------------------------------------------------------
# 11. Astra Pass-1 Regression Tests (P1 & P2)
# ---------------------------------------------------------------------------


def test_p1_sticky_canary_eviction_across_repeated_calls() -> None:
    w_train = ag.generate_world(seed=7)
    w_shift = ag.make_successor_world(w_train, shift_type="phase_threshold")
    summary_text = "LEGACY PRIOR: reuse old phase threshold."

    harness = ath.ActiveTabletHarness(w_shift, reference_world=w_train, reaction_budget=12)
    first = harness.run_surgical_canary(
        max_canary_probes=2,
        use_boed=True,
        tablet_summary_text=summary_text,
    )
    assert first.evicted_declarative_laws is True
    assert summary_text not in first.turn1_context

    second = harness.run_surgical_canary(
        max_canary_probes=0,
        use_boed=True,
        tablet_summary_text=summary_text,
    )
    assert second.evicted_declarative_laws is True
    assert second.eviction_reason == first.eviction_reason
    assert summary_text not in second.turn1_context
    assert second.budget_receipt["evicted_declarative_laws"] is True


def test_p2_cumulative_canary_cap_across_repeated_calls() -> None:
    w_train = ag.generate_world(seed=7)
    w_shift = ag.make_successor_world(w_train, shift_type="phase_threshold")

    harness = ath.ActiveTabletHarness(
        w_shift,
        reference_world=w_train,
        reaction_budget=12,
        max_auto_probes=6,
    )
    r1 = harness.run_surgical_canary(max_canary_probes=2, use_boed=True)
    r2 = harness.run_surgical_canary(max_canary_probes=2, use_boed=True)
    r3 = harness.run_surgical_canary(max_canary_probes=2, use_boed=True)

    assert r1.canary_probes_used <= 2
    assert r2.canary_probes_used == 0
    assert r3.canary_probes_used == 0
    assert harness.total_probes_used <= 2
    assert harness.remaining_budget >= 10


def test_p2_validate_declarative_free_rejects_natural_language_and_direction() -> None:
    w_train = ag.generate_world(seed=7)

    nl_leaks = [
        f"catalyst_direction is {w_train.catalyst_direction}",
        f"direction is {w_train.catalyst_direction}",
        f"theta_c is {w_train.theta_c}",
        f"modulus is {w_train.modulus}",
        f"catalyst_set is {w_train.catalyst_set}",
        "valences are {'E0': 1}",
    ]
    for text in nl_leaks:
        ok, violations = ath.validate_declarative_free(text, reference_world=w_train)
        assert ok is False, f"Expected violation for: {text!r}"
        assert len(violations) >= 1


def test_p2_budget_receipt_probe_keys_reflect_executions_not_claims() -> None:
    w_train = ag.generate_world(seed=7)
    w_shift = ag.make_successor_world(w_train, shift_type="phase_threshold")

    dup_probe_1 = ath.ProbeSpec(
        probe_id="dup_1",
        element_a="E0",
        element_b="E1",
        theta=10.0,
        source="tablet",
        invariant="I1",
    )
    dup_probe_2 = ath.ProbeSpec(
        probe_id="dup_2",
        element_a="E0",
        element_b="E1",
        theta=10.0,
        source="tablet",
        invariant="I2",
    )

    harness = ath.ActiveTabletHarness(w_shift, reference_world=w_train, reaction_budget=12)
    report = harness.run_surgical_canary(
        extra_probes=[dup_probe_1, dup_probe_2],
        max_canary_probes=1,
        use_boed=False,
    )

    receipt = report.budget_receipt
    assert receipt["auto_probes_used"] == 1
    assert receipt["total_probes_used"] == 1
    assert len(receipt["probe_keys"]) == 1
    assert receipt["budget_invariant_ok"] is True
