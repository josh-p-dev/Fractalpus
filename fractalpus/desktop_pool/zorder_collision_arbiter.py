"""Real-time multi-seat focus and z-order collision arbiter.

Pure Python 3.11+ stdlib plus ``fractalpus.fs_atomic`` for atomic receipt
persistence. Zero third-party dependencies and zero invented concurrency or
seat caps.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "DEFAULT_DESKTOP_1_ID",
    "ArbitrationVerdict",
    "FocusContentionEvent",
    "SeatWindowState",
    "WindowBounds",
    "ZOrderCollision",
    "ZOrderCollisionArbiter",
]

DEFAULT_DESKTOP_1_ID: str = "desktop-1"


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


@dataclass(frozen=True)
class WindowBounds:
    """Axis-aligned window rectangle in virtual desktop coordinates."""

    x: float
    y: float
    width: float
    height: float

    def __post_init__(self) -> None:
        for field_name in ("x", "y", "width", "height"):
            val = getattr(self, field_name)
            if not _is_finite_number(val):
                raise ValueError(f"{field_name} must be a finite number, got {val!r}")

    @property
    def right(self) -> float:
        return float(self.x) + max(0.0, float(self.width))

    @property
    def bottom(self) -> float:
        return float(self.y) + max(0.0, float(self.height))

    @property
    def area(self) -> float:
        if float(self.width) <= 0.0 or float(self.height) <= 0.0:
            return 0.0
        return float(self.width) * float(self.height)

    def is_empty(self) -> bool:
        return float(self.width) <= 0.0 or float(self.height) <= 0.0

    def intersection_area(self, other: WindowBounds) -> float:
        """Compute exact overlapping rectangle area with ``other``."""
        if self.is_empty() or other.is_empty():
            return 0.0
        overlap_w = min(self.right, other.right) - max(float(self.x), float(other.x))
        overlap_h = min(self.bottom, other.bottom) - max(float(self.y), float(other.y))
        if overlap_w <= 0.0 or overlap_h <= 0.0:
            return 0.0
        return overlap_w * overlap_h

    def to_dict(self) -> dict[str, float]:
        return {
            "x": float(self.x),
            "y": float(self.y),
            "width": float(self.width),
            "height": float(self.height),
        }


@dataclass(frozen=True)
class SeatWindowState:
    """Tracked geometry, visibility, focus, and z-order state for a seat window."""

    seat_id: str
    window_id: str
    bounds: WindowBounds
    z_index: int = 0
    desktop_id: str = DEFAULT_DESKTOP_1_ID
    visible: bool = True
    minimized: bool = False
    has_foreground: bool = False
    title: str = ""
    updated_at_ms: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.seat_id, str) or not self.seat_id.strip():
            raise ValueError(f"seat_id must be a non-empty string, got {self.seat_id!r}")
        if not isinstance(self.window_id, str) or not self.window_id.strip():
            raise ValueError(f"window_id must be a non-empty string, got {self.window_id!r}")
        if not isinstance(self.desktop_id, str) or not self.desktop_id.strip():
            raise ValueError(f"desktop_id must be a non-empty string, got {self.desktop_id!r}")
        if isinstance(self.z_index, bool) or not isinstance(self.z_index, int):
            raise TypeError(f"z_index must be an int, got {self.z_index!r}")

    def is_active(self) -> bool:
        """Return True when the window is visible, not minimized, and has positive area."""
        return self.visible and not self.minimized and not self.bounds.is_empty()

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "window_id": self.window_id,
            "bounds": self.bounds.to_dict(),
            "z_index": self.z_index,
            "desktop_id": self.desktop_id,
            "visible": self.visible,
            "minimized": self.minimized,
            "has_foreground": self.has_foreground,
            "title": self.title,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True)
class ZOrderCollision:
    """Pairwise window overlap between two active seats on the same desktop."""

    target_seat_id: str
    other_seat_id: str
    desktop_id: str
    occluder_seat_id: str
    occluded_seat_id: str
    target_z_index: int
    other_z_index: int
    intersection_area: float
    target_window_id: str
    other_window_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_seat_id": self.target_seat_id,
            "other_seat_id": self.other_seat_id,
            "desktop_id": self.desktop_id,
            "occluder_seat_id": self.occluder_seat_id,
            "occluded_seat_id": self.occluded_seat_id,
            "target_z_index": self.target_z_index,
            "other_z_index": self.other_z_index,
            "intersection_area": self.intersection_area,
            "target_window_id": self.target_window_id,
            "other_window_id": self.other_window_id,
        }


@dataclass(frozen=True)
class FocusContentionEvent:
    """Desktop-1 foreground focus contention blocking hardware input dispatch."""

    desktop_id: str
    target_seat_id: str
    foreground_owner: str | None
    contention_type: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "desktop_id": self.desktop_id,
            "target_seat_id": self.target_seat_id,
            "foreground_owner": self.foreground_owner,
            "contention_type": self.contention_type,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ArbitrationVerdict:
    """Structured pre-dispatch arbitration verdict for a desktop-pool seat."""

    allowed: bool
    action: str
    seat_id: str
    desktop_id: str
    timestamp_ms: float
    collisions: tuple[ZOrderCollision, ...]
    foreground_contention: FocusContentionEvent | None
    reason: str
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "action": self.action,
            "seat_id": self.seat_id,
            "desktop_id": self.desktop_id,
            "timestamp_ms": self.timestamp_ms,
            "collisions": [c.to_dict() for c in self.collisions],
            "foreground_contention": (
                self.foreground_contention.to_dict()
                if self.foreground_contention is not None
                else None
            ),
            "reason": self.reason,
            "receipt_path": self.receipt_path,
        }


class ZOrderCollisionArbiter:
    """Thread-safe arbiter for multi-seat window z-order and Desktop-1 focus contention."""

    def __init__(
        self,
        *,
        desktop_1_id: str = DEFAULT_DESKTOP_1_ID,
        clock_ms: Callable[[], float] | None = None,
    ) -> None:
        if not isinstance(desktop_1_id, str) or not desktop_1_id.strip():
            raise ValueError(f"desktop_1_id must be a non-empty string, got {desktop_1_id!r}")
        self._desktop_1_id = desktop_1_id.strip()
        self._clock_ms = clock_ms if clock_ms is not None else (lambda: time.time() * 1000.0)
        self._lock = threading.RLock()
        self._windows: dict[str, SeatWindowState] = {}
        self._foreground_owners: dict[str, str | None] = {}
        self._verdicts: list[ArbitrationVerdict] = []

    @property
    def desktop_1_id(self) -> str:
        return self._desktop_1_id

    def _now_ms(self) -> float:
        now = float(self._clock_ms())
        if not math.isfinite(now):
            raise ValueError("clock_ms returned non-finite timestamp")
        return now

    def register_window(self, state: SeatWindowState) -> SeatWindowState:
        """Register or replace a seat's window state."""
        clean_state = (
            state
            if state.updated_at_ms is not None
            else replace(state, updated_at_ms=self._now_ms())
        )
        with self._lock:
            self._windows[clean_state.seat_id] = clean_state
            if clean_state.has_foreground:
                self._foreground_owners[clean_state.desktop_id] = clean_state.seat_id
            return clean_state

    def update_window(self, seat_id: str, **updates: Any) -> SeatWindowState:
        """Update specific fields of an already-registered seat window."""
        clean_seat_id = seat_id.strip()
        with self._lock:
            current = self._windows.get(clean_seat_id)
            if current is None:
                raise KeyError(f"Seat window not registered: {clean_seat_id!r}")
            updates.setdefault("updated_at_ms", self._now_ms())
            updated = replace(current, **updates)
            self._windows[clean_seat_id] = updated
            if updates.get("has_foreground") is True:
                self._foreground_owners[updated.desktop_id] = clean_seat_id
            elif (
                updates.get("has_foreground") is False
                and self._foreground_owners.get(updated.desktop_id) == clean_seat_id
            ):
                self._foreground_owners[updated.desktop_id] = None
            return updated

    def remove_window(self, seat_id: str) -> bool:
        """Remove a seat's window state and clear foreground ownership if held."""
        clean_seat_id = seat_id.strip()
        with self._lock:
            removed = self._windows.pop(clean_seat_id, None)
            if removed is None:
                return False
            if self._foreground_owners.get(removed.desktop_id) == clean_seat_id:
                self._foreground_owners[removed.desktop_id] = None
            return True

    def clear(self) -> None:
        """Clear all tracked window states and foreground ownership records."""
        with self._lock:
            self._windows.clear()
            self._foreground_owners.clear()

    def get_window(self, seat_id: str) -> SeatWindowState | None:
        with self._lock:
            return self._windows.get(seat_id.strip())

    def list_windows(self, desktop_id: str | None = None) -> tuple[SeatWindowState, ...]:
        with self._lock:
            if desktop_id is None:
                return tuple(self._windows.values())
            clean_desktop = desktop_id.strip()
            return tuple(w for w in self._windows.values() if w.desktop_id == clean_desktop)

    def set_foreground_owner(self, desktop_id: str, owner_id: str | None) -> None:
        """Explicitly set the foreground window/seat owner for a desktop."""
        if not isinstance(desktop_id, str) or not desktop_id.strip():
            raise ValueError(f"desktop_id must be a non-empty string, got {desktop_id!r}")
        with self._lock:
            self._foreground_owners[desktop_id.strip()] = owner_id

    def get_foreground_owner(self, desktop_id: str) -> str | None:
        with self._lock:
            return self._foreground_owners.get(desktop_id.strip())

    def detect_collisions(self, seat_id: str) -> tuple[ZOrderCollision, ...]:
        """Detect active overlapping z-order collisions for ``seat_id`` on its desktop."""
        clean_seat_id = seat_id.strip()
        with self._lock:
            target = self._windows.get(clean_seat_id)
            if target is None or not target.is_active():
                return ()
            collisions: list[ZOrderCollision] = []
            for other_id, other in self._windows.items():
                if other_id == clean_seat_id:
                    continue
                if other.desktop_id != target.desktop_id:
                    continue
                if not other.is_active():
                    continue
                area = target.bounds.intersection_area(other.bounds)
                if area <= 0.0:
                    continue
                if (target.z_index, target.seat_id) >= (other.z_index, other.seat_id):
                    occluder, occluded = target.seat_id, other.seat_id
                else:
                    occluder, occluded = other.seat_id, target.seat_id
                collisions.append(
                    ZOrderCollision(
                        target_seat_id=target.seat_id,
                        other_seat_id=other.seat_id,
                        desktop_id=target.desktop_id,
                        occluder_seat_id=occluder,
                        occluded_seat_id=occluded,
                        target_z_index=target.z_index,
                        other_z_index=other.z_index,
                        intersection_area=area,
                        target_window_id=target.window_id,
                        other_window_id=other.window_id,
                    )
                )
            return tuple(collisions)

    def _evaluate_foreground_contention(
        self,
        target: SeatWindowState,
        *,
        foreground_owner: str | None,
    ) -> FocusContentionEvent | None:
        if target.desktop_id != self._desktop_1_id:
            return None

        resolved_owner = (
            foreground_owner
            if foreground_owner is not None
            else self._foreground_owners.get(target.desktop_id)
        )
        if resolved_owner == target.seat_id:
            return None

        if resolved_owner is None:
            if target.has_foreground:
                return None
            return FocusContentionEvent(
                desktop_id=target.desktop_id,
                target_seat_id=target.seat_id,
                foreground_owner=None,
                contention_type="no_foreground_owner",
                reason=f"desktop_1_foreground_not_held_by:{target.seat_id}",
            )

        if resolved_owner in self._windows:
            return FocusContentionEvent(
                desktop_id=target.desktop_id,
                target_seat_id=target.seat_id,
                foreground_owner=resolved_owner,
                contention_type="other_seat_foreground",
                reason=f"other_seat_holds_foreground:{resolved_owner}",
            )

        return FocusContentionEvent(
            desktop_id=target.desktop_id,
            target_seat_id=target.seat_id,
            foreground_owner=resolved_owner,
            contention_type="external_window_foreground",
            reason=f"external_window_holds_foreground:{resolved_owner}",
        )

    def arbitrate_dispatch(
        self,
        seat_id: str,
        *,
        require_foreground: bool = True,
        foreground_owner: str | None = None,
        receipt_path: Path | str | None = None,
        timestamp_ms: float | None = None,
    ) -> ArbitrationVerdict:
        """Arbitrate whether hardware input may safely dispatch to ``seat_id``."""
        clean_seat_id = seat_id.strip()
        ts_ms = self._now_ms() if timestamp_ms is None else float(timestamp_ms)

        with self._lock:
            target = self._windows.get(clean_seat_id)
            if target is None:
                verdict = ArbitrationVerdict(
                    allowed=False,
                    action="defer_unregistered_seat",
                    seat_id=clean_seat_id,
                    desktop_id="",
                    timestamp_ms=ts_ms,
                    collisions=(),
                    foreground_contention=None,
                    reason="seat_window_not_registered",
                    receipt_path=None,
                )
            else:
                collisions = self.detect_collisions(clean_seat_id)
                contention = (
                    self._evaluate_foreground_contention(
                        target,
                        foreground_owner=foreground_owner,
                    )
                    if require_foreground
                    else None
                )
                if contention is not None:
                    allowed = False
                    action = "defer_foreground_contention"
                    reason = contention.reason
                elif collisions:
                    allowed = False
                    action = "defer_collision"
                    reason = f"zorder_collision:{len(collisions)}"
                else:
                    allowed = True
                    action = "allow"
                    reason = "clear"
                verdict = ArbitrationVerdict(
                    allowed=allowed,
                    action=action,
                    seat_id=target.seat_id,
                    desktop_id=target.desktop_id,
                    timestamp_ms=ts_ms,
                    collisions=collisions,
                    foreground_contention=contention,
                    reason=reason,
                    receipt_path=None,
                )

            if receipt_path is not None:
                resolved_path = str(receipt_path)
                verdict = replace(verdict, receipt_path=resolved_path)
                atomic_write_json(receipt_path, verdict.to_dict())

            self._verdicts.append(verdict)
            return verdict

    def recent_verdicts(self, seat_id: str | None = None) -> tuple[ArbitrationVerdict, ...]:
        """Return recorded arbitration verdicts, optionally filtered by ``seat_id``."""
        with self._lock:
            if seat_id is None:
                return tuple(self._verdicts)
            clean_seat_id = seat_id.strip()
            return tuple(v for v in self._verdicts if v.seat_id == clean_seat_id)
