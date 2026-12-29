"""Behavioral tests for multi-desktop (#unlimited HDESK/Xvfb/Spaces) fleet stress & AIMD backpressure."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from fractalpus.auditor_cells.hard_cap_ast import extract_hard_cap_ast_evidence
from fractalpus.ghost_hands.aimd_fleet_stress import (
    DESKTOP_KIND_HDESK,
    DESKTOP_KIND_SPACES,
    DESKTOP_KIND_XVFB,
    LANE_KIND_BROWSER,
    LANE_KIND_NATIVE_DESKTOP,
    DesktopLeaseRegistry,
    FleetAimdController,
    FleetLaneSpec,
    HostTelemetry,
    RateLimitBackpressureSignal,
    VirtualDesktopDescriptor,
    build_desktop_descriptor,
    resolve_desktop_kind,
    run_multidesktop_aimd_stress,
    run_multidesktop_aimd_stress_async,
)
from fractalpus.ghost_hands.browser_executor import (
    TAB_STATUS_COMPLETED,
    BrowserExecutor,
    BrowserExecutorConfig,
    BrowserTask,
)
from fractalpus.ghost_hands.swarm_executor import (
    NativeDesktopTask,
    SwarmExecutor,
)


def _healthy_telemetry(ts: float = 1000.0) -> HostTelemetry:
    return HostTelemetry(
        free_ram_mb=16384.0,
        total_ram_mb=32768.0,
        cpu_percent=18.0,
        timestamp=ts,
        source="injected_healthy",
    )


def test_multidesktop_descriptors_cross_os_isolation() -> None:
    assert resolve_desktop_kind("win32") == DESKTOP_KIND_HDESK
    assert resolve_desktop_kind("linux") == DESKTOP_KIND_XVFB
    assert resolve_desktop_kind("darwin") == DESKTOP_KIND_SPACES

    win_desc = build_desktop_descriptor("lane-w", LANE_KIND_NATIVE_DESKTOP, index=0, os_platform="win32")
    lin_desc = build_desktop_descriptor("lane-l", LANE_KIND_BROWSER, index=1, os_platform="linux")
    mac_desc = build_desktop_descriptor("lane-m", LANE_KIND_NATIVE_DESKTOP, index=2, os_platform="darwin")

    assert win_desc.desktop_kind == DESKTOP_KIND_HDESK
    assert win_desc.display_target.startswith("hdesk://")
    assert lin_desc.desktop_kind == DESKTOP_KIND_XVFB
    assert lin_desc.display_target.startswith("xvfb://:101/")
    assert mac_desc.desktop_kind == DESKTOP_KIND_SPACES
    assert mac_desc.display_target.startswith("spaces://space-3/")

    assert len({win_desc.desktop_id, lin_desc.desktop_id, mac_desc.desktop_id}) == 3
    assert len({win_desc.isolation_token, lin_desc.isolation_token, mac_desc.isolation_token}) == 3


def test_heterogeneous_browser_and_native_fleet_zero_interference() -> None:
    now = [100.0]

    def _clock() -> float:
        now[0] += 1.0
        return now[0]

    controller = FleetAimdController(
        initial_concurrency=2,
        additive_step=2,
        telemetry_probe=lambda: _healthy_telemetry(now[0]),
        clock=_clock,
    )

    seen_by_lane: dict[str, tuple[str, str]] = {}

    async def _workload(desc: VirtualDesktopDescriptor, reg: DesktopLeaseRegistry) -> dict[str, Any]:
        proc_id = f"proc-{desc.lane_id}"
        reg.register_process(proc_id, payload=desc.desktop_id)
        await asyncio.sleep(0)
        seen_by_lane[desc.lane_id] = (desc.desktop_id, desc.isolation_token)
        reg.release_process(proc_id)
        return {"lane_id": desc.lane_id, "kind": desc.lane_kind, "desktop": desc.desktop_kind}

    lanes = [
        FleetLaneSpec(lane_id=f"b-{i}", lane_kind=LANE_KIND_BROWSER, workload=_workload, os_platform="linux")
        for i in range(6)
    ] + [
        FleetLaneSpec(lane_id=f"n-{i}", lane_kind=LANE_KIND_NATIVE_DESKTOP, workload=_workload, os_platform="win32")
        for i in range(6)
    ] + [
        FleetLaneSpec(lane_id=f"m-{i}", lane_kind=LANE_KIND_NATIVE_DESKTOP, workload=_workload, os_platform="darwin")
        for i in range(4)
    ]

    report = run_multidesktop_aimd_stress(lanes, controller=controller)

    assert report.total_lanes == 16
    assert report.completed_lanes == 16
    assert report.failed_lanes == 0
    assert report.browser_lanes == 6
    assert report.native_desktop_lanes == 10
    assert sorted(report.desktop_kinds_used) == [DESKTOP_KIND_HDESK, DESKTOP_KIND_SPACES, DESKTOP_KIND_XVFB]
    assert report.cross_lane_interference_detected is False
    assert report.leaked_handles == 0
    assert report.orphan_processes == 0
    assert report.teardown_clean is True
    assert len({v[0] for v in seen_by_lane.values()}) == 16
    assert len({v[1] for v in seen_by_lane.values()}) == 16


def test_aimd_unlimited_scale_up_exceeds_old_arbitrary_caps() -> None:
    now = [1000.0]

    def _clock() -> float:
        now[0] += 1.0
        return now[0]

    controller = FleetAimdController(
        initial_concurrency=4,
        additive_step=8,
        telemetry_probe=lambda: _healthy_telemetry(now[0]),
        clock=_clock,
    )

    # 8 consecutive healthy evaluations should scale additively past 64 with no static cap
    for _ in range(8):
        decision = controller.evaluate()
        assert decision.action == "scale_up"

    assert controller.current_concurrency == 68
    assert controller.peak_concurrency == 68


def test_aimd_scale_down_on_ram_cpu_and_http_429_retry_after() -> None:
    now = [500.0]
    telemetry_state = {
        "free_ram_mb": 16384.0,
        "cpu_percent": 20.0,
    }

    def _clock() -> float:
        return now[0]

    def _probe() -> HostTelemetry:
        return HostTelemetry(
            free_ram_mb=telemetry_state["free_ram_mb"],
            total_ram_mb=32768.0,
            cpu_percent=telemetry_state["cpu_percent"],
            timestamp=now[0],
            source="injected_dynamic",
        )

    controller = FleetAimdController(
        initial_concurrency=16,
        additive_step=4,
        backoff_factor=0.5,
        min_free_ram_mb=2048.0,
        max_cpu_percent=80.0,
        telemetry_probe=_probe,
        clock=_clock,
    )

    # Healthy scale-up: 16 -> 20
    d1 = controller.evaluate()
    assert d1.action == "scale_up"
    assert d1.new_concurrency == 20

    # RAM pressure -> multiplicative decrease: 20 -> 10
    telemetry_state["free_ram_mb"] = 512.0
    d2 = controller.evaluate()
    assert d2.action == "backoff"
    assert "ram_pressure" in d2.pressure_sources
    assert d2.new_concurrency == 10

    # CPU saturation -> multiplicative decrease: 10 -> 5
    telemetry_state["free_ram_mb"] = 16384.0
    telemetry_state["cpu_percent"] = 95.0
    d3 = controller.evaluate()
    assert d3.action == "backoff"
    assert "cpu_pressure" in d3.pressure_sources
    assert d3.new_concurrency == 5

    # HTTP 429 + Retry-After=3.0s -> multiplicative decrease: 5 -> 2 and cooldown active
    telemetry_state["cpu_percent"] = 25.0
    d4 = controller.record_http_429(retry_after_seconds=3.0, origin="https://rate-limited.example")
    assert d4.action == "backoff"
    assert d4.new_concurrency == 2
    assert controller.is_in_cooldown() is True

    # During cooldown, evaluate() holds concurrency rather than scaling up
    now[0] += 1.0
    d5 = controller.evaluate()
    assert d5.action == "hold"
    assert d5.new_concurrency == 2

    # After Retry-After expires, additive increase resumes: 2 -> 6
    now[0] += 3.0
    d6 = controller.evaluate()
    assert d6.action == "scale_up"
    assert d6.new_concurrency == 6


def test_fleet_stress_honors_429_retry_after_and_recovers() -> None:
    sleeps: list[float] = []
    attempts_by_lane: dict[str, int] = {}

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    async def _flaky_429_workload(desc: VirtualDesktopDescriptor, reg: DesktopLeaseRegistry) -> dict[str, Any]:
        attempts_by_lane[desc.lane_id] = attempts_by_lane.get(desc.lane_id, 0) + 1
        if attempts_by_lane[desc.lane_id] == 1:
            raise RateLimitBackpressureSignal(retry_after_seconds=0.25, origin="https://api.example")
        return {"ok": True, "lane": desc.lane_id}

    controller = FleetAimdController(
        initial_concurrency=4,
        additive_step=2,
        telemetry_probe=lambda: _healthy_telemetry(),
    )
    lanes = [
        FleetLaneSpec(
            lane_id=f"rate-{i}",
            lane_kind=LANE_KIND_BROWSER,
            workload=_flaky_429_workload,
            os_platform="win32",
            max_retries=2,
        )
        for i in range(4)
    ]

    report = run_multidesktop_aimd_stress(lanes, controller=controller, sleep_fn=_fake_sleep)
    assert report.completed_lanes == 4
    assert report.failed_lanes == 0
    assert report.http_429_events == 4
    assert report.total_retry_after_seconds == pytest.approx(1.0)
    assert len(sleeps) == 4
    assert all(s == pytest.approx(0.25) for s in sleeps)
    assert report.teardown_clean is True


def test_fail_closed_teardown_on_exception_and_cancellation() -> None:
    released_desktops: list[str] = []
    released_procs: list[str] = []

    # 1. Simulated crash inside context manager
    with pytest.raises(RuntimeError, match="simulated_crash"), DesktopLeaseRegistry() as reg:
        d1 = build_desktop_descriptor("crash-1", LANE_KIND_NATIVE_DESKTOP, os_platform="win32")
        reg.register_desktop(d1, release_hook=lambda d: released_desktops.append(d.desktop_id))
        reg.register_process("pid-9001", payload=9001, close_hook=lambda p: released_procs.append(str(p)))
        raise RuntimeError("simulated_crash")

    assert len(released_desktops) == 1
    assert released_procs == ["9001"]

    # 2. Async task cancellation during stress run
    async def _run_cancel() -> None:
        started = asyncio.Event()

        async def _blocking_lane(desc: VirtualDesktopDescriptor, reg: DesktopLeaseRegistry) -> None:
            reg.register_process(f"orphan-{desc.lane_id}", payload=desc.lane_id)
            started.set()
            await asyncio.sleep(10.0)

        task = asyncio.create_task(
            run_multidesktop_aimd_stress_async(
                [FleetLaneSpec(lane_id="cancel-me", lane_kind=LANE_KIND_BROWSER, workload=_blocking_lane)]
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run_cancel())


def test_swarm_and_browser_executor_429_backpressure_integration() -> None:
    class _RateLimitingTransport:
        name = "test_rate_limiting_transport"

        def __init__(self) -> None:
            self.calls = 0

        async def fetch(self, url: str, *, headers: Any = None, timeout_seconds: float = 30.0) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                return {
                    "url": url,
                    "status_code": 429,
                    "headers": {"Retry-After": "0.01"},
                    "body": "Too Many Requests",
                }
            return {
                "url": url,
                "status_code": 200,
                "headers": {},
                "body": "<html><title>OK</title><body>Recovered</body></html>",
            }

        async def action(self, url: str, **kwargs: Any) -> dict[str, Any]:
            return await self.fetch(url)

        async def close(self) -> None:
            return None

    controller = FleetAimdController(
        initial_concurrency=4,
        additive_step=2,
        telemetry_probe=lambda: _healthy_telemetry(),
    )
    browser_exec = BrowserExecutor(
        transport=_RateLimitingTransport(),
        config=BrowserExecutorConfig(max_retries=2, base_backoff_seconds=0.01, max_backoff_seconds=0.05),
        aimd_controller=controller,
    )
    swarm = SwarmExecutor(browser_executor=browser_exec, aimd_controller=controller)

    report = asyncio.run(
        swarm.execute_mixed_fleet(
            browser_tasks=[BrowserTask(url="https://example.com/page1", task_id="b-1")],
            native_tasks=[NativeDesktopTask(task_id="n-1", app_name="notepad.exe")],
            os_platform="win32",
        )
    )

    assert report.total_lanes == 2
    assert report.completed_lanes == 2
    assert report.failed_lanes == 0
    assert report.http_429_events >= 1
    assert report.teardown_clean is True
    assert report.leaked_handles == 0
    assert report.orphan_processes == 0

    # Verify browser lane outcome completed after 429 retry
    browser_outcome = next(o for o in report.lane_outcomes if o["lane_id"] == "b-1")
    assert browser_outcome["result"]["status"] == TAB_STATUS_COMPLETED


def test_zero_hard_cap_ast_violations_on_owned_files() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    owned_files = [
        repo_root / "fractalpus" / "ghost_hands" / "aimd_fleet_stress.py",
        repo_root / "fractalpus" / "ghost_hands" / "swarm_executor.py",
        repo_root / "fractalpus" / "ghost_hands" / "browser_executor.py",
        Path(__file__).resolve(),
    ]
    for file_path in owned_files:
        violations = extract_hard_cap_ast_evidence(
            file_path.read_text(encoding="utf-8"),
            path=str(file_path),
        )
        assert violations == [], f"Unexpected hard_cap_ast violations in {file_path}: {violations}"
