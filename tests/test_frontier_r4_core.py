"""Behavioral tests for fractalpus.map_elites.psychometric_persona_space."""

from __future__ import annotations

import itertools
import random
import re

import pytest

from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.map_elites.archive import DESCRIPTOR_AXES
from fractalpus.map_elites.psychometric_persona_space import (
    BIG_FIVE_AXES,
    CANONICAL_BUILDER_ID,
    CANONICAL_ECHO_CHAMBER_ID,
    CANONICAL_SKEPTIC_ID,
    CONSUMER_ID,
    ORGAN_ID,
    PERSONA_COUNT,
    RECEIPT_SCHEMA_VERSION,
    DyadObservation,
    DynamicChemistryScorer,
    LivePersonaBAIRacer,
    PersonaDyad,
    PersonaRaceReceiptV1,
    PersonaVertex,
    all_32_personas,
    decode_persona,
    encode_persona,
    hamming_distance,
    persona_from_bitmask,
    persona_to_bitmask,
    run_persona_bai_race,
    run_self_verification,
    score_persona_dyad,
    verify_32_persona_bijection,
)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# 1. Complete 32-persona bijection
# ---------------------------------------------------------------------------


def test_all_32_personas_ordered_and_complete() -> None:
    personas = all_32_personas()
    assert len(personas) == PERSONA_COUNT == 32
    assert [p.index for p in personas] == list(range(32))
    assert len({p.persona_id for p in personas}) == 32
    assert len({p.slug for p in personas}) == 32
    assert all(isinstance(p, PersonaVertex) for p in personas)


def test_verify_32_persona_bijection_report() -> None:
    report = verify_32_persona_bijection()
    assert report["ok"] is True
    assert report["count"] == 32
    assert report["unique_ids"] == 32
    assert report["unique_slugs"] == 32
    assert report["unique_masks"] == 32
    assert report["canonical_skeptic_id"] == CANONICAL_SKEPTIC_ID == "O+C+E+A-N-"


def test_full_hypercube_round_trips() -> None:
    for bits in itertools.product((False, True), repeat=5):
        o, c, e, a, n = bits
        v = encode_persona(O=o, C=c, E=e, A=a, N=n)
        expected_mask = (int(o) << 4) | (int(c) << 3) | (int(e) << 2) | (int(a) << 1) | int(n)
        assert v.index == expected_mask
        assert (v.O, v.C, v.E, v.A, v.N) == bits
        assert persona_to_bitmask(v) == expected_mask
        assert persona_from_bitmask(expected_mask) == v
        assert decode_persona(v) == v
        assert decode_persona(v.index) == v
        assert decode_persona(v.persona_id) == v
        assert decode_persona(v.slug) == v
        assert persona_to_bitmask(v.persona_id) == expected_mask
        assert persona_to_bitmask(v.index) == expected_mask
        traits = v.traits_dict()
        assert tuple(traits.keys()) == BIG_FIVE_AXES
        reconstructed_id = "".join(f"{ax}{traits[ax]}" for ax in BIG_FIVE_AXES)
        assert reconstructed_id == v.persona_id


def test_decode_persona_accepts_permutations_whitespace_and_case() -> None:
    expected = decode_persona(CANONICAL_SKEPTIC_ID)
    variants = [
        "O+C+E+A-N-",
        "E+ A- C+ N- O+",
        "E+A-C+N-O+",
        "o+ c+ e+ a- n-",
        "  n-   e+  o+  a-  c+  ",
        expected.slug,
        expected.slug.upper(),
        expected.index,
        expected,
    ]
    for variant in variants:
        assert decode_persona(variant) == expected, f"failed to decode {variant!r}"


@pytest.mark.parametrize(
    "bad_input",
    [
        True,
        False,
        -1,
        32,
        999,
        "",
        "   ",
        "O+C+E+A-",  # missing N
        "O+C+E+A-N-O-",  # duplicate O
        "O+O+E+A-N-",  # duplicate O replacing C
        "O+C+E+A-X-",  # unknown axis X
        "garbage_token",
        "O+C+E+A-N?",
    ],
)
def test_decode_persona_rejects_invalid_inputs(bad_input: object) -> None:
    with pytest.raises((ValueError, TypeError)):
        decode_persona(bad_input)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_mask", [True, False, -1, 32, 100])
def test_persona_from_bitmask_rejects_invalid_masks(bad_mask: int) -> None:
    with pytest.raises((ValueError, TypeError)):
        persona_from_bitmask(bad_mask)


def test_hamming_distance_metric_axioms() -> None:
    personas = all_32_personas()
    # Identity and opposite extremes
    for p in personas:
        assert hamming_distance(p, p) == 0
        opposite = persona_from_bitmask(p.index ^ 0b11111)
        assert hamming_distance(p, opposite) == 5
        assert hamming_distance(p.persona_id, opposite.persona_id) == 5

    # Symmetry and triangle inequality over a deterministic subset
    sample = personas[::4]  # 8 vertices spread across hypercube
    for a in sample:
        for b in sample:
            dab = hamming_distance(a, b)
            assert dab == hamming_distance(b, a)
            for c in sample:
                assert hamming_distance(a, c) <= dab + hamming_distance(b, c)


def test_canonical_skeptic_uniquely_maximizes_antagonistic_score() -> None:
    personas = all_32_personas()
    skeptic = decode_persona(CANONICAL_SKEPTIC_ID)
    assert skeptic.antagonistic_verifier_score == pytest.approx(1.0)
    assert skeptic.archetype == "makino_sakai_antagonistic_skeptic"
    others = [p for p in personas if p.persona_id != CANONICAL_SKEPTIC_ID]
    assert len(others) == 31
    for p in others:
        assert 0.0 <= p.antagonistic_verifier_score < 1.0


def test_builder_eligible_matches_conscientiousness() -> None:
    personas = all_32_personas()
    eligible = [p for p in personas if p.builder_eligible]
    assert len(eligible) == 16
    for p in personas:
        assert p.builder_eligible is p.C


# ---------------------------------------------------------------------------
# 2. Exhaustive C+ x O+C+E+A-N- vs A+ x A+ echo-chamber invariant
# ---------------------------------------------------------------------------


def test_exhaustive_c_plus_vs_echo_chamber_invariant() -> None:
    scorer = DynamicChemistryScorer()
    personas = all_32_personas()
    skeptic = decode_persona(CANONICAL_SKEPTIC_ID)
    c_plus_builders = [p for p in personas if p.C]
    a_plus_vertices = [p for p in personas if p.A]
    assert len(c_plus_builders) == 16
    assert len(a_plus_vertices) == 16

    # Precompute all 256 A+ x A+ echo-chamber scores
    echo_scores = [
        scorer.score_dyad(b, v, task_family="adversarial_defect_review")
        for b in a_plus_vertices
        for v in a_plus_vertices
    ]
    assert len(echo_scores) == 256
    assert all(s.is_echo_chamber for s in echo_scores)
    max_echo_structural = max(s.structural_chemistry for s in echo_scores)
    max_echo_composite = max(s.composite_score for s in echo_scores)
    min_echo_penalty = min(s.echo_chamber_penalty for s in echo_scores)
    assert min_echo_penalty > 0.0

    # Every C+ x O+C+E+A-N- dyad strictly dominates ALL A+ x A+ echo-chamber dyads
    for builder in c_plus_builders:
        good = scorer.score_dyad(builder, skeptic, task_family="adversarial_defect_review")
        assert not good.is_echo_chamber
        assert good.is_makino_sakai_verifier
        assert good.echo_chamber_penalty == 0.0
        assert good.echo_chamber_penalty < min_echo_penalty
        assert good.structural_chemistry > max_echo_structural
        assert good.composite_score > max_echo_composite


# ---------------------------------------------------------------------------
# 3. Dynamic extensible task_family posteriors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_family", ["", "   ", "\t\n"])
def test_empty_task_family_rejected(bad_family: str) -> None:
    scorer = DynamicChemistryScorer()
    with pytest.raises(ValueError):
        scorer.score_dyad(CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family=bad_family)
    with pytest.raises(ValueError):
        scorer.get_posterior(CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family=bad_family)
    with pytest.raises(ValueError):
        scorer.record_observation(
            CANONICAL_BUILDER_ID,
            CANONICAL_SKEPTIC_ID,
            DyadObservation(task_family=bad_family, defect_present=True, verifier_rejected=True),
        )


def test_dynamic_task_families_and_posterior_updates() -> None:
    scorer = DynamicChemistryScorer()
    fam_a = "quantum_compiler_pass"
    fam_b = "biomedical_triage_v7"

    # Prior baseline before observations
    prior = scorer.get_posterior(CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family=fam_a)
    assert prior.observations == 0
    assert prior.defect_trials == 0
    assert prior.clean_trials == 0

    # Record defect catch
    p1 = scorer.record_observation(
        CANONICAL_BUILDER_ID,
        CANONICAL_SKEPTIC_ID,
        DyadObservation(task_family=fam_a, defect_present=True, verifier_rejected=True),
    )
    assert p1.observations == 1
    assert p1.defect_trials == 1
    assert p1.clean_trials == 0
    assert p1.catch_alpha == prior.catch_alpha + 1.0
    assert p1.false_accept_beta == prior.false_accept_beta + 1.0
    assert p1.posterior_catch_rate > prior.posterior_catch_rate
    assert p1.posterior_false_accept_rate < prior.posterior_false_accept_rate

    # Record false accept
    p2 = scorer.record_observation(
        CANONICAL_ECHO_CHAMBER_ID,
        CANONICAL_ECHO_CHAMBER_ID,
        DyadObservation(task_family=fam_b, defect_present=True, verifier_rejected=False),
    )
    assert p2.defect_trials == 1
    assert p2.false_accept_alpha > prior.false_accept_alpha
    assert p2.catch_beta > prior.catch_beta
    assert p2.posterior_false_accept_rate > prior.posterior_false_accept_rate

    # Record clean false alarm
    p3 = scorer.record_observation(
        CANONICAL_BUILDER_ID,
        CANONICAL_SKEPTIC_ID,
        DyadObservation(task_family=fam_a, defect_present=False, verifier_rejected=True),
    )
    assert p3.clean_trials == 1
    assert p3.false_alarm_alpha > prior.false_alarm_alpha
    assert p3.posterior_false_alarm_rate > prior.posterior_false_alarm_rate

    families = scorer.list_task_families()
    assert fam_a in families
    assert fam_b in families

    # Empirical score is populated after observations
    scored = scorer.score_dyad(CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family=fam_a)
    assert scored.empirical_score is not None


def test_scorer_serialization_round_trip() -> None:
    scorer = DynamicChemistryScorer()
    for _ in range(3):
        scorer.record_observation(
            CANONICAL_BUILDER_ID,
            CANONICAL_SKEPTIC_ID,
            DyadObservation(task_family="distributed_consensus_v3", defect_present=True, verifier_rejected=True),
        )
    scorer.record_observation(
        CANONICAL_ECHO_CHAMBER_ID,
        CANONICAL_ECHO_CHAMBER_ID,
        DyadObservation(task_family="distributed_consensus_v3", defect_present=True, verifier_rejected=False),
    )

    payload = scorer.to_dict()
    restored = DynamicChemistryScorer.from_dict(payload)
    assert restored.list_task_families() == scorer.list_task_families()

    for b, v in [
        (CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID),
        (CANONICAL_ECHO_CHAMBER_ID, CANONICAL_ECHO_CHAMBER_ID),
    ]:
        p_orig = scorer.get_posterior(b, v, task_family="distributed_consensus_v3")
        p_rest = restored.get_posterior(b, v, task_family="distributed_consensus_v3")
        assert p_rest.to_dict() == p_orig.to_dict()

        s_orig = scorer.score_dyad(b, v, task_family="distributed_consensus_v3")
        s_rest = restored.score_dyad(b, v, task_family="distributed_consensus_v3")
        assert s_rest.to_dict() == s_orig.to_dict()


def test_behavioral_descriptor_matches_map_elites_axes() -> None:
    scorer = DynamicChemistryScorer()
    score = scorer.score_dyad(CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family="general")
    desc = scorer.to_behavioral_descriptor(score)
    assert tuple(desc.keys()) == DESCRIPTOR_AXES or set(DESCRIPTOR_AXES).issubset(desc.keys())
    for axis in DESCRIPTOR_AXES:
        val = desc[axis]
        assert isinstance(val, (int, float))
        assert 0.0 <= float(val) <= 1.0


def test_score_persona_dyad_and_rank_dyads() -> None:
    direct = score_persona_dyad(CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family="ranking_check")
    echo = score_persona_dyad(CANONICAL_ECHO_CHAMBER_ID, CANONICAL_ECHO_CHAMBER_ID, task_family="ranking_check")
    assert direct.composite_score > echo.composite_score

    scorer = DynamicChemistryScorer()
    ranked = scorer.rank_dyads(
        [
            (CANONICAL_ECHO_CHAMBER_ID, CANONICAL_ECHO_CHAMBER_ID),
            (CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID),
        ],
        task_family="ranking_check",
    )
    assert len(ranked) == 2
    assert ranked[0].dyad.builder.persona_id == CANONICAL_BUILDER_ID
    assert ranked[0].dyad.verifier.persona_id == CANONICAL_SKEPTIC_ID
    assert ranked[0].composite_score >= ranked[1].composite_score


# ---------------------------------------------------------------------------
# 4. Live Persona BAI Racing
# ---------------------------------------------------------------------------


def test_race_deterministic_reproducibility_and_receipt_hash() -> None:
    r1 = run_persona_bai_race(seed=1337, max_rounds=60, task_family="adversarial_defect_review")
    r2 = run_persona_bai_race(seed=1337, max_rounds=60, task_family="adversarial_defect_review")
    assert isinstance(r1, PersonaRaceReceiptV1)
    assert r1.schema_version == RECEIPT_SCHEMA_VERSION
    assert _HEX64_RE.match(r1.receipt_hash)
    assert r1.receipt_hash == r2.receipt_hash
    assert r1.winner_dyad_id == r2.winner_dyad_id
    assert r1.rounds_completed == r2.rounds_completed


def test_race_eliminates_sycophants_and_promotes_makino_sakai_dyad() -> None:
    receipt = run_persona_bai_race(seed=42, max_rounds=80, task_family="adversarial_defect_review")
    assert receipt.promoted is True
    assert receipt.winner_dyad_id is not None
    assert receipt.winner_dyad_id.endswith(f"->{CANONICAL_SKEPTIC_ID}")
    assert isinstance(receipt.winner_overlay, dict) and len(receipt.winner_overlay) > 0
    assert len(receipt.eliminated_sycophantic_dyads) >= 1
    assert receipt.fail_closed_reason is None

    statuses = {a.dyad_id: a.status for a in receipt.arms}
    assert statuses[receipt.winner_dyad_id] == "PROMOTED"
    for syc_id in receipt.eliminated_sycophantic_dyads:
        assert statuses[syc_id] == "SYCOPHANTIC_ELIMINATED"


def test_race_eliminates_dominated_non_sycophantic_arm() -> None:
    strong_b = decode_persona(CANONICAL_BUILDER_ID)
    strong_v = decode_persona(CANONICAL_SKEPTIC_ID)
    weak_b = decode_persona("O-C+E-A-N+")
    weak_v = decode_persona("O-C-E-A-N+")
    strong_dyad = PersonaDyad(builder=strong_b, verifier=strong_v, dyad_id=f"{strong_b.persona_id}->{strong_v.persona_id}")
    weak_dyad = PersonaDyad(builder=weak_b, verifier=weak_v, dyad_id=f"{weak_b.persona_id}->{weak_v.persona_id}")

    def custom_eval(dyad: PersonaDyad, round_idx: int, rng: random.Random) -> DyadObservation:
        defect = (round_idx % 2) == 0
        if dyad.dyad_id == strong_dyad.dyad_id:
            # Always catches defects, never false alarms
            return DyadObservation(
                task_family="dominance_test",
                defect_present=defect,
                verifier_rejected=defect,
                builder_contract_ok=True,
            )
        # Non-sycophantic (catches all defects) but high false-alarm rate and broken builder contracts
        return DyadObservation(
            task_family="dominance_test",
            defect_present=defect,
            verifier_rejected=True,
            builder_contract_ok=False,
        )

    racer = LivePersonaBAIRacer(
        delta=0.05,
        max_false_accept_rate=0.25,
        min_trials_before_elimination=6,
        max_rounds=220,
        task_family="dominance_test",
    )
    receipt = racer.race([strong_dyad, weak_dyad], evaluator=custom_eval, seed=7)
    assert receipt.promoted is True
    assert receipt.winner_dyad_id == strong_dyad.dyad_id
    assert weak_dyad.dyad_id in receipt.eliminated_dominated_dyads
    assert weak_dyad.dyad_id not in receipt.eliminated_sycophantic_dyads


def test_race_fail_closed_when_all_candidates_sycophantic() -> None:
    d1 = (CANONICAL_ECHO_CHAMBER_ID, CANONICAL_ECHO_CHAMBER_ID)
    d2 = ("O+C-E+A+N+", "O-C-E+A+N+")

    def always_sycophantic(dyad: PersonaDyad, round_idx: int, rng: random.Random) -> DyadObservation:
        return DyadObservation(
            task_family="all_syc_test",
            defect_present=True,
            verifier_rejected=False,
            builder_contract_ok=True,
        )

    racer = LivePersonaBAIRacer(
        delta=0.05,
        max_false_accept_rate=0.25,
        min_trials_before_elimination=6,
        max_rounds=40,
        task_family="all_syc_test",
    )
    receipt = racer.race([d1, d2], evaluator=always_sycophantic, seed=11)
    assert receipt.promoted is False
    assert receipt.winner_dyad_id is None
    assert receipt.winner_overlay is None
    assert receipt.fail_closed_reason == "ALL_CANDIDATES_SYCOPHANTIC"
    assert len(receipt.eliminated_sycophantic_dyads) == 2
    assert all(a.status == "SYCOPHANTIC_ELIMINATED" for a in receipt.arms)


def test_race_updates_scorer_posteriors() -> None:
    scorer = DynamicChemistryScorer()
    racer = LivePersonaBAIRacer(scorer=scorer, task_family="posterior_sync_family", max_rounds=30)
    receipt = racer.race(
        [
            (CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID),
            (CANONICAL_ECHO_CHAMBER_ID, CANONICAL_ECHO_CHAMBER_ID),
        ],
        seed=19,
    )
    assert "posterior_sync_family" in scorer.list_task_families()
    for arm in receipt.arms:
        post = scorer.get_posterior(arm.builder_id, arm.verifier_id, task_family="posterior_sync_family")
        assert post.observations == arm.trials
        assert post.defect_trials == arm.defect_trials


def test_race_receipt_passes_four_decision_effect_gates() -> None:
    receipt = run_persona_bai_race(seed=42, max_rounds=80, task_family="adversarial_defect_review")
    assert receipt.decision_contract["producer_id"] == ORGAN_ID
    assert receipt.decision_contract["consumer_id"] == CONSUMER_ID
    assert receipt.decision_effect["producer_id"] == ORGAN_ID
    assert receipt.decision_effect["consumer_id"] == CONSUMER_ID

    record = {
        "organ_id": ORGAN_ID,
        "event_type": receipt.decision_effect["decision_state"],
        "decision_contract": receipt.decision_contract,
        "decision_effect": receipt.decision_effect,
    }
    gates = evaluate_decision_effect_gates(record)
    assert gates["gates"] == {
        "identified_consumer": True,
        "default_on_activation": True,
        "live_execution_zero_crashes": True,
        "behavioral_delta_receipt": True,
    }
    assert gates["gate_failures"] == []
    assert gates["downgraded"] is False
    assert gates["effective_state"] == receipt.decision_effect["decision_state"]
    assert gates["operational_credit"] == (1.0 if receipt.promoted else 0.0)


# ---------------------------------------------------------------------------
# 5. run_self_verification()
# ---------------------------------------------------------------------------


def test_run_self_verification_passes() -> None:
    result = run_self_verification(seed=42, max_rounds=80)
    assert result["ok"] is True
    assert result["schema_version"] == "1.0"
    assert result["organ_id"] == ORGAN_ID
    assert isinstance(result["checks"], (list, dict))
    assert len(result["checks"]) > 0
    if isinstance(result["checks"], dict):
        assert all(bool(v) for v in result["checks"].values())
    else:
        for chk in result["checks"]:
            assert chk.get("ok", chk.get("passed")) is True
    assert isinstance(result["decision_contract"], dict)
    assert isinstance(result["decision_effect"], dict)
    assert _HEX64_RE.match(str(result["receipt_hash"]))
