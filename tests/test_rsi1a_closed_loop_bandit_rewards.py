"""Closed-loop bandit reward calibration and cold-import tests (RSI-1A #9651)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.routing.bandit_cells.ledger_feedback_cell import (
    calibrate_outcome_reward,
    extract_verified_feedback_rows,
)
from fractalpus.routing.decision_ledger import (
    compute_behavioral_delta_score,
    record_routing_ledger_outcome,
)
from fractalpus.routing.thompson_bandit import (
    ContextualThompsonBandit,
    EmpiricalOutcomeReceipt,
)
from fractalpus.routing.thompson_reward_calibrator import (
    MergeOutcomeTelemetry,
    ThompsonRewardCalibrator,
)


@pytest.mark.parametrize(
    "snippet",
    [
        "import fractalpus.routing.thompson_bandit",
        "import fractalpus.routing.arbitrage_cells.models; import fractalpus.routing.thompson_bandit",
        "import fractalpus.routing.decision_ledger; import fractalpus.routing.thompson_reward_calibrator",
    ],
)
def test_cold_imports_no_circular_errors(snippet: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-c", snippet],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Cold import failed: {proc.stderr or proc.stdout}"


def test_record_routing_ledger_outcome_strict_reward_calibration(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"

    green = record_routing_ledger_outcome(
        source="ci",
        passed=True,
        pr_number=101,
        candidate_sha="abc123",
        ledger_path=ledger,
    )
    assert green["outcome_verified"] is True
    assert green["pass_at_1"] is True
    assert green["reward"] == 1.0
    assert green["verified_pass"] is True
    assert green["ci_passed"] is True
    assert green["first_pass_merge"] is True

    ci_bounce = record_routing_ledger_outcome(
        source="ci",
        passed=True,
        pr_number=102,
        candidate_sha="def456",
        ci_bounces=2,
        ledger_path=ledger,
    )
    assert ci_bounce["reward"] == 0.0
    assert ci_bounce["pass_at_1"] is False
    assert ci_bounce["ci_passed"] is False

    sniper = record_routing_ledger_outcome(
        source="ci",
        passed=True,
        pr_number=103,
        candidate_sha="ghi789",
        metadata={"sniper_rescued": True},
        ledger_path=ledger,
    )
    assert sniper["reward"] == 0.0
    assert sniper["sniper_rescued"] is True

    stalled = record_routing_ledger_outcome(
        source="ci",
        passed=True,
        pr_number=104,
        candidate_sha="jkl012",
        stalled=True,
        ledger_path=ledger,
    )
    assert stalled["reward"] == 0.0
    assert stalled["stalled"] is True

    unverified = record_routing_ledger_outcome(
        source="inflight",
        passed=True,
        ledger_path=ledger,
    )
    assert unverified["outcome_verified"] is False
    assert unverified["reward"] == 0.0
    assert unverified["verified_pass"] is False

    tier_outcomes_path = tmp_path / "tier_outcomes.jsonl"
    tier_rows = [json.loads(line) for line in tier_outcomes_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(tier_rows) == 4
    assert tier_rows[0]["reward"] == 1.0
    assert tier_rows[1]["reward"] == 0.0
    assert tier_rows[2]["reward"] == 0.0
    assert tier_rows[3]["reward"] == 0.0


def test_compute_behavioral_delta_score_penalizes_non_green_and_unverified() -> None:
    assert compute_behavioral_delta_score(ci_passed=True) == 1.0
    assert compute_behavioral_delta_score(ci_passed=True, outcome_verified=False) == 0.0
    assert compute_behavioral_delta_score(ci_passed=True, ci_bounces=1) == 0.0
    assert compute_behavioral_delta_score(ci_passed=True, sniper_rescued=True) == 0.0
    assert compute_behavioral_delta_score(ci_passed=True, stalled=True) == 0.0


def test_replay_mixed_routing_ledger_updates_bandit_without_double_counting(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    lines = [
        json.dumps({"outcome_verified": True, "pr_number": 1, "candidate_sha": "a1", "model_tier": "cruise", "passed": True, "pass_at_1": True}),
        json.dumps({"outcome_verified": True, "pr_number": 2, "candidate_sha": "a2", "model_tier": "cruise", "passed": True, "pass_at_1": True}),
        json.dumps({"outcome_verified": True, "pr_number": 3, "candidate_sha": "a3", "model_tier": "cruise", "passed": True, "metadata": {"ci_bounces": 1}}),
        json.dumps({"outcome_verified": True, "pr_number": 4, "candidate_sha": "a4", "model_tier": "cruise", "passed": True, "metadata": {"sniper_rescued": True}}),
        json.dumps({"outcome_verified": True, "pr_number": 5, "candidate_sha": "a5", "model_tier": "cruise", "passed": True, "metadata": {"stalled": True}}),
        json.dumps({"outcome_verified": False, "model_tier": "cruise", "passed": True}),
        json.dumps({"event": "routing_decision", "model_tier": "cruise"}),
        "{corrupt json line",
        "[1, 2, 3]",
    ]
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

    bandit = ContextualThompsonBandit(seed=7)
    summary = bandit.sync_feedback_from_routing_ledger(ledger)

    assert summary["verified_samples"] == 5
    assert summary["positive_rewards"] == 2
    assert summary["negative_rewards"] == 3
    assert summary["unverified_skipped"] == 2
    assert summary["invalid_lines_skipped"] == 2
    assert summary["mean_reward"] == 0.4
    assert summary["bandit_ingested"] == 5
    assert summary["calibrator_ingested"] == 5
    assert bandit.verified_samples == 5
    assert bandit.calibrator.verified_samples == 5
    assert bandit.calibrator.total_observations == 5
    assert bandit.invalid_lines_skipped == 2

    arm_post = summary["arm_posteriors"]["cruise"]
    assert arm_post["observations"] == 5
    assert arm_post["posterior_mean"] < 1.0
    assert arm_post["empirical_mean_reward"] == 0.4


def test_calibrator_and_receipt_reject_unverified_and_penalize_friction() -> None:
    cal = ThompsonRewardCalibrator()
    cal.record(MergeOutcomeTelemetry(arm="cruise", passed=True, outcome_verified=False))
    assert cal.verified_samples == 0
    assert cal.unverified_skipped == 1
    assert cal.total_observations == 0

    cal.record(MergeOutcomeTelemetry(arm="cruise", passed=True, ci_bounces=1))
    cal.record(MergeOutcomeTelemetry(arm="cruise", passed=True, sniper_rescued=True))
    cal.record(MergeOutcomeTelemetry(arm="cruise", passed=True, stalled=True))
    cal.record(MergeOutcomeTelemetry(arm="cruise", passed=True))
    assert cal.verified_samples == 4
    post = cal.posterior("cruise")
    assert post.alpha == 2.0  # prior 1.0 + 1 green
    assert post.beta == 4.0  # prior 1.0 + 3 penalized

    restored = ThompsonRewardCalibrator.from_dict(cal.to_dict())
    assert restored.verified_samples == 4
    assert restored.unverified_skipped == 1

    with pytest.raises(ValueError):
        MergeOutcomeTelemetry(arm="cruise", passed=True, ci_bounces=-1)
    with pytest.raises(ValueError):
        MergeOutcomeTelemetry(arm="cruise", passed=True, ci_bounces=True)  # type: ignore[arg-type]

    bandit = ContextualThompsonBandit(seed=11)
    unverified_receipt = EmpiricalOutcomeReceipt(gear="cruise", pass_at_1=True, outcome_verified=False)
    assert bandit.ingest_empirical_receipt(unverified_receipt) is False
    assert bandit.verified_samples == 0

    bounced_receipt = EmpiricalOutcomeReceipt(gear="cruise", pass_at_1=True, ci_bounces=1, receipt_id="r-bounce")
    assert bounced_receipt.effective_reward() == 0.0
    assert bandit.ingest_empirical_receipt(bounced_receipt) is True
    assert bandit.verified_samples == 1
    assert bandit.calibrator.posterior("cruise").beta == 2.0


def test_calibrate_outcome_reward_edge_cases(tmp_path: Path) -> None:
    assert calibrate_outcome_reward({"passed": True}) == (None, False, "unverified_or_inflight")
    assert calibrate_outcome_reward(
        {"outcome_verified": True, "pr_number": 9, "passed": True, "pass_at_1": False}
    ) == (0.0, True, "failed")
    assert calibrate_outcome_reward(
        {"outcome_verified": True, "verified_non_pr_outcome": True, "verifier_verdict": "PASS"}
    ) == (1.0, True, "first_pass_green_merge")
    assert calibrate_outcome_reward(
        {"outcome_verified": True, "verified_non_pr_outcome": True, "verifier_verdict": "FAIL"}
    ) == (0.0, True, "verifier_fail")

    missing = extract_verified_feedback_rows(tmp_path / "does_not_exist.jsonl")
    assert missing["verified_samples"] == 0
    assert missing["invalid_lines_skipped"] == 0
