"""Fractalpus runtime primitives."""

from __future__ import annotations

from typing import Any

from fractalpus.runtime.host_smoothness_governor import (
    BELOW_NORMAL_PRIORITY_CLASS,
    CREATE_NO_WINDOW,
    DEFAULT_CPU_THRESHOLD_PCT,
    DEFAULT_RAM_THRESHOLD_PCT,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    PROCESS_MODE_BACKGROUND_BEGIN,
    PROCESS_MODE_BACKGROUND_END,
    AdmissionDecision,
    HeadroomSnapshot,
    HostSmoothnessGovernor,
    JobObjectGuard,
    ManagedSubprocess,
    get_process_priority_class,
    sample_os_headroom,
    set_current_process_background_io,
)

_HEADROOM_BROKER_EXPORTS = frozenset(
    {
        "DEFAULT_BROKER_STATE_FILE",
        "DEFAULT_CPU_DEFER_PCT",
        "DEFAULT_CPU_PACE_PCT",
        "DEFAULT_GPU_DEFER_PCT",
        "DEFAULT_GPU_PACE_PCT",
        "DEFAULT_LEASE_TTL_SECONDS",
        "DEFAULT_RAM_DEFER_PCT",
        "DEFAULT_RAM_PACE_PCT",
        "DEFAULT_VRAM_DEFER_PCT",
        "DEFAULT_VRAM_PACE_PCT",
        "CrossProjectHeadroomBroker",
        "GpuHeadroomReading",
        "HeadroomBroker",
        "HeadroomBrokerDecision",
        "MachineHeadroomSample",
        "RetryAfterWindow",
        "evaluate_headroom_decision",
        "sample_gpu_headroom",
        "sample_machine_headroom",
    }
)


_EXCLUSIVE_RESOURCE_QUEUE_EXPORTS = frozenset(
    {
        "ExclusiveJobSpec",
        "ExclusiveResourceQueue",
        "JobHandle",
        "JobReceipt",
        "JobStatus",
    }
)


def __getattr__(name: str) -> Any:
    if name in _HEADROOM_BROKER_EXPORTS:
        from fractalpus.runtime import headroom_broker

        value = getattr(headroom_broker, name)
        globals()[name] = value
        return value
    if name in _EXCLUSIVE_RESOURCE_QUEUE_EXPORTS:
        from fractalpus.runtime import exclusive_resource_queue

        value = getattr(exclusive_resource_queue, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "BELOW_NORMAL_PRIORITY_CLASS",
    "CREATE_NO_WINDOW",
    "DEFAULT_BROKER_STATE_FILE",
    "DEFAULT_CPU_DEFER_PCT",
    "DEFAULT_CPU_PACE_PCT",
    "DEFAULT_CPU_THRESHOLD_PCT",
    "DEFAULT_GPU_DEFER_PCT",
    "DEFAULT_GPU_PACE_PCT",
    "DEFAULT_LEASE_TTL_SECONDS",
    "DEFAULT_RAM_DEFER_PCT",
    "DEFAULT_RAM_PACE_PCT",
    "DEFAULT_RAM_THRESHOLD_PCT",
    "DEFAULT_VRAM_DEFER_PCT",
    "DEFAULT_VRAM_PACE_PCT",
    "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
    "PROCESS_MODE_BACKGROUND_BEGIN",
    "PROCESS_MODE_BACKGROUND_END",
    "AdmissionDecision",
    "CrossProjectHeadroomBroker",
    "ExclusiveJobSpec",
    "ExclusiveResourceQueue",
    "GpuHeadroomReading",
    "HeadroomBroker",
    "HeadroomBrokerDecision",
    "HeadroomSnapshot",
    "HostSmoothnessGovernor",
    "JobHandle",
    "JobObjectGuard",
    "JobReceipt",
    "JobStatus",
    "MachineHeadroomSample",
    "ManagedSubprocess",
    "RetryAfterWindow",
    "evaluate_headroom_decision",
    "get_process_priority_class",
    "sample_gpu_headroom",
    "sample_machine_headroom",
    "sample_os_headroom",
    "set_current_process_background_io",
]
