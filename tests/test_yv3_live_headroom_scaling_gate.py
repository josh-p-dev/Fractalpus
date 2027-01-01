"""Behavioral tests for LiveHeadroomScalingGate."""

from __future__ import annotations

import re
from pathlib import Path

from fractalpus.hardware.cross_repo_headroom_broker import (
    PRESSURE_AMPLE,
    PRESSURE_CRITICAL,
    PRESSURE_ELEVATED,
    PRESSURE_PRESSURED,
    CrossRepoHeadroomBroker,
    HardwareHeadroomSnapshot,
)
from fractalpus.hardware.live_headroom_scaling_gate import (
    DECISION_ALLOW,
    DECISION_DEFER,
    DECISION_DENY,
    LiveHeadroomScalingGate,
    SeatResourceDemand,
    evaluate_live_headroom_scaling,
)


def _snap(
    *,
    ram_total_mb: float | None = 16384.0,
    ram_available_mb: float | None = 12000.0,
    ram_used_pct: float | None = 26.8,
    cpu_count: int = 8,
    cpu_utilization_pct: float | None = 25.0,
    vram_total_mb: float | None = 8192.0,
    vram_free_mb: float | None = 6000.0,
    vram_used_pct: float | None = 26.8,
    gpu_utilization_pct: float | None = 20.0,
    pressure_level: str = PRESSURE_AMPLE,
    pressure_score: float = 0.27,
) -> HardwareHeadroomSnapshot:
    return HardwareHeadroomSnapshot(
        measured_utc="2027-01-01T00:00:00+00:00",
        ram_total_mb=ram_total_mb,
        ram_available_mb=ram_available_mb,
        ram_used_pct=ram_used_pct,
        cpu_count=cpu_count,
        cpu_utilization_pct=cpu_utilization_pct,
        vram_total_mb=vram_total_mb,
        vram_free_mb=vram_free_mb,
        vram_used_pct=vram_used_pct,
        gpu_utilization_pct=gpu_utilization_pct,
        gpu_backend="cuda" if vram_total_mb is not None else "none",
        gpu_available=vram_total_mb is not None,
        gpu_names=("GPU-0",) if vram_total_mb is not None else (),
        pressure_level=pressure_level,
        pressure_score=pressure_score,
        source="synthetic_test",
    )


def test_healthy_headroom_allows_full_request_and_records_lease() -> None:
    gate = LiveHeadroomScalingGate()
    demand = SeatResourceDemand(
        tenant_id="repo-alpha",
        requested_seats=4,
        ram_mb_per_seat=512.0,
        vram_mb_per_seat=256.0,
        cpu_pct_per_seat=5.0,
    )
    decision, lease = gate.acquire(demand, snapshot=_snap())
    assert decision.decision == DECISION_ALLOW
    assert decision.allowed_seats == 4
    assert decision.reasons == ()
    assert decision.retry_after_seconds == 0.0
    assert lease is not None
    assert lease.seats == 4
    assert lease.reserved_ram_mb == 2048.0
    assert lease.reserved_vram_mb == 1024.0
    assert lease.reserved_cpu_pct == 20.0
    assert len(gate.list_leases()) == 1


def test_ram_pressure_denies_or_defers() -> None:
    gate = LiveHeadroomScalingGate()
    # host reserve = 16384 * 0.15 = 2457.6; available = 2500 -> usable ~42.4 MB
    tight_ram = _snap(
        ram_available_mb=2500.0,
        ram_used_pct=84.7,
        pressure_level=PRESSURE_PRESSURED,
        pressure_score=0.847,
    )
    decision = gate.evaluate(
        SeatResourceDemand(tenant_id="repo-a", requested_seats=2, ram_mb_per_seat=512.0),
        snapshot=tight_ram,
    )
    assert decision.decision == DECISION_DEFER
    assert decision.allowed_seats == 0
    assert "ram_pressure" in decision.reasons
    assert decision.retry_after_seconds > 0.0

    # Same tight RAM with ample pressure label and no sibling leases -> deny
    deny_decision = gate.evaluate(
        SeatResourceDemand(tenant_id="repo-a", requested_seats=1, ram_mb_per_seat=512.0),
        snapshot=_snap(ram_available_mb=2500.0, pressure_level=PRESSURE_AMPLE),
    )
    assert deny_decision.decision == DECISION_DENY
    assert deny_decision.allowed_seats == 0
    assert "ram_pressure" in deny_decision.reasons


def test_cpu_pressure_blocks_scaling() -> None:
    gate = LiveHeadroomScalingGate()
    # 100 - 82 - 15 reserve = 3% usable CPU
    cpu_tight = _snap(
        cpu_utilization_pct=82.0,
        pressure_level=PRESSURE_PRESSURED,
        pressure_score=0.82,
    )
    decision = gate.evaluate(
        SeatResourceDemand(
            tenant_id="repo-cpu",
            requested_seats=2,
            ram_mb_per_seat=128.0,
            cpu_pct_per_seat=5.0,
        ),
        snapshot=cpu_tight,
    )
    assert decision.decision == DECISION_DEFER
    assert decision.allowed_seats == 0
    assert "cpu_pressure" in decision.reasons
    assert decision.retry_after_seconds > 0.0


def test_vram_pressure_blocks_scaling() -> None:
    gate = LiveHeadroomScalingGate()
    # host vram reserve = 8192 * 0.10 = 819.2; free = 900 -> usable ~80.8 MB
    vram_tight = _snap(
        vram_free_mb=900.0,
        vram_used_pct=89.0,
        pressure_level=PRESSURE_PRESSURED,
        pressure_score=0.89,
    )
    decision = gate.evaluate(
        SeatResourceDemand(
            tenant_id="repo-gpu",
            requested_seats=1,
            ram_mb_per_seat=128.0,
            vram_mb_per_seat=512.0,
        ),
        snapshot=vram_tight,
    )
    assert decision.decision == DECISION_DEFER
    assert decision.allowed_seats == 0
    assert "vram_pressure" in decision.reasons
    assert decision.retry_after_seconds > 0.0


def test_critical_host_pressure_denies_with_retry_hint() -> None:
    gate = LiveHeadroomScalingGate()
    crit = _snap(
        ram_available_mb=1000.0,
        ram_used_pct=93.9,
        pressure_level=PRESSURE_CRITICAL,
        pressure_score=0.939,
    )
    decision, lease = gate.acquire(
        SeatResourceDemand(tenant_id="repo-x", requested_seats=1),
        snapshot=crit,
    )
    assert decision.decision == DECISION_DENY
    assert decision.allowed_seats == 0
    assert decision.reasons == ("critical_host_pressure",)
    assert decision.retry_after_seconds > 0.0
    assert lease is None


def test_sibling_swarm_reservation_protection() -> None:
    gate = LiveHeadroomScalingGate()
    snap = _snap(ram_total_mb=10000.0, ram_available_mb=6000.0, cpu_utilization_pct=20.0)
    # host ram reserve = 1500 -> usable = 4500 MB
    sibling_demand = SeatResourceDemand(
        tenant_id="sibling-swarm",
        requested_seats=4,
        ram_mb_per_seat=1000.0,
        cpu_pct_per_seat=10.0,
        is_sibling_swarm=True,
    )
    sib_decision, sib_lease = gate.acquire(sibling_demand, snapshot=snap)
    assert sib_decision.decision == DECISION_ALLOW
    assert sib_lease is not None

    # Only ~500 MB RAM remains; new tenant requesting 1000 MB is deferred to protect sibling
    other_decision = gate.evaluate(
        SeatResourceDemand(
            tenant_id="repo-new",
            requested_seats=1,
            ram_mb_per_seat=1000.0,
            cpu_pct_per_seat=5.0,
        ),
        snapshot=snap,
    )
    assert other_decision.decision == DECISION_DEFER
    assert other_decision.allowed_seats == 0
    assert "ram_pressure" in other_decision.reasons
    assert "sibling_swarm_reservation_protection" in other_decision.reasons
    assert other_decision.reserved_sibling_ram_mb == 4000.0


def test_lease_release_and_ttl_expiry_reclaim_headroom() -> None:
    now = [100.0]
    gate = LiveHeadroomScalingGate(clock=lambda: now[0], default_ttl_seconds=10.0)
    snap = _snap(ram_total_mb=10000.0, ram_available_mb=4000.0, cpu_utilization_pct=20.0)
    # usable RAM = 4000 - 1500 = 2500 MB
    d1, l1 = gate.acquire(
        SeatResourceDemand(tenant_id="t1", requested_seats=2, ram_mb_per_seat=1000.0),
        snapshot=snap,
    )
    assert d1.decision == DECISION_ALLOW
    assert l1 is not None

    # Release by lease ID reclaims capacity
    assert gate.release(l1.lease_id) is True
    assert gate.release("missing") is False
    assert len(gate.list_leases()) == 0

    # Acquire again and test release_tenant
    _, l2 = gate.acquire(
        SeatResourceDemand(tenant_id="t2", requested_seats=1, ram_mb_per_seat=1000.0),
        snapshot=snap,
    )
    assert l2 is not None
    assert gate.release_tenant("t2") == 1
    assert gate.release_tenant("t2") == 0

    # Acquire and expire by advancing clock past TTL
    _, l3 = gate.acquire(
        SeatResourceDemand(tenant_id="t3", requested_seats=2, ram_mb_per_seat=1000.0),
        snapshot=snap,
    )
    assert l3 is not None
    now[0] = 115.0
    evicted = gate.evict_expired_leases()
    assert evicted == (l3.lease_id,)
    assert len(gate.list_leases()) == 0


def test_partial_seat_deferral() -> None:
    gate = LiveHeadroomScalingGate()
    # host reserve = 10000 * 0.15 = 1500; available = 3500 -> usable = 2000 MB -> fits 2 of 5
    snap = _snap(
        ram_total_mb=10000.0,
        ram_available_mb=3500.0,
        cpu_utilization_pct=10.0,
        pressure_level=PRESSURE_ELEVATED,
        pressure_score=0.65,
    )
    decision = gate.evaluate(
        SeatResourceDemand(tenant_id="repo-part", requested_seats=5, ram_mb_per_seat=900.0),
        snapshot=snap,
    )
    assert decision.decision == DECISION_DEFER
    assert decision.allowed_seats == 2
    assert decision.requested_seats == 5
    assert "ram_pressure" in decision.reasons
    assert decision.retry_after_seconds > 0.0


def test_broker_evaluate_scaling_gate_integration(tmp_path: Path) -> None:
    broker = CrossRepoHeadroomBroker(
        broker_dir=tmp_path,
        telemetry_sampler=lambda: _snap(),
    )
    decision = broker.evaluate_scaling_gate("repo-int", requested_seats=3, ram_mb_per_seat=256.0)
    assert decision.decision == DECISION_ALLOW
    assert decision.allowed_seats == 3
    assert decision.tenant_id == "repo-int"

    conv = evaluate_live_headroom_scaling(
        "repo-conv",
        requested_seats=2,
        snapshot=_snap(),
    )
    assert conv.decision == DECISION_ALLOW
    assert conv.allowed_seats == 2


def test_zero_invented_caps_in_module_source() -> None:
    src_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "hardware"
        / "live_headroom_scaling_gate.py"
    )
    source = src_path.read_text(encoding="utf-8")
    for pattern in (
        r"\bHARD_CAP_\w*",
        r"\bMAX_WORKERS\b",
        r"\bMAX_TABS\b",
        r"\bMAX_SEATS\b",
        r"\bMAX_REPOS\b",
    ):
        assert re.search(pattern, source) is None, f"Found forbidden cap pattern: {pattern}"
