"""Behavioral contract tests for P2-C Sovereign Dyadic Squads (Issue #3093)."""

from __future__ import annotations

import inspect
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.sovereign import squad_process
from fractalpus.sovereign.ephemeral_mind import IndividualCartridge
from fractalpus.sovereign.hyper_squad_runner import (
    AIMDBackpressureController,
    HyperSquadRunner,
    NormalMixtureBAIRacer,
    _FallbackNormalMixtureBAIRacer,
    calibrate_sigma_from_pilot,
    compile_persona_prompt,
    normalize_persona_code,
)
from fractalpus.sovereign.squad_process import (
    AutonomicProcessRunner,
    SquadMemberSlot,
    SquadTopology,
    compute_adaptive_concurrency,
)


def _fake_chat_response(content_obj: Any, *, prompt_tokens: int = 20, completion_tokens: int = 15) -> dict[str, Any]:
    text = content_obj if isinstance(content_obj, str) else json.dumps(content_obj)
    return {
        "choices": [{"message": {"content": text}}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }


class TestIndividualCartridgePersona:
    def test_persona_code_none_is_backward_compatible(self) -> None:
        cart = IndividualCartridge(
            cartridge_id="legacy_worker",
            specialty="analysis",
            system_prompt="Return JSON.",
            evolved_scars=("keep schema",),
            version="1.2.3",
        )
        rendered = cart.render_system_prompt()
        expected = (
            "[Cartridge: legacy_worker v1.2.3 | Specialty: analysis]\n\n"
            "Return JSON.\n\n"
            "Evolved Scars (mandatory invariants):\n- keep schema"
        )
        assert rendered == expected
        assert "You are a character who is" not in rendered

    def test_orion_a2_renders_exact_personallm_sentence(self) -> None:
        cart = IndividualCartridge(
            cartridge_id="orion_synth",
            specialty="synthesis",
            system_prompt="Synthesize proposals.",
            persona_code="+-+-+",
            dyadic_seat="a_2",
        )
        rendered = cart.render_system_prompt()
        assert (
            "You are a character who is extroverted, antagonistic, conscientious, "
            "emotionally stable, and open to experience."
        ) in rendered
        assert "Seat: a_2 Synthesizer" in rendered

    def test_a1_renders_proposer_seat_directive(self) -> None:
        cart = IndividualCartridge(
            cartridge_id="proposer_1",
            specialty="proposal",
            system_prompt="Propose ideas.",
            persona_code="+++++",
            dyadic_seat="a_1",
        )
        rendered = cart.render_system_prompt()
        assert (
            "You are a character who is extroverted, agreeable, conscientious, "
            "neurotic, and open to experience."
        ) in rendered
        assert "Seat: a_1 Proposer" in rendered

    def test_invalid_dyadic_seat_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="dyadic_seat"):
            IndividualCartridge(
                cartridge_id="bad_seat",
                specialty="test",
                system_prompt="Hello",
                dyadic_seat="a_3",
            )

    def test_with_lesson_preserves_persona_and_seat(self) -> None:
        cart = IndividualCartridge(
            cartridge_id="evolver",
            specialty="review",
            system_prompt="Review carefully.",
            persona_code="+-+-+",
            dyadic_seat="a_2",
            version="2.0.0",
        )
        evolved = cart.with_lesson("never swallow errors")
        assert evolved.persona_code == "+-+-+"
        assert evolved.dyadic_seat == "a_2"
        assert evolved.version == "2.0.1"
        assert "never swallow errors" in evolved.evolved_scars

    def test_long_prompt_and_scars_not_truncated_at_400_chars(self) -> None:
        long_prompt = "P" * 500
        long_scar = "S" * 450
        cart = IndividualCartridge(
            cartridge_id="long_cart",
            specialty="deep_work",
            system_prompt=long_prompt,
            evolved_scars=(long_scar,),
            persona_code="+-+-+",
            dyadic_seat="a_2",
        )
        rendered = cart.render_system_prompt()
        assert len(rendered) > 1000
        assert long_prompt in rendered
        assert long_scar in rendered


class TestSquadProcessUncorked:
    def test_cpu_multiplier_cap_removed_from_source(self) -> None:
        src = inspect.getsource(squad_process)
        assert "cpus * 8" not in src
        assert "cpu_budget" not in src

    def test_compute_adaptive_concurrency_scales_beyond_cpus_times_8(self) -> None:
        workers = compute_adaptive_concurrency(
            100,
            os_cpu_count=2,
            available_ram_mb=4096,
            ram_mb_per_worker=16,
        )
        assert workers == 100

    def test_compute_adaptive_concurrency_respects_pressure_factor(self) -> None:
        workers = compute_adaptive_concurrency(
            100,
            os_cpu_count=2,
            available_ram_mb=4096,
            pressure_factor=0.25,
            ram_mb_per_worker=16,
        )
        assert workers == 25

    def test_autonomic_runner_delegates_to_aimd_controller(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events: list[str] = []
        orig_on_success = AIMDBackpressureController.on_success
        orig_on_rl = AIMDBackpressureController.on_rate_limit

        def _spy_success(self: AIMDBackpressureController) -> int:
            events.append("success")
            return orig_on_success(self)

        def _spy_rl(self: AIMDBackpressureController, retry_after_s: float | None = None) -> tuple[int, float]:
            events.append("rate_limit")
            return orig_on_rl(self, retry_after_s)

        monkeypatch.setattr(AIMDBackpressureController, "on_success", _spy_success)
        monkeypatch.setattr(AIMDBackpressureController, "on_rate_limit", _spy_rl)

        cart = IndividualCartridge("worker", "test", "Return JSON.")
        topo = SquadTopology(
            topology_id="t_aimd",
            name="AIMD test",
            slots=(
                SquadMemberSlot("s0_a", "proposer", cart, stage=0),
                SquadMemberSlot("s1_a", "synthesizer", cart, stage=1),
            ),
        )
        runner = AutonomicProcessRunner(telemetry_path=tmp_path / "telemetry.jsonl")
        res = runner.run(
            topo,
            {"q": "ping"},
            client_fn=lambda _payload: _fake_chat_response({"answer": "pong"}),
        )
        assert res.ok is True
        assert events == ["success", "success"]


class TestBAIRacerAndPersonaAdapters:
    def test_eq1_confidence_width_and_bonferroni_delta_prime(self) -> None:
        racer = _FallbackNormalMixtureBAIRacer(
            ["arm_a", "arm_b", "arm_c", "arm_d"],
            sigma=6.3369,
            rho=30.0,
            alpha=0.05,
        )
        expected_dp = 0.05 / 3.0
        assert racer.delta_prime == pytest.approx(expected_dp, rel=1e-12)

        n = 10
        expected_w = 6.3369 * math.sqrt(
            ((n + 30.0) / (n**2)) * math.log((n + 30.0) / (30.0 * (expected_dp**2)))
        )
        assert racer.confidence_width(n) == pytest.approx(expected_w, rel=1e-12)

    def test_clear_leader_eliminates_inferior_arm_and_roundtrips_disk(self, tmp_path: Path) -> None:
        racer = NormalMixtureBAIRacer(
            ["orion", "placebo"],
            sigma=0.2,
            rho=10.0,
            alpha=0.05,
        )
        for _ in range(15):
            racer.record("orion", 0.95)
            racer.record("placebo", 0.15)

        assert "placebo" in racer.eliminated_arms
        assert racer.active_arms == ("orion",)
        assert racer.winner == "orion"

        state_file = tmp_path / "bai_state.json"
        racer.save(state_file)
        loaded = NormalMixtureBAIRacer.load(state_file)
        assert loaded.active_arms == racer.active_arms
        assert loaded.eliminated_arms == racer.eliminated_arms
        assert loaded.winner == "orion"
        assert loaded.mean("orion") == pytest.approx(0.95, rel=1e-9)

    def test_calibrate_sigma_from_pilot_returns_positive_finite(self) -> None:
        sigma = calibrate_sigma_from_pilot([1.0, 2.0, 3.0, 4.0, 5.0])
        assert math.isfinite(sigma) and sigma > 0.0
        assert calibrate_sigma_from_pilot([]) == 1.0
        sigma_const = calibrate_sigma_from_pilot([2.0, 2.0, 2.0])
        assert math.isfinite(sigma_const) and sigma_const > 0.0

    def test_normalize_persona_code_duck_typed_big_five(self) -> None:
        assert normalize_persona_code("+-+-+") == "+-+-+"
        duck_float = SimpleNamespace(
            extraversion=0.8,
            agreeableness=-0.4,
            conscientiousness=0.9,
            neuroticism=-0.7,
            openness=0.5,
        )
        assert normalize_persona_code(duck_float) == "+-+-+"
        duck_sign = SimpleNamespace(
            extraversion="+",
            agreeableness="-",
            conscientiousness="+",
            neuroticism="-",
            openness="+",
        )
        assert normalize_persona_code(duck_sign) == "+-+-+"
        duck_pole = SimpleNamespace(pole_code="-++--")
        assert normalize_persona_code(duck_pole) == "-++--"

        with pytest.raises(ValueError):
            normalize_persona_code("invalid")

    def test_compile_persona_prompt_contract_strict_guard(self) -> None:
        prompt = compile_persona_prompt(
            "+-+-+",
            seat="a_2",
            regime="contract_strict",
            craft_lens="Blood S0 invariant check.",
        )
        assert "CONTRACT_CHALLENGE" in prompt
        assert "Blood S0 invariant check." in prompt


class TestHyperSquadDyadicRunner:
    def test_one_round_dyadic_hyper_squad_prompts_routing_and_bai(self) -> None:
        seen_payloads: list[dict[str, Any]] = []

        def _client(payload: dict[str, Any]) -> dict[str, Any]:
            seen_payloads.append(payload)
            sys_prompt = payload["messages"][0]["content"]
            if "Seat: a_1 Proposer" in sys_prompt:
                return _fake_chat_response(
                    {
                        "proposal": "split_cache",
                        "confidence": 0.9,
                        "disagreement": 0.05,
                        "perturbation_delta": 0.05,
                    }
                )
            return _fake_chat_response(
                {
                    "synthesis": "tiered_cache",
                    "confidence": 0.95,
                    "disagreement": 0.05,
                    "perturbation_delta": 0.05,
                }
            )

        runner = HyperSquadRunner(daily_budget_usd=None, auto_provider_routing=True)
        res = runner.run_dyadic_hyper_squad(
            {"problem": "reduce tail latency"},
            a1_personas=["+++++", "-++++"],
            a2_persona_code="+-+-+",
            rounds=1,
            client_fn=_client,
        )

        assert res["ok"] is True
        assert res["topology"] == "a_1->a_2"
        assert res["shadow_eval_count"] == 0
        assert res["aggregate_outcome"] == "act"
        assert len(res["round_history"]) == 1
        assert len(res["bai_updates"]) == 2

        # Check outbound payloads: 2 a_1 calls + 1 a_2 call
        assert len(seen_payloads) == 3
        a1_payloads = [p for p in seen_payloads if "Seat: a_1 Proposer" in p["messages"][0]["content"]]
        a2_payloads = [p for p in seen_payloads if "Seat: a_2 Synthesizer" in p["messages"][0]["content"]]
        assert len(a1_payloads) == 2
        assert len(a2_payloads) == 1

        # Verify OpenRouter price routing preserved with zero max_price when uncapped
        for p in seen_payloads:
            assert p["provider"]["sort"] == "price"
            assert "max_price" not in p["provider"]

        # Verify a_2 receives antagonistic PersonaLLM prompt + a_1 proposals
        a2_sys = a2_payloads[0]["messages"][0]["content"]
        a2_user = a2_payloads[0]["messages"][1]["content"]
        assert "antagonistic" in a2_sys
        assert "a1_proposals" in a2_user
        assert "split_cache" in a2_user

    def test_two_round_dyadic_topology_alternates_rounds(self) -> None:
        runner = HyperSquadRunner(daily_budget_usd=None)
        res = runner.run_dyadic_hyper_squad(
            {"problem": "design protocol"},
            a1_personas=["+++++", "+-+++"],
            a2_persona_code="+-+-+",
            rounds=2,
            client_fn=lambda _p: _fake_chat_response(
                {
                    "text": "ok",
                    "confidence": 0.92,
                    "disagreement": 0.04,
                    "perturbation_delta": 0.04,
                }
            ),
        )
        assert res["ok"] is True
        assert res["rounds"] == 2
        assert res["topology"] == "a_1->a_2->a_1->a_2"
        assert len(res["round_history"]) == 2
        assert len(res["bai_updates"]) == 4

    @pytest.mark.parametrize(
        ("conf", "dis", "delta", "expected_outcome"),
        [
            (0.95, 0.05, 0.05, "act"),
            (0.70, 0.20, 0.15, "escalate"),
            (0.20, 0.80, 0.80, "hold"),
        ],
    )
    def test_jev_three_outcome_perturbation_gate_flips_outcome(
        self,
        conf: float,
        dis: float,
        delta: float,
        expected_outcome: str,
    ) -> None:
        runner = HyperSquadRunner(daily_budget_usd=None)
        res = runner.run_dyadic_hyper_squad(
            {"problem": "gate check"},
            a1_personas=["+++++"],
            a2_persona_code="+-+-+",
            rounds=1,
            client_fn=lambda _p: _fake_chat_response(
                {
                    "confidence": conf,
                    "disagreement": dis,
                    "perturbation_delta": delta,
                }
            ),
        )
        assert res["aggregate_outcome"] == expected_outcome
