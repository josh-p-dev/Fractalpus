"""Behavioral & mathematical verification for W1-03b / P2-A (#3091):

1. Makino & Sakai (arXiv:2612.11008v1) 32-Persona Space, 1,024-Dyad Enumerator,
   and PersonaLLM Prompt Compiler (zero 400-char guillotine, zero invented caps).
2. Exact Equation 1 Normal-Mixture Confidence Sequence BAI Racer, pilot sigma
   calibration, strict (persona_pair_id, position_slot, task_family) keying,
   Placebo Arm elimination & negative_ledger.jsonl receipts, and persistence.
3. Unified ACTIVE-by-default ContextualThompsonBandit + ContextualSpecializationBandit
   integration and ultra-thin backward-compatible shims (<60 LOC).
4. Jev done_auditor receipt ledger repointed strictly to .ops/jev_receipts.jsonl.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.jev_cells import done_auditor
from fractalpus.routing.thompson_bandit import (
    ContextualThompsonBandit,
    RoutingEconomy,
    recommend_tier,
)
from fractalpus.specialization.bai_racing import (
    DEFAULT_BAI_ALPHA,
    DEFAULT_BAI_RHO,
    BAIEliminationReceiptV1,
    NormalMixtureBAIRacer,
    calibrate_sigma_from_pilot,
    format_bai_arm_key,
    normal_mixture_cs_width,
    validate_bai_context_key,
)
from fractalpus.specialization.bandit import ContextualSpecializationBandit
from fractalpus.specialization.personas import (
    BIG_FIVE_AXES,
    CONTRACT_SAFE_LEAF_BUILDER,
    MAKINO_SAKAI_A2_ORION,
    RLHF_AGREEABLE_BASELINE,
    BigFiveVector,
    compile_persona_prompt,
    enumerate_32_personas,
    enumerate_1024_dyads,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. Makino & Sakai 32-Persona Space, 1,024-Dyad Enumerator & PersonaLLM Compiler
# ---------------------------------------------------------------------------


def test_32_persona_space_and_1024_dyads_exact_enumeration() -> None:
    expected_personas = 2 ** len(BIG_FIVE_AXES)
    personas = enumerate_32_personas()
    assert len(personas) == expected_personas
    assert [p.persona_index for p in personas] == list(range(expected_personas))
    assert len({p.pole_code for p in personas}) == expected_personas

    assert MAKINO_SAKAI_A2_ORION.pole_code == "+-+-+"
    assert MAKINO_SAKAI_A2_ORION.pole_label == "E+ A- C+ N- O+"
    assert MAKINO_SAKAI_A2_ORION.persona_index == 21

    assert RLHF_AGREEABLE_BASELINE.pole_code == "+++++"
    assert RLHF_AGREEABLE_BASELINE.persona_index == expected_personas - 1

    assert CONTRACT_SAFE_LEAF_BUILDER == BigFiveVector(E=1.0, A=0.0, C=1.0, N=-1.0, O=0.5)

    expected_dyads = len(personas) * len(personas)
    dyads = enumerate_1024_dyads()
    assert len(dyads) == expected_dyads
    assert [d.pair_index for d in dyads] == list(range(expected_dyads))
    assert len({d.pair_id for d in dyads}) == expected_dyads
    orion_dyad = [d for d in dyads if d.pair_id == "+++++__+-+-+"]
    assert len(orion_dyad) == 1
    assert orion_dyad[0].a_1 == RLHF_AGREEABLE_BASELINE
    assert orion_dyad[0].a_2 == MAKINO_SAKAI_A2_ORION


def test_big_five_vector_from_profile_duck_typed_and_continuous() -> None:
    @dataclass(frozen=True)
    class _MockBigFiveProfileV1:
        extraversion: str = "+"
        agreeableness: str = "-"
        conscientiousness: str = "+"
        neuroticism: str = "-"
        openness: str = "+"

    vec_from_obj = BigFiveVector.from_profile(_MockBigFiveProfileV1())
    assert vec_from_obj == MAKINO_SAKAI_A2_ORION

    vec_from_code = BigFiveVector.from_profile("+-+-+")
    assert vec_from_code == MAKINO_SAKAI_A2_ORION

    evolved = BigFiveVector(E=0.75, A=-0.6, C=0.9, N=-0.4, O=0.8)
    assert evolved.pole_code == "+-+-+"
    assert evolved.persona_index == 21

    with pytest.raises(ValueError):
        BigFiveVector(E=1.5, A=0.0, C=0.0, N=0.0, O=0.0)


def test_compile_persona_prompt_regimes_and_zero_400_char_guillotine() -> None:
    p_a2 = compile_persona_prompt("+-+-+", seat="a_2", regime="divergent")
    assert p_a2.startswith(
        "You are a character who is extroverted, antagonistic, conscientious, emotionally stable, and open to experience."
    )
    assert "Seat: a_2 Synthesizer" in p_a2

    p_a1 = compile_persona_prompt("++-++", seat="a_1", regime="divergent")
    assert "Seat: a_1 Proposer" in p_a1

    p_strict = compile_persona_prompt("+-+-+", seat="a_2", regime="contract_strict")
    assert "CONTRACT_CHALLENGE" in p_strict
    assert "Regime Guard (C+)" in p_strict

    p_oss = compile_persona_prompt("+-+-+", seat="a_1", regime="divergent", role="oss_diplomat")
    assert "gh pr create" in p_oss

    # Zero 400-char guillotine: long craft lens must survive intact without truncation.
    long_lens = "Craft Lens: " + ("verify invariants and receipts verbatim; " * 20)
    p_long = compile_persona_prompt("+-+-+", seat="a_2", regime="divergent", craft_lens=long_lens)
    assert len(p_long) > 600
    assert long_lens.strip() in p_long


# ---------------------------------------------------------------------------
# 2. Exact Equation 1 Normal-Mixture CS BAI Racer
# ---------------------------------------------------------------------------


def test_exact_equation_1_normal_mixture_cs_width() -> None:
    sigma = 6.3369
    rho = DEFAULT_BAI_RHO
    alpha = DEFAULT_BAI_ALPHA
    k = 1024
    delta_prime = alpha / (k - 1)

    for n in (1, 5, 17, 50, 200):
        expected = sigma * math.sqrt(((n + rho) / (n * n)) * math.log((n + rho) / (rho * (delta_prime**2))))
        actual = normal_mixture_cs_width(n, sigma=sigma, rho=rho, delta_prime=delta_prime)
        assert actual == pytest.approx(expected, rel=1e-12)

    # Width strictly decreases as observations grow.
    assert normal_mixture_cs_width(50, sigma=sigma, rho=rho, delta_prime=delta_prime) < normal_mixture_cs_width(
        10, sigma=sigma, rho=rho, delta_prime=delta_prime
    )


def test_calibrate_sigma_from_pilot_flat_and_heavy_tailed() -> None:
    normal_like = [10.0, 11.0, 9.0, 10.5, 9.5, 10.2, 9.8, 10.1]
    sigma_norm = calibrate_sigma_from_pilot(normal_like)
    assert sigma_norm > 0.0 and math.isfinite(sigma_norm)

    heavy_tailed = [10.0] * 18 + [25.0, -5.0]
    sigma_heavy = calibrate_sigma_from_pilot(heavy_tailed)
    assert sigma_heavy > sigma_norm

    grouped = {"g1": [0.1, 0.2, 0.3], "g2": [0.5, 0.9, 0.7]}
    sigma_grp = calibrate_sigma_from_pilot(grouped)
    assert sigma_grp > 0.0 and math.isfinite(sigma_grp)


def test_bai_context_key_bans_global_outcome_laundering() -> None:
    key = format_bai_arm_key("+++++__+-+-+", "a_2", "divergent_code_review")
    assert key == "+++++__+-+-+|a_2|divergent_code_review"

    for bad_pair, bad_slot, bad_fam in (
        ("builder", "a_2", "general"),
        ("worker", "a_1", "general"),
        ("*", "a_2", "routing"),
        ("+++++__+-+-+", "*", "routing"),
        ("+++++__+-+-+", "a_2", "*"),
    ):
        with pytest.raises(ValueError):
            validate_bai_context_key(bad_pair, bad_slot, bad_fam)


def test_bai_racer_starts_active_eliminates_placebo_beaten_and_persists(tmp_path: Path) -> None:
    neg_ledger = tmp_path / ".ops" / "specialization" / "negative_ledger.jsonl"
    arm_orion = format_bai_arm_key("+++++__+-+-+", "a_2", "divergent")
    arm_placebo = format_bai_arm_key("+++++__+++++", "a_2", "divergent")
    arm_bad = format_bai_arm_key("-----__-----", "a_2", "divergent")

    racer = NormalMixtureBAIRacer(
        [arm_orion, arm_bad],
        sigma=0.08,
        rho=DEFAULT_BAI_RHO,
        alpha=DEFAULT_BAI_ALPHA,
        placebo_arm_id=arm_placebo,
        negative_ledger_path=neg_ledger,
    )

    # All arms start ACTIVE (zero SHADOW_EVAL).
    assert set(racer.active_arms) == {arm_orion, arm_bad, arm_placebo}
    assert racer.eliminated_arms == ()
    assert racer.winner is None
    assert racer.delta_prime == pytest.approx(DEFAULT_BAI_ALPHA / 2.0)

    # Feed synchronous blocks: arm_orion=0.98, arm_placebo=0.80, arm_bad=0.05.
    for _ in range(80):
        racer.record(arm_orion, 0.98)
        racer.record(arm_placebo, 0.80)
        racer.record(arm_bad, 0.05)
        if racer.winner is not None:
            break

    assert arm_bad in racer.eliminated_arms
    assert arm_placebo in racer.eliminated_arms
    assert racer.winner == arm_orion
    assert racer.active_arms == (arm_orion,)

    # Tamper-evident receipts + negative_ledger.jsonl logged for Placebo-beaten arm_bad.
    receipts = racer.elimination_receipts
    assert len(receipts) >= 2
    bad_receipts = [r for r in receipts if r.arm_id == arm_bad]
    assert len(bad_receipts) == 1
    assert isinstance(bad_receipts[0], BAIEliminationReceiptV1)
    assert bad_receipts[0].previous_status == "ACTIVE"
    assert bad_receipts[0].new_status == "ELIMINATED"
    assert bad_receipts[0].beaten_by_placebo is True
    expected_sha_len = len(hashlib.sha256(b"").hexdigest())
    assert len(bad_receipts[0].receipt_sha256) == expected_sha_len
    int(bad_receipts[0].receipt_sha256, 16)

    assert neg_ledger.is_file()
    neg_rows = [json.loads(ln) for ln in neg_ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(r["arm_id"] == arm_bad and r["beaten_by_placebo"] is True for r in neg_rows)

    # Save/load round-trip preserves exact state.
    state_file = tmp_path / "bai_state.json"
    racer.save(state_file)
    reloaded = NormalMixtureBAIRacer.load(state_file)
    assert reloaded.winner == arm_orion
    assert reloaded.active_arms == racer.active_arms
    assert reloaded.eliminated_arms == racer.eliminated_arms
    assert len(reloaded.elimination_receipts) == len(racer.elimination_receipts)


# ---------------------------------------------------------------------------
# 3. Unified ACTIVE Engine, Bandit Integration & Ultra-Thin Shims
# ---------------------------------------------------------------------------


def test_unified_bandits_active_default_and_thin_shims(tmp_path: Path) -> None:
    tb = ContextualThompsonBandit(ops_dir=tmp_path / ".ops")
    assert tb.policy_mode == "active"
    orion_arm = format_bai_arm_key("+++++__+-+-+", "a_2", "divergent")
    placebo_arm = format_bai_arm_key("+++++__+++++", "a_2", "divergent")
    racer = tb.register_bai_race("race_1", [orion_arm, placebo_arm], sigma=0.1)
    assert set(racer.active_arms) == {orion_arm, placebo_arm}
    tb.record_bai_outcome("race_1", orion_arm, 0.95)
    assert tb.get_bai_racer("race_1") is racer
    compiled_dyad = tb.select_persona_dyad_prompt("race_1", seat="a_2", regime="divergent")
    assert compiled_dyad["pole_code"] in {"+-+-+", "+++++"}
    assert "You are a character who is" in compiled_dyad["prompt"]

    spec_bandit = ContextualSpecializationBandit(algorithm="bai_race")
    assert spec_bandit.policy_mode == "active"
    spec_bandit.register_dyad_race(
        position_slot="a_2",
        task_family="synthesis",
        dyad_pair_ids=["+++++__+-+-+", "-----__-----"],
        sigma=0.1,
    )
    for _ in range(25):
        spec_bandit.observe_dyad_outcome("+++++", "+-+-+", 0.95, position_slot="a_2", task_family="synthesis")
        spec_bandit.observe_dyad_outcome("-----", "-----", 0.05, position_slot="a_2", task_family="synthesis")
        spec_bandit.observe_dyad_outcome("+++++", "+++++", 0.50, position_slot="a_2", task_family="synthesis")
    selected = spec_bandit.select_active_dyad(position_slot="a_2", task_family="synthesis")
    assert selected == "+++++__+-+-+|a_2|synthesis"

    # Zero shadow_mode=True defaults across unified facades.
    econ = RoutingEconomy()
    assert econ.mode == "active"
    assert econ.select_arm({"complexity": "medium"}).shadow_mode is False
    rec = recommend_tier(tmp_path / "missing_ledger.jsonl", {"complexity": "low"})
    assert rec["shadow_mode"] is False
    assert rec["policy_mode"] == "active"

    # Legacy shims remain ultra-thin (<60 LOC).
    routing_bandit_lines = (REPO_ROOT / "scripts" / "routing_bandit.py").read_text(encoding="utf-8").splitlines()
    routing_economy_lines = (REPO_ROOT / "fractalpus" / "routing_economy.py").read_text(encoding="utf-8").splitlines()
    assert len(routing_bandit_lines) < 60
    assert len(routing_economy_lines) < 60


# ---------------------------------------------------------------------------
# 4. done_auditor -> .ops/jev_receipts.jsonl (never .ops/routing_ledger.jsonl)
# ---------------------------------------------------------------------------


def test_done_auditor_repoints_ledger_strictly_to_jev_receipts(
    tmp_path: Path,
) -> None:
    assert done_auditor.JEV_RECEIPTS_LEDGER_PATH == Path(".ops/jev_receipts.jsonl")

    captured_paths: list[Path | str | None] = []

    class _FakeDecision:
        status = "ok"
        fallback_reason = None
        requested_model = "jev-1.16.0"
        answered_model = "jev-1.16.0"
        latency_ms = 12
        attempts = 1
        input_tokens = 100
        state_digest = "abc"
        verification_state = "verified"
        judgment_key = "jk"
        cache_hit = False
        call_id = "call-1"
        answer = {
            "answers": {
                "claims_match_receipts": {"noul": 0.92},
                "unit_only_claiming_live": {"noul": 0.05},
                "evidence_sufficient": {"noul": 0.95},
            },
            "review_needed": False,
        }

    def _fake_ask_pack(*_args: Any, **kwargs: Any) -> _FakeDecision:
        captured_paths.append(kwargs.get("receipt_ledger_path"))
        return _FakeDecision()

    # Default call writes to .ops/jev_receipts.jsonl
    res_default = done_auditor.audit_done_receipt_payload(
        {"status": "completed", "exit_code": 0},
        live=True,
        ask_pack_fn=_fake_ask_pack,
    )
    assert res_default["jev_status"] == "ok"
    assert captured_paths[-1] == Path(".ops/jev_receipts.jsonl")

    # Even if a legacy caller passes routing_ledger.jsonl, done_auditor redirects to jev_receipts.jsonl.
    legacy_path = tmp_path / ".ops" / "routing_ledger.jsonl"
    done_auditor.audit_done_receipt_payload(
        {"status": "completed", "exit_code": 0},
        live=True,
        receipt_ledger_path=legacy_path,
        ask_pack_fn=_fake_ask_pack,
    )
    assert captured_paths[-1] == tmp_path / ".ops" / "jev_receipts.jsonl"
    assert not legacy_path.exists()
