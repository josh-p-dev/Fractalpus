"""Behavioral tests for P2-B Dyadic Showrunner (Maya=a_1, Leo=a_2=+-+-+) & Humanizer wiring."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

import pytest

from fractalpus.humanizer import bridge as humanizer_bridge
from fractalpus.humanizer import communication_profile as comm_profile
from fractalpus.humanizer.anti_slop_prose_gate import resolve_jev_model_slug
from fractalpus.humanizer.dyadic_showrunner import (
    DEFAULT_A1_POLE_CODE,
    DEFAULT_A2_POLE_CODE,
    DEFAULT_HOST_A,
    DEFAULT_HOST_B,
    DyadicShowrunnerReceiptV1,
    NormalMixtureBAIRacer,
    calibrate_sigma_from_pilot,
    coerce_pole_code,
    compile_host_personas,
    compile_persona_prompt,
    run_dyadic_showrunner_act,
)
from fractalpus.humanizer.longform_podcast_portal import produce_longform_podcast


@dataclass
class _DuckBigFiveProfileV1:
    extraversion: str
    agreeableness: str
    conscientiousness: str
    neuroticism: str
    openness: str


def test_personallm_prompt_exact_line1_regimes_and_no_400_char_truncation() -> None:
    prompt_a2 = compile_persona_prompt("+-+-+", seat="a_2", regime="divergent")
    lines = prompt_a2.splitlines()
    assert lines[0] == (
        "You are a character who is extroverted, antagonistic, conscientious, "
        "emotionally stable, and open to experience."
    )
    assert "a_2" in lines[1]

    prompt_a1 = compile_persona_prompt("++-++", seat="a_1", regime="divergent")
    assert "a_1" in prompt_a1.splitlines()[1]
    assert "agreeable" in prompt_a1.splitlines()[0]

    strict = compile_persona_prompt("+-+-+", seat="a_2", regime="contract_strict")
    assert "CONTRACT_CHALLENGE" in strict

    oss = compile_persona_prompt("+-+-+", seat="a_2", regime="oss_diplomat")
    assert "gh pr create" in oss
    oss_role = compile_persona_prompt("+-+-+", seat="a_2", role="oss_diplomat")
    assert "gh pr create" in oss_role

    # ZERO 400-char truncation guillotine on craft_lens
    long_lens = "Craft Directive: " + ("verify real receipts end to end without shortcuts. " * 18)
    assert len(long_lens) > 700
    full_prompt = compile_persona_prompt("+-+-+", seat="a_2", regime="divergent", craft_lens=long_lens)
    assert long_lens.strip() in full_prompt
    assert len(full_prompt) > 700


def test_duck_typed_big_five_profile_v1_interop() -> None:
    profile = _DuckBigFiveProfileV1("+", "-", "+", "-", "+")
    assert coerce_pole_code(profile) == "+-+-+"
    assert coerce_pole_code("++-++") == "++-++"
    with pytest.raises(ValueError, match="Invalid Big-Five pole_code"):
        coerce_pole_code("bad")


def test_compile_host_personas_defaults_maya_a1_leo_a2_orion() -> None:
    personas = compile_host_personas()
    assert personas["mode"] == "ACTIVE"
    assert personas["host_a"] == DEFAULT_HOST_A == "Maya"
    assert personas["host_b"] == DEFAULT_HOST_B == "Leo"
    assert personas["a1_pole_code"] == DEFAULT_A1_POLE_CODE == "++-++"
    assert personas["a2_pole_code"] == DEFAULT_A2_POLE_CODE == "+-+-+"
    assert personas["final_responder"] == "a_2"
    assert personas["turn_rule"] == "a_1 -> a_2 -> a_1 -> a_2"
    assert "extroverted, antagonistic, conscientious, emotionally stable, and open to experience" in (
        personas["a2_prompt"]
    )


def test_enforce_dyadic_act_closure_and_receipt_schema() -> None:
    odd_turns = [
        {"speaker": "Maya", "text": "Commit abc1234 landed #42 with 0 failures and exit_code=0."},
        {"speaker": "Leo", "text": "Checking #42: 0 failures needs a cold-start check too."},
        {"speaker": "Maya", "text": "Agreed, commit abc1234 still passes cleanly."},
    ]
    racer = NormalMixtureBAIRacer(
        ["++-++__+-+-+", "+++++__+++++"],
        sigma=0.25,
        rho=30.0,
        alpha=0.05,
        epsilon=0.02,
    )
    closed, receipt = run_dyadic_showrunner_act(
        odd_turns,
        source_text="Commit abc1234 landed #42 with exit_code=0.",
        bai_racer=racer,
        reward_score=0.92,
    )
    assert isinstance(receipt, DyadicShowrunnerReceiptV1)
    d = receipt.to_dict()
    assert d["schema_version"] == "DyadicShowrunnerReceiptV1"
    assert d["final_responder"] == "a_2"
    assert d["a2_pole_code"] == "+-+-+"
    assert d["bai_mode"] == "ACTIVE"
    assert d["turn_sequence"] == ["a_1", "a_2", "a_1", "a_2"]
    assert closed[-1]["speaker"] == "Leo"
    assert closed[-1]["seat"] == "a_2"
    assert d["claim_lock_receipts"][0]["preserved"] is True
    assert (d["bai_reward_result"].get("n") or d["bai_reward_result"].get("n_observations")) == 1
    assert (d["bai_reward_result"].get("status") or d["bai_reward_result"].get("mode")) == "ACTIVE"


def test_normal_mixture_bai_racer_elimination_save_load_and_sigma_calibration(
    tmp_path: Path,
) -> None:
    sigma = calibrate_sigma_from_pilot([0.85, 0.90, 0.88, 0.91, 0.87, 0.20, 0.25, 0.22])
    assert sigma > 0.0

    racer = NormalMixtureBAIRacer(
        ["arm_orion", "arm_placebo"],
        sigma=0.1,
        rho=1.0,
        alpha=0.05,
        epsilon=0.0,
    )
    assert racer.active_arms == ("arm_orion", "arm_placebo")
    assert racer.eliminated_arms == ()

    # Feed clearly separated live observations until Normal-Mixture CS eliminates placebo
    for _ in range(15):
        racer.record("arm_orion", 0.95)
        racer.record("arm_placebo", 0.20)

    assert "arm_placebo" in racer.eliminated_arms
    assert racer.active_arms == ("arm_orion",)
    assert racer.winner == "arm_orion"

    state_file = tmp_path / "bai_state.json"
    racer.save(state_file)
    loaded = NormalMixtureBAIRacer.load(state_file)
    assert loaded.active_arms == ("arm_orion",)
    assert loaded.eliminated_arms == ("arm_placebo",)
    assert loaded.winner == "arm_orion"


def test_bridge_and_communication_profile_default_on_wiring() -> None:
    # communication_profile defaults to mode="auto"
    prof = comm_profile.CommunicationProfile(humanize_reports=True)
    assert prof.mode == "auto"
    res = comm_profile.humanize_with_profile(
        "The orchestrator merged #99 at abc1234 with exit_code=0.",
        profile=prof,
        deterministic=True,
    )
    assert res["mode"] == "auto"
    assert res["claims_preserved"] is True

    dp = comm_profile.get_dyadic_showrunner_personas()
    assert dp["a2_pole_code"] == "+-+-+"
    assert dp["mode"] == "ACTIVE"

    # bridge.build_dialogue wires dyadic showrunner default-ON and ends on a_2
    dlg = humanizer_bridge.build_dialogue(
        "First observation is clean. Second observation needs verification. Third line wraps up.",
        prefer_native=False,
        deterministic=True,
    )
    assert dlg["final_responder"] == "a_2"
    assert dlg["a2_pole_code"] == "+-+-+"
    assert dlg["dyadic_receipt"]["turn_sequence"][-1] == "a_2"
    assert dlg["turns"][-1]["speaker"] == "Leo"
    assert dlg["dyadic_personas"]["mode"] == "ACTIVE"


def test_jev_model_slug_ssot_and_podcast_receipt_dyadic_metadata(tmp_path: Path) -> None:
    slug = resolve_jev_model_slug()
    assert slug and isinstance(slug, str)

    receipt = produce_longform_podcast(
        topic="dyadic showrunner podcast",
        out_dir=tmp_path / "pod_out",
        source_text="## Overview\n\nLatency held at 12ms and throughput reached 1420 req/s.",
        repo_root=tmp_path,
        min_minutes=2,
        chapters=1,
        wpm=120,
        render=False,
        deterministic=True,
    )
    assert receipt["ok"] is True
    assert receipt["dyadic_showrunner"]["a2_pole_code"] == "+-+-+"
    assert receipt["dyadic_showrunner"]["mode"] == "ACTIVE"

    pod_receipt_path = Path(receipt["podcast_receipt_path"])
    assert pod_receipt_path.is_file()
    pod_receipt = json.loads(pod_receipt_path.read_text(encoding="utf-8"))
    assert pod_receipt["schema_version"] == "PodcastReceiptV1"
    assert pod_receipt["dyadic_showrunner"]["final_responder"] == "a_2"
    assert pod_receipt["speaker_voice_map"] == {"Maya": "af_heart", "Leo": "am_michael"}
    assert pod_receipt["multivoice_verified"] is True
