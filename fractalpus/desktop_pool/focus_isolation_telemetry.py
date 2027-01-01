"""Thread-safe Desktop-1 focus-isolation telemetry for virtual desktop seats.

Tracks foreground isolation invariants across concurrent virtual desktop seats
(Desktops 2..N) and fails closed on any Desktop-1/primary/default focus steal,
cross-seat desktop bleed, stale/mismatched epoch, invalid lease token, missing
foreground identity, unknown lease, or non-live lease observation.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

FIRST_ISOLATED_DESKTOP_INDEX = 2

__all__ = [
    "FocusIsolationReceipt",
    "FocusIsolationTelemetry",
    "FocusObservationResult",
    "FocusViolation",
]

_FORBIDDEN_HDESK_TOKENS = frozenset(
    {
        "1",
        "0",
        "default",
        "desktop-1",
        "desktop_1",
        "desktop1",
        "hdesk://default",
        "hdesk://desktop-1",
        "hdesk://desktop_1",
        "hdesk://desktop1",
        "winsta0/default",
        "primary",
    }
)
_FORBIDDEN_SUFFIXES = ("/default", "/desktop-1", "/desktop_1", "/desktop1", "/primary")
_HDESK_INDEX_RE = re.compile(r"^hdesk://desktop-(\d+)$", re.IGNORECASE)


def _normalize_slash_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/")


def _normalize_hdesk_uri(raw: str) -> str:
    return _normalize_slash_path(raw).lower()


def _parse_hdesk_index(raw_uri: str) -> int | None:
    norm = _normalize_hdesk_uri(raw_uri)
    match = _HDESK_INDEX_RE.match(norm)
    if match is None:
        return None
    return int(match.group(1))


def _is_forbidden_hdesk_uri(raw_uri: str) -> bool:
    norm = _normalize_hdesk_uri(raw_uri)
    if not norm or norm in _FORBIDDEN_HDESK_TOKENS:
        return True
    match = _HDESK_INDEX_RE.match(norm)
    if match is not None:
        return int(match.group(1)) < FIRST_ISOLATED_DESKTOP_INDEX
    return norm.endswith(_FORBIDDEN_SUFFIXES)


def _is_desktop_1_index(index: int | None) -> bool:
    return index is not None and index <= 1


@dataclass(frozen=True)
class FocusViolation:
    """Structured record of a single focus-isolation violation."""

    violation_kind: str
    message: str
    desktop_id: str
    seat_id: str | None
    expected_desktop_index: int | None
    observed_desktop_index: int | None
    observed_desktop_uri: str | None
    foreground_window: str | None
    epoch: int | None
    lease_token: str | None
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize this violation to a JSON-compatible dictionary."""
        return {
            "violation_kind": self.violation_kind,
            "message": self.message,
            "desktop_id": self.desktop_id,
            "seat_id": self.seat_id,
            "expected_desktop_index": self.expected_desktop_index,
            "observed_desktop_index": self.observed_desktop_index,
            "observed_desktop_uri": self.observed_desktop_uri,
            "foreground_window": self.foreground_window,
            "epoch": self.epoch,
            "lease_token": self.lease_token,
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True)
class FocusObservationResult:
    """Outcome of recording a foreground focus observation for a seat lease."""

    ok: bool
    violated: bool
    violation_kind: str | None
    reason: str
    desktop_id: str
    seat_id: str | None
    foreground_window: str | None
    observed_desktop_index: int | None
    observed_desktop_uri: str | None
    epoch: int | None
    lease_token: str | None
    timestamp: float
    violation: FocusViolation | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this observation result to a JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "violated": self.violated,
            "violation_kind": self.violation_kind,
            "reason": self.reason,
            "desktop_id": self.desktop_id,
            "seat_id": self.seat_id,
            "foreground_window": self.foreground_window,
            "observed_desktop_index": self.observed_desktop_index,
            "observed_desktop_uri": self.observed_desktop_uri,
            "epoch": self.epoch,
            "lease_token": self.lease_token,
            "timestamp": self.timestamp,
            "violation": None if self.violation is None else self.violation.to_dict(),
        }


@dataclass(frozen=True)
class FocusIsolationReceipt:
    """Immutable receipt summarizing focus-isolation state for one lease."""

    desktop_id: str
    seat_id: str
    desktop_index: int
    hdesk_uri: str
    epoch: int
    lease_token: str
    state: str
    verified_zero_focus_steal: bool
    focus_steal_count: int
    observation_count: int
    violations: tuple[FocusViolation, ...] = field(default_factory=tuple)
    created_at: float = 0.0
    activated_at: float | None = None
    released_at: float | None = None
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dictionary."""
        return {
            "desktop_id": self.desktop_id,
            "seat_id": self.seat_id,
            "desktop_index": self.desktop_index,
            "hdesk_uri": self.hdesk_uri,
            "epoch": self.epoch,
            "lease_token": self.lease_token,
            "state": self.state,
            "verified_zero_focus_steal": self.verified_zero_focus_steal,
            "focus_steal_count": self.focus_steal_count,
            "observation_count": self.observation_count,
            "violations": [v.to_dict() for v in self.violations],
            "created_at": self.created_at,
            "activated_at": self.activated_at,
            "released_at": self.released_at,
            "updated_at": self.updated_at,
        }


@dataclass
class _LeaseRecord:
    desktop_id: str
    seat_id: str
    desktop_index: int
    hdesk_uri: str
    normalized_uri: str
    epoch: int
    lease_token: str
    state: str
    focus_steal_count: int
    observation_count: int
    violations: list[FocusViolation]
    created_at: float
    activated_at: float | None
    released_at: float | None
    updated_at: float

    def to_receipt(self) -> FocusIsolationReceipt:
        return FocusIsolationReceipt(
            desktop_id=self.desktop_id,
            seat_id=self.seat_id,
            desktop_index=self.desktop_index,
            hdesk_uri=self.hdesk_uri,
            epoch=self.epoch,
            lease_token=self.lease_token,
            state=self.state,
            verified_zero_focus_steal=(
                self.focus_steal_count == 0 and self.state != "failed"
            ),
            focus_steal_count=self.focus_steal_count,
            observation_count=self.observation_count,
            violations=tuple(self.violations),
            created_at=self.created_at,
            activated_at=self.activated_at,
            released_at=self.released_at,
            updated_at=self.updated_at,
        )


class FocusIsolationTelemetry:
    """Thread-safe tracker of Desktop-1 foreground isolation invariants."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._leases: dict[str, _LeaseRecord] = {}

    def register_lease(
        self,
        *,
        desktop_id: str,
        seat_id: str,
        desktop_index: int,
        hdesk_uri: str,
        epoch: int,
        lease_token: str,
    ) -> FocusIsolationReceipt:
        """Register a newly bound virtual desktop lease."""
        now = float(self._clock())
        norm_uri = _normalize_hdesk_uri(hdesk_uri)
        violations: list[FocusViolation] = []
        state = "bound"
        steal_count = 0

        if _is_desktop_1_index(desktop_index) or _is_forbidden_hdesk_uri(hdesk_uri):
            state = "failed"
            steal_count = 1
            violations.append(
                FocusViolation(
                    violation_kind="desktop_1_focus_steal",
                    message=(
                        f"Lease registered on forbidden desktop index={desktop_index} "
                        f"uri={hdesk_uri!r}"
                    ),
                    desktop_id=desktop_id,
                    seat_id=seat_id,
                    expected_desktop_index=desktop_index,
                    observed_desktop_index=desktop_index,
                    observed_desktop_uri=hdesk_uri,
                    foreground_window=None,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=now,
                )
            )

        record = _LeaseRecord(
            desktop_id=desktop_id,
            seat_id=seat_id,
            desktop_index=desktop_index,
            hdesk_uri=hdesk_uri,
            normalized_uri=norm_uri,
            epoch=epoch,
            lease_token=lease_token,
            state=state,
            focus_steal_count=steal_count,
            observation_count=0,
            violations=violations,
            created_at=now,
            activated_at=None,
            released_at=None,
            updated_at=now,
        )
        with self._lock:
            self._leases[desktop_id] = record
            return record.to_receipt()

    def _record_violation_locked(
        self,
        record: _LeaseRecord,
        *,
        violation_kind: str,
        message: str,
        foreground_window: str | None,
        observed_desktop_index: int | None,
        observed_desktop_uri: str | None,
        epoch: int | None,
        lease_token: str | None,
        timestamp: float,
    ) -> FocusObservationResult:
        violation = FocusViolation(
            violation_kind=violation_kind,
            message=message,
            desktop_id=record.desktop_id,
            seat_id=record.seat_id,
            expected_desktop_index=record.desktop_index,
            observed_desktop_index=observed_desktop_index,
            observed_desktop_uri=observed_desktop_uri,
            foreground_window=foreground_window,
            epoch=epoch,
            lease_token=lease_token,
            timestamp=timestamp,
        )
        record.violations.append(violation)
        record.focus_steal_count += 1
        record.state = "failed"
        record.updated_at = timestamp
        return FocusObservationResult(
            ok=False,
            violated=True,
            violation_kind=violation_kind,
            reason=message,
            desktop_id=record.desktop_id,
            seat_id=record.seat_id,
            foreground_window=foreground_window,
            observed_desktop_index=observed_desktop_index,
            observed_desktop_uri=observed_desktop_uri,
            epoch=epoch,
            lease_token=lease_token,
            timestamp=timestamp,
            violation=violation,
        )

    def mark_active(
        self,
        desktop_id: str,
        *,
        epoch: int | None = None,
        lease_token: str | None = None,
        foreground_window: str | None = None,
        foreground_desktop_index: int | None = None,
        foreground_desktop_uri: str | None = None,
    ) -> FocusIsolationReceipt:
        """Transition a registered lease to ``active`` and optionally record focus."""
        now = float(self._clock())
        with self._lock:
            record = self._leases.get(desktop_id)
            if record is None:
                raise ValueError(f"Unknown desktop_id for focus telemetry: {desktop_id}")
            if epoch is not None and record.epoch != epoch:
                self._record_violation_locked(
                    record,
                    violation_kind="epoch_mismatch",
                    message=(
                        f"Epoch mismatch activating {desktop_id}: "
                        f"expected {record.epoch}, got {epoch}"
                    ),
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=now,
                )
                return record.to_receipt()
            if lease_token is not None and record.lease_token != lease_token:
                self._record_violation_locked(
                    record,
                    violation_kind="invalid_lease_token",
                    message=f"Invalid lease_token activating {desktop_id}",
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=now,
                )
                return record.to_receipt()

            if record.state == "bound":
                record.state = "active"
                record.activated_at = now
                record.updated_at = now

            if (
                foreground_window is not None
                or foreground_desktop_index is not None
                or foreground_desktop_uri is not None
            ):
                self.record_observation(
                    desktop_id=desktop_id,
                    foreground_window=foreground_window,
                    foreground_desktop_index=foreground_desktop_index,
                    foreground_desktop_uri=foreground_desktop_uri,
                    timestamp=now,
                    epoch=epoch,
                    lease_token=lease_token,
                )
            return record.to_receipt()

    def record_observation(
        self,
        *,
        desktop_id: str,
        foreground_window: str | None,
        foreground_desktop_index: int | None = None,
        foreground_desktop_uri: str | None = None,
        timestamp: float | None = None,
        epoch: int | None = None,
        lease_token: str | None = None,
    ) -> FocusObservationResult:
        """Record a foreground focus observation and fail closed on violations."""
        ts = float(self._clock()) if timestamp is None else float(timestamp)
        with self._lock:
            record = self._leases.get(desktop_id)
            if record is None:
                violation = FocusViolation(
                    violation_kind="unknown_lease",
                    message=f"Unknown desktop lease: {desktop_id}",
                    desktop_id=desktop_id,
                    seat_id=None,
                    expected_desktop_index=None,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    foreground_window=foreground_window,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=ts,
                )
                return FocusObservationResult(
                    ok=False,
                    violated=True,
                    violation_kind="unknown_lease",
                    reason=violation.message,
                    desktop_id=desktop_id,
                    seat_id=None,
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=ts,
                    violation=violation,
                )

            if record.state not in {"bound", "active"}:
                return self._record_violation_locked(
                    record,
                    violation_kind="lease_not_live",
                    message=(
                        f"Observation on non-live lease {desktop_id} (state={record.state})"
                    ),
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=ts,
                )

            if epoch is not None and record.epoch != epoch:
                return self._record_violation_locked(
                    record,
                    violation_kind="epoch_mismatch",
                    message=(
                        f"Epoch mismatch for {desktop_id}: "
                        f"expected {record.epoch}, got {epoch}"
                    ),
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=ts,
                )

            if lease_token is not None and record.lease_token != lease_token:
                return self._record_violation_locked(
                    record,
                    violation_kind="invalid_lease_token",
                    message=f"Invalid lease_token for {desktop_id}",
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=ts,
                )

            if foreground_window is None or not str(foreground_window).strip():
                return self._record_violation_locked(
                    record,
                    violation_kind="missing_foreground_identity",
                    message=f"Missing foreground_window for {desktop_id}",
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=ts,
                )

            has_uri = (
                foreground_desktop_uri is not None
                and bool(str(foreground_desktop_uri).strip())
            )
            if foreground_desktop_index is None and not has_uri:
                return self._record_violation_locked(
                    record,
                    violation_kind="missing_foreground_identity",
                    message=f"Missing foreground desktop identity for {desktop_id}",
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=ts,
                )

            if _is_desktop_1_index(foreground_desktop_index) or (
                has_uri and _is_forbidden_hdesk_uri(str(foreground_desktop_uri))
            ):
                return self._record_violation_locked(
                    record,
                    violation_kind="desktop_1_focus_steal",
                    message=(
                        f"Desktop-1/primary/default focus steal detected on {desktop_id}: "
                        f"index={foreground_desktop_index} uri={foreground_desktop_uri!r}"
                    ),
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=ts,
                )

            if (
                foreground_desktop_index is not None
                and foreground_desktop_index != record.desktop_index
            ):
                return self._record_violation_locked(
                    record,
                    violation_kind="cross_seat_desktop_bleed",
                    message=(
                        f"Cross-seat desktop bleed on {desktop_id}: "
                        f"expected index {record.desktop_index}, got {foreground_desktop_index}"
                    ),
                    foreground_window=foreground_window,
                    observed_desktop_index=foreground_desktop_index,
                    observed_desktop_uri=foreground_desktop_uri,
                    epoch=epoch,
                    lease_token=lease_token,
                    timestamp=ts,
                )

            if has_uri:
                norm_obs_uri = _normalize_hdesk_uri(str(foreground_desktop_uri))
                if norm_obs_uri != record.normalized_uri:
                    parsed_index = _parse_hdesk_index(norm_obs_uri)
                    if (
                        parsed_index is not None
                        and parsed_index <= 1
                    ):
                        return self._record_violation_locked(
                            record,
                            violation_kind="desktop_1_focus_steal",
                            message=(
                                f"Desktop-1/primary/default focus steal detected on {desktop_id}: "
                                f"uri={foreground_desktop_uri!r}"
                            ),
                            foreground_window=foreground_window,
                            observed_desktop_index=foreground_desktop_index,
                            observed_desktop_uri=foreground_desktop_uri,
                            epoch=epoch,
                            lease_token=lease_token,
                            timestamp=ts,
                        )
                    return self._record_violation_locked(
                        record,
                        violation_kind="cross_seat_desktop_bleed",
                        message=(
                            f"Cross-seat desktop bleed on {desktop_id}: "
                            f"expected uri {record.hdesk_uri!r}, got {foreground_desktop_uri!r}"
                        ),
                        foreground_window=foreground_window,
                        observed_desktop_index=foreground_desktop_index,
                        observed_desktop_uri=foreground_desktop_uri,
                        epoch=epoch,
                        lease_token=lease_token,
                        timestamp=ts,
                    )

            record.observation_count += 1
            record.updated_at = ts
            return FocusObservationResult(
                ok=True,
                violated=False,
                violation_kind=None,
                reason="isolated",
                desktop_id=record.desktop_id,
                seat_id=record.seat_id,
                foreground_window=foreground_window,
                observed_desktop_index=foreground_desktop_index,
                observed_desktop_uri=foreground_desktop_uri,
                epoch=record.epoch if epoch is None else epoch,
                lease_token=record.lease_token if lease_token is None else lease_token,
                timestamp=ts,
                violation=None,
            )

    def finalize_lease(
        self,
        desktop_id: str,
        *,
        final_state: str = "released",
    ) -> FocusIsolationReceipt:
        """Finalize a lease as ``released`` (unless already ``failed``)."""
        now = float(self._clock())
        with self._lock:
            record = self._leases.get(desktop_id)
            if record is None:
                raise ValueError(f"Unknown desktop_id for focus telemetry: {desktop_id}")
            if record.state != "failed":
                record.state = final_state
            record.released_at = now
            record.updated_at = now
            return record.to_receipt()

    def get_receipt(self, desktop_id: str) -> FocusIsolationReceipt | None:
        """Return the receipt for ``desktop_id``, if registered."""
        with self._lock:
            record = self._leases.get(desktop_id)
            return None if record is None else record.to_receipt()

    def summary(self) -> dict[str, Any]:
        """Return an aggregate JSON-serializable summary across all leases."""
        with self._lock:
            receipts = [record.to_receipt() for record in self._leases.values()]
        live = sum(1 for r in receipts if r.state in {"bound", "active"})
        released = sum(1 for r in receipts if r.state == "released")
        failed = sum(1 for r in receipts if r.state == "failed")
        total_observations = sum(r.observation_count for r in receipts)
        total_focus_steals = sum(r.focus_steal_count for r in receipts)
        return {
            "total_leases": len(receipts),
            "live_leases": live,
            "released_leases": released,
            "failed_leases": failed,
            "total_observations": total_observations,
            "total_focus_steals": total_focus_steals,
            "verified_zero_focus_steal": (total_focus_steals == 0 and failed == 0),
            "leases": [r.to_dict() for r in receipts],
        }
