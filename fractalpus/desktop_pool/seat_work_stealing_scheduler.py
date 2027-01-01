"""Cross-OS multi-seat work-stealing scheduler.

Pure-stdlib module (Python 3.10+) coordinating work deques across arbitrary
registered seats on Windows, macOS, and Linux. Integrates with
``seat_leak_detector.SeatLeakReport`` to refuse scheduling or stealing work
onto leaked or orphaned seats and to drain queued work back onto healthy seats.

Canon Law 1 compliant: pure scheduling coordination only; zero automation
drivers, bypasses, or invented concurrency caps.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.desktop_pool.seat_leak_detector import (
    SeatLeakReport,
    normalize_os_family,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_task_os_family(raw: str) -> str:
    cleaned = str(raw or "").strip().lower()
    if not cleaned or cleaned == "any":
        return "any"
    return normalize_os_family(cleaned)


class SeatUnavailableError(RuntimeError):
    """Raised when attempting to route or steal work onto an unavailable seat."""


@dataclass(frozen=True)
class SeatWorkItem:
    """Single unit of work scheduled onto a desktop seat deque."""

    task_id: str
    payload: Any = None
    os_family: str = "any"
    priority: int = 0
    enqueued_utc: str = field(default_factory=_utc_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "os_family", _normalize_task_os_family(self.os_family))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)


@dataclass(frozen=True)
class SeatQueueState:
    """Point-in-time state summary for a registered seat."""

    seat_id: str
    os_family: str
    healthy: bool
    leaked: bool
    orphaned: bool
    leak_reason: str
    queue_depth: int
    stolen_in_count: int
    stolen_out_count: int
    refused_count: int
    updated_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)


@dataclass(frozen=True)
class StealEvent:
    """Record of a single task stolen from a donor seat to a thief seat."""

    task_id: str
    donor_seat_id: str
    thief_seat_id: str
    donor_os_family: str
    thief_os_family: str
    donor_remaining_depth: int
    thief_new_depth: int
    timestamp_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)


@dataclass(frozen=True)
class ScheduleDecision:
    """Decision returned by ``SeatWorkStealingScheduler.enqueue``."""

    accepted: bool
    task_id: str
    seat_id: str
    reason: str
    timestamp_utc: str = field(default_factory=_utc_now_iso)
    stolen_events: list[StealEvent] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "accepted": self.accepted,
            "task_id": self.task_id,
            "seat_id": self.seat_id,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
            "stolen_events": [event.to_dict() for event in self.stolen_events],
        }


@dataclass(frozen=True)
class WorkStealingReport:
    """Snapshot report of scheduler seats, queues, and work-stealing telemetry."""

    generated_utc: str
    total_seats: int
    healthy_seat_ids: list[str]
    leaked_seat_ids: list[str]
    orphaned_seat_ids: list[str]
    total_queued: int
    stolen_count: int
    drained_count: int
    refused_count: int
    steal_history: list[StealEvent]
    seat_states: dict[str, SeatQueueState]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "generated_utc": self.generated_utc,
            "total_seats": self.total_seats,
            "healthy_seat_ids": list(self.healthy_seat_ids),
            "leaked_seat_ids": list(self.leaked_seat_ids),
            "orphaned_seat_ids": list(self.orphaned_seat_ids),
            "total_queued": self.total_queued,
            "stolen_count": self.stolen_count,
            "drained_count": self.drained_count,
            "refused_count": self.refused_count,
            "steal_history": [event.to_dict() for event in self.steal_history],
            "seat_states": {
                seat_id: state.to_dict()
                for seat_id, state in self.seat_states.items()
            },
        }

    def to_json(self, indent: int = 2) -> str:
        """Serialize the report to formatted JSON."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)


@dataclass
class _SeatRecord:
    seat_id: str
    os_family: str
    queue: deque[SeatWorkItem] = field(default_factory=deque)
    leaked: bool = False
    orphaned: bool = False
    leak_reason: str = ""
    stolen_in_count: int = 0
    stolen_out_count: int = 0
    refused_count: int = 0
    updated_utc: str = field(default_factory=_utc_now_iso)

    @property
    def healthy(self) -> bool:
        return not self.leaked and not self.orphaned

    def to_state(self) -> SeatQueueState:
        return SeatQueueState(
            seat_id=self.seat_id,
            os_family=self.os_family,
            healthy=self.healthy,
            leaked=self.leaked,
            orphaned=self.orphaned,
            leak_reason=self.leak_reason,
            queue_depth=len(self.queue),
            stolen_in_count=self.stolen_in_count,
            stolen_out_count=self.stolen_out_count,
            refused_count=self.refused_count,
            updated_utc=self.updated_utc,
        )


def _coerce_work_item(
    task: SeatWorkItem | Mapping[str, Any] | str,
    *,
    default_os_family: str = "any",
) -> SeatWorkItem:
    if isinstance(task, SeatWorkItem):
        return task
    if isinstance(task, str):
        return SeatWorkItem(task_id=task, os_family=default_os_family)
    if isinstance(task, Mapping):
        task_id = str(task.get("task_id", "")).strip()
        if not task_id:
            raise ValueError("Task mapping must contain a non-empty 'task_id'")
        raw_meta = task.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        return SeatWorkItem(
            task_id=task_id,
            payload=task.get("payload"),
            os_family=str(task.get("os_family", default_os_family)),
            priority=int(task.get("priority", 0)),
            enqueued_utc=str(task.get("enqueued_utc") or _utc_now_iso()),
            metadata=metadata,
        )
    raise TypeError(f"Expected SeatWorkItem, mapping, or str, got {type(task).__name__}")


class SeatWorkStealingScheduler:
    """Work-stealing scheduler managing per-seat deques with leak refusal."""

    def __init__(self) -> None:
        self._seats: dict[str, _SeatRecord] = {}
        self._steal_history: list[StealEvent] = []
        self._stolen_count: int = 0
        self._drained_count: int = 0
        self._refused_count: int = 0

    @property
    def stolen_count(self) -> int:
        """Total number of tasks stolen across seats."""
        return self._stolen_count

    @property
    def drained_count(self) -> int:
        """Total number of tasks drained off unavailable seats."""
        return self._drained_count

    @property
    def refused_count(self) -> int:
        """Total number of scheduling/steal refusals due to leaked/orphaned seats."""
        return self._refused_count

    @property
    def steal_history(self) -> list[StealEvent]:
        """Copy of the chronological work-stealing event history."""
        return list(self._steal_history)

    def _require_seat(self, seat_id: str) -> _SeatRecord:
        if seat_id not in self._seats:
            raise KeyError(f"Unknown seat_id: {seat_id}")
        return self._seats[seat_id]

    def _healthy_records(self, *, preferred_os: str = "any") -> list[_SeatRecord]:
        healthy = [rec for rec in self._seats.values() if rec.healthy]
        if preferred_os not in ("", "any", "unknown"):
            matching = [rec for rec in healthy if rec.os_family == preferred_os]
            if matching:
                return matching
        return healthy

    def register_seat(
        self,
        seat_id: str,
        os_family: str = "unknown",
        *,
        leaked: bool = False,
        orphaned: bool = False,
        leak_reason: str = "",
    ) -> SeatQueueState:
        """Register a seat or update its normalized OS family and health flags."""
        cleaned_id = str(seat_id).strip()
        if not cleaned_id:
            raise ValueError("seat_id must be non-empty")
        normalized_os = normalize_os_family(os_family)
        now = _utc_now_iso()
        if cleaned_id in self._seats:
            rec = self._seats[cleaned_id]
            rec.os_family = normalized_os
            rec.leaked = bool(leaked)
            rec.orphaned = bool(orphaned)
            rec.leak_reason = str(leak_reason)
            rec.updated_utc = now
        else:
            rec = _SeatRecord(
                seat_id=cleaned_id,
                os_family=normalized_os,
                leaked=bool(leaked),
                orphaned=bool(orphaned),
                leak_reason=str(leak_reason),
                updated_utc=now,
            )
            self._seats[cleaned_id] = rec
        return rec.to_state()

    def unregister_seat(
        self,
        seat_id: str,
        *,
        drain_to_healthy: bool = True,
    ) -> list[StealEvent]:
        """Remove a seat from the scheduler, optionally draining queued work first."""
        rec = self._require_seat(seat_id)
        events: list[StealEvent] = []
        if drain_to_healthy and rec.queue:
            events = self.drain_seat(seat_id)
        del self._seats[seat_id]
        return events

    def mark_seat_leaked(
        self,
        seat_id: str,
        reason: str = "flagged_leaked",
        *,
        orphaned: bool = False,
        drain_queued: bool = True,
    ) -> list[StealEvent]:
        """Flag a seat as leaked (or orphaned) and optionally drain its queue."""
        rec = self._require_seat(seat_id)
        rec.leaked = True
        rec.orphaned = bool(orphaned)
        rec.leak_reason = str(reason)
        rec.updated_utc = _utc_now_iso()
        if drain_queued and rec.queue:
            return self.drain_seat(seat_id)
        return []

    def mark_seat_healthy(self, seat_id: str) -> SeatQueueState:
        """Clear leak/orphan flags on an existing registered seat."""
        rec = self._require_seat(seat_id)
        rec.leaked = False
        rec.orphaned = False
        rec.leak_reason = ""
        rec.updated_utc = _utc_now_iso()
        return rec.to_state()

    def update_health_from_leak_report(
        self,
        report: SeatLeakReport,
        *,
        drain_queued: bool = True,
    ) -> WorkStealingReport:
        """Apply a ``SeatLeakReport`` to registered seats and drain newly flagged queues."""
        if not isinstance(report, SeatLeakReport):
            raise TypeError(f"Expected SeatLeakReport, got {type(report).__name__}")

        finding_reasons: dict[str, list[str]] = {}
        finding_os: dict[str, str] = {}
        for finding in report.findings:
            finding_reasons.setdefault(finding.seat_id, []).append(finding.detail)
            if finding.os_family:
                finding_os[finding.seat_id] = normalize_os_family(finding.os_family)

        for seat_id in report.orphaned_seat_ids:
            reason = "; ".join(finding_reasons.get(seat_id, [])) or "orphaned_dead_pid"
            if seat_id not in self._seats:
                self.register_seat(
                    seat_id,
                    os_family=finding_os.get(seat_id, "unknown"),
                    leaked=True,
                    orphaned=True,
                    leak_reason=reason,
                )
            else:
                self.mark_seat_leaked(
                    seat_id,
                    reason=reason,
                    orphaned=True,
                    drain_queued=drain_queued,
                )

        for seat_id in report.leaking_seat_ids:
            if seat_id in report.orphaned_seat_ids:
                continue
            reason = "; ".join(finding_reasons.get(seat_id, [])) or "resource_leak_detected"
            if seat_id not in self._seats:
                self.register_seat(
                    seat_id,
                    os_family=finding_os.get(seat_id, "unknown"),
                    leaked=True,
                    orphaned=False,
                    leak_reason=reason,
                )
            else:
                self.mark_seat_leaked(
                    seat_id,
                    reason=reason,
                    orphaned=False,
                    drain_queued=drain_queued,
                )

        for seat_id in report.healthy_seat_ids:
            if seat_id in self._seats:
                self.mark_seat_healthy(seat_id)

        return self.report()

    def _pick_least_loaded(
        self,
        candidates: list[_SeatRecord],
        *,
        exclude_seat_id: str | None = None,
    ) -> _SeatRecord | None:
        eligible = [
            rec
            for rec in candidates
            if rec.healthy and rec.seat_id != exclude_seat_id
        ]
        if not eligible:
            return None
        return min(eligible, key=lambda rec: (len(rec.queue), rec.seat_id))

    def _record_steal(
        self,
        item: SeatWorkItem,
        donor: _SeatRecord,
        thief: _SeatRecord,
        *,
        is_drain: bool = False,
    ) -> StealEvent:
        now = _utc_now_iso()
        thief.queue.append(item)
        donor.stolen_out_count += 1
        thief.stolen_in_count += 1
        donor.updated_utc = now
        thief.updated_utc = now
        self._stolen_count += 1
        if is_drain:
            self._drained_count += 1
        event = StealEvent(
            task_id=item.task_id,
            donor_seat_id=donor.seat_id,
            thief_seat_id=thief.seat_id,
            donor_os_family=donor.os_family,
            thief_os_family=thief.os_family,
            donor_remaining_depth=len(donor.queue),
            thief_new_depth=len(thief.queue),
            timestamp_utc=now,
        )
        self._steal_history.append(event)
        return event

    def drain_seat(self, seat_id: str) -> list[StealEvent]:
        """Drain queued work off ``seat_id`` onto healthy seats without losing tasks."""
        donor = self._require_seat(seat_id)
        if not donor.queue:
            return []
        targets = [
            rec
            for rec in self._seats.values()
            if rec.healthy and rec.seat_id != seat_id
        ]
        if not targets:
            self._refused_count += 1
            donor.refused_count += 1
            raise SeatUnavailableError(
                f"Cannot drain {len(donor.queue)} queued task(s) from seat {seat_id}: "
                "no healthy target seats available"
            )
        events: list[StealEvent] = []
        while donor.queue:
            target = self._pick_least_loaded(targets, exclude_seat_id=seat_id)
            if target is None:
                break
            item = donor.queue.popleft()
            events.append(self._record_steal(item, donor, target, is_drain=True))
        return events

    def enqueue(
        self,
        task: SeatWorkItem | Mapping[str, Any] | str,
        seat_id: str | None = None,
        *,
        auto_rebalance: bool = True,
        os_family: str = "any",
    ) -> ScheduleDecision:
        """Enqueue a task onto an explicit healthy seat or the least-loaded healthy seat."""
        item = _coerce_work_item(task, default_os_family=os_family)
        now = _utc_now_iso()

        if seat_id is not None:
            rec = self._require_seat(seat_id)
            if not rec.healthy:
                rec.refused_count += 1
                self._refused_count += 1
                state_label = "orphaned" if rec.orphaned else "leaked"
                raise SeatUnavailableError(
                    f"Refusing to schedule task {item.task_id} onto {state_label} "
                    f"seat {seat_id}: {rec.leak_reason}"
                )
            target = rec
            reason = f"enqueued_explicit:{seat_id}"
        else:
            candidates = self._healthy_records(preferred_os=item.os_family)
            target = self._pick_least_loaded(candidates)
            if target is None:
                self._refused_count += 1
                raise SeatUnavailableError(
                    f"Refusing to schedule task {item.task_id}: "
                    "no healthy seat available"
                )
            reason = f"enqueued_least_loaded:{target.seat_id}"

        target.queue.append(item)
        target.updated_utc = now

        stolen_events: list[StealEvent] = []
        if auto_rebalance:
            stolen_events = self.rebalance()

        return ScheduleDecision(
            accepted=True,
            task_id=item.task_id,
            seat_id=target.seat_id,
            reason=reason,
            timestamp_utc=now,
            stolen_events=stolen_events,
        )

    def steal_for(self, seat_id: str) -> StealEvent | None:
        """Steal a single tail task from the busiest healthy donor for ``seat_id``."""
        thief = self._require_seat(seat_id)
        if not thief.healthy:
            thief.refused_count += 1
            self._refused_count += 1
            state_label = "orphaned" if thief.orphaned else "leaked"
            raise SeatUnavailableError(
                f"Refusing to steal work onto {state_label} "
                f"seat {seat_id}: {thief.leak_reason}"
            )
        donors = [
            rec
            for rec in self._seats.values()
            if rec.healthy
            and rec.seat_id != seat_id
            and len(rec.queue) - len(thief.queue) >= 2
        ]
        if not donors:
            return None
        donor = max(donors, key=lambda rec: (len(rec.queue), rec.seat_id))
        item = donor.queue.pop()
        return self._record_steal(item, donor, thief)

    def rebalance(self) -> list[StealEvent]:
        """Balance queues across healthy seats by stealing tail tasks from busiest donors."""
        events: list[StealEvent] = []
        while True:
            healthy = [rec for rec in self._seats.values() if rec.healthy]
            if len(healthy) < 2:
                break
            busiest = max(healthy, key=lambda rec: (len(rec.queue), rec.seat_id))
            idlest = min(healthy, key=lambda rec: (len(rec.queue), rec.seat_id))
            if busiest.seat_id == idlest.seat_id:
                break
            if len(busiest.queue) - len(idlest.queue) < 2:
                break
            item = busiest.queue.pop()
            events.append(self._record_steal(item, busiest, idlest))
        return events

    def pop_next(
        self,
        seat_id: str,
        *,
        auto_steal: bool = True,
    ) -> SeatWorkItem | None:
        """Pop the next FIFO task for ``seat_id``, optionally stealing if idle."""
        rec = self._require_seat(seat_id)
        if not rec.healthy:
            rec.refused_count += 1
            self._refused_count += 1
            state_label = "orphaned" if rec.orphaned else "leaked"
            raise SeatUnavailableError(
                f"Refusing to pop work from {state_label} "
                f"seat {seat_id}: {rec.leak_reason}"
            )
        if not rec.queue and auto_steal:
            self.steal_for(seat_id)
        if not rec.queue:
            return None
        rec.updated_utc = _utc_now_iso()
        return rec.queue.popleft()

    def get_seat_queue(self, seat_id: str) -> list[SeatWorkItem]:
        """Return a snapshot list of items currently queued on ``seat_id``."""
        return list(self._require_seat(seat_id).queue)

    def get_seat_state(self, seat_id: str) -> SeatQueueState:
        """Return the current ``SeatQueueState`` for ``seat_id``."""
        return self._require_seat(seat_id).to_state()

    def report(self) -> WorkStealingReport:
        """Return a full snapshot report of all seats and work-stealing counters."""
        healthy_ids: list[str] = []
        leaked_ids: list[str] = []
        orphaned_ids: list[str] = []
        seat_states: dict[str, SeatQueueState] = {}
        total_queued = 0

        for seat_id in sorted(self._seats):
            rec = self._seats[seat_id]
            state = rec.to_state()
            seat_states[seat_id] = state
            total_queued += state.queue_depth
            if rec.orphaned:
                orphaned_ids.append(seat_id)
            elif rec.leaked:
                leaked_ids.append(seat_id)
            else:
                healthy_ids.append(seat_id)

        return WorkStealingReport(
            generated_utc=_utc_now_iso(),
            total_seats=len(self._seats),
            healthy_seat_ids=healthy_ids,
            leaked_seat_ids=leaked_ids,
            orphaned_seat_ids=orphaned_ids,
            total_queued=total_queued,
            stolen_count=self._stolen_count,
            drained_count=self._drained_count,
            refused_count=self._refused_count,
            steal_history=list(self._steal_history),
            seat_states=seat_states,
        )
