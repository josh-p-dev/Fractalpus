"""Behavioral tests for closed-loop Thompson/Pareto posterior calibration."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, register_all_commands
from fractalpus.routing.bandit_calibration import (
    VERDICT_CALIBRATED,
    VERDICT_INSUFFICIENT_DATA,
    VERDICT_OVER_CONFIDENT,
    VERDICT_UNDER_CONFIDENT,
    CalibrationObservation,
    evaluate_calibration,
    evaluate_observations,
    format_calibration_summary,
)


def _write_jsonl(path: Path, lines: list[dict[str, Any] | str]) -> Path:
    rendered = [
        item if isinstance(item, str) else json.dumps(item) for item in lines
    ]
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")
    return path


def test_deterministic_offline_replay_metrics_exact(tmp_path: Path) -> None:
    """Offline replay computes exact Brier score, ECE, lift, and cost/merged PR."""
    rows: list[dict[str, Any]] = []
    # Strong arm: 8/10 pass & merge, predicted_prob=0.8, cost=$1.00 each
    for idx in range(10):
        passed = idx < 8
        rows.append(
            {
                "arm_id": "arm-alpha",
                "verified_pass": passed,
                "first_pass_merge": passed,
                "predicted_prob": 0.8,
                "cost_usd": 1.0,
            }
        )
    # Weak arm: 2/10 pass & merge, predicted_prob=0.2, cost=$3.00 each
    for idx in range(10):
        passed = idx < 2
        rows.append(
            {
                "arm_id": "arm-beta",
                "verified_pass": passed,
                "first_pass_merge": passed,
                "predicted_prob": 0.2,
                "cost_usd": 3.0,
            }
        )

    ledger = _write_jsonl(tmp_path / "replay.jsonl", rows)
    report = evaluate_calibration(ledger, replay_mode=True, num_bins=10, min_samples=5)

    assert report.replay_mode is True
    assert report.verdict == VERDICT_CALIBRATED
    assert report.total_rows == 20
    assert report.valid_observations == 20
    assert report.malformed_rows == 0
    assert report.skipped_rows == 0

    # Exact Brier score:
    # arm-alpha: 8*(0.8-1)^2 + 2*(0.8-0)^2 = 8*0.04 + 2*0.64 = 1.60
    # arm-beta:  2*(0.2-1)^2 + 8*(0.2-0)^2 = 2*0.64 + 8*0.04 = 1.60
    # mean = 3.20 / 20 = 0.16
    assert report.brier_score == pytest.approx(0.16, abs=1e-9)

    # Exact ECE: predicted probs match empirical accuracy in both populated bins (0.8 vs 0.8, 0.2 vs 0.2)
    assert report.ece == pytest.approx(0.0, abs=1e-9)

    # Flat prior CI first-pass rate = (0.8 + 0.2) / 2 = 0.5
    assert report.flat_prior_ci_first_pass_rate == pytest.approx(0.5, abs=1e-9)
    assert report.empirical_ci_first_pass_rate == pytest.approx(0.5, abs=1e-9)

    # Posterior policy concentrates on arm-alpha (posterior_mean = 9/12 = 0.75 vs 3/12 = 0.25)
    # weights: 0.75^2 = 0.5625, 0.25^2 = 0.0625 -> normalized 0.9 and 0.1
    # expected pass rate = 0.9*0.8 + 0.1*0.2 = 0.74 -> lift = +0.24
    assert report.posterior_policy_ci_first_pass_rate == pytest.approx(0.74, abs=1e-9)
    assert report.posterior_vs_flat_prior_lift == pytest.approx(0.24, abs=1e-9)
    assert report.posterior_vs_flat_prior_lift > 0.0

    # Empirical cost per merged PR: total_cost = 10*1 + 10*3 = 40, merged_prs = 10 -> $4.00
    assert report.total_cost_usd == pytest.approx(40.0, abs=1e-9)
    assert report.merged_prs == 10
    assert report.empirical_cost_per_merged_pr_usd == pytest.approx(4.0, abs=1e-9)

    # Per-arm diagnostics
    arms_by_id = {arm.arm_id: arm for arm in report.arms}
    assert set(arms_by_id) == {"arm-alpha", "arm-beta"}
    assert arms_by_id["arm-alpha"].cost_per_merged_pr_usd == pytest.approx(10.0 / 8.0, abs=1e-9)
    assert arms_by_id["arm-beta"].cost_per_merged_pr_usd == pytest.approx(30.0 / 2.0, abs=1e-9)


def test_calibration_verdicts_all_four_states() -> None:
    """Verdicts distinguish calibrated, over_confident, under_confident, and insufficient_data."""
    calibrated_obs = [
        CalibrationObservation(arm_id="a", passed=(i < 8), merged=(i < 8), predicted_prob=0.8)
        for i in range(10)
    ]
    assert evaluate_observations(calibrated_obs, min_samples=5).verdict == VERDICT_CALIBRATED

    over_obs = [
        CalibrationObservation(arm_id="a", passed=(i < 2), merged=(i < 2), predicted_prob=0.95)
        for i in range(10)
    ]
    over_report = evaluate_observations(over_obs, min_samples=5)
    assert over_report.verdict == VERDICT_OVER_CONFIDENT
    assert over_report.mean_confidence is not None
    assert over_report.empirical_ci_first_pass_rate is not None
    assert over_report.mean_confidence > over_report.empirical_ci_first_pass_rate

    under_obs = [
        CalibrationObservation(arm_id="a", passed=(i < 9), merged=(i < 9), predicted_prob=0.10)
        for i in range(10)
    ]
    under_report = evaluate_observations(under_obs, min_samples=5)
    assert under_report.verdict == VERDICT_UNDER_CONFIDENT
    assert under_report.mean_confidence is not None
    assert under_report.empirical_ci_first_pass_rate is not None
    assert under_report.mean_confidence < under_report.empirical_ci_first_pass_rate

    few_obs = calibrated_obs[:3]
    assert evaluate_observations(few_obs, min_samples=5).verdict == VERDICT_INSUFFICIENT_DATA


def test_handles_missing_empty_and_malformed_ledgers(tmp_path: Path) -> None:
    """Missing, empty, and mixed malformed/skipped JSONL ledgers degrade gracefully."""
    missing_report = evaluate_calibration(tmp_path / "does_not_exist.jsonl", min_samples=5)
    assert missing_report.verdict == VERDICT_INSUFFICIENT_DATA
    assert missing_report.total_rows == 0
    assert missing_report.valid_observations == 0
    assert missing_report.brier_score is None
    assert missing_report.ece is None

    empty_path = tmp_path / "empty.jsonl"
    empty_path.write_text("\n   \n", encoding="utf-8")
    empty_report = evaluate_calibration(empty_path, min_samples=5)
    assert empty_report.verdict == VERDICT_INSUFFICIENT_DATA
    assert empty_report.total_rows == 0
    assert empty_report.valid_observations == 0

    mixed_path = _write_jsonl(
        tmp_path / "mixed.jsonl",
        [
            "{not valid json",
            '["json-list-not-object"]',
            {"arm_id": "arm-x", "note": "missing outcome field"},
            {"arm_id": "arm-x", "verified_pass": True, "predicted_prob": 0.9, "cost_usd": 0.5},
            {"arm_id": "arm-x", "verified_pass": False, "predicted_prob": 0.1, "cost_usd": 0.5},
        ],
    )
    mixed_report = evaluate_calibration(mixed_path, min_samples=2)
    assert mixed_report.total_rows == 5
    assert mixed_report.malformed_rows == 2
    assert mixed_report.skipped_rows == 1
    assert mixed_report.valid_observations == 2
    assert mixed_report.verdict == VERDICT_CALIBRATED
    assert "Routing Calibration Verdict: calibrated" in format_calibration_summary(mixed_report)


def test_cli_discovery_and_invocation_json_and_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Live CLI entrypoint discovers routing-calibration and runs --replay/--ledger with --json and text."""
    specs = discover_commands()
    assert "routing-calibration" in specs

    ledger = _write_jsonl(
        tmp_path / "cli_ledger.jsonl",
        [
            {
                "arm_id": "arm-one",
                "verified_pass": i < 4,
                "first_pass_merge": i < 4,
                "predicted_prob": 0.8,
                "cost_usd": 2.0,
            }
            for i in range(5)
        ],
    )

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_all_commands(subparsers)

    # 1. --replay + --json
    args_json = parser.parse_args(
        ["routing-calibration", "--replay", str(ledger), "--json", "--bins", "5", "--min-samples", "5"]
    )
    rc_json = args_json.func(args_json)
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == VERDICT_CALIBRATED
    assert payload["replay_mode"] is True
    assert payload["valid_observations"] == 5
    assert len(payload["bins"]) == 5

    # 2. --ledger + plain-English output
    args_text = parser.parse_args(
        ["routing-calibration", "--ledger", str(ledger), "--min-samples", "5"]
    )
    rc_text = args_text.func(args_text)
    assert rc_text == 0
    text_out = capsys.readouterr().out
    assert "Routing Calibration Verdict: calibrated (live-ledger)" in text_out
    assert "arm-one" in text_out
