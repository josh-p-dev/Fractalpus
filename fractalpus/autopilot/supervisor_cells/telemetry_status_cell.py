"""Status snapshot, lease health, backpressure, and live config telemetry cell.

Extracted from ``fractalpus.autopilot.daemon_supervisor`` (SING-37A, #9931).
All patchable collaborators are resolved dynamically via ``get_facade()``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from fractalpus.autopilot.supervisor_cells import get_facade


def evaluate_backpressure(sup: Any) -> dict[str, Any]:
    """Compute dynamic backoff from live RAM/CPU/429 telemetry with zero static caps."""
    ds = get_facade()
    return ds._ds_helpers.evaluate_backpressure_payload(
        sup.governor.evaluate(),
        min_ram_headroom_default=sup.governor.min_ram_headroom_gb,
        cpu_pause_threshold=float(sup.governor.cpu_pause_threshold),
        interval_seconds=float(sup.interval_seconds),
        evaluate_wave_admission_fn=ds.evaluate_wave_admission,
    )


def lease_health(sup: Any) -> dict[str, Any]:
    """Return a thread-safe snapshot of active in-flight leases and eviction counters."""
    ds = get_facade()
    now_mono = ds.time.monotonic()
    with sup._in_flight_lock:
        return ds._ds_helpers.build_lease_health_snapshot(
            sup._in_flight,
            sup._evicted_lease_count,
            sup._last_eviction,
            now_mono=now_mono,
            ttl_for_subsystem_fn=sup._lease_ttl_for_subsystem,
        )


def write_status(sup: Any, payload: dict[str, Any]) -> None:
    ds = get_facade()
    ds._atomic_write_json(sup.status_path, payload)


def load_live_autopilot_config(sup: Any) -> dict[str, Any]:
    """Hot-reload ``.ops/fractalpus.json`` per tick using (mtime_ns, size) cache."""
    ds = get_facade()
    sig, data = ds._ds_helpers.load_live_autopilot_config(
        sup.repo_dir,
        sup._live_cfg_cache_sig,
        sup._live_cfg_cache_data,
    )
    sup._live_cfg_cache_sig = sig
    sup._live_cfg_cache_data = data
    return data


def is_subsystem_disabled_by_config(
    sup: Any,
    name: str,
    live_cfg: Mapping[str, Any],
) -> tuple[bool, str]:
    """Return ``(disabled, reason)`` from live ``.ops/fractalpus.json`` flags."""
    _ = sup
    ds = get_facade()
    return ds._ds_helpers.is_subsystem_disabled_by_config(name, live_cfg)


def build_status(sup: Any) -> dict[str, Any]:
    """Inspect live PID lock and atomic heartbeat status file."""
    ds = get_facade()
    inspection = ds.inspect_pid_lock(
        sup.pid_path,
        pid_alive_fn=sup._pid_alive,
        identity_fn=sup._get_identity_fn(),
        expected_repo_dir=sup.repo_dir,
    )
    return ds._ds_helpers.build_status_payload(
        inspection=inspection,
        status_data=ds._read_json(sup.status_path, {}),
        pid_path=sup.pid_path,
        status_path=sup.status_path,
        default_active_subsystems=sup.active_subsystems,
        default_shifts_dir=sup.shifts_dir,
        last_tick_cells=sup._last_tick_cells,
        evaluate_backpressure_fn=sup.evaluate_backpressure,
        lease_health_fn=sup.lease_health,
        last_hook_watchdog_event=sup._last_hook_watchdog_event,
    )


def compute_phase_timings_ms(subsystems_out: Mapping[str, Any]) -> dict[str, float]:
    """Aggregate subsystem execution durations into phase timing buckets."""

    def _phase_ms(*names: str) -> float:
        total = 0.0
        for sub_name in names:
            rec = subsystems_out.get(sub_name)
            if isinstance(rec, Mapping):
                raw_ms = rec.get("duration_ms")
                if raw_ms is not None:
                    try:
                        val = float(raw_ms)
                        if math.isfinite(val) and val >= 0.0:
                            total += val
                    except (TypeError, ValueError):
                        pass
        return round(total, 2)

    return {
        "hud_ms": _phase_ms("heartbeat", "proprioception"),
        "smartscript_ms": _phase_ms("smartscript_canary", "smartscript_crystallizer"),
        "ci_ms": _phase_ms("ci_triage"),
        "release_ms": _phase_ms("release_train", "merge_train"),
    }
