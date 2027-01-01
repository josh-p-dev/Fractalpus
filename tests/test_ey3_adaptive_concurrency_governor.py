"""Tests for Cross-OS Resource-Adaptive Concurrency Governor (EY-3 #8874)."""

from __future__ import annotations

import ast
from pathlib import Path

from fractalpus.scale_ops.adaptive_concurrency_governor import (
    AdaptiveConcurrencyGovernor,
    ResourceTelemetry,
    recommended_parallelism,
    sample_resource_telemetry,
)
from fractalpus.scale_ops.global_backpressure_broker import GlobalBackpressureBroker

_MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "fractalpus"
    / "scale_ops"
    / "adaptive_concurrency_governor.py"
)


def test_no_invented_cap_identifiers() -> None:
    """AST self-check: zero HARD_CAP_*, MAX_WORKERS, MAX_TABS, or clamp_*_concurrency."""
    source = _MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    banned_exact = {"MAX_WORKERS", "MAX_TABS"}
    violations: list[str] = []
    for node in ast.walk(tree):
        name: str | None = None
        if isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            name = node.name
        if name is None:
            continue
        if (
            name in banned_exact
            or name.startswith("HARD_CAP_")
            or (name.startswith("clamp_") and name.endswith("_concurrency"))
        ):
            violations.append(name)
    assert not violations, f"Invented cap identifiers found: {violations}"


def test_high_headroom_scales_above_100() -> None:
    """256 GB RAM, low CPU, ample disk, 0 cooldown scales linearly above 100 workers."""
    telemetry = ResourceTelemetry(
        free_ram_mb=240_000.0,
        total_ram_mb=262_144.0,
        cpu_util_pct=5.0,
        cpu_count=64,
        free_disk_mb=500_000.0,
        active_429_cooldown_s=0.0,
        retry_after_s=0.0,
    )
    workers = recommended_parallelism(telemetry)
    assert workers > 100


def test_high_ram_pressure_throttles_to_one() -> None:
    """92% RAM used throttles proportionally down to 1 worker."""
    total_mb = 32_768.0
    free_mb = total_mb * 0.08
    telemetry = ResourceTelemetry(
        free_ram_mb=free_mb,
        total_ram_mb=total_mb,
        cpu_util_pct=20.0,
        cpu_count=16,
        free_disk_mb=100_000.0,
    )
    assert recommended_parallelism(telemetry) == 1


def test_disk_pressure_throttles_proportionally() -> None:
    """Low disk space throttles down; critically low disk pauses to 0."""
    constrained = ResourceTelemetry(
        free_ram_mb=100_000.0,
        total_ram_mb=128_000.0,
        cpu_util_pct=10.0,
        cpu_count=32,
        free_disk_mb=1_024.0,
        per_worker_disk_mb=256.0,
    )
    workers = recommended_parallelism(constrained)
    assert 1 <= workers <= 3

    critical = ResourceTelemetry(
        free_ram_mb=100_000.0,
        total_ram_mb=128_000.0,
        cpu_util_pct=10.0,
        cpu_count=32,
        free_disk_mb=32.0,
        per_worker_disk_mb=256.0,
    )
    assert recommended_parallelism(critical) == 0


def test_active_429_and_retry_after_throttle_to_zero() -> None:
    """Active 429 cooldown or Retry-After pauses concurrency to 0."""
    base = ResourceTelemetry(
        free_ram_mb=200_000.0,
        total_ram_mb=262_144.0,
        cpu_util_pct=5.0,
        cpu_count=64,
        free_disk_mb=500_000.0,
        active_429_cooldown_s=5.0,
    )
    assert recommended_parallelism(base) == 0

    retry_after_only = ResourceTelemetry(
        free_ram_mb=200_000.0,
        total_ram_mb=262_144.0,
        cpu_util_pct=5.0,
        cpu_count=64,
        free_disk_mb=500_000.0,
        retry_after_s=12.0,
    )
    assert recommended_parallelism(retry_after_only) == 0


def test_sample_resource_telemetry_live_smoke() -> None:
    """Real live telemetry call returns positive CPU count and disk headroom."""
    sample = sample_resource_telemetry()
    assert sample.cpu_count >= 1
    assert sample.free_disk_mb > 0.0
    assert sample.sampled_utc


def test_global_backpressure_broker_integration(tmp_path: Path) -> None:
    """Broker 429 cooldown throttles to 0 and healthy 200 restores high parallelism."""
    now = [1_700_000_000.0]
    broker = GlobalBackpressureBroker(
        state_path=tmp_path / "backpressure.json",
        wall_clock=lambda: now[0],
        decay_factor=0.0,
        zero_snap_ms=1.0,
    )
    high_headroom = ResourceTelemetry(
        free_ram_mb=240_000.0,
        total_ram_mb=262_144.0,
        cpu_util_pct=5.0,
        cpu_count=64,
        free_disk_mb=500_000.0,
    )
    governor = AdaptiveConcurrencyGovernor()

    # Healthy baseline scales above 100
    assert broker.recommended_parallelism("openrouter", telemetry=high_headroom) > 100

    # 429 cooldown throttles immediately to 0
    broker.record_response("openrouter", 429, headers={"Retry-After": "10"})
    assert (
        broker.recommended_parallelism(
            "openrouter", telemetry=high_headroom, governor=governor
        )
        == 0
    )

    # Healthy 200 clears cooldown and restores high parallelism
    broker.record_response("openrouter", 200, latency_ms=50.0)
    assert broker.recommended_parallelism("openrouter", telemetry=high_headroom) > 100
