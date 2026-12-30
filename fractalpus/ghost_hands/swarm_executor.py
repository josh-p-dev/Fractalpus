"""Heterogeneous multi-desktop swarm executor for Ghost Hands.

Orchestrates concurrent ``browser`` and ``native_desktop`` lanes across isolated
virtual desktops (Windows HDESK, Linux Xvfb, macOS Spaces) with shared AIMD
congestion control (RAM/CPU telemetry + HTTP 429 ``Retry-After`` backpressure)
and fail-closed LIFO teardown. Contains zero invented static concurrency caps.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.ghost_hands.aimd_fleet_stress import (
    LANE_KIND_BROWSER,
    LANE_KIND_NATIVE_DESKTOP,
    DesktopLeaseRegistry,
    FleetAimdController,
    FleetLaneSpec,
    MultidesktopAimdStressReport,
    VirtualDesktopDescriptor,
    run_multidesktop_aimd_stress_async,
)
from fractalpus.ghost_hands.browser_executor import (
    BrowserExecutor,
    BrowserTask,
    TabExecutionResult,
)


@dataclass
class SwarmExecutionConfig:
    """Configuration for :class:`SwarmExecutor` (zero invented concurrency caps)."""

    initial_concurrency: int = 1
    additive_step: int = 1
    backoff_factor: float = 0.5
    min_free_ram_mb: float = 1024.0
    max_cpu_percent: float = 85.0
    honor_retry_after_sleep: bool = True


@dataclass(frozen=True)
class NativeDesktopTask:
    """Declarative native desktop application task executed inside an isolated desktop."""

    task_id: str
    app_name: str
    handler: Callable[[VirtualDesktopDescriptor, DesktopLeaseRegistry], Any] | None = None
    desktop_kind: str | None = None
    os_platform: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class SwarmExecutor:
    """Unified heterogeneous multi-desktop swarm executor with shared AIMD backpressure."""

    def __init__(
        self,
        *,
        browser_executor: BrowserExecutor | None = None,
        aimd_controller: FleetAimdController | None = None,
        config: SwarmExecutionConfig | None = None,
    ) -> None:
        self.config = config if config is not None else SwarmExecutionConfig()
        self.aimd_controller = (
            aimd_controller
            if aimd_controller is not None
            else FleetAimdController(
                initial_concurrency=self.config.initial_concurrency,
                additive_step=self.config.additive_step,
                backoff_factor=self.config.backoff_factor,
                min_free_ram_mb=self.config.min_free_ram_mb,
                max_cpu_percent=self.config.max_cpu_percent,
            )
        )
        self.browser_executor = browser_executor
        if self.browser_executor is not None and getattr(self.browser_executor, "aimd_controller", None) is None:
            self.browser_executor.aimd_controller = self.aimd_controller

    async def execute_mixed_fleet(
        self,
        *,
        browser_tasks: Sequence[BrowserTask] = (),
        native_tasks: Sequence[NativeDesktopTask] = (),
        os_platform: str | None = None,
        desktop_kind: str | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
    ) -> MultidesktopAimdStressReport:
        """Execute mixed browser + native desktop tasks under shared AIMD congestion control."""
        lanes: list[FleetLaneSpec] = []

        for idx, btask in enumerate(browser_tasks):
            lane_id = btask.task_id or f"browser-{idx}"

            async def _run_browser(
                descriptor: VirtualDesktopDescriptor,
                registry: DesktopLeaseRegistry,
                *,
                _task: BrowserTask = btask,
            ) -> TabExecutionResult | dict[str, Any]:
                tab_handle = f"tab-{descriptor.lane_id}-{descriptor.isolation_token}"
                registry.register_process(tab_handle, payload={"url": _task.url, "desktop_id": descriptor.desktop_id})
                try:
                    if self.browser_executor is not None:
                        return await self.browser_executor.execute_task(_task)
                    return {
                        "task_id": _task.task_id,
                        "url": _task.url,
                        "desktop_id": descriptor.desktop_id,
                        "status": "COMPLETED",
                    }
                finally:
                    registry.release_process(tab_handle)

            lanes.append(
                FleetLaneSpec(
                    lane_id=lane_id,
                    lane_kind=LANE_KIND_BROWSER,
                    workload=_run_browser,
                    desktop_kind=desktop_kind,
                    os_platform=os_platform,
                    origin=btask.url,
                )
            )

        for idx, ntask in enumerate(native_tasks):
            lane_id = ntask.task_id or f"native-{idx}"

            async def _run_native(
                descriptor: VirtualDesktopDescriptor,
                registry: DesktopLeaseRegistry,
                *,
                _task: NativeDesktopTask = ntask,
            ) -> Any:
                proc_handle = f"native-proc-{descriptor.lane_id}-{descriptor.isolation_token}"
                registry.register_process(
                    proc_handle,
                    payload={"app_name": _task.app_name, "desktop_id": descriptor.desktop_id},
                )
                try:
                    if _task.handler is not None:
                        res = _task.handler(descriptor, registry)
                        if asyncio.iscoroutine(res):
                            return await res
                        return res
                    return {
                        "task_id": _task.task_id,
                        "app_name": _task.app_name,
                        "desktop_id": descriptor.desktop_id,
                        "desktop_kind": descriptor.desktop_kind,
                        "status": "COMPLETED",
                    }
                finally:
                    registry.release_process(proc_handle)

            lanes.append(
                FleetLaneSpec(
                    lane_id=lane_id,
                    lane_kind=LANE_KIND_NATIVE_DESKTOP,
                    workload=_run_native,
                    desktop_kind=ntask.desktop_kind or desktop_kind,
                    os_platform=ntask.os_platform or os_platform,
                    metadata=dict(ntask.metadata),
                )
            )

        return await run_multidesktop_aimd_stress_async(
            lanes,
            controller=self.aimd_controller,
            sleep_fn=sleep_fn,
            honor_retry_after_sleep=self.config.honor_retry_after_sleep,
        )

    async def run_stress(
        self,
        lanes: Sequence[FleetLaneSpec],
        *,
        sleep_fn: Callable[[float], Any] | None = None,
    ) -> MultidesktopAimdStressReport:
        """Run a multi-desktop AIMD stress benchmark over explicit lane specs."""
        return await run_multidesktop_aimd_stress_async(
            lanes,
            controller=self.aimd_controller,
            sleep_fn=sleep_fn,
            honor_retry_after_sleep=self.config.honor_retry_after_sleep,
        )


__all__ = [
    "NativeDesktopTask",
    "SwarmExecutionConfig",
    "SwarmExecutor",
]
