"""Behavioral and adversarial tests for EW-1 #8854 IPS / DR policy evaluation."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import pytest

from fractalpus.routing.decision_ledger import (
    evaluate_routing_ledger_policy,
    record_routing_ledger_outcome,
    resolve_routing_ledger_path,
)
from fractalpus.routing.ips_policy_evaluator import (
    IPSEvaluationReport,
    PropensityRecord,
    evaluate_doubly_robust_policy,
    evaluate_ips_policy,
    load_propensity_records,
)


def _exact_two_arm_records(
    *,
    p_weak: float = 0.8,
    p_strong: float = 0.2,
    r_weak: float = 0.2,
    r_strong: float = 0.9,
    n_total: int = 100,
) -> list[PropensityRecord]:
    """Build exact-proportion deterministic records for a two-arm contextual bandit."""
    n_weak = round(n_total * p_weak)
    n_strong = n_total - n_weak
    records: list[PropensityRecord] = []
    for _ in range(n_weak):
        records.append(
            PropensityRecord(
                action="weak",
                reward=r_weak,
                propensity=p_weak,
                context_key="ctx-default",
            )
        )
    for _ in range(n_strong):
        records.append(
            PropensityRecord(
                action="strong",
                reward=r_strong,
                propensity=p_strong,
                context_key="ctx-default",
            )
        )
    return records


def _seeded_bandit_records(
    *,
    seed: int = 42,
    n_total: int = 2000,
    log_probs: dict[str, float] | None = None,
    true_means: dict[str, float] | None = None,
) -> list[PropensityRecord]:
    """Build seeded stochastic logged bandit data."""
    rng = random.Random(seed)
    probs = log_probs or {"weak": 0.8, "strong": 0.2}
    means = true_means or {"weak": 0.2, "strong": 0.9}
    records: list[PropensityRecord] = []
    for i in range(n_total):
        draw = rng.random()
        action = "weak" if draw < probs["weak"] else "strong"
        reward = 1.0 if rng.random() < means[action] else 0.0
        records.append(
            PropensityRecord(
                action=action,
                reward=reward,
                propensity=probs[action],
                context_key=f"ctx-{i % 4}",
            )
        )
    return records


class TestPolicyValueRecovery:
    """Verify IPS, SNIPS, and DR recover the true value of a higher-value target policy."""

    def test_ips_snips_dr_recover_true_value_deterministic(self) -> None:
        target = {"weak": 0.2, "strong": 0.8}
        true_value = 0.2 * 0.2 + 0.8 * 0.9  # 0.76
        records = _exact_two_arm_records()

        ips_report = evaluate_ips_policy(records, target_policy_prob=target, estimator="ips")
        snips_report = evaluate_ips_policy(records, target_policy_prob=target, estimator="snips")
        dr_report = evaluate_doubly_robust_policy(
            records,
            target_policy_prob=target,
            reward_model={"weak": 0.2, "strong": 0.9},
        )

        assert ips_report.mean_logged_reward == pytest.approx(0.34, abs=1e-9)
        assert ips_report.ips_estimate == pytest.approx(true_value, abs=1e-9)
        assert ips_report.snips_estimate == pytest.approx(true_value, abs=1e-9)
        assert snips_report.snips_estimate == pytest.approx(true_value, abs=1e-9)
        assert dr_report.dr_estimate == pytest.approx(true_value, abs=1e-9)
        assert ips_report.dr_estimate is None
        assert ips_report.estimator == "ips"
        assert snips_report.estimator == "snips"
        assert dr_report.estimator == "dr"

    def test_ips_snips_dr_recover_true_value_seeded_stochastic(self) -> None:
        target = {"weak": 0.15, "strong": 0.85}
        true_means = {"weak": 0.2, "strong": 0.9}
        true_value = sum(target[a] * true_means[a] for a in target)
        records = _seeded_bandit_records(seed=42, n_total=4000, true_means=true_means)

        ips_report = evaluate_ips_policy(records, target_policy_prob=target, estimator="ips")
        snips_report = evaluate_ips_policy(records, target_policy_prob=target, estimator="snips")
        dr_report = evaluate_doubly_robust_policy(
            records,
            target_policy_prob=target,
            reward_model={"weak": 0.25, "strong": 0.85},
        )

        assert ips_report.ips_estimate == pytest.approx(true_value, abs=0.05)
        assert snips_report.snips_estimate == pytest.approx(true_value, abs=0.05)
        assert dr_report.dr_estimate == pytest.approx(true_value, abs=0.04)
        assert dr_report.dr_estimate > dr_report.mean_logged_reward

    def test_target_policy_prob_accepts_callable_and_record_field(self) -> None:
        target_map = {"weak": 0.2, "strong": 0.8}
        records = [
            PropensityRecord(
                action=rec.action,
                reward=rec.reward,
                propensity=rec.propensity,
                target_prob=target_map[rec.action],
            )
            for rec in _exact_two_arm_records()
        ]

        from_field = evaluate_ips_policy(records, target_policy_prob=None)
        from_callable = evaluate_ips_policy(
            records,
            target_policy_prob=lambda r: target_map[r.action],
        )

        assert from_field.ips_estimate == pytest.approx(0.76, abs=1e-9)
        assert from_callable.ips_estimate == pytest.approx(0.76, abs=1e-9)


class TestDoublyRobustProperty:
    """Verify DR stays accurate when either the reward model OR propensities are wrong."""

    def test_dr_accurate_with_accurate_reward_model_and_biased_propensities(self) -> None:
        target = {"weak": 0.1, "strong": 0.9}
        true_rewards = {"weak": 0.15, "strong": 0.88}
        true_value = sum(target[a] * true_rewards[a] for a in target)

        # Severely bias logged propensities so pure IPS fails badly.
        biased_records = [
            PropensityRecord(
                action=rec.action,
                reward=rec.reward,
                propensity=0.5,
                context_key=rec.context_key,
            )
            for rec in _exact_two_arm_records(r_weak=0.15, r_strong=0.88)
        ]

        ips_report = evaluate_ips_policy(biased_records, target_policy_prob=target)
        dr_report = evaluate_doubly_robust_policy(
            biased_records,
            target_policy_prob=target,
            reward_model=lambda _rec, action: true_rewards[action],
        )

        assert abs(ips_report.ips_estimate - true_value) > 0.25
        assert dr_report.dr_estimate == pytest.approx(true_value, abs=1e-9)

    def test_dr_accurate_with_accurate_propensities_and_wrong_reward_model(self) -> None:
        target = {"weak": 0.2, "strong": 0.8}
        true_rewards = {"weak": 0.2, "strong": 0.9}
        true_value = sum(target[a] * true_rewards[a] for a in target)
        records = _exact_two_arm_records(r_weak=0.2, r_strong=0.9)

        wrong_model = {"weak": 4.5, "strong": -3.2}
        dr_report = evaluate_doubly_robust_policy(
            records,
            target_policy_prob=target,
            reward_model=wrong_model,
        )

        assert dr_report.dr_estimate == pytest.approx(true_value, abs=1e-9)

    def test_dr_supports_one_arg_callable_and_record_arm_rewards(self) -> None:
        target = {"weak": 0.2, "strong": 0.8}
        true_rewards = {"weak": 0.2, "strong": 0.9}
        true_value = sum(target[a] * true_rewards[a] for a in target)

        records_with_arms = [
            PropensityRecord(
                action=rec.action,
                reward=rec.reward,
                propensity=rec.propensity,
                arm_rewards=dict(true_rewards),
            )
            for rec in _exact_two_arm_records(r_weak=0.2, r_strong=0.9)
        ]

        dr_from_arms = evaluate_doubly_robust_policy(
            records_with_arms,
            target_policy_prob=target,
            reward_model=None,
        )
        dr_from_one_arg = evaluate_doubly_robust_policy(
            records_with_arms,
            target_policy_prob=target,
            reward_model=lambda r: true_rewards[r.action],
        )

        assert dr_from_arms.dr_estimate == pytest.approx(true_value, abs=1e-9)
        assert dr_from_one_arg.dr_estimate == pytest.approx(true_value, abs=1e-9)


class TestDiagnosticsAndDeterminism:
    """Verify ESS formula, weight clipping diagnostics, deterministic CIs, and round-trips."""

    def test_effective_sample_size_and_clipping_diagnostics(self) -> None:
        records = [
            PropensityRecord(action="a", reward=1.0, propensity=0.05),  # raw w = 20.0 -> clipped to 5.0
            PropensityRecord(action="b", reward=0.0, propensity=0.25),  # raw w = 2.0
            PropensityRecord(action="b", reward=0.5, propensity=0.50),  # raw w = 1.0
            PropensityRecord(action="a", reward=1.0, propensity=0.20),  # raw w = 5.0 (at boundary)
        ]
        target = {"a": 1.0, "b": 0.5}
        clip_weight = 5.0
        report = evaluate_ips_policy(records, target_policy_prob=target, clip_weight=clip_weight)

        weights = [5.0, 2.0, 1.0, 5.0]
        sum_w = sum(weights)
        sum_w2 = sum(w * w for w in weights)
        expected_ess = (sum_w * sum_w) / sum_w2

        assert report.sample_count == 4
        assert report.clipped_count == 1
        assert report.clipped_fraction == pytest.approx(0.25, abs=1e-9)
        assert report.clip_weight == pytest.approx(clip_weight, abs=1e-9)
        assert report.max_weight == pytest.approx(5.0, abs=1e-9)
        assert report.mean_weight == pytest.approx(sum_w / 4.0, abs=1e-9)
        assert report.effective_sample_size == pytest.approx(expected_ess, abs=1e-9)

    def test_confidence_bounds_are_finite_ordered_and_deterministic(self) -> None:
        target = {"weak": 0.2, "strong": 0.8}
        records = _seeded_bandit_records(seed=7, n_total=200)

        ips_1 = evaluate_ips_policy(records, target_policy_prob=target, estimator="ips")
        ips_2 = evaluate_ips_policy(records, target_policy_prob=target, estimator="ips")
        snips_1 = evaluate_ips_policy(records, target_policy_prob=target, estimator="snips")
        snips_2 = evaluate_ips_policy(records, target_policy_prob=target, estimator="snips")
        dr_1 = evaluate_doubly_robust_policy(
            records,
            target_policy_prob=target,
            reward_model={"weak": 0.2, "strong": 0.8},
        )
        dr_2 = evaluate_doubly_robust_policy(
            records,
            target_policy_prob=target,
            reward_model={"weak": 0.2, "strong": 0.8},
        )

        for r1, r2, est in (
            (ips_1, ips_2, ips_1.ips_estimate),
            (snips_1, snips_2, snips_1.snips_estimate),
            (dr_1, dr_2, dr_1.dr_estimate),
        ):
            assert r2.dr_estimate == r1.dr_estimate
            assert math.isfinite(r1.ci_lower)
            assert math.isfinite(r1.ci_upper)
            assert r1.ci_lower <= est <= r1.ci_upper
            assert r1.ci_lower == r2.ci_lower
            assert r1.ci_upper == r2.ci_upper
            assert r1.confidence_level == pytest.approx(0.95)

    def test_record_and_report_to_dict_round_trip(self) -> None:
        original = PropensityRecord(
            action="worker-fast",
            reward=1.0,
            propensity=0.4,
            target_prob=0.75,
            context_key="code-edit",
            predicted_reward=0.8,
            arm_rewards={"worker-fast": 0.8, "worker-deep": 0.6},
            metadata={"wave": "ew1"},
            timestamp_utc="2027-01-01T00:00:00Z",
        )
        rebuilt = PropensityRecord.from_dict(original.to_dict())
        assert rebuilt == original

        # Verify fallback alias resolution in from_dict.
        aliased = PropensityRecord.from_dict(
            {
                "model_tier": "worker",
                "passed": True,
                "task_family": "refactor",
                "metadata": {"logged_propensity": 0.25},
            }
        )
        assert aliased.action == "worker"
        assert aliased.reward == 1.0
        assert aliased.propensity == 0.25
        assert aliased.context_key == "refactor"

        report = evaluate_ips_policy([original], target_policy_prob=None)
        payload = report.to_dict()
        assert isinstance(report, IPSEvaluationReport)
        encoded = json.dumps(payload, allow_nan=False)
        decoded = json.loads(encoded)
        for key in (
            "estimator",
            "sample_count",
            "ips_estimate",
            "snips_estimate",
            "dr_estimate",
            "effective_sample_size",
            "clipped_count",
            "clipped_fraction",
            "clip_weight",
            "ci_lower",
            "ci_upper",
            "confidence_level",
            "mean_logged_reward",
            "mean_weight",
            "max_weight",
            "timestamp_utc",
        ):
            assert key in decoded


class TestFailClosedValidation:
    """Verify invalid inputs fail closed with ValueError."""

    def test_empty_records_rejected(self) -> None:
        with pytest.raises(ValueError):
            evaluate_ips_policy([], target_policy_prob={"a": 1.0})
        with pytest.raises(ValueError):
            evaluate_doubly_robust_policy([], target_policy_prob={"a": 1.0})

    @pytest.mark.parametrize(
        "bad_propensity",
        [0.0, -0.1, 1.01, float("nan"), float("inf"), float("-inf"), True, False],
    )
    def test_invalid_propensity_rejected(self, bad_propensity: object) -> None:
        with pytest.raises(ValueError):
            PropensityRecord(action="a", reward=1.0, propensity=bad_propensity)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_reward",
        [float("nan"), float("inf"), float("-inf"), True, False],
    )
    def test_invalid_reward_rejected(self, bad_reward: object) -> None:
        with pytest.raises(ValueError):
            PropensityRecord(action="a", reward=bad_reward, propensity=0.5)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_action", ["", "   "])
    def test_empty_action_rejected(self, bad_action: str) -> None:
        with pytest.raises(ValueError):
            PropensityRecord(action=bad_action, reward=1.0, propensity=0.5)

    @pytest.mark.parametrize(
        "bad_clip",
        [0.0, -1.0, float("nan"), float("inf"), True],
    )
    def test_invalid_clip_weight_rejected(self, bad_clip: object) -> None:
        records = _exact_two_arm_records(n_total=10)
        with pytest.raises(ValueError):
            evaluate_ips_policy(
                records,
                target_policy_prob={"weak": 0.5, "strong": 0.5},
                clip_weight=bad_clip,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize(
        "bad_conf",
        [0.0, 1.0, -0.5, 1.2, float("nan"), float("inf"), True],
    )
    def test_invalid_confidence_level_rejected(self, bad_conf: object) -> None:
        records = _exact_two_arm_records(n_total=10)
        with pytest.raises(ValueError):
            evaluate_ips_policy(
                records,
                target_policy_prob={"weak": 0.5, "strong": 0.5},
                confidence_level=bad_conf,  # type: ignore[arg-type]
            )

    def test_invalid_estimator_rejected(self) -> None:
        records = _exact_two_arm_records(n_total=10)
        with pytest.raises(ValueError):
            evaluate_ips_policy(
                records,
                target_policy_prob={"weak": 0.5, "strong": 0.5},
                estimator="dm",
            )

    @pytest.mark.parametrize("bad_prob", [-0.1, 1.5, float("nan"), float("inf"), True])
    def test_invalid_target_policy_prob_rejected(self, bad_prob: object) -> None:
        records = _exact_two_arm_records(n_total=10)
        with pytest.raises(ValueError):
            evaluate_ips_policy(
                records,
                target_policy_prob={"weak": bad_prob, "strong": 0.5},  # type: ignore[dict-item]
            )

    def test_missing_target_policy_prob_rejected(self) -> None:
        records = [PropensityRecord(action="weak", reward=0.2, propensity=0.5)]
        with pytest.raises(ValueError):
            evaluate_ips_policy(records, target_policy_prob=None)

    def test_load_propensity_records_missing_and_non_finite_json(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.jsonl"
        with pytest.raises(FileNotFoundError):
            load_propensity_records(missing)

        ledger = tmp_path / "mixed.jsonl"
        lines = [
            "",
            json.dumps({"action": "strong", "reward": 1.0, "propensity": 0.5}),
            '{"action": "bad", "reward": NaN, "propensity": 0.5}',
            '{"action": "bad2", "reward": Infinity, "propensity": 0.5}',
            "{corrupt json",
            json.dumps({"action": "no-prop", "reward": 1.0}),
        ]
        ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

        loaded = load_propensity_records(ledger, strict=False)
        assert len(loaded) == 1
        assert loaded[0].action == "strong"

        with pytest.raises(ValueError):
            load_propensity_records(ledger, strict=True)


class TestDecisionLedgerIntegration:
    """End-to-end wiring tests through decision_ledger.py."""

    def test_record_and_evaluate_routing_ledger_policy_ips_and_dr(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops"
        candidate_probs = {"fast": 0.8, "deep": 0.2}
        # Exact 80/20 logged split for "fast" (reward 0.0) and "deep" (reward 1.0).
        for _ in range(8):
            record_routing_ledger_outcome(
                source="ew1-test",
                passed=False,
                role="builder",
                model_tier="fast",
                task_family="code",
                propensity=0.8,
                candidate_probs=candidate_probs,
                ops_dir=ops_dir,
            )
        for _ in range(2):
            record_routing_ledger_outcome(
                source="ew1-test",
                passed=True,
                role="builder",
                model_tier="deep",
                task_family="code",
                propensity=0.2,
                candidate_probs=candidate_probs,
                ops_dir=ops_dir,
            )
        # Backwards-compatible row without propensity should be skipped in non-strict mode.
        record_routing_ledger_outcome(
            source="ew1-test",
            passed=True,
            role="builder",
            model_tier="fast",
            task_family="code",
            ops_dir=ops_dir,
        )

        target = {"fast": 0.2, "deep": 0.8}
        ips_report = evaluate_routing_ledger_policy(
            target_policy_prob=target,
            estimator="ips",
            ops_dir=ops_dir,
        )
        dr_report = evaluate_routing_ledger_policy(
            target_policy_prob=target,
            reward_model={"fast": 0.0, "deep": 1.0},
            estimator="dr",
            ops_dir=ops_dir,
        )

        assert resolve_routing_ledger_path(ops_dir).is_file()
        assert ips_report.sample_count == 10
        assert ips_report.ips_estimate == pytest.approx(0.8, abs=1e-9)
        assert dr_report.sample_count == 10
        assert dr_report.dr_estimate == pytest.approx(0.8, abs=1e-9)

    @pytest.mark.parametrize(
        "bad_propensity",
        [0.0, -0.25, 1.5, float("nan"), float("inf"), True],
    )
    def test_record_routing_ledger_outcome_rejects_invalid_propensity(
        self,
        tmp_path: Path,
        bad_propensity: object,
    ) -> None:
        with pytest.raises((ValueError, TypeError)):
            record_routing_ledger_outcome(
                source="ew1-test",
                passed=True,
                model_tier="worker",
                propensity=bad_propensity,  # type: ignore[arg-type]
                ops_dir=tmp_path / "ops",
            )
