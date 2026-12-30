"""Behavioral tests for the Shared World-State Fabric superlinear benchmark (Issue #4876)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.commands import world_fabric_bench_cmd
from fractalpus.ghost_hands.shared_world_fabric_bench import (
    compute_receipt_sha256,
    run_superlinear_fabric_benchmark,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

RECEIPT_FILENAME = "shared_world_fabric_superlinear_receipt.json"


def _assert_receipt_integrity(receipt: dict, monkeypatch) -> None:
    expected_sha = receipt["receipt_sha256"]
    payload_without_sha = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    assert expected_sha == compute_receipt_sha256(payload_without_sha)
    assert receipt["vision_model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert receipt["jev_accounting_mode"] == "calibrated_cost_model"


def test_command_spec_identity() -> None:
    assert world_fabric_bench_cmd.COMMAND_SPEC.name == "world-fabric-bench"


def test_superlinear_scaling_invariants_via_direct_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    receipt = run_superlinear_fabric_benchmark(
        tiers=(1, 10, 50, 100),
        ops_per_seat=40,
        output_dir=tmp_path,
        live_jev=False,
    )

    _assert_receipt_integrity(receipt, monkeypatch)
    assert receipt["tiers_requested"] == [1, 10, 50, 100]
    assert receipt["ops_per_seat"] == 40

    tiers = receipt["tiers"]
    assert [t["seat_count"] for t in tiers] == [1, 10, 50, 100]

    # 6. Zero lease corruption and sub-1ms median lookup at every tier.
    for tier in tiers:
        assert tier["lease_corruptions"] == 0
        assert tier["total_ops"] == tier["seat_count"] * tier["ops_per_seat"]
        assert tier["p50_lookup_latency_ms"] < 1.0
        assert 0.0 <= tier["sub_1ms_zero_dollar_hit_rate"] <= 1.0

    # 1. zero_dollar_cache_hit_rate rises monotonically.
    hit_rates = [t["zero_dollar_cache_hit_rate"] for t in tiers]
    assert hit_rates[0] < hit_rates[1] < hit_rates[2] < hit_rates[3]

    # 2. per_agent_cost_usd drops monotonically (non-increasing, strictly lower at N=100 than N=1).
    costs = [t["per_agent_cost_usd"] for t in tiers]
    assert costs[0] >= costs[1] >= costs[2] >= costs[3]
    assert costs[-1] < costs[0]

    # 3. median_state_freshness_age_ms improves from N=1 to N=100.
    ages = [t["median_state_freshness_age_ms"] for t in tiers]
    assert ages[-1] < ages[0]

    # 4. aggregate_ops_per_sec rises monotonically.
    throughputs = [t["aggregate_ops_per_sec"] for t in tiers]
    assert throughputs[0] < throughputs[1] < throughputs[2] < throughputs[3]

    # 5. Proof summary flags all four axes improved.
    proof = receipt["monotonic_superlinear_proof"]
    assert proof["freshness_age_improved"] is True
    assert proof["hit_rate_monotonic_rise"] is True
    assert proof["per_agent_cost_monotonic_drop"] is True
    assert proof["aggregate_throughput_monotonic_rise"] is True
    assert proof["all_four_axes_improved"] is True

    # Receipt JSON file is written to output_dir.
    receipt_path = tmp_path / RECEIPT_FILENAME
    assert receipt_path.is_file()
    on_disk = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert on_disk["receipt_sha256"] == receipt["receipt_sha256"]


def test_cli_json_emits_receipt_and_writes_file(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    rc = world_fabric_bench_cmd.main(
        ["--tiers", "1,10,50,100", "--output-dir", str(tmp_path), "--json"]
    )
    assert rc == 0

    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    _assert_receipt_integrity(receipt, monkeypatch)
    assert receipt["monotonic_superlinear_proof"]["all_four_axes_improved"] is True
    assert all(t["lease_corruptions"] == 0 for t in receipt["tiers"])

    receipt_path = tmp_path / RECEIPT_FILENAME
    assert receipt_path.is_file()
    on_disk = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert on_disk == receipt


def test_zero_invented_caps_above_100_seats(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    rc = world_fabric_bench_cmd.main(
        ["--tiers", "1,120", "--ops-per-seat", "5", "--output-dir", str(tmp_path), "--json"]
    )
    assert rc == 0

    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    _assert_receipt_integrity(receipt, monkeypatch)
    assert [t["seat_count"] for t in receipt["tiers"]] == [1, 120]
    assert receipt["tiers"][1]["total_ops"] == 120 * 5
    assert receipt["tiers"][1]["lease_corruptions"] == 0
