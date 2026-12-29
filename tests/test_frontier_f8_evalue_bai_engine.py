"""Red-team falsification tests for fractalpus.arena_v2.evalue_bai_router."""

from __future__ import annotations

import math
import pathlib
import random
import re
from typing import Any

import pytest

from fractalpus.arena_v2.evalue_bai_router import (
    DEFAULT_DELTA,
    DEFAULT_NUM_GRID_BINS,
    ORGAN_ID,
    SCHEMA_VERSION,
    ArmSpec,
    ArmStats,
    BenchmarkResult,
    EpochSnapshot,
    EValueBAIRouter,
    ObservationReceipt,
    PageHinkleyShiftMonitor,
    PairwiseEProcessState,
    PairwiseGRAPAEProcess,
    SelectionDecision,
    ShiftReopenReceiptV1,
    run_bai_benchmark,
    verify_f8_invariants,
)

ENGINE_PATH = (
    pathlib.Path(__file__).resolve().parent.parent
    / "fractalpus"
    / "arena_v2"
    / "evalue_bai_router.py"
)


def _is_valid_sha256(value: str) -> bool:
    return bool(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value))


def _make_standard_arms() -> list[ArmSpec]:
    return [
        ArmSpec(arm_id="arm_a", kind="policy_alpha", unit_cost=1.0, expected_latency_ms=100.0),
        ArmSpec(arm_id="arm_b", kind="policy_beta", unit_cost=1.5, expected_latency_ms=150.0),
        ArmSpec(arm_id="arm_c", kind="policy_gamma", unit_cost=2.0, expected_latency_ms=200.0),
    ]


class TestConstantsAndDataclassRoundTrip:
    """Public contract smoke checks for constants and JSON round-trip helpers."""

    def test_constants_are_populated(self) -> None:
        assert isinstance(SCHEMA_VERSION, str) and SCHEMA_VERSION
        assert 0.0 < DEFAULT_DELTA < 1.0
        assert isinstance(DEFAULT_NUM_GRID_BINS, int) and DEFAULT_NUM_GRID_BINS >= 4
        assert ORGAN_ID == "fractalpus.arena_v2.evalue_bai_router"

    def test_dataclass_round_trips(self) -> None:
        spec = ArmSpec(
            arm_id="cell_0",
            kind="custom_verifier_quorum",
            unit_cost=2.25,
            expected_latency_ms=42.5,
            metadata={"quorum": 3, "tags": ["v1", "prod"]},
        )
        assert ArmSpec.from_dict(spec.to_dict()) == spec

        stats = ArmStats(
            arm_id="cell_0",
            pulls=5,
            reward_sum=3.5,
            reward_sq_sum=2.6,
            total_cost=11.25,
            total_latency_ms=212.5,
            empirical_mean=0.7,
            empirical_variance=0.03,
            active=True,
            eliminated_by=None,
            eliminated_at_step=None,
        )
        assert ArmStats.from_dict(stats.to_dict()) == stats

        pair_state = PairwiseEProcessState(
            winner_arm_id="a",
            loser_arm_id="b",
            log_evalue=2.5,
            threshold_log_evalue=3.0,
            pulls_winner=10,
            pulls_loser=9,
            eliminated=False,
        )
        assert PairwiseEProcessState.from_dict(pair_state.to_dict()) == pair_state

        snap = EpochSnapshot(
            epoch_id=0,
            started_at_step=0,
            ended_at_step=25,
            total_pulls=25,
            total_cost=30.0,
            winner_arm_id="a",
            active_arms=["a"],
            eliminated_arms=["b"],
            arm_means={"a": 0.85, "b": 0.25},
            pairwise_log_evalues={"a>b": 3.4},
            digest_sha256="a" * 64,
            timestamp_utc="2026-12-29T00:00:00Z",
        )
        assert EpochSnapshot.from_dict(snap.to_dict()) == snap

        shift = ShiftReopenReceiptV1(
            receipt_id="b" * 64,
            epoch_from=0,
            epoch_to=1,
            trigger_arm_id="a",
            baseline_mean=0.85,
            recent_mean=0.25,
            ph_statistic=2.9,
            ph_threshold=2.4,
            preserved_audit_digest="a" * 64,
            reopened_arms=["a", "b"],
            timestamp_utc="2026-12-29T00:05:00Z",
        )
        assert ShiftReopenReceiptV1.from_dict(shift.to_dict()) == shift

        sel = SelectionDecision(
            arm_id="a",
            contender_pair=("a", "b"),
            is_identified=False,
            winner_arm_id=None,
            active_arms=["a", "b"],
            eliminated_arms=[],
            min_leader_log_evalue=0.4,
            threshold_log_evalue=3.0,
            epoch_id=0,
            total_pulls=4,
            total_cost=5.0,
            reason="neyman_allocation",
            receipt_id="c" * 64,
        )
        assert SelectionDecision.from_dict(sel.to_dict()) == sel

        obs = ObservationReceipt(
            arm_id="a",
            reward=0.8,
            cost=1.0,
            latency_ms=100.0,
            step=1,
            epoch_id=0,
            bet_fractions_used={"a>b": 0.0},
            newly_eliminated=[],
            is_identified=False,
            winner_arm_id=None,
            shift_reopen_receipt=shift,
            active_arms=["a", "b"],
            threshold_log_evalue=3.0,
            receipt_id="d" * 64,
        )
        assert ObservationReceipt.from_dict(obs.to_dict()) == obs

        bench = BenchmarkResult(
            schema_version=SCHEMA_VERSION,
            seed=42,
            num_runs=10,
            delta=0.05,
            empirical_misidentification_rate=0.0,
            misidentification_bound_ok=True,
            mean_bai_samples=50.0,
            mean_uniform_samples=120.0,
            sample_savings_ratio=2.4,
            mean_bai_cost=60.0,
            mean_uniform_cost=180.0,
            cost_savings_ratio=3.0,
            shift_detected=True,
            shift_recovered_new_best=True,
            shift_receipt_count=1,
            digest_sha256="e" * 64,
        )
        assert BenchmarkResult.from_dict(bench.to_dict()) == bench


class TestPredictabilityFtMinus1:
    """F_{t-1}-predictability red-team falsification tests."""

    def test_initial_step_bets_are_strictly_zero_and_independent_of_rt(self) -> None:
        router = EValueBAIRouter(_make_standard_arms(), delta=0.05)
        state = router.to_dict()
        clone_low = EValueBAIRouter.from_dict(state)
        clone_high = EValueBAIRouter.from_dict(state)

        receipt_low = clone_low.observe("arm_a", 0.05)
        receipt_high = clone_high.observe("arm_a", 0.95)

        assert receipt_low.bet_fractions_used
        assert receipt_low.bet_fractions_used == receipt_high.bet_fractions_used
        for bet in receipt_low.bet_fractions_used.values():
            assert bet == 0.0

    def test_post_warmup_bets_are_bit_for_bit_identical_for_extreme_rt(self) -> None:
        router = EValueBAIRouter(_make_standard_arms(), delta=0.05, enable_shift_monitor=False)
        rng = random.Random(123)
        for _ in range(18):
            arm_id = router.select().arm_id
            reward = 0.85 if arm_id == "arm_a" else (0.55 if arm_id == "arm_b" else 0.25)
            noisy = max(0.0, min(1.0, reward + rng.uniform(-0.1, 0.1)))
            router.observe(arm_id, noisy)

        target_arm = "arm_a"
        predicted_before = router.predict_bets_for_arm(target_arm)
        snapshot = router.to_dict()
        clone_low = EValueBAIRouter.from_dict(snapshot)
        clone_high = EValueBAIRouter.from_dict(snapshot)

        r_low = clone_low.observe(target_arm, 0.05)
        r_high = clone_high.observe(target_arm, 0.95)

        assert r_low.bet_fractions_used == r_high.bet_fractions_used
        assert r_low.bet_fractions_used == predicted_before
        assert any(v > 0.0 for v in r_low.bet_fractions_used.values())

    def test_pairwise_grapa_predict_bin_bets_before_and_after_update(self) -> None:
        proc = PairwiseGRAPAEProcess("arm_i", "arm_j", num_grid_bins=20)
        assert all(b == 0.0 for b in proc.predict_bin_bets("i"))
        assert all(b == 0.0 for b in proc.predict_bin_bets("j"))

        for _ in range(6):
            proc.update("i", 0.85)
            proc.update("j", 0.20)

        snap = proc.to_dict()
        c_low = PairwiseGRAPAEProcess.from_dict(snap)
        c_high = PairwiseGRAPAEProcess.from_dict(snap)

        pre_i_low = c_low.predict_bin_bets("i")
        pre_i_high = c_high.predict_bin_bets("i")
        pre_j_low = c_low.predict_bin_bets("j")
        pre_j_high = c_high.predict_bin_bets("j")

        assert pre_i_low == pre_i_high
        assert pre_j_low == pre_j_high
        assert any(b > 0.0 for b in pre_i_low)
        assert any(b > 0.0 for b in pre_j_low)

        c_low.update("i", 0.05)
        c_high.update("i", 0.95)

        post_i_low = c_low.predict_bin_bets("i")
        post_i_high = c_high.predict_bin_bets("i")
        assert post_i_low != post_i_high
        assert all(b >= 0.0 and math.isfinite(b) for b in post_i_low)
        assert all(b >= 0.0 and math.isfinite(b) for b in post_i_high)

        # Updating winner side must not alter loser side's predictable bets
        assert c_low.predict_bin_bets("j") == pre_j_low
        assert c_high.predict_bin_bets("j") == pre_j_high
        assert math.isfinite(c_low.log_evalue())
        assert math.isfinite(c_high.log_evalue())


class TestMisidentificationAndEfficiency:
    """Empirical error-rate bound and sample/cost dominance tests."""

    def test_benchmark_error_bound_and_2x_efficiency(self) -> None:
        bench = run_bai_benchmark(seed=42, num_runs=150, delta=0.05)

        assert bench.num_runs >= 150
        assert bench.delta == pytest.approx(0.05)
        assert bench.empirical_misidentification_rate <= 0.05
        assert bench.misidentification_bound_ok is True

        assert bench.mean_bai_samples < bench.mean_uniform_samples
        assert bench.mean_bai_cost < bench.mean_uniform_cost
        assert bench.sample_savings_ratio >= 2.0
        assert bench.cost_savings_ratio >= 2.0

        assert bench.shift_detected is True
        assert bench.shift_recovered_new_best is True
        assert bench.shift_receipt_count >= 1
        assert _is_valid_sha256(bench.digest_sha256)

    def test_adversarial_close_arms_misidentification_bound(self) -> None:
        delta = 0.05
        num_runs = 150
        max_steps = 900
        means = {"a": 0.55, "b": 0.50, "c": 0.45}
        true_best = "a"
        rng = random.Random(2026)

        wrong_identifications = 0
        for _ in range(num_runs):
            arms = [ArmSpec(arm_id=aid, kind="close_arm", unit_cost=1.0) for aid in means]
            router = EValueBAIRouter(arms, delta=delta, enable_shift_monitor=False)
            for _step in range(max_steps):
                decision = router.select()
                if decision.is_identified:
                    if decision.winner_arm_id != true_best:
                        wrong_identifications += 1
                    break
                reward = 1.0 if rng.random() < means[decision.arm_id] else 0.0
                router.observe(decision.arm_id, reward)

        misid_rate = wrong_identifications / num_runs
        assert misid_rate <= delta, f"Adversarial close-arm misid rate {misid_rate:.4f} > {delta}"


class TestNonStationaryRegimeShiftRecovery:
    """Detect sudden 0.85 -> 0.25 degradation, preserve audit, reopen, converge."""

    def test_shift_monitor_detects_downward_drift(self) -> None:
        monitor = PageHinkleyShiftMonitor(
            "leader", slack=0.08, threshold=2.4, min_samples=8, ewma_alpha=0.05
        )
        for _ in range(15):
            triggered, stat, _base, _recent = monitor.update(0.85)
            assert triggered is False
            assert stat == 0.0

        fired = False
        for _ in range(25):
            triggered, stat, base, recent = monitor.update(0.25)
            if triggered:
                fired = True
                assert stat >= 2.4
                assert recent < base
                break
        assert fired is True

        restored = PageHinkleyShiftMonitor.from_dict(monitor.to_dict())
        assert restored.to_dict() == monitor.to_dict()
        restored.reset()
        assert restored.update(0.85)[0] is False

    def test_router_reopens_preserves_audit_and_recovers_new_best(self) -> None:
        arms = [
            ArmSpec(arm_id="incumbent", kind="model_a", unit_cost=1.0),
            ArmSpec(arm_id="competitor", kind="model_b", unit_cost=1.0),
        ]
        router = EValueBAIRouter(arms, delta=0.05, enable_shift_monitor=True)
        rng = random.Random(77)

        def _sample(mean: float) -> float:
            return max(0.0, min(1.0, mean + rng.uniform(-0.08, 0.08)))

        # Phase 1: incumbent (0.85) beats competitor (0.75) or establishes strong baseline.
        for _ in range(400):
            decision = router.select()
            if decision.is_identified:
                break
            reward = _sample(0.85 if decision.arm_id == "incumbent" else 0.75)
            router.observe(decision.arm_id, reward)

        # Even if incumbent was not eliminated/fully separated within 400 pulls, ensure it has
        # enough high observations so the baseline is firmly near 0.85 before the regime shift.
        pre_shift_decision = router.select()
        if not pre_shift_decision.is_identified:
            for _ in range(15):
                router.observe("incumbent", _sample(0.85))
                router.observe("competitor", _sample(0.75))

        # Phase 2: incumbent drops 0.85 -> 0.25 while competitor stays at 0.75.
        shift_receipt: ShiftReopenReceiptV1 | None = None
        for _ in range(120):
            receipt = router.observe("incumbent", _sample(0.25))
            if receipt.shift_reopen_receipt is not None:
                shift_receipt = receipt.shift_reopen_receipt
                break
            # Occasionally observe competitor at 0.75 to mimic live traffic
            if rng.random() < 0.25:
                router.observe("competitor", _sample(0.75))

        assert shift_receipt is not None
        assert len(router.shift_receipts) >= 1
        assert router.audit_history
        prior_snapshot = router.audit_history[-1]
        assert _is_valid_sha256(prior_snapshot.digest_sha256)
        assert shift_receipt.preserved_audit_digest == prior_snapshot.digest_sha256
        assert set(shift_receipt.reopened_arms) == {"incumbent", "competitor"}

        post_shift_decision = router.select()
        assert post_shift_decision.is_identified is False
        assert set(post_shift_decision.active_arms) == {"incumbent", "competitor"}

        # Phase 3: converge to new true best arm ("competitor" at 0.75 vs "incumbent" at 0.25).
        recovered_winner: str | None = None
        for _ in range(400):
            decision = router.select()
            if decision.is_identified:
                recovered_winner = decision.winner_arm_id
                break
            reward = _sample(0.25 if decision.arm_id == "incumbent" else 0.75)
            router.observe(decision.arm_id, reward)

        assert recovered_winner == "competitor"


class TestExtensibilityPersistenceAndSafety:
    """Open arm kinds, validation, atomic save/load, invariants, hygiene, fail-open ledger."""

    def test_open_arm_kinds_via_spec_and_mapping(self) -> None:
        router = EValueBAIRouter(delta=0.05)
        spec_a = router.register_arm(
            ArmSpec(
                arm_id="quorum_1",
                kind="custom_verifier_quorum",
                unit_cost=1.2,
                expected_latency_ms=80.0,
            )
        )
        spec_b = router.register_arm(
            {
                "arm_id": "prompt_1",
                "kind": "prompt_cell_x",
                "unit_cost": 0.9,
                "expected_latency_ms": 55.0,
                "metadata": {"template": "v3"},
            }
        )
        assert spec_a.kind == "custom_verifier_quorum"
        assert spec_b.kind == "prompt_cell_x"
        status = router.status()
        assert "quorum_1" in str(status)
        assert "prompt_1" in str(status)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"arm_id": "", "unit_cost": 1.0, "expected_latency_ms": 10.0},
            {"arm_id": "   ", "unit_cost": 1.0, "expected_latency_ms": 10.0},
            {"arm_id": "bad_cost_zero", "unit_cost": 0.0, "expected_latency_ms": 10.0},
            {"arm_id": "bad_cost_neg", "unit_cost": -1.5, "expected_latency_ms": 10.0},
            {"arm_id": "bad_cost_nan", "unit_cost": float("nan"), "expected_latency_ms": 10.0},
            {"arm_id": "bad_cost_inf", "unit_cost": float("inf"), "expected_latency_ms": 10.0},
            {"arm_id": "bad_lat_neg", "unit_cost": 1.0, "expected_latency_ms": -0.1},
            {"arm_id": "bad_lat_nan", "unit_cost": 1.0, "expected_latency_ms": float("nan")},
            {"arm_id": "bad_lat_inf", "unit_cost": 1.0, "expected_latency_ms": float("inf")},
        ],
    )
    def test_invalid_arm_spec_rejected(self, kwargs: dict[str, Any]) -> None:
        with pytest.raises((ValueError, TypeError)):
            ArmSpec(**kwargs)

    @pytest.mark.parametrize("bad_reward", [-0.01, -1.0, 1.01, 2.0, float("nan"), float("inf")])
    def test_out_of_range_rewards_rejected(self, bad_reward: float) -> None:
        router = EValueBAIRouter(_make_standard_arms())
        with pytest.raises(ValueError):
            router.observe("arm_a", bad_reward)

        proc = PairwiseGRAPAEProcess("arm_a", "arm_b")
        with pytest.raises(ValueError):
            proc.update("i", bad_reward)

    def test_save_and_load_state_yields_identical_continuation(
        self, tmp_path: pathlib.Path
    ) -> None:
        router = EValueBAIRouter(_make_standard_arms(), delta=0.05, enable_shift_monitor=True)
        rng = random.Random(99)
        for _ in range(15):
            sel = router.select()
            reward = 0.85 if sel.arm_id == "arm_a" else 0.30
            router.observe(sel.arm_id, max(0.0, min(1.0, reward + rng.uniform(-0.1, 0.1))))

        state_file = tmp_path / "state.json"
        router.save_state(state_file)
        assert state_file.is_file()

        reloaded = EValueBAIRouter.load_state(state_file)

        for step_reward in (0.9, 0.2, 0.8, 0.15, 0.75, 0.25):
            d1 = router.select()
            d2 = reloaded.select()
            assert d1.arm_id == d2.arm_id
            assert d1.contender_pair == d2.contender_pair
            assert d1.is_identified == d2.is_identified
            assert d1.winner_arm_id == d2.winner_arm_id
            assert d1.active_arms == d2.active_arms
            assert d1.min_leader_log_evalue == pytest.approx(d2.min_leader_log_evalue)

            r1 = router.observe(d1.arm_id, step_reward)
            r2 = reloaded.observe(d2.arm_id, step_reward)
            assert r1.bet_fractions_used == r2.bet_fractions_used
            assert r1.newly_eliminated == r2.newly_eliminated
            assert r1.is_identified == r2.is_identified
            assert r1.winner_arm_id == r2.winner_arm_id

    def test_verify_f8_invariants_passes_all_four_checks(self) -> None:
        report = verify_f8_invariants(seed=42, num_runs=150, delta=0.05)
        assert report["ok"] is True
        checks = report["checks"]
        assert checks["predictability_ok"] is True
        assert checks["misidentification_bound_ok"] is True
        assert checks["sample_efficiency_ok"] is True
        assert checks["shift_recovery_ok"] is True
        assert _is_valid_sha256(report["digest_sha256"])

    def test_fail_open_ledger_with_ops_dir(self, tmp_path: pathlib.Path) -> None:
        arms = [
            ArmSpec(arm_id="strong", kind="verifier", unit_cost=1.0),
            ArmSpec(arm_id="weak", kind="verifier", unit_cost=1.0),
        ]
        router = EValueBAIRouter(
            arms, delta=0.05, enable_shift_monitor=True, ops_dir=tmp_path
        )

        # Drive elimination and identification
        for _ in range(120):
            dec = router.select()
            if dec.is_identified:
                break
            reward = 0.95 if dec.arm_id == "strong" else 0.05
            router.observe(dec.arm_id, reward)

        assert router.select().is_identified is True

        # Trigger reopen under fail-open ledger emission
        reopened = False
        for _ in range(50):
            receipt = router.observe("strong", 0.05)
            if receipt.shift_reopen_receipt is not None:
                reopened = True
                break
        assert reopened is True

    def test_engine_source_has_no_secret_tokens_or_local_home_paths(self) -> None:
        assert ENGINE_PATH.is_file(), f"Missing engine file: {ENGINE_PATH}"
        source = ENGINE_PATH.read_text(encoding="utf-8")

        secret_patterns = [
            r"sk-[A-Za-z0-9]{20,}",
            r"ghp_[A-Za-z0-9]{20,}",
            r"AKIA[0-9A-Z]{16}",
            r"AIza[0-9A-Za-z\-_]{35}",
        ]
        for pattern in secret_patterns:
            assert not re.search(pattern, source), f"Matched secret pattern {pattern!r}"

        home_path_patterns = [
            r"[A-Za-z]:\\Users\\[^\\\"\s]+",
            r"/Users/[^/\"\s]+",
            r"/home/[^/\"\s]+",
        ]
        for pattern in home_path_patterns:
            assert not re.search(pattern, source), f"Matched local home path {pattern!r}"
