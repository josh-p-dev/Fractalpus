"""Behavioral pytest suite for the 250-seat superlinear Shared World-State crucible."""

from __future__ import annotations

import ast
import itertools
import json
from pathlib import Path

import pytest

from fractalpus.commands import gh_superlinear_250_cmd
from fractalpus.ghost_hands.crucibles import superlinear_250_fabric_crucible as mod
from fractalpus.ghost_hands.crucibles.superlinear_250_fabric_crucible import (
    RECEIPT_KIND,
    HeadroomSnapshot,
    Superlinear250Config,
    compute_receipt_sha256,
    run_superlinear_250_crucible,
)


def _generous_headroom() -> HeadroomSnapshot:
    return HeadroomSnapshot(
        free_ram_mb=32768.0,
        total_ram_mb=65536.0,
        cpu_percent=20.0,
        gpu_utilization_percent=15.0,
        backpressure_429_active=False,
        retry_after_seconds=0.0,
        timestamp=1.0,
        source="test_probe",
    )


def test_stepped_10_50_100_250_superlinear_network_effect() -> None:
    """Default 10 -> 50 -> 100 -> 250 sweep proves monotonic network-effect gains."""
    receipt = run_superlinear_250_crucible(
        Superlinear250Config(),
        headroom_probe=_generous_headroom,
    )

    assert receipt.passed is True
    assert receipt.tiers_admitted == (10, 50, 100, 250)
    assert receipt.honesty_ladder == "unit_verified"
    assert receipt.verdict.superlinear_network_effect_proven is True

    results = receipt.tier_results
    assert len(results) == 4

    hit_rates = [r.sub_ms_zero_cost_hit_rate for r in results]
    freshness_ages = [r.median_freshness_age_ms for r in results]
    accuracies = [r.visual_grounding_accuracy for r in results]
    costs = [r.per_action_cost_usd for r in results]
    p95_latencies = [r.p95_effective_latency_ms for r in results]

    # Monotonic non-decreasing / strictly increasing hit rate
    assert all(b >= a for a, b in itertools.pairwise(hit_rates))
    assert hit_rates[-1] > hit_rates[0]

    # Monotonic non-increasing / strictly decreasing freshness age
    assert all(b <= a for a, b in itertools.pairwise(freshness_ages))
    assert freshness_ages[-1] < freshness_ages[0]

    # Monotonic non-decreasing / strictly increasing visual grounding accuracy
    assert all(b >= a for a, b in itertools.pairwise(accuracies))
    assert accuracies[-1] > accuracies[0]

    # Monotonic non-increasing / strictly decreasing per-action cost
    assert all(b <= a for a, b in itertools.pairwise(costs))
    assert costs[-1] < costs[0]

    # Strictly decreasing p95 effective latency from 10 -> 250
    assert p95_latencies[-1] < p95_latencies[0]

    # Zero lease collisions and zero leaked leases across all tiers
    for tier in results:
        assert tier.isolation.lease_collisions == 0
        assert tier.isolation.leaked_leases_after_teardown == 0


@pytest.mark.parametrize(
    ("label", "snapshot"),
    [
        (
            "ram_constrained",
            HeadroomSnapshot(
                free_ram_mb=512.0,
                total_ram_mb=65536.0,
                cpu_percent=20.0,
                gpu_utilization_percent=15.0,
                backpressure_429_active=False,
                retry_after_seconds=0.0,
                timestamp=1.0,
                source="test_ram_pressure",
            ),
        ),
        (
            "cpu_pressure",
            HeadroomSnapshot(
                free_ram_mb=32768.0,
                total_ram_mb=65536.0,
                cpu_percent=95.0,
                gpu_utilization_percent=15.0,
                backpressure_429_active=False,
                retry_after_seconds=0.0,
                timestamp=1.0,
                source="test_cpu_pressure",
            ),
        ),
        (
            "gpu_pressure",
            HeadroomSnapshot(
                free_ram_mb=32768.0,
                total_ram_mb=65536.0,
                cpu_percent=20.0,
                gpu_utilization_percent=98.0,
                backpressure_429_active=False,
                retry_after_seconds=0.0,
                timestamp=1.0,
                source="test_gpu_pressure",
            ),
        ),
        (
            "http_429_backpressure",
            HeadroomSnapshot(
                free_ram_mb=32768.0,
                total_ram_mb=65536.0,
                cpu_percent=20.0,
                gpu_utilization_percent=15.0,
                backpressure_429_active=True,
                retry_after_seconds=5.0,
                timestamp=1.0,
                source="test_429_pressure",
            ),
        ),
    ],
)
def test_headroom_backpressure_governs_admission_without_invented_caps(
    label: str,
    snapshot: HeadroomSnapshot,
) -> None:
    """Constrained RAM/CPU/GPU/429 dynamically throttles admission with zero invented caps."""
    receipt = run_superlinear_250_crucible(
        Superlinear250Config(tiers=(100,)),
        headroom_probe=lambda: snapshot,
    )
    tier = receipt.tier_results[0]
    assert tier.admitted_seats < tier.requested_seats, label
    assert tier.backpressure_triggered is True, label

    # Verify via source & AST inspection that no invented seat cap identifiers exist.
    source_path = Path(mod.__file__)
    source_text = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source_text, filename=str(source_path))
    banned_tokens = ("MAX_SEATS", "HARD_CAP_", "clamp_")

    for token in banned_tokens:
        assert token not in source_text, f"Unexpected cap identifier {token!r} in source"

    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            for token in banned_tokens:
                assert token not in node.id, f"Unexpected Name {node.id!r}"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for token in banned_tokens:
                assert token not in node.name, f"Unexpected definition {node.name!r}"


def test_receipt_json_schema_and_sha256_integrity(tmp_path: Path) -> None:
    """Receipt JSON preserves schema, honesty ladder, Canon Law 1, and SHA-256 digest."""
    for live_flag, expected_ladder in ((False, "unit_verified"), (True, "live_verified")):
        out_path = tmp_path / f"receipt_{expected_ladder}.json"
        receipt = run_superlinear_250_crucible(
            Superlinear250Config(
                tiers=(10, 50),
                output_path=out_path,
                live_verified=live_flag,
            ),
            headroom_probe=_generous_headroom,
        )
        assert out_path.is_file()
        data = json.loads(out_path.read_text(encoding="utf-8"))

        assert data["receipt_kind"] == RECEIPT_KIND
        assert data["honesty_ladder"] == expected_ladder
        assert data["canon_law_1"]["perception_mode"] == "hybrid_read_only"
        assert data["canon_law_1"]["mutation_channel"] == "os_hardware_input_only"
        assert data["canon_law_1"]["banned_hollowing_bypasses_detected"] == 0
        assert compute_receipt_sha256(data) == data["receipt_sha256"]
        assert receipt.receipt_sha256 == data["receipt_sha256"]


def test_cli_entrypoint_auto_registered_and_executes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI entrypoint gh-superlinear-250 executes cleanly and writes its receipt JSON."""
    out_path = tmp_path / "cli_receipt.json"
    exit_code = gh_superlinear_250_cmd.main(
        ["--tiers", "10,50,100", "--output", str(out_path), "--json"]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert out_path.is_file()

    payload = json.loads(captured.out)
    assert payload["passed"] is True
    assert payload["receipt_kind"] == RECEIPT_KIND

    disk_payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert disk_payload["passed"] is True
    assert compute_receipt_sha256(disk_payload) == disk_payload["receipt_sha256"]
