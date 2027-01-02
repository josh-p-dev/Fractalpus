"""Event-driven liveness watchdog telemetry and classification.

Pure classification and snapshot builders for zombie tasks, lease expiry,
and heartbeat staleness/crash-rescue detection. Performs no polling loops,
no sleeps, and spawns no background threads.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.supervisor.common import (
    DEFAULT_SWARM_IDLE_GRACE,
    _emit_supervisor_decision_effect,
    _is_finite_num,
    _parse_iso_utc_ts,
)

WATCHDOG_SCHEMA_VERSION = "WatchdogTelemetryV1"
RAM_PRESSURE_SCHEMA_VERSION = "RamPressureTelemetryV1"
RAM_PRESSURE_FILENAME = "ram_pressure_telemetry.json"

TASK_STATUS_ACTIVE = "active"
TASK_STATUS_ZOMBIE = "zombie"
TASK_STATUS_FINISHED = "finished"
TASK_STATUS_INVALID = "invalid"

LEASE_STATUS_ACTIVE = "active"
LEASE_STATUS_EXPIRED = "expired"
LEASE_STATUS_MISSING = "missing"
LEASE_STATUS_INVALID = "invalid"

HEARTBEAT_STATUS_HEALTHY = "healthy"
HEARTBEAT_STATUS_STALE = "stale"
HEARTBEAT_STATUS_CRASH_RESCUE = "crash_rescue"
HEARTBEAT_STATUS_MISSING = "missing"
HEARTBEAT_STATUS_INVALID = "invalid"

DEFAULT_WATCHDOG_MAX_TASK_AGE_S = 3600.0
DEFAULT_HEARTBEAT_STALE_AFTER_S = DEFAULT_SWARM_IDLE_GRACE
DEFAULT_HEARTBEAT_CRASH_RESCUE_AFTER_S = DEFAULT_SWARM_IDLE_GRACE * 2.0

LEASE_EXPIRY_KEYS: tuple[str, ...] = (
    "lease_expires_at",
    "expires_at",
    "expiry_ts",
    "expires_utc",
    "lease_until",
)
HEARTBEAT_KEYS: tuple[str, ...] = (
    "last_heartbeat_at",
    "last_heartbeat_utc",
    "heartbeat_at",
    "heartbeat_utc",
    "last_heartbeat_ts",
)

_TASK_START_KEYS: tuple[str, ...] = ("started_at", "created_ts", "ts")


@dataclass(frozen=True)
class WatchdogClassification:
    """Immutable classification result for a single watchdog signal."""

    kind: str
    subject_id: str
    status: str
    reason: str
    age_s: float | None = None
    threshold_s: float | None = None
    is_anomaly: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "kind": self.kind,
            "subject_id": self.subject_id,
            "status": self.status,
            "reason": self.reason,
            "age_s": self.age_s,
            "threshold_s": self.threshold_s,
            "is_anomaly": self.is_anomaly,
            "detail": dict(self.detail),
        }


def _extract_first_key(
    keys: tuple[str, ...],
    *sources: Mapping[str, Any] | None,
) -> Any:
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for key in keys:
            if key in source and source[key] is not None:
                return source[key]
    return None


def extract_heartbeat_value(*sources: Mapping[str, Any] | None) -> Any:
    """Extract the first non-None heartbeat value from ``sources``."""
    return _extract_first_key(HEARTBEAT_KEYS, *sources)


def extract_lease_expiry_value(*sources: Mapping[str, Any] | None) -> Any:
    """Extract the first non-None lease expiry value from ``sources``."""
    return _extract_first_key(LEASE_EXPIRY_KEYS, *sources)


def _coerce_timestamp(raw: Any) -> float | None:
    """Coerce an epoch number or ISO-8601 UTC string to finite non-negative seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if _is_finite_num(raw) and float(raw) >= 0.0:
            return float(raw)
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        parsed = _parse_iso_utc_ts(text)
        if parsed is not None and _is_finite_num(parsed) and float(parsed) >= 0.0:
            return float(parsed)
    return None


def _is_valid_non_negative_float(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    return _is_finite_num(value) and float(value) >= 0.0


def _resolve_now_s(now_s: float | None) -> float | None:
    if now_s is None:
        return time.time()
    if not _is_valid_non_negative_float(now_s):
        return None
    return float(now_s)


def classify_zombie_task(
    task_id: str,
    *,
    started_at: Any,
    now_s: float | None = None,
    max_task_age_s: float = DEFAULT_WATCHDOG_MAX_TASK_AGE_S,
    finished: bool = False,
) -> WatchdogClassification:
    """Classify whether an unresolved task has exceeded ``max_task_age_s``."""
    subject = str(task_id or "")
    if finished:
        return WatchdogClassification(
            kind="task",
            subject_id=subject,
            status=TASK_STATUS_FINISHED,
            reason="task_finished",
            age_s=0.0,
            threshold_s=float(max_task_age_s) if _is_valid_non_negative_float(max_task_age_s) else None,
            is_anomaly=False,
        )

    ref_now = _resolve_now_s(now_s)
    if ref_now is None:
        return WatchdogClassification(
            kind="task",
            subject_id=subject,
            status=TASK_STATUS_INVALID,
            reason="invalid_now_s",
            is_anomaly=False,
        )

    if not _is_valid_non_negative_float(max_task_age_s):
        return WatchdogClassification(
            kind="task",
            subject_id=subject,
            status=TASK_STATUS_INVALID,
            reason="invalid_max_task_age_s",
            is_anomaly=False,
        )
    max_age = float(max_task_age_s)

    start_ts = _coerce_timestamp(started_at)
    if start_ts is None:
        return WatchdogClassification(
            kind="task",
            subject_id=subject,
            status=TASK_STATUS_INVALID,
            reason="invalid_started_at",
            threshold_s=max_age,
            is_anomaly=False,
        )

    if start_ts > ref_now:
        return WatchdogClassification(
            kind="task",
            subject_id=subject,
            status=TASK_STATUS_ACTIVE,
            reason="clock_skew_future_start",
            age_s=0.0,
            threshold_s=max_age,
            is_anomaly=False,
        )

    age_s = round(ref_now - start_ts, 3)
    if age_s > max_age:
        return WatchdogClassification(
            kind="task",
            subject_id=subject,
            status=TASK_STATUS_ZOMBIE,
            reason="unresolved_task_exceeded_max_age",
            age_s=age_s,
            threshold_s=max_age,
            is_anomaly=True,
        )

    return WatchdogClassification(
        kind="task",
        subject_id=subject,
        status=TASK_STATUS_ACTIVE,
        reason="unresolved_task_within_max_age",
        age_s=age_s,
        threshold_s=max_age,
        is_anomaly=False,
    )


def classify_lease_expiry(
    lease: Mapping[str, Any] | None = None,
    *,
    lease_expires_at: Any = None,
    now_s: float | None = None,
    subject_id: str = "",
) -> WatchdogClassification:
    """Classify whether a lease is active, expired, missing, or invalid."""
    subject = str(subject_id or "")
    if not subject and isinstance(lease, Mapping):
        for id_key in ("lease_id", "owner", "conversation_id"):
            raw_id = lease.get(id_key)
            if raw_id is not None and str(raw_id).strip():
                subject = str(raw_id).strip()
                break
    raw_expiry = lease_expires_at if lease_expires_at is not None else extract_lease_expiry_value(lease)
    if raw_expiry is None or (isinstance(raw_expiry, str) and not raw_expiry.strip()):
        return WatchdogClassification(
            kind="lease",
            subject_id=subject,
            status=LEASE_STATUS_MISSING,
            reason="lease_missing",
            is_anomaly=False,
        )

    ref_now = _resolve_now_s(now_s)
    if ref_now is None:
        return WatchdogClassification(
            kind="lease",
            subject_id=subject,
            status=LEASE_STATUS_INVALID,
            reason="invalid_now_s",
            is_anomaly=False,
        )

    expires_ts = _coerce_timestamp(raw_expiry)
    if expires_ts is None:
        return WatchdogClassification(
            kind="lease",
            subject_id=subject,
            status=LEASE_STATUS_INVALID,
            reason="invalid_lease_expiry",
            is_anomaly=False,
        )

    if expires_ts <= ref_now:
        return WatchdogClassification(
            kind="lease",
            subject_id=subject,
            status=LEASE_STATUS_EXPIRED,
            reason="lease_expired",
            age_s=round(max(0.0, ref_now - expires_ts), 3),
            is_anomaly=True,
        )

    return WatchdogClassification(
        kind="lease",
        subject_id=subject,
        status=LEASE_STATUS_ACTIVE,
        reason="lease_active",
        age_s=0.0,
        is_anomaly=False,
        detail={"remaining_s": round(expires_ts - ref_now, 3)},
    )


def classify_heartbeat(
    heartbeat_at: Any = None,
    *,
    now_s: float | None = None,
    stale_after_s: float = DEFAULT_HEARTBEAT_STALE_AFTER_S,
    crash_rescue_after_s: float | None = None,
    subject_id: str = "",
) -> WatchdogClassification:
    """Classify heartbeat freshness, staleness, or crash-rescue escalation."""
    subject = str(subject_id or "")
    if heartbeat_at is None or (isinstance(heartbeat_at, str) and not heartbeat_at.strip()):
        return WatchdogClassification(
            kind="heartbeat",
            subject_id=subject,
            status=HEARTBEAT_STATUS_MISSING,
            reason="heartbeat_missing",
            is_anomaly=False,
        )

    ref_now = _resolve_now_s(now_s)
    if ref_now is None:
        return WatchdogClassification(
            kind="heartbeat",
            subject_id=subject,
            status=HEARTBEAT_STATUS_INVALID,
            reason="invalid_now_s",
            is_anomaly=False,
        )

    if not _is_valid_non_negative_float(stale_after_s):
        return WatchdogClassification(
            kind="heartbeat",
            subject_id=subject,
            status=HEARTBEAT_STATUS_INVALID,
            reason="invalid_stale_after_s",
            is_anomaly=False,
        )
    stale_after = float(stale_after_s)

    if crash_rescue_after_s is None:
        crash_after = max(stale_after * 2.0, stale_after)
    else:
        if not _is_valid_non_negative_float(crash_rescue_after_s):
            return WatchdogClassification(
                kind="heartbeat",
                subject_id=subject,
                status=HEARTBEAT_STATUS_INVALID,
                reason="invalid_crash_rescue_threshold",
                is_anomaly=False,
            )
        crash_after = float(crash_rescue_after_s)
        if crash_after < stale_after:
            return WatchdogClassification(
                kind="heartbeat",
                subject_id=subject,
                status=HEARTBEAT_STATUS_INVALID,
                reason="invalid_crash_rescue_threshold",
                is_anomaly=False,
            )

    hb_ts = _coerce_timestamp(heartbeat_at)
    if hb_ts is None:
        return WatchdogClassification(
            kind="heartbeat",
            subject_id=subject,
            status=HEARTBEAT_STATUS_INVALID,
            reason="invalid_heartbeat_at",
            threshold_s=stale_after,
            is_anomaly=False,
        )

    if hb_ts > ref_now:
        return WatchdogClassification(
            kind="heartbeat",
            subject_id=subject,
            status=HEARTBEAT_STATUS_HEALTHY,
            reason="clock_skew_future_heartbeat",
            age_s=0.0,
            threshold_s=stale_after,
            is_anomaly=False,
        )

    age_s = round(ref_now - hb_ts, 3)
    if age_s >= crash_after:
        return WatchdogClassification(
            kind="heartbeat",
            subject_id=subject,
            status=HEARTBEAT_STATUS_CRASH_RESCUE,
            reason="heartbeat_crash_rescue_threshold_exceeded",
            age_s=age_s,
            threshold_s=crash_after,
            is_anomaly=True,
        )
    if age_s >= stale_after:
        return WatchdogClassification(
            kind="heartbeat",
            subject_id=subject,
            status=HEARTBEAT_STATUS_STALE,
            reason="heartbeat_stale_threshold_exceeded",
            age_s=age_s,
            threshold_s=stale_after,
            is_anomaly=True,
        )

    return WatchdogClassification(
        kind="heartbeat",
        subject_id=subject,
        status=HEARTBEAT_STATUS_HEALTHY,
        reason="heartbeat_fresh",
        age_s=age_s,
        threshold_s=stale_after,
        is_anomaly=False,
    )


def _iter_task_entries(
    tasks: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
) -> list[tuple[str, Mapping[str, Any]]]:
    if tasks is None:
        return []
    entries: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(tasks, Mapping):
        for raw_id, meta in tasks.items():
            if isinstance(meta, Mapping):
                entries.append((str(raw_id), meta))
    elif isinstance(tasks, Sequence) and not isinstance(tasks, (str, bytes)):
        for item in tasks:
            if not isinstance(item, Mapping):
                continue
            task_id = item.get("task_id")
            if task_id is None:
                task_id = item.get("id")
            entries.append((str(task_id or ""), item))
    return entries


def build_liveness_watchdog_snapshot(
    cid: str,
    *,
    tasks: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    lease: Mapping[str, Any] | None = None,
    lease_expires_at: Any = None,
    heartbeat_at: Any = None,
    now_s: float | None = None,
    max_task_age_s: float = DEFAULT_WATCHDOG_MAX_TASK_AGE_S,
    stale_after_s: float = DEFAULT_HEARTBEAT_STALE_AFTER_S,
    crash_rescue_after_s: float | None = None,
) -> dict[str, Any]:
    """Build a structured liveness watchdog snapshot for conversation ``cid``."""
    conversation_id = str(cid or "")
    ref_now = _resolve_now_s(now_s)
    evaluated_at = ref_now if ref_now is not None else now_s

    zombie_ids: list[str] = []
    active_ids: list[str] = []
    finished_ids: list[str] = []
    invalid_ids: list[str] = []
    task_dicts: list[dict[str, Any]] = []
    anomaly_count = 0

    for task_id, meta in _iter_task_entries(tasks):
        started_at = _extract_first_key(_TASK_START_KEYS, meta)
        finished = bool(meta.get("finished", False))
        cls = classify_zombie_task(
            task_id,
            started_at=started_at,
            now_s=now_s,
            max_task_age_s=max_task_age_s,
            finished=finished,
        )
        task_dicts.append(cls.to_dict())
        if cls.status == TASK_STATUS_ZOMBIE:
            zombie_ids.append(task_id)
        elif cls.status == TASK_STATUS_ACTIVE:
            active_ids.append(task_id)
        elif cls.status == TASK_STATUS_FINISHED:
            finished_ids.append(task_id)
        else:
            invalid_ids.append(task_id)
        if cls.is_anomaly:
            anomaly_count += 1

    lease_cls = classify_lease_expiry(
        lease,
        lease_expires_at=lease_expires_at,
        now_s=now_s,
        subject_id=conversation_id,
    )
    if lease_cls.is_anomaly:
        anomaly_count += 1

    hb_cls = classify_heartbeat(
        heartbeat_at,
        now_s=now_s,
        stale_after_s=stale_after_s,
        crash_rescue_after_s=crash_rescue_after_s,
        subject_id=conversation_id,
    )
    if hb_cls.is_anomaly:
        anomaly_count += 1

    has_anomalies = anomaly_count > 0
    if hb_cls.status == HEARTBEAT_STATUS_CRASH_RESCUE:
        summary_status = "crash_rescue"
    elif has_anomalies:
        summary_status = "degraded"
    else:
        summary_status = "healthy"

    return {
        "schema_version": WATCHDOG_SCHEMA_VERSION,
        "conversation_id": conversation_id,
        "evaluated_at_s": evaluated_at,
        "zombie_task_ids": zombie_ids,
        "active_task_ids": active_ids,
        "finished_task_ids": finished_ids,
        "invalid_task_ids": invalid_ids,
        "task_classifications": task_dicts,
        "lease": lease_cls.to_dict(),
        "heartbeat": hb_cls.to_dict(),
        "anomaly_count": anomaly_count,
        "has_anomalies": has_anomalies,
        "summary_status": summary_status,
    }


def emit_watchdog_telemetry(
    snapshot: Mapping[str, Any],
    *,
    emitter: Callable[..., Any] | None = None,
    action: str = "watchdog_snapshot",
    receipt_id: str = "",
) -> dict[str, Any]:
    """Emit a watchdog snapshot effect fail-open without raising."""
    target_emitter = emitter if emitter is not None else _emit_supervisor_decision_effect
    schema_version = str(snapshot.get("schema_version") or WATCHDOG_SCHEMA_VERSION)
    summary_status = str(snapshot.get("summary_status") or "healthy")
    cid = str(snapshot.get("conversation_id") or "")
    zombie_ids = snapshot.get("zombie_task_ids")
    zombie_count = len(zombie_ids) if isinstance(zombie_ids, Sequence) and not isinstance(zombie_ids, (str, bytes)) else 0
    lease = snapshot.get("lease")
    lease_status = str(lease.get("status") or LEASE_STATUS_MISSING) if isinstance(lease, Mapping) else LEASE_STATUS_MISSING
    hb = snapshot.get("heartbeat")
    hb_status = str(hb.get("status") or HEARTBEAT_STATUS_MISSING) if isinstance(hb, Mapping) else HEARTBEAT_STATUS_MISSING

    try:
        target_emitter(
            module_name="zombie_watchdog_telemetry",
            action=action,
            consumer_id="supervisor.zombie_watchdog_consumer",
            activation_mechanism="fractalpus.supervisor.zombie_watchdog_telemetry:emit_watchdog_telemetry",
            effective=bool(snapshot.get("has_anomalies")),
            before=f"cid:{cid}",
            after=f"status:{summary_status},zombies:{zombie_count},lease:{lease_status},hb:{hb_status}",
            receipt_id=receipt_id or f"watchdog:{cid}",
        )
    except Exception as exc:  # noqa: BLE001 - telemetry must fail open and never break liveness
        return {
            "emitted": False,
            "error": f"{type(exc).__name__}:{exc}",
            "schema_version": schema_version,
            "summary_status": summary_status,
        }

    return {
        "emitted": True,
        "error": None,
        "schema_version": schema_version,
        "summary_status": summary_status,
    }


def build_ram_pressure_telemetry(
    pressure: Mapping[str, Any] | Any,
    *,
    orphan_reap_report: Mapping[str, Any] | None = None,
    now_s: float | None = None,
) -> dict[str, Any]:
    """Build a schema-validated host RAM-pressure telemetry snapshot."""
    if hasattr(pressure, "to_dict") and callable(pressure.to_dict):
        raw: Mapping[str, Any] = pressure.to_dict()
    elif isinstance(pressure, Mapping):
        raw = pressure
    else:
        raise TypeError("pressure must be a mapping or expose to_dict()")

    ref_now = _resolve_now_s(now_s)
    if ref_now is None:
        raise ValueError(f"invalid now_s: {now_s!r}")
    observed_utc = str(
        raw.get("observed_utc")
        or datetime.fromtimestamp(ref_now, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    )
    available_ram_gb = float(raw["available_ram_gb"])
    total_ram_gb = float(raw["total_ram_gb"])
    used_ratio = float(raw["used_ratio"])
    pressure_level = str(raw["pressure_level"])
    if pressure_level not in {"low", "moderate", "high", "critical"}:
        raise ValueError(f"invalid pressure_level: {pressure_level!r}")
    budget_raw = raw["recommended_parallel_budget"]
    if isinstance(budget_raw, bool) or not isinstance(budget_raw, int) or budget_raw < 0:
        raise ValueError(f"invalid recommended_parallel_budget: {budget_raw!r}")
    cpu_raw = raw["cpu_count"]
    if isinstance(cpu_raw, bool) or not isinstance(cpu_raw, int) or cpu_raw < 1:
        raise ValueError(f"invalid cpu_count: {cpu_raw!r}")
    rss_ratio = float(raw.get("rss_pressure_ratio", 0.0))

    payload: dict[str, Any] = {
        "schema_version": RAM_PRESSURE_SCHEMA_VERSION,
        "observed_utc": observed_utc,
        "evaluated_at_s": ref_now,
        "available_ram_gb": available_ram_gb,
        "total_ram_gb": total_ram_gb,
        "used_ratio": used_ratio,
        "pressure_level": pressure_level,
        "recommended_parallel_budget": budget_raw,
        "cpu_count": cpu_raw,
        "rss_pressure_ratio": rss_ratio,
    }
    if isinstance(orphan_reap_report, Mapping):
        payload["orphan_reap_summary"] = {
            "dry_run": bool(orphan_reap_report.get("dry_run", True)),
            "kill_method": str(orphan_reap_report.get("kill_method", "exact_numeric_pid")),
            "terminated_count": len(orphan_reap_report.get("terminated_pids") or ()),
            "would_terminate_count": len(orphan_reap_report.get("would_terminate_pids") or ()),
            "skipped_protected_count": len(orphan_reap_report.get("skipped_protected_pids") or ()),
            "failed_count": len(orphan_reap_report.get("failed_pids") or ()),
        }
    return payload


def write_ram_pressure_telemetry(
    ops_dir: Path | str,
    payload: Mapping[str, Any],
    *,
    filename: str = RAM_PRESSURE_FILENAME,
) -> Path:
    """Atomically persist RAM-pressure telemetry JSON under ``<ops_dir>/``."""
    target = Path(ops_dir) / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def emit_ram_pressure_telemetry(
    payload: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
    emitter: Callable[..., Any] | None = None,
    action: str = "ram_pressure_snapshot",
    receipt_id: str = "",
) -> dict[str, Any]:
    """Persist optional ``.ops`` snapshot and emit fail-open RAM-pressure effect."""
    persisted_path: str | None = None
    if ops_dir is not None:
        persisted_path = str(write_ram_pressure_telemetry(ops_dir, payload))

    target_emitter = emitter if emitter is not None else _emit_supervisor_decision_effect
    pressure_level = str(payload.get("pressure_level") or "low")
    avail_gb = payload.get("available_ram_gb")
    budget = payload.get("recommended_parallel_budget")
    schema_version = str(payload.get("schema_version") or RAM_PRESSURE_SCHEMA_VERSION)
    effective = pressure_level in {"high", "critical"}

    try:
        target_emitter(
            module_name="zombie_watchdog_telemetry",
            action=action,
            consumer_id="supervisor.ram_pressure_consumer",
            activation_mechanism="fractalpus.supervisor.zombie_watchdog_telemetry:emit_ram_pressure_telemetry",
            effective=effective,
            before=f"avail_gb:{avail_gb}",
            after=f"pressure:{pressure_level},budget:{budget}",
            receipt_id=receipt_id or f"ram_pressure:{pressure_level}",
        )
    except Exception as exc:  # noqa: BLE001 - telemetry must fail open
        return {
            "emitted": False,
            "error": f"{type(exc).__name__}:{exc}",
            "persisted_path": persisted_path,
            "schema_version": schema_version,
            "pressure_level": pressure_level,
        }

    return {
        "emitted": True,
        "error": None,
        "persisted_path": persisted_path,
        "schema_version": schema_version,
        "pressure_level": pressure_level,
    }


__all__ = [
    "DEFAULT_HEARTBEAT_CRASH_RESCUE_AFTER_S",
    "DEFAULT_HEARTBEAT_STALE_AFTER_S",
    "DEFAULT_WATCHDOG_MAX_TASK_AGE_S",
    "HEARTBEAT_KEYS",
    "HEARTBEAT_STATUS_CRASH_RESCUE",
    "HEARTBEAT_STATUS_HEALTHY",
    "HEARTBEAT_STATUS_INVALID",
    "HEARTBEAT_STATUS_MISSING",
    "HEARTBEAT_STATUS_STALE",
    "LEASE_EXPIRY_KEYS",
    "LEASE_STATUS_ACTIVE",
    "LEASE_STATUS_EXPIRED",
    "LEASE_STATUS_INVALID",
    "LEASE_STATUS_MISSING",
    "RAM_PRESSURE_FILENAME",
    "RAM_PRESSURE_SCHEMA_VERSION",
    "TASK_STATUS_ACTIVE",
    "TASK_STATUS_FINISHED",
    "TASK_STATUS_INVALID",
    "TASK_STATUS_ZOMBIE",
    "WATCHDOG_SCHEMA_VERSION",
    "WatchdogClassification",
    "build_liveness_watchdog_snapshot",
    "build_ram_pressure_telemetry",
    "classify_heartbeat",
    "classify_lease_expiry",
    "classify_zombie_task",
    "emit_ram_pressure_telemetry",
    "emit_watchdog_telemetry",
    "extract_heartbeat_value",
    "extract_lease_expiry_value",
    "write_ram_pressure_telemetry",
]
