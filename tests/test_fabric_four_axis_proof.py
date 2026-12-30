"""Tests for SharedWorldStateFabric 4-axis compounding proof and CLI command."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

import fractalpus.commands as commands_registry
from fractalpus import cli
from fractalpus.ghost_hands.fabric_four_axis_proof import (
    ConfidenceInterval,
    TierMetrics,
    evaluate_four_axis_proof,
    load_and_verify_proof_receipt,
    run_four_axis_proof,
    write_proof_receipt,
)


def _make_tier_metrics(
    *,
    seats: int,
    staleness_ms: float,
    accuracy: float,
    cost_per_action_usd: float,
    p50_latency_ms: float,
    p95_latency_ms: float,
) -> TierMetrics:
    total_ops = max(1, seats * 4)
    atlas_hits = total_ops // 2
    atlas_misses = total_ops - atlas_hits
    return TierMetrics(
        seats=seats,
        total_ops=total_ops,
        atlas_hits=atlas_hits,
        atlas_misses=atlas_misses,
        hit_rate=atlas_hits / total_ops,
        staleness_ms=staleness_ms,
        staleness_ci=ConfidenceInterval(
            low=max(0.0, staleness_ms - 1.0),
            high=staleness_ms + 1.0,
            mean=staleness_ms,
        ),
        accuracy=accuracy,
        accuracy_ci=ConfidenceInterval(
            low=max(0.0, accuracy - 0.01),
            high=min(1.0, accuracy + 0.01),
            mean=accuracy,
        ),
        cost_per_action_usd=cost_per_action_usd,
        cost_ci=ConfidenceInterval(
            low=max(0.0, cost_per_action_usd - 0.0001),
            high=cost_per_action_usd + 0.0001,
            mean=cost_per_action_usd,
        ),
        p50_latency_ms=p50_latency_ms,
        p95_latency_ms=p95_latency_ms,
        latency_ci=ConfidenceInterval(
            low=max(0.0, p50_latency_ms - 0.5),
            high=p95_latency_ms + 0.5,
            mean=(p50_latency_ms + p95_latency_ms) / 2.0,
        ),
        used_native=False,
        elapsed_ms=10.0,
    )


def _baseline_and_improving_peak() -> tuple[TierMetrics, TierMetrics]:
    baseline = _make_tier_metrics(
        seats=1,
        staleness_ms=100.0,
        accuracy=0.85,
        cost_per_action_usd=0.0025,
        p50_latency_ms=18.0,
        p95_latency_ms=25.0,
    )
    peak = _make_tier_metrics(
        seats=16,
        staleness_ms=20.0,
        accuracy=0.98,
        cost_per_action_usd=0.0005,
        p50_latency_ms=2.0,
        p95_latency_ms=6.0,
    )
    return baseline, peak


def test_four_axis_proof_compounds_under_real_concurrent_load() -> None:
    result = run_four_axis_proof(tiers=(1, 8, 24), ops_per_seat=6)

    assert result.passed is True
    assert result.failing_axes == []
    assert result.verification_level == "unit_verified"

    axis_names = {axis.axis for axis in result.axes}
    assert {"FRESHER", "BETTER", "CHEAPER", "FASTER"}.issubset(axis_names)
    for axis in result.axes:
        assert axis.passed is True
        assert axis.baseline_ci.low <= axis.baseline_ci.mean <= axis.baseline_ci.high
        assert axis.peak_ci.low <= axis.peak_ci.mean <= axis.peak_ci.high

    for tier in result.tiers:
        for ci in (tier.staleness_ci, tier.accuracy_ci, tier.cost_ci, tier.latency_ci):
            assert ci.low <= ci.mean <= ci.high


def test_arbitrary_high_tier_no_invented_cap() -> None:
    result = run_four_axis_proof(tiers=(1, 64), ops_per_seat=2)
    assert [t.seats for t in result.tiers] == [1, 64]

    baseline = _make_tier_metrics(
        seats=1,
        staleness_ms=120.0,
        accuracy=0.85,
        cost_per_action_usd=0.0025,
        p50_latency_ms=18.0,
        p95_latency_ms=22.0,
    )
    peak_500 = _make_tier_metrics(
        seats=500,
        staleness_ms=12.0,
        accuracy=0.99,
        cost_per_action_usd=0.0002,
        p50_latency_ms=1.5,
        p95_latency_ms=5.0,
    )
    eval_result = evaluate_four_axis_proof([baseline, peak_500])
    assert eval_result.passed is True
    assert eval_result.tiers[-1].seats == 500


def test_fail_closed_when_fresher_regresses() -> None:
    baseline, _ = _baseline_and_improving_peak()
    peak = _make_tier_metrics(
        seats=16,
        staleness_ms=150.0,
        accuracy=0.98,
        cost_per_action_usd=0.0005,
        p50_latency_ms=2.0,
        p95_latency_ms=6.0,
    )
    result = evaluate_four_axis_proof([baseline, peak])
    assert result.passed is False
    assert "FRESHER" in result.failing_axes


def test_fail_closed_when_better_regresses() -> None:
    baseline, _ = _baseline_and_improving_peak()
    peak = _make_tier_metrics(
        seats=16,
        staleness_ms=20.0,
        accuracy=0.70,
        cost_per_action_usd=0.0005,
        p50_latency_ms=2.0,
        p95_latency_ms=6.0,
    )
    result = evaluate_four_axis_proof([baseline, peak])
    assert result.passed is False
    assert "BETTER" in result.failing_axes


def test_fail_closed_when_cheaper_regresses() -> None:
    baseline, _ = _baseline_and_improving_peak()
    peak = _make_tier_metrics(
        seats=16,
        staleness_ms=20.0,
        accuracy=0.98,
        cost_per_action_usd=0.0050,
        p50_latency_ms=2.0,
        p95_latency_ms=6.0,
    )
    result = evaluate_four_axis_proof([baseline, peak])
    assert result.passed is False
    assert "CHEAPER" in result.failing_axes


def test_fail_closed_when_faster_regresses() -> None:
    baseline, _ = _baseline_and_improving_peak()
    peak = _make_tier_metrics(
        seats=16,
        staleness_ms=20.0,
        accuracy=0.98,
        cost_per_action_usd=0.0005,
        p50_latency_ms=22.0,
        p95_latency_ms=40.0,
    )
    result = evaluate_four_axis_proof([baseline, peak])
    assert result.passed is False
    assert "FASTER" in result.failing_axes


def test_receipt_sha256_integrity_and_tamper_detection(tmp_path: Path) -> None:
    baseline, peak = _baseline_and_improving_peak()
    result = evaluate_four_axis_proof([baseline, peak])
    receipt_path = tmp_path / "proof_receipt.json"
    write_proof_receipt(result, receipt_path)

    ok, reason, payload = load_and_verify_proof_receipt(receipt_path)
    assert ok is True
    assert reason == "ok"
    assert payload["receipt_sha256"] == result.receipt_sha256

    tampered = json.loads(receipt_path.read_text(encoding="utf-8"))
    tampered["passed"] = False
    receipt_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

    ok_after, reason_after, _ = load_and_verify_proof_receipt(receipt_path)
    assert ok_after is False
    assert "mismatch" in reason_after


def test_verification_level_honesty() -> None:
    unit_result = run_four_axis_proof(tiers=(1, 8), ops_per_seat=2, live_telemetry_backed=False)
    assert unit_result.verification_level == "unit_verified"

    live_result = run_four_axis_proof(tiers=(1, 8), ops_per_seat=2, live_telemetry_backed=True)
    assert live_result.verification_level == "live_verified"

    baseline, peak = _baseline_and_improving_peak()
    with pytest.raises(ValueError, match="verification_level"):
        evaluate_four_axis_proof([baseline, peak], verification_level="mocked_verified")


def test_cli_gh_four_axis_prove_and_verify_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    receipt_path = tmp_path / "cli_receipt.json"

    rc_prove = cli.main(
        [
            "gh-four-axis",
            "prove",
            "--tiers",
            "1,8,24",
            "--ops-per-seat",
            "6",
            "--receipt-path",
            str(receipt_path),
            "--json",
        ]
    )
    assert rc_prove == 0
    prove_out = json.loads(capsys.readouterr().out)
    assert prove_out["passed"] is True
    assert receipt_path.is_file()

    rc_verify = cli.main(
        [
            "gh-four-axis",
            "verify",
            "--receipt-path",
            str(receipt_path),
            "--json",
        ]
    )
    assert rc_verify == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["passed"] is True
    assert verify_out["signature_valid"] is True

    tampered = json.loads(receipt_path.read_text(encoding="utf-8"))
    tampered["verification_level"] = "live_verified"
    receipt_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

    rc_tampered = cli.main(
        [
            "gh-four-axis",
            "verify",
            "--receipt-path",
            str(receipt_path),
            "--json",
        ]
    )
    assert rc_tampered == 1


def test_cli_gh_four_axis_benchmark_alias_and_evaluate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_bench = cli.main(
        [
            "gh-four-axis",
            "benchmark",
            "--tiers",
            "1,8",
            "--ops-per-seat",
            "4",
            "--json",
        ]
    )
    assert rc_bench == 0
    bench_out = json.loads(capsys.readouterr().out)
    assert bench_out["passed"] is True

    baseline, peak = _baseline_and_improving_peak()
    metrics_path = tmp_path / "tier_metrics.json"
    metrics_path.write_text(
        json.dumps([baseline.to_dict(), peak.to_dict()], indent=2),
        encoding="utf-8",
    )

    rc_eval = cli.main(
        [
            "gh-four-axis",
            "evaluate",
            "--input-path",
            str(metrics_path),
            "--json",
        ]
    )
    assert rc_eval == 0
    eval_out = json.loads(capsys.readouterr().out)
    assert eval_out["passed"] is True


def test_commands_registry_live_entrypoint_discovers_and_dispatches_gh_four_axis(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = commands_registry.discover_commands()
    assert "gh-four-axis" in registry

    spec = commands_registry.get_command_spec("gh-four-axis")
    assert spec is not None
    assert spec.name == "gh-four-axis"
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    registered = commands_registry.register_all_commands(subparsers)
    assert "gh-four-axis" in registered

    receipt_path = tmp_path / "entrypoint_receipt.json"
    prove_args = parser.parse_args(
        [
            "gh-four-axis",
            "prove",
            "--tiers",
            "1,8",
            "--ops-per-seat",
            "4",
            "--receipt-path",
            str(receipt_path),
            "--json",
        ]
    )
    rc_prove = prove_args.func(prove_args)
    assert rc_prove == 0
    prove_out = json.loads(capsys.readouterr().out)
    assert prove_out["passed"] is True
    assert prove_out["verification_level"] == "unit_verified"
    assert receipt_path.is_file()

    verify_args = parser.parse_args(
        [
            "gh-four-axis",
            "verify",
            "--receipt-path",
            str(receipt_path),
            "--json",
        ]
    )
    rc_verify = verify_args.func(verify_args)
    assert rc_verify == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["passed"] is True
    assert verify_out["signature_valid"] is True
