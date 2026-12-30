"""Behavioral tests for P38.3 Cross-Repo Hardware Headroom Broker & seams."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest

from fractalpus import hardware_discovery
from fractalpus.autopilot.adaptive_scheduler import AdaptiveScheduler
from fractalpus.hardware.cross_repo_headroom_broker import (
    PRESSURE_AMPLE,
    PRESSURE_CRITICAL,
    PRESSURE_ELEVATED,
    PRESSURE_LEVELS,
    PRESSURE_PRESSURED,
    CrossRepoHeadroomBroker,
    HardwareHeadroomSnapshot,
    HeadroomArbitration,
    RepoTenantLease,
    compute_pressure_state,
    sample_hardware_headroom,
)


def _make_snapshot(
    *,
    ram_total_mb: float = 32768.0,
    ram_available_mb: float = 20000.0,
    ram_used_pct: float = 38.96,
    cpu_count: int = 16,
    cpu_utilization_pct: float = 25.0,
    vram_total_mb: float | None = 16384.0,
    vram_free_mb: float | None = 12000.0,
    vram_used_pct: float | None = 26.76,
    gpu_utilization_pct: float | None = 20.0,
    gpu_backend: str | None = "cuda",
    gpu_available: bool = True,
    gpu_names: tuple[str, ...] = ("NVIDIA GeForce RTX 4090",),
) -> HardwareHeadroomSnapshot:
    level, score = compute_pressure_state(
        ram_used_pct=ram_used_pct,
        cpu_utilization_pct=cpu_utilization_pct,
        vram_used_pct=vram_used_pct,
        gpu_utilization_pct=gpu_utilization_pct,
    )
    return HardwareHeadroomSnapshot(
        measured_utc="2026-12-30T19:00:00Z",
        ram_total_mb=ram_total_mb,
        ram_available_mb=ram_available_mb,
        ram_used_pct=ram_used_pct,
        cpu_count=cpu_count,
        cpu_utilization_pct=cpu_utilization_pct,
        vram_total_mb=vram_total_mb,
        vram_free_mb=vram_free_mb,
        vram_used_pct=vram_used_pct,
        gpu_utilization_pct=gpu_utilization_pct,
        gpu_backend=gpu_backend,
        gpu_available=gpu_available,
        gpu_names=gpu_names,
        pressure_level=level,
        pressure_score=score,
        source="test_telemetry",
    )


class _MutableClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# 1. Multi-repo concurrent arbitration & atomic persistence
# ---------------------------------------------------------------------------


def test_multi_repo_concurrent_arbitration_and_weighted_fair_shares(tmp_path: Path) -> None:
    clock = _MutableClock()
    state: dict[str, HardwareHeadroomSnapshot] = {
        "snap": _make_snapshot(
            ram_total_mb=32000.0,
            ram_available_mb=24000.0,
            ram_used_pct=25.0,
            cpu_utilization_pct=20.0,
            vram_total_mb=16000.0,
            vram_free_mb=12000.0,
            vram_used_pct=25.0,
            gpu_utilization_pct=15.0,
        )
    }

    broker = CrossRepoHeadroomBroker(
        broker_dir=tmp_path / "broker",
        stale_ttl_seconds=30.0,
        telemetry_sampler=lambda: state["snap"],
        clock=clock,
    )

    lease_a = broker.heartbeat("repo-a", repo_path="/work/repo-a", active_demand_weight=1.0)
    lease_b = broker.heartbeat("repo-b", repo_path="/work/repo-b", active_demand_weight=2.0)
    lease_c = broker.heartbeat("repo-c", repo_path="/work/repo-c", active_demand_weight=1.0)

    assert isinstance(lease_a, RepoTenantLease)
    assert isinstance(lease_b, RepoTenantLease)
    assert isinstance(lease_c, RepoTenantLease)

    tenants_file = tmp_path / "broker" / "tenants.json"
    assert tenants_file.is_file()
    persisted = json.loads(tenants_file.read_text(encoding="utf-8"))
    assert {"repo-a", "repo-b", "repo-c"}.issubset(persisted["tenants"])
    assert len(persisted["tenants"]) == 3

    # Under ample headroom, total weight = 4.0 -> repo-b gets 50%, repo-a gets 25%
    arb_b_ample = broker.arbitrate("repo-b", active_demand_weight=2.0)
    arb_a_ample = broker.arbitrate("repo-a", active_demand_weight=1.0)

    assert isinstance(arb_b_ample, HeadroomArbitration)
    assert arb_b_ample.pressure_level == PRESSURE_AMPLE
    assert arb_b_ample.active_tenants == 3
    assert arb_b_ample.pacing_multiplier == pytest.approx(1.0)
    assert arb_b_ample.should_backpressure is False
    assert arb_b_ample.fair_ram_share_mb == pytest.approx(12000.0, rel=1e-2)
    assert arb_a_ample.fair_ram_share_mb == pytest.approx(6000.0, rel=1e-2)
    assert arb_b_ample.fair_vram_share_mb == pytest.approx(6000.0, rel=1e-2)
    assert arb_b_ample.fair_cpu_share_pct == pytest.approx(50.0, rel=1e-2)
    assert arb_a_ample.fair_cpu_share_pct == pytest.approx(25.0, rel=1e-2)

    # Dynamic pacing_multiplier scaling across elevated -> pressured -> critical
    state["snap"] = _make_snapshot(ram_used_pct=65.0, cpu_utilization_pct=40.0, vram_used_pct=50.0)
    arb_elevated = broker.arbitrate("repo-a", active_demand_weight=1.0)
    assert arb_elevated.pressure_level == PRESSURE_ELEVATED
    assert arb_elevated.pacing_multiplier > 1.0

    state["snap"] = _make_snapshot(ram_used_pct=82.0, cpu_utilization_pct=50.0, vram_used_pct=60.0)
    arb_pressured = broker.arbitrate("repo-a", active_demand_weight=1.0)
    assert arb_pressured.pressure_level == PRESSURE_PRESSURED
    assert arb_pressured.should_backpressure is True
    assert arb_pressured.pacing_multiplier > arb_elevated.pacing_multiplier

    state["snap"] = _make_snapshot(ram_used_pct=94.0, cpu_utilization_pct=88.0, vram_used_pct=92.0)
    arb_critical = broker.arbitrate("repo-a", active_demand_weight=1.0)
    assert arb_critical.pressure_level == PRESSURE_CRITICAL
    assert arb_critical.should_backpressure is True
    assert arb_critical.pacing_multiplier > arb_pressured.pacing_multiplier

    snap_dict = broker.snapshot()
    assert len(snap_dict["active_tenants"]) == 3
    assert set(PRESSURE_LEVELS) == {
        PRESSURE_AMPLE,
        PRESSURE_ELEVATED,
        PRESSURE_PRESSURED,
        PRESSURE_CRITICAL,
    }


# ---------------------------------------------------------------------------
# 2. Stale tenant eviction
# ---------------------------------------------------------------------------


def test_stale_tenant_eviction_frees_fair_shares(tmp_path: Path) -> None:
    clock = _MutableClock(1000.0)
    broker = CrossRepoHeadroomBroker(
        broker_dir=tmp_path / "broker",
        stale_ttl_seconds=15.0,
        telemetry_sampler=lambda: _make_snapshot(
            ram_total_mb=16000.0,
            ram_available_mb=10000.0,
            ram_used_pct=37.5,
        ),
        clock=clock,
    )

    broker.heartbeat("repo-stale-1")
    broker.heartbeat("repo-stale-2")
    clock.advance(10.0)
    broker.heartbeat("repo-fresh")

    # Advance 10s more: stale-1 and stale-2 are 20s old (>15s TTL), fresh is 10s old
    clock.advance(10.0)
    arb = broker.arbitrate("repo-fresh")

    assert set(arb.evicted_stale_tenants) == {"repo-stale-1", "repo-stale-2"}
    assert arb.active_tenants == 1
    assert arb.fair_ram_share_mb == pytest.approx(10000.0, rel=1e-2)
    assert arb.fair_cpu_share_pct == pytest.approx(100.0, rel=1e-2)

    # Explicit evict_stale_tenants() after TTL expires
    clock.advance(20.0)
    evicted = broker.evict_stale_tenants()
    assert evicted == ("repo-fresh",)
    assert broker.list_active_tenants() == ()


# ---------------------------------------------------------------------------
# 3. Tenant release
# ---------------------------------------------------------------------------


def test_tenant_release_removes_cleanly_and_returns_accurate_bool(tmp_path: Path) -> None:
    broker = CrossRepoHeadroomBroker(
        broker_dir=tmp_path / "broker",
        telemetry_sampler=lambda: _make_snapshot(),
    )

    broker.heartbeat("repo-one")
    broker.heartbeat("repo-two")
    assert len(broker.list_active_tenants()) == 2

    assert broker.release("repo-one") is True
    assert broker.release("repo-one") is False
    assert broker.release("repo-never-existed") is False

    remaining = [t.repo_id for t in broker.list_active_tenants()]
    assert remaining == ["repo-two"]


# ---------------------------------------------------------------------------
# 4. Zero invented caps (INVENTED_CAP guard)
# ---------------------------------------------------------------------------


def test_zero_invented_caps_25_plus_concurrent_tenants_and_source_guard(tmp_path: Path) -> None:
    broker = CrossRepoHeadroomBroker(
        broker_dir=tmp_path / "broker",
        stale_ttl_seconds=60.0,
        telemetry_sampler=lambda: _make_snapshot(
            ram_total_mb=65536.0,
            ram_available_mb=50000.0,
            ram_used_pct=23.7,
        ),
    )

    tenant_count = 30
    for idx in range(tenant_count):
        broker.heartbeat(f"repo-{idx:02d}", active_demand_weight=1.0)

    active = broker.list_active_tenants()
    assert len(active) == tenant_count

    arb = broker.arbitrate("repo-00", active_demand_weight=1.0)
    assert arb.active_tenants == tenant_count
    assert arb.fair_ram_share_mb == pytest.approx(50000.0 / tenant_count, rel=1e-2)

    # Source AST / text guard against invented slot/repo/worker caps
    broker_src_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "hardware"
        / "cross_repo_headroom_broker.py"
    )
    src = broker_src_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    assert isinstance(tree, ast.Module)

    forbidden_patterns = (
        r"\bHARD_CAP_",
        r"\bMAX_SEATS\b",
        r"\bMAX_REPOS\b",
        r"\bMAX_WORKERS\b",
        r"\bclamp_[a-zA-Z0-9_]*_concurrency\b",
    )
    for pattern in forbidden_patterns:
        assert re.search(pattern, src) is None, f"Forbidden cap pattern {pattern!r} found in broker"


# ---------------------------------------------------------------------------
# 5. Scar [scar-c8e9776679bf] & live discover_hardware_headroom(...)
# ---------------------------------------------------------------------------


def test_discover_hardware_headroom_honest_cuda_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        hardware_discovery,
        "probe_cuda_driver",
        lambda **kwargs: hardware_discovery.CudaCapability(
            driver_detected=False,
            error="nvidia-smi not found",
        ),
    )
    monkeypatch.setattr(
        hardware_discovery,
        "probe_rocm_driver",
        lambda **kwargs: hardware_discovery.RocmCapability(driver_detected=False),
    )
    monkeypatch.setattr(
        hardware_discovery,
        "probe_apple_silicon",
        lambda **kwargs: hardware_discovery.AppleSiliconCapability(hardware_supported=False),
    )

    result = hardware_discovery.discover_hardware_headroom(
        candidates=[],
        ram_sampler=lambda: (16384.0, 10240.0),
        cpu_sampler=lambda: 20.0,
        gpu_sampler=lambda: {
            "gpu_available": False,
            "gpu_backend": None,
            "gpu_names": (),
            "vram_total_mb": None,
            "vram_free_mb": None,
            "vram_used_pct": None,
            "gpu_utilization_pct": None,
        },
    )

    assert result["prefer_gpu"] is True
    assert result["device_preference"] is None
    headroom: HardwareHeadroomSnapshot = result["headroom"]
    assert headroom.gpu_available is False
    assert headroom.gpu_backend != "cuda"
    assert headroom.gpu_backend is None

    # Explicit device_preference="cpu" is respected
    cpu_result = hardware_discovery.discover_hardware_headroom(
        device_preference="cpu",
        candidates=[],
        ram_sampler=lambda: (16384.0, 10240.0),
        cpu_sampler=lambda: 20.0,
    )
    assert cpu_result["device_preference"] == "cpu"
    assert cpu_result["recommended_backend"] == "cpu"


def test_discover_hardware_headroom_preserves_cuda_gpu_preference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        hardware_discovery,
        "probe_cuda_driver",
        lambda **kwargs: hardware_discovery.CudaCapability(
            driver_detected=True,
            driver_version="560.94",
            gpus=[{"name": "NVIDIA GeForce RTX 4090", "memory_total_mb": 24576}],
        ),
    )
    monkeypatch.setattr(
        hardware_discovery,
        "probe_rocm_driver",
        lambda **kwargs: hardware_discovery.RocmCapability(driver_detected=False),
    )
    monkeypatch.setattr(
        hardware_discovery,
        "probe_apple_silicon",
        lambda **kwargs: hardware_discovery.AppleSiliconCapability(hardware_supported=False),
    )

    result = hardware_discovery.discover_hardware_headroom(
        candidates=[],
        ram_sampler=lambda: (65536.0, 48000.0),
        cpu_sampler=lambda: 15.0,
        gpu_sampler=lambda: {
            "gpu_available": True,
            "gpu_backend": "cuda",
            "gpu_names": ("NVIDIA GeForce RTX 4090",),
            "vram_total_mb": 24576.0,
            "vram_free_mb": 20000.0,
            "vram_used_pct": 18.62,
            "gpu_utilization_pct": 10.0,
        },
    )

    assert result["prefer_gpu"] is True
    headroom: HardwareHeadroomSnapshot = result["headroom"]
    assert headroom.gpu_available is True
    assert headroom.gpu_backend == "cuda"
    assert "NVIDIA GeForce RTX 4090" in headroom.gpu_names


# ---------------------------------------------------------------------------
# 6. Live AdaptiveScheduler runtime seam integration
# ---------------------------------------------------------------------------


def test_adaptive_scheduler_live_cross_repo_headroom_seam(tmp_path: Path) -> None:
    telemetry: dict[str, HardwareHeadroomSnapshot] = {
        "snap": _make_snapshot(
            ram_used_pct=25.0,
            cpu_utilization_pct=15.0,
            vram_used_pct=20.0,
            gpu_utilization_pct=10.0,
        )
    }
    broker = CrossRepoHeadroomBroker(
        broker_dir=tmp_path / "broker",
        stale_ttl_seconds=60.0,
        telemetry_sampler=lambda: telemetry["snap"],
    )

    scheduler = AdaptiveScheduler(
        backoff_schedule=(1.0, 2.0),
        jitter_ratio=0.0,
        rss_soft_limit_mb=100_000.0,
        cpu_budget_pct=100.0,
        rss_sampler=lambda: 128.0,
        headroom_broker=broker,
        repo_id="repo-alpha",
    )

    # Under ample headroom -> not throttled
    res_ample = scheduler.sample_resources()
    snap_ample = scheduler.snapshot()
    assert res_ample["throttled"] is False
    assert res_ample["throttle_factor"] == pytest.approx(1.0)
    assert res_ample["cross_repo_pressure_level"] == PRESSURE_AMPLE
    assert res_ample["cross_repo_active_tenants"] == 1
    assert res_ample["cross_repo_pacing_multiplier"] == pytest.approx(1.0)
    assert snap_ample["throttled"] is False
    assert snap_ample["effective_interval"] == pytest.approx(snap_ample["current_interval"])

    # Add competing repo tenants and raise hardware pressure to critical
    broker.heartbeat("repo-beta", active_demand_weight=1.0)
    broker.heartbeat("repo-gamma", active_demand_weight=1.0)
    telemetry["snap"] = _make_snapshot(
        ram_used_pct=93.0,
        cpu_utilization_pct=91.0,
        vram_used_pct=92.0,
        gpu_utilization_pct=90.0,
    )

    res_crit = scheduler.sample_resources()
    snap_crit = scheduler.snapshot()
    assert res_crit["throttled"] is True
    assert res_crit["throttle_factor"] > 1.0
    assert res_crit["cross_repo_pressure_level"] == PRESSURE_CRITICAL
    assert res_crit["cross_repo_active_tenants"] == 3
    assert res_crit["cross_repo_pacing_multiplier"] > 1.0

    assert snap_crit["throttled"] is True
    assert snap_crit["throttle_factor"] > 1.0
    assert snap_crit["effective_interval"] > snap_crit["current_interval"]
    assert snap_crit["cross_repo_pressure_level"] == PRESSURE_CRITICAL
    assert snap_crit["cross_repo_active_tenants"] == 3
    assert snap_crit["cross_repo_pacing_multiplier"] > 1.0


def test_sample_hardware_headroom_live_smoke() -> None:
    snap = sample_hardware_headroom()
    assert isinstance(snap, HardwareHeadroomSnapshot)
    assert snap.pressure_level in PRESSURE_LEVELS
    assert 0.0 <= snap.pressure_score <= 1.0
    d: dict[str, Any] = snap.to_dict()
    assert d["pressure_level"] == snap.pressure_level
