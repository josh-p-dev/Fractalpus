"""Unit tests for fractalpus.anytime_scientist and DoublyRobustOPE.compute_dr_terms."""

from __future__ import annotations

import math
from pathlib import Path
import random
import subprocess
import sys

import pytest

from fractalpus.anytime_scientist import (
    AnytimeConfig,
    AnytimeScientist,
    BettingEProcess,
    ScientistCycleReceipt,
    StoppedEBHController,
)
from fractalpus.causal_replay import DoublyRobustOPE, LoggedTrace


class TestBettingEProcess:
    def test_non_negativity_under_adversarial_stream(self) -> None:
        proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0), eta=0.5)
        rng = random.Random(42)
        for _ in range(100):
            x_t = rng.choice([-1.0, 1.0, -0.99, 0.99, 0.0])
            w = proc.step(x_t)
            assert w >= 0.0
            assert math.isfinite(w)

    def test_predictability_uses_prior_lambda_only(self) -> None:
        proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0), eta=0.5)
        # At t=1, lambda_1 == 0.0 (depends only on F_0), so W_1 == 1.0 regardless of x_1.
        w1 = proc.step(0.9)
        assert w1 == pytest.approx(1.0)
        # After observing x_1 = 0.9, lambda_2 becomes positive; observing x_2 = 0.9 grows wealth.
        w2 = proc.step(0.9)
        assert w2 > 1.0

    def test_type_i_calibration_under_null(self) -> None:
        # Under H0: E[X_t] = 0.0, P(exists t <= T: W_t >= 1/alpha) <= alpha.
        alpha = 0.05
        threshold = 1.0 / alpha
        rng = random.Random(2026)
        n_trials = 200
        rejections = 0
        for _ in range(n_trials):
            proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0), eta=0.5)
            for _ in range(80):
                x_t = rng.choice([-0.5, 0.5])
                if proc.step(x_t) >= threshold:
                    rejections += 1
                    break
        # With alpha=0.05 over 200 trials, false-positive rate should be <= 0.10 (well within Ville bound).
        assert rejections / n_trials <= 0.10


class TestMELOPEConfidenceSequence:
    def test_cs_covers_true_mean_across_time(self) -> None:
        true_mu = 0.25
        rng = random.Random(12345)
        n_trials = 40
        misses = 0
        for _ in range(n_trials):
            proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0), eta=0.5)
            ever_missed = False
            for t in range(1, 51):
                x_t = true_mu + rng.choice([-0.4, 0.4])
                proc.step(x_t)
                if t in (10, 25, 50):
                    cs_low, cs_high = proc.confidence_sequence(alpha=0.05)
                    assert cs_low <= cs_high
                    if not (cs_low <= true_mu <= cs_high):
                        ever_missed = True
            if ever_missed:
                misses += 1
        assert misses / n_trials <= 0.15


class TestStoppedEBHController:
    def test_m10_fdr_control(self) -> None:
        # M=10 hypotheses: 2 true signals, 8 nulls.
        ctrl = StoppedEBHController()
        for i in range(8):
            null_proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0), eta=0.5)
            rng = random.Random(100 + i)
            for _ in range(40):
                null_proc.step(rng.choice([-0.5, 0.5]))
            ctrl.register_arm(f"null-{i}", null_proc)

        for i in range(2):
            sig_proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0), eta=0.5)
            for _ in range(50):
                sig_proc.step(0.6)
            ctrl.register_arm(f"sig-{i}", sig_proc)

        discoveries = ctrl.select_discoveries(fdr_alpha=0.05)
        assert "sig-0" in discoveries
        assert "sig-1" in discoveries
        false_discoveries = [d for d in discoveries if d.startswith("null-")]
        fdr = len(false_discoveries) / max(1, len(discoveries))
        assert fdr <= 0.05


class TestDoublyRobustOPEComputeDRTerms:
    def test_compute_dr_terms_matches_dr_estimate(self) -> None:
        traces = [
            LoggedTrace(
                trace_id=f"t-{i}",
                context={"x": i % 2},
                action="a" if i % 2 == 0 else "b",
                reward=1.0 if i % 2 == 0 else 0.2,
                propensity=0.5,
            )
            for i in range(10)
        ]
        target_policy = lambda ctx: "a"
        outcome_model = lambda ctx, act: 0.8 if act == "a" else 0.3

        terms = DoublyRobustOPE.compute_dr_terms(
            logged_traces=traces,
            target_policy=target_policy,
            outcome_model=outcome_model,
        )
        res = DoublyRobustOPE.evaluate_counterfactual_policy(
            logged_traces=traces,
            target_policy=target_policy,
            outcome_model=outcome_model,
            min_ess=1.0,
        )
        assert len(terms) == len(traces)
        assert sum(terms) / len(terms) == pytest.approx(res.dr, rel=1e-6)


class TestAnytimeScientist:
    def test_early_abort_on_regressing_stream(self) -> None:
        cfg = AnytimeConfig(alpha=0.05, max_steps=100, ceiling_window=10, value_bounds=(-1.0, 1.0))
        sci = AnytimeScientist(config=cfg)
        receipt = sci.evaluate_stream("hyp-regress", [-0.6] * 100, ess=80.0, clipping_rate=0.05)
        assert isinstance(receipt, ScientistCycleReceipt)
        assert receipt.verdict == "GRAVEYARDED"
        assert receipt.steps_executed < 50  # < 50% of max_steps
        assert receipt.cs_high < 0.0

    def test_early_abort_on_ceiling_stream(self) -> None:
        cfg = AnytimeConfig(alpha=0.05, max_steps=100, ceiling_window=5, value_bounds=(-1.0, 1.0))
        sci = AnytimeScientist(config=cfg)
        receipt = sci.evaluate_stream("hyp-ceil", [1.0] * 100, ess=80.0, clipping_rate=0.05)
        assert receipt.verdict == "CEILING_ABORT"
        assert receipt.steps_executed < 50  # < 50% of max_steps
        assert receipt.steps_executed == 5

    def test_prescreen_gate_returns_inconclusive_on_low_ess(self) -> None:
        cfg = AnytimeConfig(min_ess=30.0, max_clipping_rate=0.25)
        sci = AnytimeScientist(config=cfg)
        receipt = sci.evaluate_stream("hyp-low-ess", [0.5] * 50, ess=10.0, clipping_rate=0.0)
        assert receipt.verdict == "INCONCLUSIVE"
        assert receipt.steps_executed == 0
        assert receipt.reason == "ope_prescreen_failed"


class TestZeroNullCoercion:
    @pytest.mark.parametrize("bad_val", [None, float("nan"), float("inf"), True])
    def test_betting_eprocess_rejects_non_finite_or_null(self, bad_val: object) -> None:
        proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0))
        with pytest.raises(ValueError):
            proc.step(bad_val)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_val", [None, float("nan"), float("-inf")])
    def test_evaluate_stream_rejects_null_or_nan(self, bad_val: object) -> None:
        sci = AnytimeScientist(config=AnytimeConfig(max_steps=20, value_bounds=(-1.0, 1.0)))
        with pytest.raises(ValueError):
            sci.evaluate_stream("hyp-bad", [0.1, bad_val], ess=50.0, clipping_rate=0.0)  # type: ignore[list-item]

    def test_prescreen_dr_ope_rejects_null_reward(self) -> None:
        sci = AnytimeScientist()
        bad_traces = [{"trace_id": "t1", "context": {}, "action": "a", "reward": None, "propensity": 0.5}]
        with pytest.raises(ValueError):
            sci.prescreen_dr_ope(bad_traces, target_policy=lambda _ctx: "a")


class TestSelfTestCLI:
    def test_self_test_isolated_python_flag(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus.anytime_scientist", "--self-test"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        assert "anytime_scientist self-test PASSED" in proc.stdout
