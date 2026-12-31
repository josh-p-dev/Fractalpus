"""Cross-Project Pressure Telemetry Aggregator for the RSI Cockpit.

Aggregates live OS CPU/RAM/GPU/VRAM headroom, shared HTTP 429 Retry-After
windows, active cross-project lease share, disk free space, and disk-hygiene
reaper receipts into a single typed advisory snapshot.

Zero static integer concurrency caps are enforced anywhere in this module:
``cap`` is always ``None`` on every emitted snapshot.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.runtime.headroom_broker import (
    DEFAULT_CPU_DEFER_PCT,
    DEFAULT_CPU_PACE_PCT,
    DEFAULT_GPU_DEFER_PCT,
    DEFAULT_GPU_PACE_PCT,
    DEFAULT_RAM_DEFER_PCT,
    DEFAULT_RAM_PACE_PCT,
    DEFAULT_VRAM_DEFER_PCT,
    DEFAULT_VRAM_PACE_PCT,
    CrossProjectHeadroomBroker,
    HeadroomBrokerDecision,
    MachineHeadroomSample,
    RetryAfterWindow,
    evaluate_headroom_decision,
    sample_machine_headroom,
)

# ---------------------------------------------------------------------------
# Public Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION = "1.0"
DEFAULT_DISK_FREE_WARNING_GB = 15.0
DEFAULT_DISK_FREE_CRITICAL_GB = 5.0
DEFAULT_DISK_FREE_WARNING_PCT = 10.0
DEFAULT_DISK_FREE_CRITICAL_PCT = 5.0
ADVISORY_MODES = frozenset(
    {"admit_unbounded", "pace", "defer_retry_after", "disk_floor_warning"}
)

_BYTES_PER_GB = float(1024**3)


# ---------------------------------------------------------------------------
# Frozen Telemetry Dataclasses
# ---------------------------------------------------------------------------


def _retry_window_to_dict(window: RetryAfterWindow) -> dict[str, Any]:
    return {
        "provider": window.provider,
        "retry_after_until": window.retry_after_until,
        "reason": window.reason,
        "recorded_at": window.recorded_at,
        "workspace": window.workspace,
    }


@dataclass(frozen=True)
class DiskFreeReading:
    """Point-in-time disk free space reading paired with optional hygiene stats."""

    path: str
    free_gb: float
    total_gb: float
    free_pct: float
    source: str = "shutil.disk_usage"
    hygiene_bytes_reclaimed: int = 0
    hygiene_reaped: int = 0
    hygiene_errors: tuple[str, ...] = ()
    warning_level: str = "ok"
    early_warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "free_gb": self.free_gb,
            "total_gb": self.total_gb,
            "free_pct": self.free_pct,
            "source": self.source,
            "hygiene_bytes_reclaimed": self.hygiene_bytes_reclaimed,
            "hygiene_reaped": self.hygiene_reaped,
            "hygiene_errors": list(self.hygiene_errors),
            "warning_level": self.warning_level,
            "early_warning": self.early_warning,
        }


@dataclass(frozen=True)
class RepoPressureSnapshot:
    """Per-repository pressure advisory derived from live headroom and disk state."""

    repo: str
    workspace: str
    advisory: str
    admission_mode: str
    cap: None
    admitted: bool
    retry_after_seconds: float
    reason: str
    active_leases: int
    total_active_leases: int
    lease_share_ratio: float
    priority_score: float
    active_429_providers: tuple[str, ...]
    disk: DiskFreeReading | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "workspace": self.workspace,
            "advisory": self.advisory,
            "admission_mode": self.admission_mode,
            "cap": self.cap,
            "admitted": self.admitted,
            "retry_after_seconds": self.retry_after_seconds,
            "reason": self.reason,
            "active_leases": self.active_leases,
            "total_active_leases": self.total_active_leases,
            "lease_share_ratio": self.lease_share_ratio,
            "priority_score": self.priority_score,
            "active_429_providers": list(self.active_429_providers),
            "disk": self.disk.to_dict() if self.disk is not None else None,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class CrossProjectPressureSnapshot:
    """Machine-wide and per-repo cross-project pressure telemetry snapshot."""

    schema_version: str
    timestamp: float
    admission_mode: str
    cap: None
    overall_advisory: str
    cpu_pct: float
    ram_pct: float
    ram_available_mb: float
    ram_total_mb: float
    gpu_utilization_pct: float | None
    vram_utilization_pct: float | None
    vram_used_mb: float | None
    vram_total_mb: float | None
    total_active_leases: int
    active_429_windows: tuple[RetryAfterWindow, ...]
    disk_readings: tuple[DiskFreeReading, ...]
    drive_exhaustion_warnings: tuple[str, ...]
    repos: tuple[RepoPressureSnapshot, ...]
    sample_source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "timestamp": self.timestamp,
            "admission_mode": self.admission_mode,
            "cap": self.cap,
            "overall_advisory": self.overall_advisory,
            "cpu_pct": self.cpu_pct,
            "ram_pct": self.ram_pct,
            "ram_available_mb": self.ram_available_mb,
            "ram_total_mb": self.ram_total_mb,
            "gpu_utilization_pct": self.gpu_utilization_pct,
            "vram_utilization_pct": self.vram_utilization_pct,
            "vram_used_mb": self.vram_used_mb,
            "vram_total_mb": self.vram_total_mb,
            "total_active_leases": self.total_active_leases,
            "active_429_windows": [
                _retry_window_to_dict(win) for win in self.active_429_windows
            ],
            "disk_readings": [reading.to_dict() for reading in self.disk_readings],
            "drive_exhaustion_warnings": list(self.drive_exhaustion_warnings),
            "repos": [repo.to_dict() for repo in self.repos],
            "sample_source": self.sample_source,
        }


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def _extract_hygiene_fields(
    hygiene_receipt: Mapping[str, Any] | None,
) -> tuple[int, int, tuple[str, ...]]:
    if not isinstance(hygiene_receipt, Mapping):
        return 0, 0, ()
    try:
        reclaimed = max(0, int(hygiene_receipt.get("bytes_reclaimed", 0) or 0))
    except (TypeError, ValueError):
        reclaimed = 0
    try:
        reaped = max(0, int(hygiene_receipt.get("reaped", 0) or 0))
    except (TypeError, ValueError):
        reaped = 0
    raw_errors = hygiene_receipt.get("errors", ())
    if isinstance(raw_errors, (str, bytes)):
        errors = (str(raw_errors),)
    elif isinstance(raw_errors, Sequence):
        errors = tuple(str(err) for err in raw_errors)
    else:
        errors = ()
    return reclaimed, reaped, errors


def _extract_usage_bytes(usage: Any) -> tuple[float, float]:
    """Extract ``(total_bytes, free_bytes)`` from a ``disk_usage`` result."""
    if hasattr(usage, "total") and hasattr(usage, "free"):
        return float(usage.total), float(usage.free)
    total_bytes, _used_bytes, free_bytes = usage
    return float(total_bytes), float(free_bytes)


def _normalize_repo_entry(entry: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(entry, Mapping):
        raw_repo = entry.get("repo") or entry.get("name") or ""
        raw_workspace = entry.get("workspace") or entry.get("path") or raw_repo
        repo = str(raw_repo or raw_workspace)
        workspace = str(raw_workspace or raw_repo)
        raw_wait_age = entry.get("wait_age_seconds", 0.0)
        try:
            wait_age = max(0.0, float(raw_wait_age))
        except (TypeError, ValueError):
            wait_age = 0.0
        return {
            "repo": repo,
            "workspace": workspace,
            "provider": entry.get("provider"),
            "hygiene_receipt": entry.get("hygiene_receipt"),
            "disk_reading": entry.get("disk_reading"),
            "wait_age_seconds": wait_age,
        }
    text = str(entry)
    return {
        "repo": text,
        "workspace": text,
        "provider": None,
        "hygiene_receipt": None,
        "disk_reading": None,
        "wait_age_seconds": 0.0,
    }


def _broker_thresholds(broker: CrossProjectHeadroomBroker | None) -> dict[str, float]:
    if broker is None:
        return {
            "cpu_pace_pct": DEFAULT_CPU_PACE_PCT,
            "ram_pace_pct": DEFAULT_RAM_PACE_PCT,
            "gpu_pace_pct": DEFAULT_GPU_PACE_PCT,
            "vram_pace_pct": DEFAULT_VRAM_PACE_PCT,
            "cpu_defer_pct": DEFAULT_CPU_DEFER_PCT,
            "ram_defer_pct": DEFAULT_RAM_DEFER_PCT,
            "gpu_defer_pct": DEFAULT_GPU_DEFER_PCT,
            "vram_defer_pct": DEFAULT_VRAM_DEFER_PCT,
        }
    return {
        "cpu_pace_pct": broker.cpu_pace_pct,
        "ram_pace_pct": broker.ram_pace_pct,
        "gpu_pace_pct": broker.gpu_pace_pct,
        "vram_pace_pct": broker.vram_pace_pct,
        "cpu_defer_pct": broker.cpu_defer_pct,
        "ram_defer_pct": broker.ram_defer_pct,
        "gpu_defer_pct": broker.gpu_defer_pct,
        "vram_defer_pct": broker.vram_defer_pct,
    }


def _lookup_mapping_value(
    mapping: Mapping[str, Any] | None, *keys: str
) -> Any | None:
    if not isinstance(mapping, Mapping):
        return None
    for key in keys:
        if key and key in mapping:
            return mapping[key]
    return None


def _active_429_providers_for_repo(
    windows: Sequence[RetryAfterWindow],
    *,
    provider: str | None,
    decision_ts: float,
) -> tuple[str, ...]:
    provider_key = provider.strip().lower() if provider is not None else None
    seen: list[str] = []
    for win in windows:
        if win.retry_after_until <= decision_ts:
            continue
        if provider_key is not None and win.provider.strip().lower() != provider_key:
            continue
        if win.provider not in seen:
            seen.append(win.provider)
    return tuple(seen)


def _map_advisory(
    decision: HeadroomBrokerDecision,
    disk: DiskFreeReading | None,
) -> tuple[str, str, bool]:
    if decision.action == "defer_with_retry_after":
        return "defer_retry_after", "deferred", False
    if disk is not None and disk.warning_level in {"warning", "critical"}:
        return "disk_floor_warning", "paced", True
    if decision.action == "pace":
        return "pace", "paced", False
    return "admit_unbounded", "unbounded", True


# ---------------------------------------------------------------------------
# Public Samplers & Aggregator
# ---------------------------------------------------------------------------


def sample_disk_free_reading(
    path: str | Path,
    *,
    warning_free_gb: float = DEFAULT_DISK_FREE_WARNING_GB,
    critical_free_gb: float = DEFAULT_DISK_FREE_CRITICAL_GB,
    warning_free_pct: float = DEFAULT_DISK_FREE_WARNING_PCT,
    critical_free_pct: float = DEFAULT_DISK_FREE_CRITICAL_PCT,
    hygiene_receipt: Mapping[str, Any] | None = None,
    disk_usage_fn: Callable[[str | Path], Any] | None = None,
) -> DiskFreeReading:
    """Sample disk free space for ``path`` and attach optional hygiene receipt data."""
    path_str = str(path)
    reclaimed, reaped, errors = _extract_hygiene_fields(hygiene_receipt)
    usage_fn = disk_usage_fn if disk_usage_fn is not None else shutil.disk_usage
    source = "custom" if disk_usage_fn is not None else "shutil.disk_usage"

    try:
        raw_usage = usage_fn(path_str)
        total_bytes, free_bytes = _extract_usage_bytes(raw_usage)
    except OSError:
        return DiskFreeReading(
            path=path_str,
            free_gb=0.0,
            total_gb=0.0,
            free_pct=0.0,
            source="unavailable",
            hygiene_bytes_reclaimed=reclaimed,
            hygiene_reaped=reaped,
            hygiene_errors=errors,
            warning_level="ok",
            early_warning=None,
        )

    total_bytes = max(0.0, total_bytes)
    free_bytes = max(0.0, free_bytes)
    total_gb = round(total_bytes / _BYTES_PER_GB, 2)
    free_gb = round(free_bytes / _BYTES_PER_GB, 2)
    free_pct = (
        round(min(100.0, max(0.0, (free_bytes / total_bytes) * 100.0)), 2)
        if total_bytes > 0.0
        else 0.0
    )

    warning_level = "ok"
    early_warning: str | None = None
    if free_gb <= critical_free_gb or (total_gb > 0.0 and free_pct <= critical_free_pct):
        warning_level = "critical"
        early_warning = (
            f"disk_floor_critical:{path_str}:free={free_gb:.2f}GB({free_pct:.2f}%)"
        )
    elif free_gb <= warning_free_gb or (total_gb > 0.0 and free_pct <= warning_free_pct):
        warning_level = "warning"
        early_warning = (
            f"disk_floor_warning:{path_str}:free={free_gb:.2f}GB({free_pct:.2f}%)"
        )

    return DiskFreeReading(
        path=path_str,
        free_gb=free_gb,
        total_gb=total_gb,
        free_pct=free_pct,
        source=source,
        hygiene_bytes_reclaimed=reclaimed,
        hygiene_reaped=reaped,
        hygiene_errors=errors,
        warning_level=warning_level,
        early_warning=early_warning,
    )


def collect_repo_disk_hygiene_receipt(
    repo_root: str | Path,
    *,
    dry_run: bool = True,
    max_age_sec: float | None = None,
    scan_roots: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """Collect a stale-scratch hygiene receipt using ``disk_hygiene_cell``."""
    from fractalpus.autopilot.heartbeat_cells.disk_hygiene_cell import (
        reap_stale_scratch_dirs,
    )

    return reap_stale_scratch_dirs(
        repo_root=repo_root,
        scan_roots=scan_roots,
        dry_run=dry_run,
        max_age_sec=max_age_sec,
    )


def aggregate_cross_project_pressure_telemetry(
    broker: CrossProjectHeadroomBroker | None = None,
    *,
    repos: Sequence[str | Path | Mapping[str, Any]] = (),
    sample: MachineHeadroomSample | None = None,
    disk_readings: Mapping[str, DiskFreeReading] | Sequence[DiskFreeReading] | None = None,
    hygiene_receipts: Mapping[str, Mapping[str, Any]] | None = None,
    provider: str | None = None,
    now: float | None = None,
    warning_free_gb: float = DEFAULT_DISK_FREE_WARNING_GB,
    critical_free_gb: float = DEFAULT_DISK_FREE_CRITICAL_GB,
    warning_free_pct: float = DEFAULT_DISK_FREE_WARNING_PCT,
    critical_free_pct: float = DEFAULT_DISK_FREE_CRITICAL_PCT,
    disk_usage_fn: Callable[[str | Path], Any] | None = None,
) -> CrossProjectPressureSnapshot:
    """Aggregate live machine headroom, 429s, lease share, and disk telemetry.

    Returns an advisory-only snapshot with ``cap=None`` on both the aggregate
    and every per-repository entry.
    """
    if sample is None:
        resolved_sample = (
            broker.sample_headroom() if broker is not None else sample_machine_headroom()
        )
    else:
        resolved_sample = sample

    decision_ts = float(resolved_sample.timestamp if now is None else now)
    thresholds = _broker_thresholds(broker)

    workspace_lease_counts: dict[str, int] = {}
    total_active_leases = 0
    if broker is not None:
        broker_state = broker.snapshot_state()
        raw_counts = broker_state.get("workspace_lease_counts", {})
        if isinstance(raw_counts, Mapping):
            workspace_lease_counts = {
                str(ws): max(0, int(count)) for ws, count in raw_counts.items()
            }
        total_active_leases = max(
            0, int(broker_state.get("total_active_leases", sum(workspace_lease_counts.values())))
        )

    normalized_repos = [_normalize_repo_entry(entry) for entry in repos]
    if not normalized_repos and workspace_lease_counts:
        normalized_repos = [
            _normalize_repo_entry(ws)
            for ws in sorted(workspace_lease_counts)
            if workspace_lease_counts[ws] > 0
        ]

    active_429_windows = tuple(
        win
        for win in resolved_sample.active_429_windows
        if win.retry_after_until > decision_ts
    )

    disk_by_key: Mapping[str, DiskFreeReading] | None = (
        disk_readings if isinstance(disk_readings, Mapping) else None
    )
    collected_disks: list[DiskFreeReading] = []
    seen_disk_keys: set[tuple[str, str]] = set()

    def _record_disk(reading: DiskFreeReading) -> None:
        key = (reading.path, reading.source)
        if key not in seen_disk_keys:
            seen_disk_keys.add(key)
            collected_disks.append(reading)

    repo_snapshots: list[RepoPressureSnapshot] = []
    for entry in normalized_repos:
        repo_name = entry["repo"]
        workspace = entry["workspace"]
        repo_provider = (
            entry["provider"] if entry["provider"] is not None else provider
        )
        ws_leases = workspace_lease_counts.get(workspace, 0)
        if ws_leases == 0 and repo_name != workspace:
            ws_leases = workspace_lease_counts.get(repo_name, 0)
        effective_total = max(ws_leases, total_active_leases)
        share_ratio = (
            round(ws_leases / effective_total, 4) if effective_total > 0 else 0.0
        )

        receipt = entry["hygiene_receipt"]
        if receipt is None:
            receipt = _lookup_mapping_value(hygiene_receipts, workspace, repo_name)

        disk: DiskFreeReading | None = None
        if isinstance(entry["disk_reading"], DiskFreeReading):
            disk = entry["disk_reading"]
        else:
            mapped_disk = _lookup_mapping_value(disk_by_key, workspace, repo_name)
            if isinstance(mapped_disk, DiskFreeReading):
                disk = mapped_disk
            elif workspace:
                disk = sample_disk_free_reading(
                    workspace,
                    warning_free_gb=warning_free_gb,
                    critical_free_gb=critical_free_gb,
                    warning_free_pct=warning_free_pct,
                    critical_free_pct=critical_free_pct,
                    hygiene_receipt=receipt,
                    disk_usage_fn=disk_usage_fn,
                )

        if disk is not None:
            _record_disk(disk)

        decision = evaluate_headroom_decision(
            resolved_sample,
            workspace=workspace,
            provider=repo_provider,
            active_workspace_leases=ws_leases,
            total_active_leases=effective_total,
            wait_age_seconds=entry["wait_age_seconds"],
            now=decision_ts,
            **thresholds,
        )
        advisory, admission_mode, admitted = _map_advisory(decision, disk)
        warnings: list[str] = []
        if disk is not None and disk.early_warning is not None:
            warnings.append(disk.early_warning)

        repo_snapshots.append(
            RepoPressureSnapshot(
                repo=repo_name,
                workspace=workspace,
                advisory=advisory,
                admission_mode=admission_mode,
                cap=None,
                admitted=admitted,
                retry_after_seconds=decision.retry_after_seconds,
                reason=decision.reason,
                active_leases=ws_leases,
                total_active_leases=effective_total,
                lease_share_ratio=share_ratio,
                priority_score=decision.priority_score,
                active_429_providers=_active_429_providers_for_repo(
                    active_429_windows,
                    provider=repo_provider,
                    decision_ts=decision_ts,
                ),
                disk=disk,
                warnings=tuple(warnings),
            )
        )

    if isinstance(disk_readings, Mapping):
        for reading in disk_readings.values():
            if isinstance(reading, DiskFreeReading):
                _record_disk(reading)
    elif isinstance(disk_readings, Sequence):
        for reading in disk_readings:
            if isinstance(reading, DiskFreeReading):
                _record_disk(reading)

    drive_exhaustion_warnings: list[str] = []
    for reading in collected_disks:
        if (
            reading.early_warning is not None
            and reading.early_warning not in drive_exhaustion_warnings
        ):
            drive_exhaustion_warnings.append(reading.early_warning)

    machine_decision = evaluate_headroom_decision(
        resolved_sample,
        provider=provider,
        now=decision_ts,
        **thresholds,
    )
    has_repo_defer = any(r.advisory == "defer_retry_after" for r in repo_snapshots)
    has_repo_pace = any(r.advisory == "pace" for r in repo_snapshots)
    has_disk_warning = bool(drive_exhaustion_warnings) or any(
        r.advisory == "disk_floor_warning" for r in repo_snapshots
    )

    if has_repo_defer or machine_decision.action == "defer_with_retry_after":
        overall_advisory = "defer_retry_after"
        overall_admission_mode = "deferred"
    elif has_repo_pace or (not repo_snapshots and machine_decision.action == "pace"):
        overall_advisory = "pace"
        overall_admission_mode = "paced"
    elif has_disk_warning:
        overall_advisory = "disk_floor_warning"
        overall_admission_mode = "paced"
    else:
        overall_advisory = "admit_unbounded"
        overall_admission_mode = "unbounded"

    gpu = resolved_sample.gpu
    return CrossProjectPressureSnapshot(
        schema_version=SCHEMA_VERSION,
        timestamp=decision_ts,
        admission_mode=overall_admission_mode,
        cap=None,
        overall_advisory=overall_advisory,
        cpu_pct=resolved_sample.cpu_pct,
        ram_pct=resolved_sample.ram_pct,
        ram_available_mb=resolved_sample.ram_available_mb,
        ram_total_mb=resolved_sample.ram_total_mb,
        gpu_utilization_pct=gpu.utilization_pct if gpu is not None else None,
        vram_utilization_pct=gpu.vram_utilization_pct if gpu is not None else None,
        vram_used_mb=gpu.vram_used_mb if gpu is not None else None,
        vram_total_mb=gpu.vram_total_mb if gpu is not None else None,
        total_active_leases=total_active_leases,
        active_429_windows=active_429_windows,
        disk_readings=tuple(collected_disks),
        drive_exhaustion_warnings=tuple(drive_exhaustion_warnings),
        repos=tuple(repo_snapshots),
        sample_source=resolved_sample.source,
    )


def build_pressure_telemetry_receipt(
    snapshot: CrossProjectPressureSnapshot,
) -> dict[str, Any]:
    """Build a deterministic rollup receipt with a SHA-256 canonical digest."""
    advisory_counts: dict[str, int] = {}
    admitted_count = 0
    deferred_count = 0
    paced_count = 0
    disk_warning_count = 0
    warning_count = len(snapshot.drive_exhaustion_warnings)
    max_lease_share_ratio = 0.0

    for repo in snapshot.repos:
        advisory_counts[repo.advisory] = advisory_counts.get(repo.advisory, 0) + 1
        if repo.admitted:
            admitted_count += 1
        if repo.advisory == "defer_retry_after":
            deferred_count += 1
        elif repo.advisory == "pace":
            paced_count += 1
        elif repo.advisory == "disk_floor_warning":
            disk_warning_count += 1
        warning_count += len(repo.warnings)
        max_lease_share_ratio = max(max_lease_share_ratio, repo.lease_share_ratio)

    receipt: dict[str, Any] = {
        "schema_version": snapshot.schema_version,
        "timestamp": snapshot.timestamp,
        "sample_source": snapshot.sample_source,
        "overall_advisory": snapshot.overall_advisory,
        "admission_mode": snapshot.admission_mode,
        "cap": None,
        "repo_count": len(snapshot.repos),
        "admitted_count": admitted_count,
        "deferred_count": deferred_count,
        "paced_count": paced_count,
        "disk_warning_count": disk_warning_count,
        "warning_count": warning_count,
        "active_429_count": len(snapshot.active_429_windows),
        "total_active_leases": snapshot.total_active_leases,
        "max_lease_share_ratio": max_lease_share_ratio,
        "advisory_counts": dict(sorted(advisory_counts.items())),
    }
    canonical = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    receipt["receipt_digest"] = hashlib.sha256(canonical).hexdigest()
    return receipt


def aggregate_pressure_rollup(**kwargs: Any) -> dict[str, Any]:
    """Aggregate cross-project pressure telemetry and return its rollup receipt."""
    snapshot = aggregate_cross_project_pressure_telemetry(**kwargs)
    return build_pressure_telemetry_receipt(snapshot)


__all__ = [
    "ADVISORY_MODES",
    "DEFAULT_DISK_FREE_CRITICAL_GB",
    "DEFAULT_DISK_FREE_CRITICAL_PCT",
    "DEFAULT_DISK_FREE_WARNING_GB",
    "DEFAULT_DISK_FREE_WARNING_PCT",
    "SCHEMA_VERSION",
    "CrossProjectPressureSnapshot",
    "DiskFreeReading",
    "RepoPressureSnapshot",
    "aggregate_cross_project_pressure_telemetry",
    "aggregate_pressure_rollup",
    "build_pressure_telemetry_receipt",
    "collect_repo_disk_hygiene_receipt",
    "sample_disk_free_reading",
]
