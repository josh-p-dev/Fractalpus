"""Cross-OS desktop seat orphan and monotonic resource-leak detector.

Pure-stdlib module (Python 3.10+) that analyzes arbitrary numbers of seat
health snapshots across Windows, macOS, and Linux to detect:
- orphaned seats whose owning PID exited without releasing the seat, and
- monotonically growing handle, memory, and timer counts on active seats.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

SEAT_LEAK_REPORT_SCHEMA = "SeatLeakReportV1"

_OS_FAMILY_ALIASES: dict[str, str] = {
    "win32": "windows",
    "win": "windows",
    "windows": "windows",
    "nt": "windows",
    "darwin": "macos",
    "osx": "macos",
    "macos": "macos",
    "mac": "macos",
    "linux": "linux",
    "posix": "linux",
    "unix": "linux",
}


def normalize_os_family(raw: str) -> str:
    """Normalize an OS platform identifier to ``windows``, ``macos``, or ``linux``."""
    cleaned = str(raw or "").strip().lower()
    return _OS_FAMILY_ALIASES.get(cleaned, cleaned or "unknown")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _command_hint_for_os(os_family: str, seat_id: str, pid: int, *, orphaned: bool) -> str:
    """Return an OS-appropriate non-destructive inspection/reap command hint."""
    verb = "reap orphaned" if orphaned else "recycle leaking"
    if os_family == "windows":
        return (
            f"Verify seat {seat_id} (PID {pid}) via "
            f"'tasklist /FI \"PID eq {pid}\"' and {verb} seat {seat_id}"
        )
    if os_family == "macos":
        return f"Verify seat {seat_id} (PID {pid}) via 'ps -p {pid}' and {verb} seat {seat_id}"
    return f"Verify seat {seat_id} (PID {pid}) via 'ps -p {pid} -o pid,comm' and {verb} seat {seat_id}"


@dataclass(frozen=True)
class SeatHealthSnapshot:
    """Point-in-time health snapshot for a single desktop seat."""

    seat_id: str
    os_family: str
    pid: int
    handle_count: int
    memory_mb: float
    opened_utc: str
    timer_count: int | None = None
    released: bool = False
    pid_alive: bool | None = None
    observed_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "os_family", normalize_os_family(self.os_family))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)


@dataclass(frozen=True)
class SeatLeakFinding:
    """Single detected orphan or monotonic leak finding for a seat."""

    seat_id: str
    os_family: str
    pid: int
    finding_kind: str
    severity: str
    detail: str
    slope_per_sample: float | None = None
    first_value: float | None = None
    last_value: float | None = None
    sample_count: int = 1
    recommended_action: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)


@dataclass(frozen=True)
class CleanupAction:
    """Actionable cleanup directive for an orphaned or leaking seat."""

    seat_id: str
    os_family: str
    pid: int
    action: str
    reason: str
    priority: str
    command_hint: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)


@dataclass(frozen=True)
class SeatLeakReport:
    """Aggregated cross-OS seat leak and orphan detection report."""

    generated_utc: str
    leaks_detected: bool
    seats_inspected: int
    orphaned_seat_ids: list[str]
    leaking_seat_ids: list[str]
    healthy_seat_ids: list[str]
    findings: list[SeatLeakFinding]
    cleanup_plan: list[CleanupAction]
    schema: str = SEAT_LEAK_REPORT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "schema": self.schema,
            "generated_utc": self.generated_utc,
            "leaks_detected": self.leaks_detected,
            "seats_inspected": self.seats_inspected,
            "orphaned_seat_ids": list(self.orphaned_seat_ids),
            "leaking_seat_ids": list(self.leaking_seat_ids),
            "healthy_seat_ids": list(self.healthy_seat_ids),
            "findings": [item.to_dict() for item in self.findings],
            "cleanup_plan": [item.to_dict() for item in self.cleanup_plan],
        }

    def to_json(self, indent: int = 2) -> str:
        """Serialize the report to formatted JSON."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)


def _coerce_snapshot(raw: SeatHealthSnapshot | Mapping[str, Any]) -> SeatHealthSnapshot:
    if isinstance(raw, SeatHealthSnapshot):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected SeatHealthSnapshot or mapping, got {type(raw).__name__}")
    raw_timer = raw.get("timer_count")
    timer_count: int | None = None if raw_timer is None else int(raw_timer)
    raw_alive = raw.get("pid_alive")
    pid_alive: bool | None = None if raw_alive is None else bool(raw_alive)
    raw_meta = raw.get("metadata")
    metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    return SeatHealthSnapshot(
        seat_id=str(raw.get("seat_id", "")),
        os_family=str(raw.get("os_family", "unknown")),
        pid=int(raw.get("pid", 0)),
        handle_count=int(raw.get("handle_count", 0)),
        memory_mb=float(raw.get("memory_mb", 0.0)),
        opened_utc=str(raw.get("opened_utc", "")),
        timer_count=timer_count,
        released=bool(raw.get("released", False)),
        pid_alive=pid_alive,
        observed_utc=str(raw.get("observed_utc", "")),
        metadata=metadata,
    )


def _sort_snapshots(items: Sequence[tuple[int, SeatHealthSnapshot]]) -> list[SeatHealthSnapshot]:
    """Order snapshots by parsed ``observed_utc`` when present, else insertion order."""
    parsed_entries = [(idx, snap, _parse_iso_utc(snap.observed_utc)) for idx, snap in items]
    if all(dt is not None for _, _, dt in parsed_entries):
        parsed_entries.sort(key=lambda entry: (entry[2], entry[0]))  # type: ignore[arg-type,return-value]
        return [snap for _, snap, _ in parsed_entries]
    return [snap for _, snap in sorted(items, key=lambda pair: pair[0])]


def _check_monotonic_slope(values: Sequence[float], min_samples: int, min_slope: float) -> float | None:
    """Return average slope per sample if series is monotonically non-decreasing with net growth."""
    if len(values) < min_samples or len(values) < 2:
        return None
    has_strict_increase = False
    for idx in range(len(values) - 1):
        if values[idx + 1] < values[idx]:
            return None
        if values[idx + 1] > values[idx]:
            has_strict_increase = True
    if not has_strict_increase or values[-1] <= values[0]:
        return None
    slope = (values[-1] - values[0]) / (len(values) - 1)
    if slope < min_slope:
        return None
    return slope


def _resolve_pid_alive(
    latest: SeatHealthSnapshot,
    pid_liveness_fn: Callable[[int], bool] | None,
) -> bool:
    if latest.pid_alive is not None:
        return bool(latest.pid_alive)
    if latest.pid <= 0:
        return False
    if pid_liveness_fn is not None:
        return bool(pid_liveness_fn(latest.pid))
    return True


def detect_seat_leaks(
    snapshots: Sequence[SeatHealthSnapshot | Mapping[str, Any]],
    *,
    pid_liveness_fn: Callable[[int], bool] | None = None,
    min_samples: int = 3,
    min_handle_slope: float = 1.0,
    min_memory_slope_mb: float = 1.0,
    min_timer_slope: float = 1.0,
) -> SeatLeakReport:
    """Analyze seat health snapshots for orphaned dead PIDs and monotonic leak slopes."""
    grouped: dict[str, list[tuple[int, SeatHealthSnapshot]]] = {}
    for idx, raw in enumerate(snapshots):
        snap = _coerce_snapshot(raw)
        grouped.setdefault(snap.seat_id, []).append((idx, snap))

    orphaned_seat_ids: list[str] = []
    leaking_seat_ids: list[str] = []
    healthy_seat_ids: list[str] = []
    findings: list[SeatLeakFinding] = []
    cleanup_plan: list[CleanupAction] = []

    for seat_id in sorted(grouped):
        series = _sort_snapshots(grouped[seat_id])
        latest = series[-1]

        if latest.released:
            healthy_seat_ids.append(seat_id)
            continue

        if not _resolve_pid_alive(latest, pid_liveness_fn):
            orphaned_seat_ids.append(seat_id)
            action_text = _command_hint_for_os(
                latest.os_family, seat_id, latest.pid, orphaned=True
            )
            findings.append(
                SeatLeakFinding(
                    seat_id=seat_id,
                    os_family=latest.os_family,
                    pid=latest.pid,
                    finding_kind="orphaned_dead_pid",
                    severity="critical",
                    detail=(
                        f"Seat {seat_id} on {latest.os_family} is still held "
                        f"but owning PID {latest.pid} is not alive"
                    ),
                    sample_count=len(series),
                    recommended_action=action_text,
                )
            )
            cleanup_plan.append(
                CleanupAction(
                    seat_id=seat_id,
                    os_family=latest.os_family,
                    pid=latest.pid,
                    action="reap_orphaned_seat",
                    reason=f"Owning PID {latest.pid} exited without releasing seat {seat_id}",
                    priority="immediate",
                    command_hint=action_text,
                )
            )
            continue

        seat_leak_reasons: list[str] = []
        handle_values = [float(s.handle_count) for s in series]
        handle_slope = _check_monotonic_slope(handle_values, min_samples, min_handle_slope)
        if handle_slope is not None:
            reason = (
                f"Monotonic handle_count leak on seat {seat_id} (PID {latest.pid}): "
                f"{handle_values[0]:.0f} -> {handle_values[-1]:.0f} "
                f"(slope={handle_slope:.2f}/sample across {len(handle_values)} samples)"
            )
            seat_leak_reasons.append(f"handle_leak_slope ({handle_slope:.2f}/sample)")
            findings.append(
                SeatLeakFinding(
                    seat_id=seat_id,
                    os_family=latest.os_family,
                    pid=latest.pid,
                    finding_kind="handle_leak_slope",
                    severity="warning",
                    detail=reason,
                    slope_per_sample=handle_slope,
                    first_value=handle_values[0],
                    last_value=handle_values[-1],
                    sample_count=len(handle_values),
                    recommended_action=_command_hint_for_os(
                        latest.os_family, seat_id, latest.pid, orphaned=False
                    ),
                )
            )

        memory_values = [float(s.memory_mb) for s in series]
        memory_slope = _check_monotonic_slope(memory_values, min_samples, min_memory_slope_mb)
        if memory_slope is not None:
            reason = (
                f"Monotonic memory_mb leak on seat {seat_id} (PID {latest.pid}): "
                f"{memory_values[0]:.2f} -> {memory_values[-1]:.2f} MB "
                f"(slope={memory_slope:.2f} MB/sample across {len(memory_values)} samples)"
            )
            seat_leak_reasons.append(f"memory_leak_slope ({memory_slope:.2f} MB/sample)")
            findings.append(
                SeatLeakFinding(
                    seat_id=seat_id,
                    os_family=latest.os_family,
                    pid=latest.pid,
                    finding_kind="memory_leak_slope",
                    severity="warning",
                    detail=reason,
                    slope_per_sample=memory_slope,
                    first_value=memory_values[0],
                    last_value=memory_values[-1],
                    sample_count=len(memory_values),
                    recommended_action=_command_hint_for_os(
                        latest.os_family, seat_id, latest.pid, orphaned=False
                    ),
                )
            )

        timer_values = [float(s.timer_count) for s in series if s.timer_count is not None]
        timer_slope = _check_monotonic_slope(timer_values, min_samples, min_timer_slope)
        if timer_slope is not None:
            reason = (
                f"Monotonic timer_count leak on seat {seat_id} (PID {latest.pid}): "
                f"{timer_values[0]:.0f} -> {timer_values[-1]:.0f} "
                f"(slope={timer_slope:.2f}/sample across {len(timer_values)} samples)"
            )
            seat_leak_reasons.append(f"timer_leak_slope ({timer_slope:.2f}/sample)")
            findings.append(
                SeatLeakFinding(
                    seat_id=seat_id,
                    os_family=latest.os_family,
                    pid=latest.pid,
                    finding_kind="timer_leak_slope",
                    severity="warning",
                    detail=reason,
                    slope_per_sample=timer_slope,
                    first_value=timer_values[0],
                    last_value=timer_values[-1],
                    sample_count=len(timer_values),
                    recommended_action=_command_hint_for_os(
                        latest.os_family, seat_id, latest.pid, orphaned=False
                    ),
                )
            )

        if seat_leak_reasons:
            leaking_seat_ids.append(seat_id)
            cleanup_plan.append(
                CleanupAction(
                    seat_id=seat_id,
                    os_family=latest.os_family,
                    pid=latest.pid,
                    action="recycle_leaking_seat",
                    reason=f"Active leak on seat {seat_id}: " + ", ".join(seat_leak_reasons),
                    priority="scheduled",
                    command_hint=_command_hint_for_os(
                        latest.os_family, seat_id, latest.pid, orphaned=False
                    ),
                )
            )
        else:
            healthy_seat_ids.append(seat_id)

    return SeatLeakReport(
        generated_utc=_utc_now_iso(),
        leaks_detected=bool(findings),
        seats_inspected=len(grouped),
        orphaned_seat_ids=orphaned_seat_ids,
        leaking_seat_ids=leaking_seat_ids,
        healthy_seat_ids=healthy_seat_ids,
        findings=findings,
        cleanup_plan=cleanup_plan,
    )


def build_seat_health_report_from_leases(
    records: Sequence[Any],
    *,
    pid_liveness_fn: Callable[[int], bool] | None = None,
) -> SeatLeakReport:
    """Convert ``SeatLeaseRecord``-like objects or mappings into a ``SeatLeakReport``."""
    snapshots: list[SeatHealthSnapshot] = []
    for rec in records:
        if isinstance(rec, Mapping):
            meta_raw = rec.get("metadata")
            meta = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
            seat_id = str(rec.get("seat_id") or rec.get("lease_id") or "")
            pid = int(rec.get("pid", 0))
            status = str(rec.get("status", ""))
            pid_alive_raw = rec.get("pid_alive")
            pid_alive: bool | None = None if pid_alive_raw is None else bool(pid_alive_raw)
        else:
            meta_raw = getattr(rec, "metadata", None)
            meta = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
            seat_id = str(getattr(rec, "seat_id", "") or getattr(rec, "lease_id", "") or "")
            pid = int(getattr(rec, "pid", 0))
            status = str(getattr(rec, "status", ""))
            pid_alive_raw = getattr(rec, "pid_alive", None)
            pid_alive = None if pid_alive_raw is None else bool(pid_alive_raw)

        released = bool(meta.get("released", False)) or status.lower() == "released"
        raw_timer = meta.get("timer_count")
        timer_count: int | None = None if raw_timer is None else int(raw_timer)
        snapshots.append(
            SeatHealthSnapshot(
                seat_id=seat_id,
                os_family=str(meta.get("os_family", "unknown")),
                pid=pid,
                handle_count=int(meta.get("handle_count", 0)),
                memory_mb=float(meta.get("memory_mb", 0.0)),
                opened_utc=str(meta.get("opened_utc", "")),
                timer_count=timer_count,
                released=released,
                pid_alive=pid_alive,
                observed_utc=str(meta.get("observed_utc", "")),
                metadata=meta,
            )
        )
    return detect_seat_leaks(snapshots, pid_liveness_fn=pid_liveness_fn)


def apply_leak_report_to_scheduler(
    report: SeatLeakReport,
    scheduler: Any,
    *,
    drain_queued: bool = True,
) -> Any:
    """Apply a ``SeatLeakReport`` to a ``SeatWorkStealingScheduler``.

    Imports ``seat_work_stealing_scheduler`` inside the function body to avoid
    circular top-level imports while maintaining real runtime wiring.
    """
    from fractalpus.desktop_pool.seat_work_stealing_scheduler import (
        SeatWorkStealingScheduler,
    )

    if not isinstance(scheduler, SeatWorkStealingScheduler):
        raise TypeError(
            f"Expected SeatWorkStealingScheduler, got {type(scheduler).__name__}"
        )
    return scheduler.update_health_from_leak_report(report, drain_queued=drain_queued)

