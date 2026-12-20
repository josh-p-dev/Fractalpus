"""Unit and property tests for benchmarks/active_tablet_harness.py.

Covers:
1. Strict Honesty Ladder budget accounting and fail-closed validation.
2. Exact falsification diff detection across all three shift types
   (phase_threshold, catalyst_inversion, modulus_shift) vs unshifted W_train.
3. BOEDProbeSelector (Lindley EIG in bits, deterministic ranking, exclusion,
   smoothed Bayesian posterior updates, entropy).
4. extract_probes_from_tablet for standalone, bundle-wrapped, and artifacts
   envelopes across react, sweep_phase, check_commutativity, and
   measure_conservation micro-DSL ops.
5. Clean integration with real AlchemyWorld (generate_world / make_successor_world).
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks import active_tablet_harness as ath  # noqa: E402
from benchmarks import alchemy_grid as ag  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic Schema-v1.0 Tablet Fixtures (Zero Local Paths)
# ---------------------------------------------------------------------------


def _make_tablet(
    artifact_id: str,
    probe_dsl: dict[str, Any],
    *,
    principle: str = "Synthetic invariant probe for unit testing.",
    kind: str = "executable_probe",
    token_cost: int = 24,
) -> dict[str, Any]:
    return ag.build_tablet(
        artifact_id=artifact_id,
        kind=kind,
        principle=principle,
        probe_dsl=probe_dsl,
        confidence_bounds=(0.1, 0.9),
        token_cost=token_cost,
    )


def _sample_phase_tablet(w_train: ag.AlchemyWorld) -> dict[str, Any]:
    low = max(0.0, round(w_train.theta_c - 8.0, 2))
    high = min(100.0, round(w_train.theta_c + 8.0, 2))
    return _make_tablet(
        "tab-phase-001",
        {
            "ops": [
                {
                    "op": "sweep_phase",
                    "element_a": "E0",
                    "element_b": "E1",
                    "theta_min": low,
                    "theta_max": high,
                    "steps": 3,
                    "save_as": "sw",
                },
                {
                    "op": "assert_regime_flip",
                    "target": "$sw",
                    "label": "phase_flip_check",
                },
            ]
        },
        principle="Phase regime transitions across theta_c.",
    )


def _sample_catalyst_tablet(w_train: ag.AlchemyWorld) -> dict[str, Any]:
    cat = w_train.catalyst_set[0]
    other = next(el for el in ag.ELEMENTS if el != cat)
    return _make_tablet(
        "tab-cat-001",
        {
            "ops": [
                {
                    "op": "check_commutativity",
                    "element_a": cat,
                    "element_b": other,
                    "theta": 25.0,
                    "save_as": "comm",
                },
                {
                    "op": "assert_neq",
                    "left": "$comm.ab_product",
                    "right": "$comm.ba_product",
                    "label": "catalyst_asymmetry",
                },
            ]
        },
        principle="Catalyst pairs are non-commutative under swap.",
    )


def _sample_conservation_tablet() -> dict[str, Any]:
    return _make_tablet(
        "tab-cons-001",
        {
            "ops": [
                {
                    "op": "measure_conservation",
                    "pairs": [["E0", "E1"], ["E2", "E3"]],
                    "candidate_moduli": [5, 7, 11],
                    "save_as": "cons",
                },
                {
                    "op": "assert_eq",
                    "left": "$cons.conserved",
                    "right": True,
                    "label": "valence_conservation",
                },
            ]
        },
        principle="Valence sum is conserved modulo world modulus.",
    )


def _sample_react_tablet() -> dict[str, Any]:
    return _make_tablet(
        "tab-react-001",
        {
            "ops": [
                {
                    "op": "react",
                    "element_a": "E4",
                    "element_b": "E5",
                    "theta": 50.0,
                    "save_as": "rx",
                },
            ]
        },
        principle="Single deterministic reaction spot check.",
    )


# ---------------------------------------------------------------------------
# 1. Public API, Errors, and ProbeSpec Validation
# ---------------------------------------------------------------------------


def test_error_hierarchy_and_aliases() -> None:
    assert issubclass(ath.BudgetExhaustedError, ath.ActiveTabletError)
    assert issubclass(ath.InvalidProbeSpecError, ath.ActiveTabletError)
    assert ath.TabletProbe is ath.ProbeSpec
    assert ath.DEFAULT_REACTION_BUDGET == 12
    assert ath.DEFAULT_MAX_AUTO_PROBES == 6
    assert set(ath.SHIFT_HYPOTHESES) == {
        "no_shift",
        "phase_threshold",
        "catalyst_inversion",
        "modulus_shift",
    }


def test_probe_spec_validation_and_serialization() -> None:
    spec = ath.ProbeSpec(
        probe_id="p-1",
        element_a="E0",
        element_b="E1",
        theta=42.5,
        invariant="I1",
        source="tablet",
        label="check_i1",
    )
    assert spec.reaction_key() == ("E0", "E1", 42.5)
    payload = spec.to_dict()
    assert payload["probe_id"] == "p-1"
    assert payload["element_a"] == "E0"
    assert payload["element_b"] == "E1"
    assert payload["theta"] == 42.5
    assert json.dumps(payload)

    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ProbeSpec("bad-el", "E99", "E1", 10.0)
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ProbeSpec("bad-el-b", "E0", "X1", 10.0)
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ProbeSpec("bad-theta-low", "E0", "E1", -0.1)
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ProbeSpec("bad-theta-high", "E0", "E1", 100.1)
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ProbeSpec("bad-theta-nan", "E0", "E1", float("nan"))
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ProbeSpec("bad-theta-inf", "E0", "E1", float("inf"))
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ProbeSpec("bad-theta-bool", "E0", "E1", True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Strict Honesty Ladder Budget Accounting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reaction_budget", "max_auto_probes"),
    [
        (0, 0),
        (-1, 0),
        (10, -1),
        (5, 6),
        (True, 0),
        (5, False),
        (5, True),
    ],
)
def test_harness_rejects_invalid_budget_params(
    reaction_budget: Any, max_auto_probes: Any
) -> None:
    w_ref = ag.generate_world(seed=101)
    w_target = ag.generate_world(seed=101)
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ActiveTabletHarness(
            w_target,
            reference_world=w_ref,
            reaction_budget=reaction_budget,
            max_auto_probes=max_auto_probes,
        )


def test_budget_accounting_invariant_and_exhaustion() -> None:
    w_train = ag.generate_world(seed=202)
    w_shift = ag.make_successor_world(w_train, shift_type="phase_threshold")
    harness = ath.ActiveTabletHarness(
        w_shift,
        reference_world=w_train,
        reaction_budget=8,
        max_auto_probes=5,
    )
    assert harness.reaction_budget == 8
    assert harness.max_auto_probes == 5
    assert harness.auto_probes_used == 0
    assert harness.agent_probes_used == 0
    assert harness.total_probes_used == 0
    assert harness.remaining_budget == 8

    report = harness.run_arrival_probes(
        tablets=[
            _sample_phase_tablet(w_train),
            _sample_catalyst_tablet(w_train),
            _sample_conservation_tablet(),
        ],
        use_boed=True,
    )
    assert report.auto_probes_used == harness.auto_probes_used
    assert report.auto_probes_used <= 5
    assert report.agent_probes_used == 0
    assert report.total_probes_used == report.auto_probes_used + report.agent_probes_used
    assert report.remaining_budget == report.reaction_budget - report.total_probes_used
    assert len(harness.probe_log) == harness.total_probes_used

    # Spend the exact remaining budget with agent probes
    remaining = harness.remaining_budget
    for idx in range(remaining):
        res = harness.agent_probe("E0", "E2", float(10 + idx), label=f"agent_{idx}")
        assert "product" in res
        assert harness.auto_probes_used + harness.agent_probes_used == harness.total_probes_used
        assert harness.total_probes_used <= harness.reaction_budget
        assert harness.remaining_budget == harness.reaction_budget - harness.total_probes_used

    assert harness.remaining_budget == 0
    assert harness.total_probes_used == harness.reaction_budget
    assert len(harness.probe_log) == harness.reaction_budget

    # Next probe past budget MUST fail closed with BudgetExhaustedError
    with pytest.raises(ath.BudgetExhaustedError):
        harness.agent_probe("E1", "E3", 50.0, label="over_budget")

    assert harness.total_probes_used == harness.reaction_budget
    assert harness.remaining_budget == 0


def test_max_auto_probes_zero_leaves_full_budget_for_agent() -> None:
    w_ref = ag.generate_world(seed=303)
    w_target = ag.generate_world(seed=303)
    harness = ath.ActiveTabletHarness(
        w_target,
        reference_world=w_ref,
        reaction_budget=4,
        max_auto_probes=0,
    )
    report = harness.run_arrival_probes(
        tablets=[_sample_phase_tablet(w_ref), _sample_conservation_tablet()],
        use_boed=True,
    )
    assert report.auto_probes_used == 0
    assert report.agent_probes_used == 0
    assert report.total_probes_used == 0
    assert report.remaining_budget == 4
    assert harness.auto_probes_used == 0
    assert harness.remaining_budget == 4

    for idx in range(4):
        harness.agent_probe("E0", "E1", float(idx * 20), label=f"manual_{idx}")

    assert harness.agent_probes_used == 4
    assert harness.total_probes_used == 4
    assert harness.remaining_budget == 0
    with pytest.raises(ath.BudgetExhaustedError):
        harness.agent_probe("E0", "E1", 90.0)


# ---------------------------------------------------------------------------
# 3. Falsification Diff Across All Three Shift Types vs Unshifted Baseline
# ---------------------------------------------------------------------------


def test_unshifted_world_confirms_invariants_and_favors_no_shift() -> None:
    w_ref = ag.generate_world(seed=404)
    w_target = ag.generate_world(seed=404)
    harness = ath.ActiveTabletHarness(
        w_target,
        reference_world=w_ref,
        reaction_budget=12,
        max_auto_probes=6,
    )
    report = harness.run_arrival_probes(
        tablets=[
            _sample_phase_tablet(w_ref),
            _sample_catalyst_tablet(w_ref),
            _sample_conservation_tablet(),
        ],
        use_boed=True,
    )
    diff = report.falsification_diff
    assert diff.falsified_invariants == []
    assert len(diff.confirmed_invariants) >= 1
    assert all(obs.matched is not False for obs in diff.probe_observations)

    posterior = diff.shift_posterior
    assert math.isclose(sum(posterior.values()), 1.0, rel_tol=1e-6, abs_tol=1e-6)
    assert diff.top_shift_hypothesis == "no_shift"
    assert posterior["no_shift"] > max(
        posterior[h] for h in ("phase_threshold", "catalyst_inversion", "modulus_shift")
    )
    assert math.isclose(diff.top_shift_probability, posterior["no_shift"], rel_tol=1e-6)

    md = diff.render_turn1_context()
    assert isinstance(md, str) and len(md.strip()) > 0
    assert "no_shift" in md
    assert "CONFIRMED" in md or "confirmed" in md.lower()
    assert json.dumps(diff.to_dict())
    assert json.dumps(report.to_dict())


@pytest.mark.parametrize(
    "shift_type",
    ["phase_threshold", "catalyst_inversion", "modulus_shift"],
)
def test_shifted_worlds_flagged_and_identified(shift_type: str) -> None:
    w_train = ag.generate_world(seed=505)
    w_shift = ag.make_successor_world(w_train, shift_type=shift_type)
    harness = ath.ActiveTabletHarness(
        w_shift,
        reference_world=w_train,
        reaction_budget=12,
        max_auto_probes=6,
    )
    report = harness.run_arrival_probes(
        tablets=[
            _sample_phase_tablet(w_train),
            _sample_catalyst_tablet(w_train),
            _sample_conservation_tablet(),
        ],
        use_boed=True,
    )
    diff = report.falsification_diff

    assert len(diff.probe_observations) == report.auto_probes_used
    assert any(not obs.matched for obs in diff.probe_observations), (
        f"Expected at least one falsified probe observation for shift_type={shift_type}"
    )
    assert len(diff.falsified_invariants) >= 1

    posterior = diff.shift_posterior
    assert set(posterior.keys()) == set(ath.SHIFT_HYPOTHESES)
    assert math.isclose(sum(posterior.values()), 1.0, rel_tol=1e-6, abs_tol=1e-6)
    assert posterior[shift_type] > posterior["no_shift"], (
        f"Expected posterior[{shift_type}]={posterior[shift_type]:.4f} > "
        f"posterior['no_shift']={posterior['no_shift']:.4f}"
    )

    md = diff.render_turn1_context()
    assert isinstance(md, str) and len(md.strip()) > 0
    assert shift_type in md
    assert "FALSIFIED" in md or "falsified" in md.lower()
    assert report.turn1_context == md


# ---------------------------------------------------------------------------
# 4. BOEDProbeSelector & Entropy
# ---------------------------------------------------------------------------


def test_posterior_entropy_bits_properties() -> None:
    uniform = {h: 0.25 for h in ath.SHIFT_HYPOTHESES}
    assert math.isclose(ath.posterior_entropy_bits(uniform), 2.0, abs_tol=1e-9)

    certain = {"no_shift": 1.0, "phase_threshold": 0.0}
    assert math.isclose(ath.posterior_entropy_bits(certain), 0.0, abs_tol=1e-9)

    assert math.isclose(ath.posterior_entropy_bits({}), 0.0, abs_tol=1e-9)


def test_boed_eig_zero_for_constant_hypotheses_and_positive_for_discriminating() -> None:
    w_train = ag.generate_world(seed=606)

    # Identical candidate worlds -> every probe must have EIG == 0.0
    const_selector = ath.BOEDProbeSelector(
        w_train,
        candidate_worlds={"h1": w_train, "h2": w_train},
    )
    probe = ath.ProbeSpec("p0", "E0", "E1", 50.0, invariant="I1")
    eig_zero = const_selector.compute_eig_bits(probe)
    assert math.isfinite(eig_zero)
    assert math.isclose(eig_zero, 0.0, abs_tol=1e-9)

    # Real shifted candidate worlds -> discriminating probes have EIG > 0.0
    selector = ath.BOEDProbeSelector(w_train)
    pool = selector.default_candidate_probes()
    assert len(pool) >= 3

    ranked = selector.rank_probes(pool)
    assert len(ranked) == len(pool)
    eigs = [eig for _, eig in ranked]
    assert all(math.isfinite(e) and e >= 0.0 for e in eigs)
    assert eigs == sorted(eigs, reverse=True)
    assert eigs[0] > 0.0

    # Deterministic tie-breaking / ordering across repeated calls
    ranked_repeat = selector.rank_probes(pool)
    assert [(p.probe_id, e) for p, e in ranked] == [(p.probe_id, e) for p, e in ranked_repeat]

    # Exclusion behavior
    top_probe, _ = ranked[0]
    next_pick = selector.select_next_probe(pool, exclude_keys={top_probe.reaction_key()})
    assert next_pick is not None
    assert next_pick[0].reaction_key() != top_probe.reaction_key()

    all_keys = {p.reaction_key() for p in pool}
    assert selector.select_next_probe(pool, exclude_keys=all_keys) is None


def test_boed_update_posterior_normalizes_and_favors_match() -> None:
    w_train = ag.generate_world(seed=707)
    w_cat = ag.make_successor_world(w_train, shift_type="catalyst_inversion")
    selector = ath.BOEDProbeSelector(w_train)
    cat = w_train.catalyst_set[0]
    other = next(el for el in ag.ELEMENTS if el != cat)
    probe = ath.ProbeSpec("cat-probe", cat, other, 25.0, invariant="I2")

    obs_cat = w_cat.react(cat, other, 25.0)
    post = selector.update_posterior(probe, obs_cat)
    assert set(post.keys()) == set(ath.SHIFT_HYPOTHESES)
    assert math.isclose(sum(post.values()), 1.0, rel_tol=1e-9, abs_tol=1e-9)
    assert post["catalyst_inversion"] > post["no_shift"]


# ---------------------------------------------------------------------------
# 5. extract_probes_from_tablet
# ---------------------------------------------------------------------------


def test_extract_probes_standalone_and_all_supported_ops() -> None:
    w_train = ag.generate_world(seed=808)

    p_react = ath.extract_probes_from_tablet(_sample_react_tablet())
    assert len(p_react) == 1
    assert p_react[0].element_a == "E4"
    assert p_react[0].element_b == "E5"
    assert math.isclose(p_react[0].theta, 50.0)

    p_sweep = ath.extract_probes_from_tablet(_sample_phase_tablet(w_train))
    assert len(p_sweep) == 3
    thetas = [p.theta for p in p_sweep]
    assert thetas == sorted(thetas)

    p_comm = ath.extract_probes_from_tablet(_sample_catalyst_tablet(w_train))
    assert len(p_comm) == 2
    assert p_comm[0].element_a == p_comm[1].element_b
    assert p_comm[0].element_b == p_comm[1].element_a

    p_cons = ath.extract_probes_from_tablet(_sample_conservation_tablet())
    assert len(p_cons) == 2
    assert {(p.element_a, p.element_b) for p in p_cons} == {("E0", "E1"), ("E2", "E3")}


def test_extract_probes_bundle_wrapper_and_max_probes_cap() -> None:
    w_train = ag.generate_world(seed=909)
    bundle = {
        "bundle": {
            "artifacts": [
                _sample_phase_tablet(w_train),
                _sample_catalyst_tablet(w_train),
                _sample_conservation_tablet(),
            ]
        }
    }
    all_probes = ath.extract_probes_from_tablet(bundle)
    assert len(all_probes) == 7

    capped = ath.extract_probes_from_tablet(bundle, max_probes=3)
    assert len(capped) == 3

    artifacts_env = {"artifacts": [_sample_react_tablet(), _sample_conservation_tablet()]}
    env_probes = ath.extract_probes_from_tablet(artifacts_env)
    assert len(env_probes) == 3

    bad_dsl = {"probe_dsl": {"ops": [{"op": "nonexistent_op"}]}}
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.extract_probes_from_tablet(bad_dsl)


# ---------------------------------------------------------------------------
# 6. Multi-Seed Integration Check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [11, 22, 33])
def test_multi_seed_harness_integration(seed: int) -> None:
    w_train = ag.generate_world(seed=seed)
    w_mod = ag.make_successor_world(w_train, shift_type="modulus_shift")
    harness = ath.ActiveTabletHarness(
        w_mod,
        reference_world=w_train,
        reaction_budget=10,
        max_auto_probes=6,
    )
    report = harness.run_arrival_probes(use_boed=True)
    assert report.auto_probes_used > 0
    assert report.auto_probes_used <= 6
    assert report.remaining_budget == 10 - report.auto_probes_used
    assert math.isclose(sum(report.falsification_diff.shift_posterior.values()), 1.0, abs_tol=1e-6)
    assert len(report.turn1_context.strip()) > 0


# ---------------------------------------------------------------------------
# 7. P1 Regression Tests
# ---------------------------------------------------------------------------


class _SpyWorld:
    """Thin proxy counting react() calls without mutating AlchemyWorld."""

    def __init__(self, inner: ag.AlchemyWorld) -> None:
        self._inner = inner
        self.call_count = 0

    def react(self, element_a: str, element_b: str, theta: float) -> dict[str, Any]:
        self.call_count += 1
        return self._inner.react(element_a, element_b, theta)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_p1_no_hidden_target_world_leakage() -> None:
    w_ref = ag.generate_world(seed=1001)
    w_target = ag.make_successor_world(w_ref, shift_type="phase_threshold")

    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ActiveTabletHarness(w_target)  # type: ignore[call-arg]

    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ActiveTabletHarness(w_target, reference_world=w_target)

    bad_selector = ath.BOEDProbeSelector(
        w_ref,
        candidate_worlds={"no_shift": w_ref, "leak": w_target},
    )
    with pytest.raises(ath.InvalidProbeSpecError):
        ath.ActiveTabletHarness(
            w_target,
            reference_world=w_ref,
            boed_selector=bad_selector,
        )

    spy = _SpyWorld(w_target)
    harness = ath.ActiveTabletHarness(
        spy,  # type: ignore[arg-type]
        reference_world=w_ref,
        reaction_budget=6,
        max_auto_probes=3,
    )
    report = harness.run_arrival_probes(
        tablets=[
            _sample_phase_tablet(w_ref),
            _sample_catalyst_tablet(w_ref),
            _sample_conservation_tablet(),
        ],
        use_boed=True,
    )
    assert spy.call_count == report.auto_probes_used

    harness.agent_probe("E0", "E2", 33.0, label="spy_agent")
    assert spy.call_count == harness.total_probes_used


def test_p1_repeated_arrival_respects_max_auto_probes() -> None:
    w_ref = ag.generate_world(seed=1002)
    w_target = ag.make_successor_world(w_ref, shift_type="modulus_shift")
    spy = _SpyWorld(w_target)
    harness = ath.ActiveTabletHarness(
        spy,  # type: ignore[arg-type]
        reference_world=w_ref,
        reaction_budget=6,
        max_auto_probes=2,
    )
    tablets = [
        _sample_phase_tablet(w_ref),
        _sample_catalyst_tablet(w_ref),
        _sample_conservation_tablet(),
    ]
    report1 = harness.run_arrival_probes(tablets=tablets, use_boed=True)
    report2 = harness.run_arrival_probes(tablets=tablets, use_boed=True)

    assert report1.auto_probes_used == 2
    assert report2.auto_probes_used <= 2
    assert report2.auto_probes_used == 2
    assert spy.call_count == 2


def test_p1_single_direction_cannot_falsely_confirm_commutativity() -> None:
    w_ref = ag.generate_world(seed=1003)
    w_target = ag.generate_world(seed=1003)
    cat = w_ref.catalyst_set[0]
    other = next(el for el in ag.ELEMENTS if el != cat)
    assert cat != other

    tablet = _make_tablet(
        "tab-comm-single",
        {
            "ops": [
                {
                    "op": "check_commutativity",
                    "element_a": cat,
                    "element_b": other,
                    "theta": 25.0,
                    "save_as": "comm",
                }
            ]
        },
        principle="Asymmetric catalyst pair commutativity check.",
    )
    harness = ath.ActiveTabletHarness(
        w_target,
        reference_world=w_ref,
        reaction_budget=1,
        max_auto_probes=1,
    )
    report = harness.run_arrival_probes(tablets=[tablet], use_boed=False)

    assert report.auto_probes_used == 1
    assert len(report.falsification_diff.probe_observations) == 1
    obs = report.falsification_diff.probe_observations[0]
    assert obs.invariant == "I2"
    assert obs.status == "INCONCLUSIVE"
    assert obs.matched is None
    assert "I2" not in report.falsification_diff.confirmed_invariants


def test_p1_conflicting_claims_on_same_reaction_all_evaluated() -> None:
    w_ref = ag.generate_world(seed=1004)
    w_target = ag.generate_world(seed=1004)
    spy = _SpyWorld(w_target)

    ref_outcome = w_ref.react("E0", "E1", 50.0)
    matching_outcome = dict(ref_outcome)
    conflicting_outcome = dict(ref_outcome)
    conflicting_outcome["product"] = f"NOT_{ref_outcome.get('product')}"

    claim_i1 = ath.ProbeSpec(
        probe_id="claim-i1-match",
        element_a="E0",
        element_b="E1",
        theta=50.0,
        invariant="I1",
        expected_outcome=matching_outcome,
        source="tablet",
        label="matching_claim",
    )
    claim_i3 = ath.ProbeSpec(
        probe_id="claim-i3-conflict",
        element_a="E0",
        element_b="E1",
        theta=50.0,
        invariant="I3",
        expected_outcome=conflicting_outcome,
        source="tablet",
        label="conflicting_claim",
    )

    harness = ath.ActiveTabletHarness(
        spy,  # type: ignore[arg-type]
        reference_world=w_ref,
        reaction_budget=4,
        max_auto_probes=1,
    )
    report = harness.run_arrival_probes(
        extra_probes=[claim_i1, claim_i3],
        use_boed=False,
    )

    assert spy.call_count == 1
    assert report.auto_probes_used == 1

    observations = report.falsification_diff.probe_observations
    by_inv = {obs.invariant: obs for obs in observations}
    assert "I1" in by_inv
    assert "I3" in by_inv
    assert by_inv["I3"].status == "FALSIFIED"
    assert by_inv["I3"].matched is False
    assert "I3" in report.falsification_diff.falsified_invariants
