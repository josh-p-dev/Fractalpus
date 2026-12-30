"""Sub-2ms native hook latency crucible and cross-OS parity benchmarks."""

from fractalpus.hooks_bench.native_hook_crucible import (
    DAEMON_SUPPORTED_EVENTS,
    DEFAULT_SLA_MS,
    EVENT_TO_NATIVE_SUBCMD,
    HOOK_EVENTS,
    REQUIRED_PARITY_PLATFORMS,
    SCHEMA_VERSION,
    build_hook_event_payload,
    compute_latency_stats,
    discover_native_binary,
    evaluate_cross_os_parity,
    get_hook_bench_status,
    normalize_platform,
    run_hook_latency_crucible,
)

__all__ = [
    "DAEMON_SUPPORTED_EVENTS",
    "DEFAULT_SLA_MS",
    "EVENT_TO_NATIVE_SUBCMD",
    "HOOK_EVENTS",
    "REQUIRED_PARITY_PLATFORMS",
    "SCHEMA_VERSION",
    "build_hook_event_payload",
    "compute_latency_stats",
    "discover_native_binary",
    "evaluate_cross_os_parity",
    "get_hook_bench_status",
    "normalize_platform",
    "run_hook_latency_crucible",
]
