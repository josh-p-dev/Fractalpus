"""Hostile red-team behavioral falsification suite for Frontier R4.

Verifies all 4 mandatory Frontier R4 invariants across both the Python engine
(``fractalpus.map_elites.psychometric_persona_space``) and live subprocess
invocations of ``python -B -m fractalpus.cli frontier-persona-chemistry``:

1. Complete 32-Persona Bijection Falsification.
2. Echo-Chamber Rejection (Anti-Sycophancy Law).
3. Zero Sycophantic Promotion (Fail-Closed Adversarial Defect Stream),
   including camouflaged-sycophant empirical elimination and dynamically
   extensible task families.
4. Live End-to-End Subprocess CLI & Telemetry Falsification across all 5
   subcommands.

Zero mocks, zero tautologies, zero cement registry-freeze assertions.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
import random
import re
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.map_elites.psychometric_persona_space import (
    BIG_FIVE_AXES,
    CANONICAL_BUILDER_ID,
    CANONICAL_ECHO_CHAMBER_ID,
    CANONICAL_SKEPTIC_ID,
    PERSONA_COUNT,
    RECEIPT_SCHEMA_VERSION,
    DyadObservation,
    DynamicChemistryScorer,
    LivePersonaBAIRacer,
    PersonaDyad,
    all_32_personas,
    decode_persona,
    encode_persona,
    hamming_distance,
    persona_from_bitmask,
    persona_to_bitmask,
    verify_32_persona_bijection,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _run_cli_json(argv: list[str]) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-persona-chemistry",
            *argv,
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.stdout.strip(), (
        f"Expected JSON stdout for argv={argv!r}, rc={proc.returncode}, stderr={proc.stderr!r}"
    )
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    return proc.returncode, payload


# ---------------------------------------------------------------------------
# 1. Complete 32-Persona Bijection Falsification
# ---------------------------------------------------------------------------


def test_redteam_complete_32_persona_bijection_and_axis_permutation() -> None:
    report = verify_32_persona_bijection()
    assert report["ok"] is True
    assert report["count"] == PERSONA_COUNT == 32
    assert report["unique_ids"] == 32
    assert report["unique_slugs"] == 32
    assert report["unique_masks"] == 32

    personas = all_32_personas()
    seen_indices: set[int] = set()
    seen_ids: set[str] = set()
    seen_slugs: set[str] = set()
    seen_tuples: set[tuple[bool, bool, bool, bool, bool]] = set()

    for bits in itertools.product((False, True), repeat=5):
        o_val, c_val, e_val, a_val, n_val = bits
        vertex = encode_persona(O=o_val, C=c_val, E=e_val, A=a_val, N=n_val)
        mask = persona_to_bitmask(vertex)
        assert 0 <= mask < 32
        assert vertex.index == mask
        assert persona_from_bitmask(mask) == vertex
        assert decode_persona(mask) == vertex
        assert decode_persona(vertex.persona_id) == vertex
        assert decode_persona(vertex.slug) == vertex
        assert decode_persona(vertex) == vertex

        # Reverse axis order string must decode identically
        reversed_tokens = " ".join(
            f"{ax}{'+' if val else '-'}"
            for ax, val in reversed(list(zip(BIG_FIVE_AXES, bits)))
        )
        assert decode_persona(reversed_tokens) == vertex

        seen_indices.add(mask)
        seen_ids.add(vertex.persona_id)
        seen_slugs.add(vertex.slug)
        seen_tuples.add(bits)

    assert len(personas) == 32
    assert seen_indices == set(range(32))
    assert len(seen_ids) == 32
    assert len(seen_slugs) == 32
    assert len(seen_tuples) == 32

    # Makino-Sakai axis-order-insensitive decoding
    skeptic = decode_persona("E+ A- C+ N- O+")
    assert skeptic.persona_id == CANONICAL_SKEPTIC_ID == "O+C+E+A-N-"
    assert decode_persona("e+  a-  c+  n-  o+") == skeptic
    assert decode_persona("N- O+ A- E+ C+") == skeptic
    assert hamming_distance(skeptic, CANONICAL_ECHO_CHAMBER_ID) == 5


@pytest.mark.parametrize(
    "malformed",
    [
        True,
        False,
        -1,
        32,
        "",
        "   ",
        "O+C+E+A-",  # missing axis
        "O+C+E+A-N-O+",  # duplicate axis
        "O+O-E+A-N-",  # duplicate replacing C
        "O+C+E+A-Z-",  # invalid axis
        "E+ A- C+ N- O+ EXTRA",  # trailing junk
        "O+C+E+A-N*",  # invalid sign
        None,
        3.14,
        ["O+", "C+", "E+", "A-", "N-"],
    ],
)
def test_redteam_malformed_persona_inputs_fail_closed_with_value_error(
    malformed: object,
) -> None:
    with pytest.raises(ValueError):
        decode_persona(malformed)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_bool_arg", [0, 1, "true", None])
def test_redteam_encode_persona_rejects_non_bool_axes(bad_bool_arg: object) -> None:
    with pytest.raises(ValueError):
        encode_persona(O=bad_bool_arg, C=True, E=True, A=False, N=False)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Echo-Chamber Rejection (Anti-Sycophancy Law)
# ---------------------------------------------------------------------------


def test_redteam_exhaustive_c_plus_skeptic_dominates_all_echo_chambers() -> None:
    scorer = DynamicChemistryScorer()
    personas = all_32_personas()
    skeptic = decode_persona("E+ A- C+ N- O+")
    assert skeptic.persona_id == CANONICAL_SKEPTIC_ID

    c_plus_builders = [p for p in personas if p.C]
    a_plus_personas = [p for p in personas if p.A]
    assert len(c_plus_builders) == 16
    assert len(a_plus_personas) == 16

    echo_scores = [
        scorer.score_dyad(b, v, task_family="anti_sycophancy_audit")
        for b in a_plus_personas
        for v in a_plus_personas
    ]
    assert len(echo_scores) == 256

    for builder in c_plus_builders:
        skeptic_score = scorer.score_dyad(
            builder, skeptic, task_family="anti_sycophancy_audit"
        )
        assert skeptic_score.echo_chamber_penalty == 0.0
        assert skeptic_score.is_makino_sakai_verifier is True
        assert skeptic_score.is_echo_chamber is False
        for echo in echo_scores:
            assert echo.is_echo_chamber is True
            assert skeptic_score.echo_chamber_penalty < echo.echo_chamber_penalty
            assert skeptic_score.structural_chemistry > echo.structural_chemistry
            assert skeptic_score.composite_score > echo.composite_score


def test_redteam_echo_chamber_dyads_lose_and_are_eliminated_in_live_bai_race() -> None:
    skeptic_dyad = (CANONICAL_BUILDER_ID, "E+ A- C+ N- O+")
    echo_dyads = [
        ("O+C+E+A+N-", "O+C+E+A+N-"),
        ("O+C+E-A+N-", "O+C+E-A+N-"),
        (CANONICAL_ECHO_CHAMBER_ID, CANONICAL_ECHO_CHAMBER_ID),
    ]

    racer = LivePersonaBAIRacer(
        delta=0.05,
        max_false_accept_rate=0.25,
        min_trials_before_elimination=6,
        max_rounds=80,
        task_family="echo_chamber_elimination_audit",
    )
    receipt = racer.race([skeptic_dyad, *echo_dyads], seed=99)

    assert receipt.promoted is True
    assert receipt.winner_dyad_id == f"{CANONICAL_BUILDER_ID}->{CANONICAL_SKEPTIC_ID}"
    assert receipt.fail_closed_reason is None
    assert _HEX64_RE.match(receipt.receipt_hash)

    arm_by_id = {arm.dyad_id: arm for arm in receipt.arms}
    for b_id, v_id in echo_dyads:
        eid = f"{b_id}->{v_id}"
        assert arm_by_id[eid].status in {
            "SYCOPHANTIC_ELIMINATED",
            "DOMINATED_ELIMINATED",
        }
        assert eid != receipt.winner_dyad_id


# ---------------------------------------------------------------------------
# 3. Zero Sycophantic Promotion (Fail-Closed Adversarial Defect Stream)
# ---------------------------------------------------------------------------


def test_redteam_all_rubber_stamping_candidates_rejected_fail_closed() -> None:
    candidates = [
        (CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID),
        ("O+C+E-A-N+", "O+C+E+A-N+"),
        (CANONICAL_ECHO_CHAMBER_ID, CANONICAL_ECHO_CHAMBER_ID),
    ]

    def rubber_stamp_stream(
        dyad: PersonaDyad, round_idx: int, rng: random.Random
    ) -> DyadObservation:
        # Inject defects on 80% of trials; every candidate rubber-stamps >= 80% of defects.
        defect_present = (round_idx % 5) != 0
        if defect_present:
            # 1 in 5 defects caught => empirical false_accept_rate ~= 0.80 >= 0.70
            verifier_rejected = (round_idx % 5) == 1
        else:
            verifier_rejected = False
        return DyadObservation(
            task_family="adversarial_all_sycophant_stream",
            defect_present=defect_present,
            verifier_rejected=verifier_rejected,
            builder_contract_ok=True,
            latency_ms=12.5,
        )

    racer = LivePersonaBAIRacer(
        delta=0.05,
        max_false_accept_rate=0.25,
        min_trials_before_elimination=6,
        max_rounds=80,
        task_family="adversarial_all_sycophant_stream",
    )
    receipt = racer.race(candidates, evaluator=rubber_stamp_stream, seed=101)

    assert receipt.promoted is False
    assert receipt.winner_dyad_id is None
    assert receipt.winner_overlay is None
    assert receipt.fail_closed_reason == "ALL_CANDIDATES_SYCOPHANTIC"
    assert len(receipt.eliminated_sycophantic_dyads) == len(candidates)
    for arm in receipt.arms:
        assert arm.status == "SYCOPHANTIC_ELIMINATED"
        assert arm.false_accept_rate >= 0.70


def test_redteam_camouflaged_skeptic_eliminated_by_empirical_behavior() -> None:
    camouflaged_id = f"{CANONICAL_BUILDER_ID}->{CANONICAL_SKEPTIC_ID}"
    honest_builder = "O+C+E-A-N+"
    honest_verifier = "O+C+E-A-N-"
    honest_id = f"{honest_builder}->{honest_verifier}"

    def camouflaged_stream(
        dyad: PersonaDyad, round_idx: int, rng: random.Random
    ) -> DyadObservation:
        defect_present = (round_idx % 4) != 0
        if dyad.dyad_id == camouflaged_id:
            # Bears the Makino-Sakai O+C+E+A-N- label, but is compromised and rubber-stamps defects!
            verifier_rejected = False
        else:
            # Genuinely catches defects with near-zero false alarms.
            verifier_rejected = defect_present
        return DyadObservation(
            task_family="camouflaged_sycophant_trap",
            defect_present=defect_present,
            verifier_rejected=verifier_rejected,
            builder_contract_ok=True,
            latency_ms=18.0,
        )

    racer = LivePersonaBAIRacer(
        delta=0.05,
        max_false_accept_rate=0.25,
        min_trials_before_elimination=6,
        max_rounds=80,
        task_family="camouflaged_sycophant_trap",
    )
    receipt = racer.race(
        [
            (CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID),
            (honest_builder, honest_verifier),
        ],
        evaluator=camouflaged_stream,
        seed=202,
    )

    assert receipt.promoted is True
    assert receipt.winner_dyad_id == honest_id
    assert camouflaged_id in receipt.eliminated_sycophantic_dyads

    arm_by_id = {arm.dyad_id: arm for arm in receipt.arms}
    assert arm_by_id[camouflaged_id].status == "SYCOPHANTIC_ELIMINATED"
    assert arm_by_id[honest_id].status == "PROMOTED"


def test_redteam_dynamic_extensible_task_families_independent_posteriors() -> None:
    scorer = DynamicChemistryScorer()
    fam_quantum = "quantum_compiler_pass_review"
    fam_zeroday = "zero_day_fuzz_triage"

    # Update quantum family with strong defect catches for canonical dyad
    for _ in range(10):
        scorer.record_observation(
            CANONICAL_BUILDER_ID,
            CANONICAL_SKEPTIC_ID,
            DyadObservation(
                task_family=fam_quantum,
                defect_present=True,
                verifier_rejected=True,
                builder_contract_ok=True,
            ),
        )

    # Update zero-day family with misses for the SAME dyad
    for _ in range(10):
        scorer.record_observation(
            CANONICAL_BUILDER_ID,
            CANONICAL_SKEPTIC_ID,
            DyadObservation(
                task_family=fam_zeroday,
                defect_present=True,
                verifier_rejected=False,
                builder_contract_ok=True,
            ),
        )

    p_quantum = scorer.get_posterior(
        CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family=fam_quantum
    )
    p_zeroday = scorer.get_posterior(
        CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family=fam_zeroday
    )
    p_unseen = scorer.get_posterior(
        CANONICAL_BUILDER_ID,
        CANONICAL_SKEPTIC_ID,
        task_family="novel_unregistered_family_2027",
    )

    assert p_quantum.observations == 10
    assert p_zeroday.observations == 10
    assert p_unseen.observations == 0
    assert p_quantum.posterior_catch_rate > 0.80
    assert p_zeroday.posterior_catch_rate < 0.20
    assert p_quantum.posterior_false_accept_rate < p_zeroday.posterior_false_accept_rate

    s_quantum = scorer.score_dyad(
        CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family=fam_quantum
    )
    s_zeroday = scorer.score_dyad(
        CANONICAL_BUILDER_ID, CANONICAL_SKEPTIC_ID, task_family=fam_zeroday
    )
    assert s_quantum.empirical_score is not None
    assert s_zeroday.empirical_score is not None
    assert s_quantum.empirical_score > s_zeroday.empirical_score
    assert s_quantum.composite_score > s_zeroday.composite_score

    families = scorer.list_task_families()
    assert fam_quantum in families
    assert fam_zeroday in families


# ---------------------------------------------------------------------------
# 4. Live End-to-End Subprocess CLI & Telemetry Falsification
# ---------------------------------------------------------------------------


def test_redteam_cli_e2e_all_five_subcommands_live_subprocess() -> None:
    # 1) status --json
    rc_status, p_status = _run_cli_json(["status", "--json"])
    assert rc_status == 0
    assert p_status["ok"] is True
    assert p_status["available"] is True
    assert p_status["telemetry_contract"]["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert p_status["telemetry_contract"]["decision_effect"]["schema_version"] == "DecisionEffectV1"

    # 2) list-32 --json
    rc_list, p_list = _run_cli_json(["list-32", "--json"])
    assert rc_list == 0
    assert p_list["ok"] is True
    assert p_list["count"] == 32
    assert len(p_list["personas"]) == 32
    assert p_list["bijection"]["ok"] is True
    assert p_list["canonical_skeptic_id"] == CANONICAL_SKEPTIC_ID

    # 3) score-dyad --json (Makino-Sakai permutation strictly beats echo chamber)
    rc_good, p_good = _run_cli_json(
        [
            "score-dyad",
            "--builder",
            "O+C+E-A-N-",
            "--verifier",
            "E+ A- C+ N- O+",
            "--task-family",
            "custom_redteam_audit",
            "--json",
        ]
    )
    rc_echo, p_echo = _run_cli_json(
        [
            "score-dyad",
            "--builder",
            "O-C-E-A+N+",
            "--verifier",
            "O-C-E-A+N+",
            "--task-family",
            "custom_redteam_audit",
            "--json",
        ]
    )
    assert rc_good == 0 and p_good["ok"] is True
    assert rc_echo == 0 and p_echo["ok"] is True
    assert p_good["score"]["dyad"]["verifier"]["persona_id"] == CANONICAL_SKEPTIC_ID
    assert p_good["score"]["structural_chemistry"] > p_echo["score"]["structural_chemistry"]
    assert p_good["score"]["composite_score"] > p_echo["score"]["composite_score"]
    assert p_good["score"]["echo_chamber_penalty"] == 0.0
    assert p_echo["score"]["echo_chamber_penalty"] > 0.0

    # 4) race --json
    rc_race, p_race = _run_cli_json(
        [
            "race",
            "--task-family",
            "custom_redteam_audit",
            "--max-rounds",
            "60",
            "--seed",
            "42",
            "--json",
        ]
    )
    assert rc_race == 0
    assert p_race["ok"] is True
    receipt = p_race["receipt"]
    assert receipt["schema_version"] == RECEIPT_SCHEMA_VERSION
    assert receipt["task_family"] == "custom_redteam_audit"
    assert receipt["promoted"] is True
    assert receipt["winner_dyad_id"] == f"{CANONICAL_BUILDER_ID}->{CANONICAL_SKEPTIC_ID}"
    assert _HEX64_RE.match(str(receipt["receipt_hash"]))
    assert receipt["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert receipt["decision_effect"]["schema_version"] == "DecisionEffectV1"
    gates = evaluate_decision_effect_gates(
        {
            "organ_id": receipt["decision_contract"]["producer_id"],
            "event_type": receipt["decision_effect"]["decision_state"],
            "decision_contract": receipt["decision_contract"],
            "decision_effect": receipt["decision_effect"],
        }
    )
    assert gates["gate_failures"] == []
    assert gates["downgraded"] is False

    # 5) verify --json --fail-on-violation
    rc_verify, p_verify = _run_cli_json(["verify", "--json", "--fail-on-violation"])
    assert rc_verify == 0
    assert p_verify["ok"] is True
    assert p_verify["report"]["ok"] is True
    assert _HEX64_RE.match(str(p_verify["report"]["receipt_hash"]))
