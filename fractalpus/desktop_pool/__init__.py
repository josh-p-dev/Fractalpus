"""Fractalpus Desktop Pool — Disjoint Virtual Desktop & Chrome-Profile Seat Coordination."""

from __future__ import annotations

from fractalpus.desktop_pool.seat_scheduler import (
    DESKTOP_1_FORBIDDEN_INDEX,
    FIRST_ISOLATED_DESKTOP_INDEX,
    PoolSnapshot,
    SeatAcquireResult,
    SeatLease,
    SeatPoolScheduler,
)

__all__ = [
    "DESKTOP_1_FORBIDDEN_INDEX",
    "FIRST_ISOLATED_DESKTOP_INDEX",
    "PoolSnapshot",
    "SeatAcquireResult",
    "SeatLease",
    "SeatPoolScheduler",
]
