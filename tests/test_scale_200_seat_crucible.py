"""Behavioral tests for the 200-seat headroom-governed scaling crucible & CLI."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, gh_scale_200_cmd
from fractalpus.ghost_hands.crucibles.scale_200_seat_crucible import (
    HeadroomSnapshot,
    Scale200CrucibleConfig,
    compute_headroom_admission,
    run_scale_200_seat_crucible,
)


def _healthy_headroom() -> HeadroomSnapshot:
    return HeadroomSnapshot(
        free_ram_mb=32_768.0,
        total_ram_mb=65_536.0,
        cpu_percent=22.5,
        gpu_utilization_percent=18.0,
        backpressure_429_active=False,
        retry_after_seconds=0.0,
        timestamp=time.time(),
        source="healthy_test_telemetry",
    )


def test_full_100_to_200_seat_crucible_healthy_telemetry() -> None:
    """Full 100 -> 200 seat ramp proves sub-ms dirty-tile lookups and zero collisions."""
    cfg = Scale200CrucibleConfig(
        tiers=(100, 200),
        shared_tile_count=16,
        lookups_per_seat=8,
        output_path=None,
    )
    receipt = run_scale_200_seat_crucible(cfg, headroom_probe=_healthy_headroom)

    assert receipt.passed is True
    assert receipt.receipt_kind == "scale_200_seat_crucible"
    assert receipt.honesty_ladder == "unit_verified"
    assert receipt.tiers_requested == (100, 200)
    assert receipt.tiers_completed == (100, 200)
    assert receipt.all_tiers_sub_ms_proven is True
    assert receipt.all_tiers_zero_collisions is True
    assert len(receipt.receipt_sha256) == 64
    assert all(ch in "0123456789abcdef" for ch in receipt.receipt_sha256)

    # Canon Law 1 & Hard Privacy Rail invariants
    canon = receipt.canon_law_1
    assert canon.perception_mode == "hybrid_read_only"
    assert canon.mutation_channel == "os_hardware_input_only"
    assert canon.banned_hollowing_bypasses_detected == 0
    assert canon.privacy_rail_enforced is True
    assert canon.captures_local_only is True

    # Verify tier 200 metrics
    tier_200 = receipt.tier_results[1]
    assert tier_200.requested_seats == 200
    assert tier_200.admitted_seats == 200
    assert tier_200.backpressure_triggered is False
    assert tier_200.pressure_sources == ()
    assert tier_200.tier_passed is True

    bench = tier_200.dirty_tile_benchmark
    assert bench.total_lookups == 200 * 8
    assert bench.dirty_tile_misses == 0
    assert bench.hit_rate == 1.0
    assert bench.p50_ms < 1.0
    assert bench.p95_ms < 1.0
    assert bench.p99_ms < 1.0
    assert bench.sub_ms_proven is True

    iso = tier_200.isolation
    assert iso.seats_admitted == 200
    assert iso.unique_desktops == 200
    assert iso.unique_hwnds == 200
    assert iso.unique_profiles == 200
    assert iso.lease_collisions == 0
    assert iso.leaked_leases_after_teardown == 0
    assert iso.disjoint_isolation_verified is True


@pytest.mark.parametrize(
    ("snapshot", "expected_source"),
    [
        (
            HeadroomSnapshot(
                free_ram_mb=1024.0,
                total_ram_mb=16_384.0,
                cpu_percent=20.0,
                gpu_utilization_percent=10.0,
                backpressure_429_active=False,
                retry_after_seconds=0.0,
                timestamp=1.0,
                source="low_ram_budget",
            ),
            "ram_headroom_budget",
        ),
        (
            HeadroomSnapshot(
                free_ram_mb=128.0,
                total_ram_mb=16_384.0,
                cpu_percent=20.0,
                gpu_utilization_percent=10.0,
                backpressure_429_active=False,
                retry_after_seconds=0.0,
                timestamp=1.0,
                source="critical_low_ram",
            ),
            "ram_pressure",
        ),
        (
            HeadroomSnapshot(
                free_ram_mb=32_768.0,
                total_ram_mb=65_536.0,
                cpu_percent=96.5,
                gpu_utilization_percent=15.0,
                backpressure_429_active=False,
                retry_after_seconds=0.0,
                timestamp=1.0,
                source="high_cpu",
            ),
            "cpu_pressure",
        ),
        (
            HeadroomSnapshot(
                free_ram_mb=32_768.0,
                total_ram_mb=65_536.0,
                cpu_percent=30.0,
                gpu_utilization_percent=97.0,
                backpressure_429_active=False,
                retry_after_seconds=0.0,
                timestamp=1.0,
                source="high_gpu",
            ),
            "gpu_pressure",
        ),
        (
            HeadroomSnapshot(
                free_ram_mb=32_768.0,
                total_ram_mb=65_536.0,
                cpu_percent=25.0,
                gpu_utilization_percent=20.0,
                backpressure_429_active=True,
                retry_after_seconds=5.0,
                timestamp=1.0,
                source="http_429",
            ),
            "http_429",
        ),
    ],
)
def test_dynamic_backpressure_reduces_admission(
    snapshot: HeadroomSnapshot,
    expected_source: str,
) -> None:
    """Headroom admission and crucible execution dynamically back off under pressure."""
    requested = 200
    admitted, triggered, sources, action = compute_headroom_admission(
        requested,
        snapshot,
    )
    assert triggered is True
    assert admitted < requested
    assert admitted >= 1
    assert action == "backoff"
    assert any(expected_source in src for src in sources)

    cfg = Scale200CrucibleConfig(
        tiers=(requested,),
        shared_tile_count=8,
        lookups_per_seat=4,
        output_path=None,
    )
    receipt = run_scale_200_seat_crucible(cfg, headroom_probe=lambda: snapshot)
    tier_res = receipt.tier_results[0]
    assert tier_res.backpressure_triggered is True
    assert tier_res.admitted_seats == admitted
    assert tier_res.admitted_seats < requested
    assert any(expected_source in src for src in tier_res.pressure_sources)
    assert tier_res.isolation.lease_collisions == 0
    assert tier_res.isolation.leaked_leases_after_teardown == 0


def test_cli_registry_discovery_and_json_modes(capsys: pytest.CaptureFixture[str]) -> None:
    """Cellular CLI registry discovers gh-scale-200 and executes live JSON modes."""
    commands = discover_commands()
    assert "gh-scale-200" in commands
    spec = commands["gh-scale-200"]
    assert spec.group == "ghost_hands"
    assert spec.passthrough is True

    # --probe-only --json
    rc_probe = gh_scale_200_cmd.main(["--probe-only", "--json"])
    assert rc_probe == 0
    probe_payload = json.loads(capsys.readouterr().out)
    assert "free_ram_mb" in probe_payload
    assert "cpu_percent" in probe_payload
    assert "gpu_utilization_percent" in probe_payload
    assert "source" in probe_payload

    # --tiers 100,200 --no-write --json
    rc_run = gh_scale_200_cmd.main(["--tiers", "100,200", "--no-write", "--json"])
    assert rc_run == 0
    run_payload = json.loads(capsys.readouterr().out)
    assert run_payload["receipt_kind"] == "scale_200_seat_crucible"
    assert run_payload["honesty_ladder"] == "unit_verified"
    assert run_payload["tiers_requested"] == [100, 200]
    assert run_payload["passed"] is True
    assert len(run_payload["receipt_sha256"]) == 64


def test_cli_writes_receipt_to_output_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI writes a valid JSON telemetry receipt to the requested --output path."""
    out_file = tmp_path / "crucible" / "receipt.json"
    rc = gh_scale_200_cmd.main(
        ["--tiers", "100,200", "--output", str(out_file), "--json"]
    )
    assert rc == 0
    stdout_payload = json.loads(capsys.readouterr().out)

    assert out_file.is_file()
    disk_payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert disk_payload["receipt_kind"] == "scale_200_seat_crucible"
    assert disk_payload["receipt_sha256"] == stdout_payload["receipt_sha256"]
    assert disk_payload["passed"] is True
    assert len(disk_payload["tier_results"]) == 2
