"""Behavioral red-team tests for fractalpus.stigmergic_board.swarm_thermodynamics."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.stigmergic_board.board import StigmergicBoard
from fractalpus.stigmergic_board.privacy import PrivacyViolationError
from fractalpus.stigmergic_board.swarm_thermodynamics import (
    CandidateArm,
    SwarmThermodynamicsController,
    ThermoRouteReceipt,
    ThermoState,
    ThermoTickReceipt,
)


def _synthetic_gh_token() -> str:
    return "ghp_" + "A" * 24


def _synthetic_sk_token() -> str:
    return "sk-" + "B" * 24


def _expected_gibbs(
    arms: list[CandidateArm],
    temperature: float,
    eps: float,
) -> tuple[dict[str, float], float, float, float]:
    scores = [(a.pheromone_strength - max(0.0, a.repel_strength) - a.energy_cost) / temperature for a in arms]
    max_s = max(scores)
    exps = [math.exp(s - max_s) for s in scores]
    denom = sum(exps)
    n = len(arms)
    probs = [(1.0 - eps) * (e / denom) + (eps / n) for e in exps]
    entropy = -sum(p * math.log(p) for p in probs if p > 0.0)
    expected_energy = sum(p * a.energy_cost for p, a in zip(probs, arms))
    free_energy = expected_energy - temperature * entropy
    return {a.arm_id: p for a, p in zip(arms, probs)}, entropy, expected_energy, free_energy


class TestGibbsAndNumericalStability:
    def test_exact_gibbs_probabilities_and_sum_to_one(self) -> None:
        state = ThermoState(temperature=1.7, exploration_floor=0.08)
        ctrl = SwarmThermodynamicsController(state=state)
        arms = [
            CandidateArm(arm_id="a", scope="mod/a", pheromone_strength=2.5, energy_cost=0.4, repel_strength=0.1),
            CandidateArm(arm_id="b", scope="mod/b", pheromone_strength=1.2, energy_cost=0.9, repel_strength=0.3),
            CandidateArm(arm_id="c", scope="mod/c", pheromone_strength=0.3, energy_cost=0.2, repel_strength=1.5),
        ]

        receipt = ctrl.route(arms)
        exp_probs, exp_h, exp_e, exp_f = _expected_gibbs(arms, state.temperature, state.exploration_floor)

        assert math.isclose(sum(receipt.probabilities.values()), 1.0, abs_tol=1e-12)
        for arm_id, expected_p in exp_probs.items():
            assert math.isclose(receipt.probabilities[arm_id], expected_p, rel_tol=1e-12, abs_tol=1e-12)
        assert math.isclose(receipt.shannon_entropy, exp_h, rel_tol=1e-12, abs_tol=1e-12)
        assert math.isclose(receipt.expected_energy, exp_e, rel_tol=1e-12, abs_tol=1e-12)
        assert math.isclose(receipt.helmholtz_free_energy, exp_f, rel_tol=1e-12, abs_tol=1e-12)

    @pytest.mark.parametrize("temperature", [0.1, 1.0, 10.0])
    def test_extreme_scores_and_temperatures_stable_with_floor(self, temperature: float) -> None:
        eps = 0.06
        state = ThermoState(temperature=temperature, t_min=0.1, t_max=10.0, exploration_floor=eps)
        ctrl = SwarmThermodynamicsController(state=state)
        arms = [
            CandidateArm(arm_id="hi", scope="mod/hi", pheromone_strength=1e6, energy_cost=0.0),
            CandidateArm(arm_id="mid", scope="mod/mid", pheromone_strength=0.0, energy_cost=0.0),
            CandidateArm(arm_id="lo", scope="mod/lo", pheromone_strength=-1e6, energy_cost=1e6),
        ]

        receipt = ctrl.route(arms)
        floor_min = eps / len(arms)

        assert math.isclose(sum(receipt.probabilities.values()), 1.0, abs_tol=1e-12)
        assert math.isfinite(receipt.shannon_entropy)
        assert math.isfinite(receipt.expected_energy)
        assert math.isfinite(receipt.helmholtz_free_energy)
        for p in receipt.probabilities.values():
            assert math.isfinite(p)
            assert p >= floor_min - 1e-15


class TestEntropyAndHelmholtzFreeEnergy:
    def test_single_arm_entropy_is_zero(self) -> None:
        ctrl = SwarmThermodynamicsController(state=ThermoState(temperature=2.5, exploration_floor=0.1))
        arm = CandidateArm(arm_id="solo", scope="mod/solo", pheromone_strength=3.0, energy_cost=4.2)

        receipt = ctrl.route([arm])

        assert math.isclose(receipt.probabilities["solo"], 1.0, abs_tol=1e-12)
        assert math.isclose(receipt.shannon_entropy, 0.0, abs_tol=1e-12)
        assert math.isclose(receipt.expected_energy, 4.2, abs_tol=1e-12)
        assert math.isclose(receipt.helmholtz_free_energy, 4.2, abs_tol=1e-12)

    @pytest.mark.parametrize("n_arms", [2, 3, 5])
    def test_uniform_distribution_entropy_matches_log_n(self, n_arms: int) -> None:
        temp = 1.8
        energy = 1.5
        ctrl = SwarmThermodynamicsController(state=ThermoState(temperature=temp, exploration_floor=0.05))
        arms = [
            CandidateArm(arm_id=f"arm-{i}", scope=f"mod/arm-{i}", pheromone_strength=1.0, energy_cost=energy)
            for i in range(n_arms)
        ]

        receipt = ctrl.route(arms)
        expected_h = math.log(n_arms)
        expected_f = energy - temp * expected_h

        for p in receipt.probabilities.values():
            assert math.isclose(p, 1.0 / n_arms, abs_tol=1e-12)
        assert math.isclose(receipt.shannon_entropy, expected_h, rel_tol=1e-12, abs_tol=1e-12)
        assert math.isclose(receipt.expected_energy, energy, rel_tol=1e-12, abs_tol=1e-12)
        assert math.isclose(receipt.helmholtz_free_energy, expected_f, rel_tol=1e-12, abs_tol=1e-12)


class TestStationaryBalanceAndMonotonicTemperature:
    def test_entropy_collapse_heats_monotonically(self) -> None:
        state = ThermoState(
            temperature=0.5,
            t_min=0.1,
            t_max=10.0,
            h_target=0.8,
            deadband=0.05,
            kappa=0.5,
            exploration_floor=0.01,
        )
        ctrl = SwarmThermodynamicsController(state=state)
        collapsed_arms = [
            CandidateArm(arm_id="dom", scope="mod/dom", pheromone_strength=50.0, energy_cost=0.0),
            CandidateArm(arm_id="weak", scope="mod/weak", pheromone_strength=0.0, energy_cost=0.0),
        ]

        t0 = ctrl.state.temperature
        r1 = ctrl.tick(collapsed_arms)
        r2 = ctrl.tick(collapsed_arms)

        assert r1.action == "heat"
        assert r1.deadband_active is False
        assert r1.previous_temperature == pytest.approx(t0)
        assert r1.new_temperature > r1.previous_temperature
        assert r2.new_temperature > r1.new_temperature
        assert ctrl.state.tick_count == 2

    def test_repel_spike_heats_and_raises_evaporation_even_above_target_entropy(self) -> None:
        uniform_arms = [
            CandidateArm(arm_id="a", scope="mod/a", pheromone_strength=1.0, energy_cost=0.0),
            CandidateArm(arm_id="b", scope="mod/b", pheromone_strength=1.0, energy_cost=0.0),
            CandidateArm(arm_id="c", scope="mod/c", pheromone_strength=1.0, energy_cost=0.0),
        ]
        # log(3) ~= 1.0986 > h_target (0.4)
        state = ThermoState(temperature=1.0, h_target=0.4, repel_heat_gain=0.8, deadband=0.05, cooling_hysteresis=0.1)
        ctrl = SwarmThermodynamicsController(state=state)
        evap_before = ctrl.evaporation_rate()

        receipt = ctrl.tick(uniform_arms, repel_spike=1.2)

        assert receipt.shannon_entropy > state.h_target
        assert receipt.action == "heat"
        assert receipt.deadband_active is False
        assert receipt.new_temperature > receipt.previous_temperature
        assert receipt.evaporation_rate > evap_before
        assert ctrl.state.tick_count == 1

    def test_deadband_holds_temperature_unchanged(self) -> None:
        arms = [
            CandidateArm(arm_id="a", scope="mod/a", pheromone_strength=1.0, energy_cost=0.0),
            CandidateArm(arm_id="b", scope="mod/b", pheromone_strength=1.0, energy_cost=0.0),
        ]
        exact_h = math.log(2)
        state = ThermoState(temperature=2.0, h_target=exact_h + 0.02, deadband=0.05)
        ctrl = SwarmThermodynamicsController(state=state)

        receipt = ctrl.tick(arms, repel_spike=0.0, verified_win=False)

        assert receipt.action == "hold_deadband"
        assert receipt.deadband_active is True
        assert receipt.new_temperature == pytest.approx(2.0)
        assert ctrl.state.temperature == pytest.approx(2.0)
        assert ctrl.state.tick_count == 1

    def test_verified_win_cools_and_raises_reinforcement_rate(self) -> None:
        arms = [
            CandidateArm(arm_id="a", scope="mod/a", pheromone_strength=1.0, energy_cost=0.0),
            CandidateArm(arm_id="b", scope="mod/b", pheromone_strength=1.0, energy_cost=0.0),
        ]
        state = ThermoState(temperature=3.0, h_target=math.log(2), deadband=0.05)
        ctrl = SwarmThermodynamicsController(state=state)
        reinf_before = ctrl.reinforcement_rate()

        receipt = ctrl.tick(arms, verified_win=True)

        assert receipt.action == "cool"
        assert receipt.deadband_active is False
        assert receipt.new_temperature < receipt.previous_temperature
        assert receipt.reinforcement_rate > reinf_before
        assert ctrl.state.tick_count == 1

    def test_cooling_hysteresis_damps_mild_negative_error_while_heating_responds_immediately(self) -> None:
        arms = [
            CandidateArm(arm_id="a", scope="mod/a", pheromone_strength=1.0, energy_cost=0.0),
            CandidateArm(arm_id="b", scope="mod/b", pheromone_strength=1.0, energy_cost=0.0),
        ]
        entropy_two = math.log(2)

        # Mild negative error: err = -0.08, |err| > deadband (0.05) but <= cooling_hysteresis (0.15)
        cool_ctrl = SwarmThermodynamicsController(
            state=ThermoState(
                temperature=2.0,
                h_target=entropy_two - 0.08,
                deadband=0.05,
                cooling_hysteresis=0.15,
            )
        )
        cool_receipt = cool_ctrl.tick(arms)
        assert cool_receipt.action == "hold_deadband"
        assert cool_receipt.deadband_active is True
        assert cool_receipt.new_temperature == pytest.approx(2.0)

        # Symmetric mild positive error: err = +0.08 > deadband (0.05) heats immediately
        heat_ctrl = SwarmThermodynamicsController(
            state=ThermoState(
                temperature=2.0,
                h_target=entropy_two + 0.08,
                deadband=0.05,
                cooling_hysteresis=0.15,
            )
        )
        heat_receipt = heat_ctrl.tick(arms)
        assert heat_receipt.action == "heat"
        assert heat_receipt.deadband_active is False
        assert heat_receipt.new_temperature > 2.0

        # Stronger negative error beyond cooling_hysteresis cools
        strong_cool_ctrl = SwarmThermodynamicsController(
            state=ThermoState(
                temperature=2.0,
                h_target=entropy_two - 0.3,
                deadband=0.05,
                cooling_hysteresis=0.15,
            )
        )
        strong_cool_receipt = strong_cool_ctrl.tick(arms)
        assert strong_cool_receipt.action == "cool"
        assert strong_cool_receipt.deadband_active is False
        assert strong_cool_receipt.new_temperature < 2.0


class TestBoundedRates:
    def test_evaporation_and_reinforcement_exact_bounds_and_monotonicity(self) -> None:
        state = ThermoState(
            t_min=1.0,
            t_max=5.0,
            temperature=3.0,
            lambda_min=0.02,
            lambda_max=0.42,
            alpha_min=0.15,
            alpha_max=0.95,
        )
        ctrl = SwarmThermodynamicsController(state=state)

        assert math.isclose(ctrl.evaporation_rate(1.0), 0.02, abs_tol=1e-12)
        assert math.isclose(ctrl.evaporation_rate(3.0), 0.22, abs_tol=1e-12)
        assert math.isclose(ctrl.evaporation_rate(5.0), 0.42, abs_tol=1e-12)

        assert math.isclose(ctrl.reinforcement_rate(1.0), 0.95, abs_tol=1e-12)
        assert math.isclose(ctrl.reinforcement_rate(3.0), 0.55, abs_tol=1e-12)
        assert math.isclose(ctrl.reinforcement_rate(5.0), 0.15, abs_tol=1e-12)

        temps = [1.0, 2.0, 3.0, 4.0, 5.0]
        evaps = [ctrl.evaporation_rate(t) for t in temps]
        reinfs = [ctrl.reinforcement_rate(t) for t in temps]
        assert all(evaps[i] < evaps[i + 1] for i in range(len(evaps) - 1))
        assert all(reinfs[i] > reinfs[i + 1] for i in range(len(reinfs) - 1))


class TestPreRoutingSafetyFilter:
    def test_filters_unsafe_blank_and_secret_arms(self) -> None:
        gh_secret = _synthetic_gh_token()
        sk_secret = _synthetic_sk_token()
        ctrl = SwarmThermodynamicsController()
        arms = [
            CandidateArm(arm_id="good", scope="pkg/good", pheromone_strength=1.0, energy_cost=0.1),
            CandidateArm(arm_id="unsafe_flag", scope="pkg/unsafe", pheromone_strength=99.0, energy_cost=0.0, safe=False),
            CandidateArm(arm_id="   ", scope="pkg/blank_id", pheromone_strength=50.0, energy_cost=0.0),
            CandidateArm(arm_id="blank_scope", scope="  \t ", pheromone_strength=50.0, energy_cost=0.0),
            CandidateArm(arm_id="secret_gh", scope=f"pkg/{gh_secret}", pheromone_strength=50.0, energy_cost=0.0),
            CandidateArm(arm_id="secret_sk", scope=f"pkg/{sk_secret}", pheromone_strength=50.0, energy_cost=0.0),
        ]

        receipt = ctrl.route(arms)

        assert "good" in receipt.probabilities
        assert len(receipt.probabilities) == 1
        assert receipt.selected_arm == "good"
        assert set(receipt.filtered_unsafe_arms) == {
            "unsafe_flag",
            "   ",
            "blank_scope",
            "secret_gh",
            "secret_sk",
        }

    def test_raises_when_empty_or_all_filtered(self) -> None:
        ctrl = SwarmThermodynamicsController()
        with pytest.raises(ValueError, match="No safe candidates"):
            ctrl.route([])
        with pytest.raises(ValueError, match="No safe candidates"):
            ctrl.route(
                [
                    CandidateArm(arm_id="bad1", scope="pkg/bad", pheromone_strength=1.0, energy_cost=0.0, safe=False),
                    CandidateArm(arm_id="bad2", scope=f"pkg/{_synthetic_gh_token()}", pheromone_strength=1.0, energy_cost=0.0),
                ]
            )


class TestSerializationAndValidation:
    def test_state_round_trip_and_temperature_clamping(self) -> None:
        original = ThermoState(
            temperature=2.2,
            t_min=0.2,
            t_max=8.0,
            h_target=0.9,
            kappa=0.4,
            deadband=0.04,
            exploration_floor=0.07,
            repel_heat_gain=0.6,
            cooling_hysteresis=0.12,
            lambda_min=0.03,
            lambda_max=0.45,
            alpha_min=0.2,
            alpha_max=0.9,
            tick_count=5,
        )
        restored = ThermoState.from_dict(original.to_dict())
        assert restored == original

        assert ThermoState(temperature=-5.0, t_min=0.5, t_max=4.0).temperature == pytest.approx(0.5)
        assert ThermoState(temperature=99.0, t_min=0.5, t_max=4.0).temperature == pytest.approx(4.0)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"temperature": float("nan")},
            {"temperature": float("inf")},
            {"t_min": 0.0},
            {"t_min": -1.0},
            {"t_min": 5.0, "t_max": 2.0},
            {"exploration_floor": -0.01},
            {"exploration_floor": 1.0},
            {"lambda_min": 0.6, "lambda_max": 0.2},
            {"alpha_min": 0.9, "alpha_max": 0.1},
        ],
    )
    def test_state_validation_rejects_invalid_params(self, kwargs: dict[str, float]) -> None:
        with pytest.raises(ValueError):
            ThermoState(**kwargs)

    def test_receipt_serialization_includes_schema_versions(self) -> None:
        ctrl = SwarmThermodynamicsController()
        arms = [
            CandidateArm(arm_id="x", scope="mod/x", pheromone_strength=1.0, energy_cost=0.1),
            CandidateArm(arm_id="y", scope="mod/y", pheromone_strength=0.5, energy_cost=0.2),
        ]
        route_receipt = ctrl.route(arms)
        tick_receipt = ctrl.tick(arms)

        assert isinstance(route_receipt, ThermoRouteReceipt)
        assert isinstance(tick_receipt, ThermoTickReceipt)
        assert route_receipt.to_dict()["schema_version"] == "ThermoRouteReceiptV1"
        assert tick_receipt.to_dict()["schema_version"] == "ThermoTickReceiptV1"


class TestDeterministicAndSeededRouting:
    def test_deterministic_argmax_and_reproducible_seeded_sampling(self) -> None:
        ctrl = SwarmThermodynamicsController(state=ThermoState(temperature=0.5, exploration_floor=0.1))
        arms = [
            CandidateArm(arm_id="best", scope="mod/best", pheromone_strength=10.0, energy_cost=0.0),
            CandidateArm(arm_id="underdog", scope="mod/underdog", pheromone_strength=0.0, energy_cost=5.0),
        ]

        for _ in range(10):
            assert ctrl.route(arms, seed=None).selected_arm == "best"

        first = ctrl.route(arms, seed=42).selected_arm
        for _ in range(10):
            assert ctrl.route(arms, seed=42).selected_arm == first

        picks = {ctrl.route(arms, seed=seed).selected_arm for seed in range(250)}
        assert "best" in picks
        assert "underdog" in picks


class TestStigmergicBoardIntegration:
    def test_route_from_board_requires_board(self) -> None:
        ctrl = SwarmThermodynamicsController(board=None)
        with pytest.raises(ValueError, match="StigmergicBoard is required"):
            ctrl.route_from_board(["mod/a", "mod/b"])

    def test_route_from_board_prefers_attract_and_suppresses_repel(self, tmp_path: Path) -> None:
        board = StigmergicBoard(board_dir=tmp_path / "board")
        try:
            board.post(kind="attract", scope="svc/hot", summary="strong verified trail", strength=1.0)
            board.post(kind="attract", scope="svc/hot", summary="second reinforcing trail", strength=0.9)
            board.post(kind="attract", scope="svc/neutral", summary="weak signal", strength=0.2)
            board.post(kind="repel", scope="svc/deadend", summary="confirmed dead end", strength=1.0)
            board.post(kind="repel", scope="svc/deadend", summary="repeated failure", strength=1.0)

            ctrl = SwarmThermodynamicsController(board=board, state=ThermoState(temperature=0.8, exploration_floor=0.05))
            receipt = ctrl.route_from_board(["svc/hot", "svc/neutral", "svc/deadend"])

            assert receipt.selected_arm == "svc/hot"
            assert receipt.probabilities["svc/hot"] > receipt.probabilities["svc/neutral"]
            assert receipt.probabilities["svc/neutral"] > receipt.probabilities["svc/deadend"]
        finally:
            board.close()

    def test_reinforce_verified_fail_closed_and_persists_when_verified(self, tmp_path: Path) -> None:
        board = StigmergicBoard(board_dir=tmp_path / "board")
        try:
            ctrl = SwarmThermodynamicsController(board=board, state=ThermoState(temperature=1.0))

            rejected = ctrl.reinforce_verified(
                scope="svc/alpha",
                summary="unverified claim",
                receipt_id="rcpt-1",
                verified=False,
            )
            assert rejected["accepted"] is False
            assert rejected["reinforced"] is False
            assert rejected["reason"] == "unverified_receipt_rejected"
            assert board.recall("svc/alpha", kind="attract", min_strength=0.0) == []

            missing_id = ctrl.reinforce_verified(
                scope="svc/alpha",
                summary="verified but missing id",
                receipt_id="   ",
                verified=True,
            )
            assert missing_id["accepted"] is False
            assert missing_id["reinforced"] is False
            assert missing_id["reason"] == "missing_receipt_id"
            assert board.recall("svc/alpha", kind="attract", min_strength=0.0) == []

            with pytest.raises(PrivacyViolationError):
                ctrl.reinforce_verified(
                    scope="svc/alpha",
                    summary=f"leak {_synthetic_sk_token()}",
                    receipt_id="rcpt-secret-1",
                    verified=True,
                )
            with pytest.raises(PrivacyViolationError):
                ctrl.reinforce_verified(
                    scope=f"svc/{_synthetic_gh_token()}",
                    summary="clean summary",
                    receipt_id="rcpt-secret-2",
                    verified=True,
                )
            assert board.recall("svc/alpha", kind="attract", min_strength=0.0) == []

            first = ctrl.reinforce_verified(
                scope="svc/alpha",
                summary="verified path",
                receipt_id="rcpt-ok-1",
                verified=True,
                author_cid="worker-1",
            )
            assert first["accepted"] is True
            assert first["reinforced"] is True
            created_hits = board.recall("svc/alpha", kind="attract", min_strength=0.0)
            assert len(created_hits) == 1
            assert created_hits[0].pheromone_id == first["pheromone_id"]
            initial_access_count = created_hits[0].access_count

            second = ctrl.reinforce_verified(
                scope="svc/alpha",
                summary="verified path again",
                receipt_id="rcpt-ok-2",
                verified=True,
                author_cid="worker-2",
            )
            assert second["accepted"] is True
            assert second["reinforced"] is True
            assert second["pheromone_id"] == first["pheromone_id"]
            updated_hits = board.recall("svc/alpha", kind="attract", min_strength=0.0)
            assert len(updated_hits) == 1
            assert updated_hits[0].access_count == initial_access_count + 1
        finally:
            board.close()


def test_telemetry_emits_decision_contract_and_effect_behavioral_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    board = StigmergicBoard(board_dir=tmp_path / "board")
    try:
        ctrl = SwarmThermodynamicsController(board=board, state=ThermoState(temperature=1.0))
        arms = [
            CandidateArm(arm_id="a", scope="svc/a", pheromone_strength=2.0, energy_cost=0.1),
            CandidateArm(arm_id="b", scope="svc/b", pheromone_strength=0.5, energy_cost=0.2),
        ]
        ctrl.route(arms)
        ctrl.tick(arms, repel_spike=1.0)
        ctrl.reinforce_verified(
            scope="svc/a",
            summary="verified telemetry path",
            receipt_id="rcpt-tele-1",
            verified=True,
        )
    finally:
        board.close()

    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    thermo_rows = [
        row
        for row in rows
        if row.get("organ_id") == "fractalpus.stigmergic_board.swarm_thermodynamics"
    ]
    phases = {row.get("phase") for row in thermo_rows}
    assert {
        "swarm_thermodynamics:route",
        "swarm_thermodynamics:tick",
        "swarm_thermodynamics:reinforce_verified",
    }.issubset(phases)

    for expected_phase in (
        "swarm_thermodynamics:route",
        "swarm_thermodynamics:tick",
        "swarm_thermodynamics:reinforce_verified",
    ):
        matching = [r for r in thermo_rows if r.get("phase") == expected_phase]
        assert matching
        detail = matching[-1]["detail"]
        contract = detail["decision_contract"]
        effect = detail["decision_effect"]
        assert contract["schema_version"] == "DecisionContractV1"
        assert contract["producer_id"] == "fractalpus.stigmergic_board.swarm_thermodynamics"
        assert contract["identified_consumer"] == "fractalpus.stigmergic_board.board"
        assert effect["schema_version"] == "DecisionEffectV1"
        assert effect["behavioral_delta"]["changed"] is True
        assert effect["behavioral_delta"]["receipt_id"]
