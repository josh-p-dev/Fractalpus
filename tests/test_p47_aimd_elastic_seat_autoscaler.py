"""Behavioral tests for P47-2 Closed-Loop AIMD Elastic Seat Autoscaler (Issue #5296)."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.aimd_governor import (
    AimdConcurrencyGovernor,
    HostTelemetry,
    probe_host_telemetry,
)
from fractalpus.ghost_hands.seat_autoscaler import (
    AimdSeatAutoscalerLoop,
    AimdSeatStepReceipt,
    GpuTelemetry,
    SeatAutoScaler,
    SeatHostTelemetry,
    probe_seat_host_telemetry,
    reconcile_seats,
)


def _make_seat_telemetry(
    *,
    free_ram_mb: float = 256_000.0,
    total_ram_mb: float = 512_000.0,
    cpu_cores: int = 128,
    cpu_percent: float = 10.0,
    cuda_available: bool = True,
    free_vram_mb: float | None = 64_000.0,
    total_vram_mb: float | None = 81_920.0,
    gpu_temp_c: float | None = 55.0,
    timestamp: float = 1_000.0,
) -> SeatHostTelemetry:
    return SeatHostTelemetry(
        free_ram_mb=free_ram_mb,
        total_ram_mb=total_ram_mb,
        cpu_cores=cpu_cores,
        cpu_percent=cpu_percent,
        gpu=GpuTelemetry(
            cuda_available=cuda_available,
            gpu_probe_status="ok" if cuda_available else "unavailable",
            gpu_probe_error=None,
            free_vram_mb=free_vram_mb if cuda_available else None,
            total_vram_mb=total_vram_mb if cuda_available else None,
            gpu_temp_c=gpu_temp_c if cuda_available else None,
            gpu_count=1 if cuda_available else 0,
        ),
        timestamp=timestamp,
        source="synthetic_p47",
    )


def test_additive_scale_up_past_64_seats_with_zero_ceiling() -> None:
    now = [100.0]
    provisioned: list[int] = []
    released: list[int] = []

    def _clock() -> float:
        now[0] += 1.0
        return now[0]

    loop = AimdSeatAutoscalerLoop(
        seat_profile="browser",
        initial_seats=4,
        additive_step=8,
        backoff_factor=0.5,
        clock=_clock,
        provision_seat=provisioned.append,
        release_seat=released.append,
    )

    abundant = _make_seat_telemetry()
    for _ in range(9):
        receipt = loop.step(telemetry=abundant)
        assert isinstance(receipt, AimdSeatStepReceipt)
        assert receipt.aimd_decision.action == "scale_up"

    assert loop.active_seats == 76
    assert len(provisioned) == 72
    assert released == []
    assert loop.last_receipt is not None
    assert loop.last_receipt.to_dict()["active_seats"] == 76


def test_multiplicative_backoff_on_ram_cpu_vram_thermal_and_429_cooldown() -> None:
    now = [500.0]
    provisioned: list[int] = []
    released: list[int] = []

    def _clock() -> float:
        return now[0]

    loop = AimdSeatAutoscalerLoop(
        seat_profile="blender",
        initial_seats=16,
        additive_step=4,
        backoff_factor=0.5,
        min_free_ram_mb=2048.0,
        max_cpu_percent=80.0,
        min_free_vram_mb=4096.0,
        max_gpu_temp_c=83.0,
        clock=_clock,
        provision_seat=provisioned.append,
        release_seat=released.append,
    )

    # 1. Healthy scale-up: 16 -> 20
    r1 = loop.step(telemetry=_make_seat_telemetry(timestamp=now[0]))
    assert r1.aimd_decision.action == "scale_up"
    assert r1.active_seats == 20
    assert r1.provisioned_seats == 4

    # 2. RAM pressure: 20 -> 10 (or lower if RAM capacity binds)
    r2 = loop.step(telemetry=_make_seat_telemetry(free_ram_mb=1024.0, timestamp=now[0]))
    assert r2.aimd_decision.action == "backoff"
    assert "ram_pressure" in r2.aimd_decision.pressure_sources
    assert r2.active_seats < 20
    assert r2.released_seats > 0

    # Reset to 16 seats for isolated CPU / VRAM / thermal / 429 checks
    loop_cpu = AimdSeatAutoscalerLoop(
        seat_profile="browser",
        initial_seats=16,
        additive_step=4,
        backoff_factor=0.5,
        max_cpu_percent=80.0,
        min_free_vram_mb=4096.0,
        max_gpu_temp_c=83.0,
        clock=_clock,
    )

    # 3. CPU pressure: 16 -> 8 (cpu_percent=81% > max_cpu_percent=80%, with headroom for >=8 seats)
    rcpu = loop_cpu.step(
        telemetry=_make_seat_telemetry(cpu_cores=256, cpu_percent=81.0, timestamp=now[0])
    )
    assert rcpu.aimd_decision.action == "backoff"
    assert "cpu_pressure" in rcpu.aimd_decision.pressure_sources
    assert rcpu.active_seats == 8

    # 4. VRAM pressure: 8 -> 4
    rvram = loop_cpu.step(
        telemetry=_make_seat_telemetry(
            cpu_percent=15.0, free_vram_mb=2048.0, timestamp=now[0]
        )
    )
    assert rvram.aimd_decision.action == "backoff"
    assert "vram_pressure" in rvram.aimd_decision.pressure_sources
    assert rvram.active_seats == 4

    # 5. GPU thermal pressure: 4 -> 2
    rtherm = loop_cpu.step(
        telemetry=_make_seat_telemetry(
            cpu_percent=15.0, free_vram_mb=64_000.0, gpu_temp_c=85.0, timestamp=now[0]
        )
    )
    assert rtherm.aimd_decision.action == "backoff"
    assert "gpu_thermal_pressure" in rtherm.aimd_decision.pressure_sources
    assert rtherm.active_seats == 2

    # 6. HTTP 429 / Retry-After=5.0s: 2 -> 1 and cooldown active
    r429 = loop_cpu.record_http_429(
        retry_after_seconds=5.0,
        telemetry=_make_seat_telemetry(timestamp=now[0]),
    )
    assert r429.aimd_decision.action == "backoff"
    assert "http_429" in r429.aimd_decision.pressure_sources
    assert r429.active_seats == 1
    assert loop_cpu.governor.is_in_cooldown() is True

    # 7. Hold during cooldown
    now[0] += 2.0
    rhold = loop_cpu.step(telemetry=_make_seat_telemetry(timestamp=now[0]))
    assert rhold.aimd_decision.action == "hold"
    assert rhold.active_seats == 1

    # 8. Recovery after cooldown expires: 1 -> 5
    now[0] += 4.0
    rrec = loop_cpu.step(telemetry=_make_seat_telemetry(timestamp=now[0]))
    assert rrec.aimd_decision.action == "scale_up"
    assert rrec.active_seats == 5


def test_reconcile_seats_callbacks_and_explicit_telemetry_evaluate() -> None:
    events: list[tuple[str, int]] = []

    active, prov, rel = reconcile_seats(
        current_seats=2,
        target_seats=5,
        provision_seat=lambda s: events.append(("provision", s)),
        release_seat=lambda s: events.append(("release", s)),
    )
    assert (active, prov, rel) == (5, 3, 0)
    assert events == [("provision", 3), ("provision", 4), ("provision", 5)]

    events.clear()
    active, prov, rel = reconcile_seats(
        current_seats=5,
        target_seats=2,
        provision_seat=lambda s: events.append(("provision", s)),
        release_seat=lambda s: events.append(("release", s)),
    )
    assert (active, prov, rel) == (2, 0, 3)
    assert events == [("release", 5), ("release", 4), ("release", 3)]

    gov = AimdConcurrencyGovernor(
        initial_concurrency=4,
        min_free_vram_mb=4096.0,
        max_gpu_temp_c=83.0,
    )
    tel = HostTelemetry(
        free_ram_mb=32_000.0,
        total_ram_mb=64_000.0,
        cpu_percent=10.0,
        timestamp=1234.0,
        source="explicit",
        free_vram_mb=1024.0,
        total_vram_mb=8192.0,
        gpu_temp_c=88.0,
        cuda_available=True,
    )
    d = gov.evaluate(telemetry=tel)
    assert d.action == "backoff"
    assert "vram_pressure" in d.pressure_sources
    assert "gpu_thermal_pressure" in d.pressure_sources
    assert d.telemetry.to_dict()["cuda_available"] is True
    assert d.telemetry.to_dict()["free_vram_mb"] == pytest.approx(1024.0)


def test_live_entrypoint_dispatch() -> None:
    host_tel = probe_host_telemetry()
    assert host_tel.total_ram_mb >= 0.0

    seat_tel = probe_seat_host_telemetry()
    assert seat_tel.cpu_cores >= 1

    gov = AimdConcurrencyGovernor(initial_concurrency=2)
    gov_decision = gov.evaluate(telemetry=seat_tel.to_host_telemetry())
    assert gov_decision.action in {"scale_up", "backoff", "hold"}

    scaler = SeatAutoScaler()
    scale_decision = scaler.evaluate(seat_profile="browser", current_seats=1, telemetry=seat_tel)
    assert scale_decision.target_seats >= 1

    loop = AimdSeatAutoscalerLoop(seat_profile="browser", initial_seats=1)
    receipt = loop.step(telemetry=seat_tel)
    assert receipt.active_seats >= 1
