"""Canon Law 1 seat boundary & window-ownership guard verifier.

Pure Python stdlib module that verifies every OS hardware action targets a
window owned by the leased virtual-desktop seat, failing closed on cross-seat,
cross-desktop, Desktop-1, or missing/invalid window-ID boundary violations.

Persisted receipts use ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

REASON_OK = "OK"
REASON_DESKTOP_1_VIOLATION = "SEAT_BOUNDARY_DESKTOP_1_VIOLATION"
REASON_CROSS_SEAT_VIOLATION = "SEAT_BOUNDARY_CROSS_SEAT_VIOLATION"
REASON_CROSS_DESKTOP_VIOLATION = "SEAT_BOUNDARY_CROSS_DESKTOP_VIOLATION"
REASON_INVALID_WINDOW_ID = "SEAT_BOUNDARY_INVALID_WINDOW_ID"
REASON_MISSING_WINDOW_ID = "SEAT_BOUNDARY_MISSING_WINDOW_ID"
REASON_INVALID_DESKTOP_INDEX = "SEAT_BOUNDARY_INVALID_DESKTOP_INDEX"
REASON_MISSING_SEAT_ID = "SEAT_BOUNDARY_MISSING_SEAT_ID"


@dataclass(frozen=True)
class WindowOwnershipRecord:
    """Observed ownership record for a target OS window."""

    window_id: str | int
    seat_id: str
    desktop_index: int
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SeatBoundaryVerdict:
    """Immutable verification verdict for a seat-boundary check."""

    allowed: bool
    reason_code: str
    message: str
    leased_seat_id: str
    leased_desktop_index: int | None
    target_window_id: str | None
    target_seat_id: str | None
    target_desktop_index: int | None
    timestamp: float
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize verdict into a JSON-safe dictionary."""
        return {
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "message": self.message,
            "leased_seat_id": self.leased_seat_id,
            "leased_desktop_index": self.leased_desktop_index,
            "target_window_id": self.target_window_id,
            "target_seat_id": self.target_seat_id,
            "target_desktop_index": self.target_desktop_index,
            "timestamp": self.timestamp,
            "details": dict(self.details),
        }


def _is_valid_desktop_index(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalize_window_id(value: Any) -> tuple[bool, str | None]:
    """Return ``(is_valid, normalized_str_or_None)`` for an OS window handle/ID."""
    if value is None or isinstance(value, bool):
        return False, None
    if isinstance(value, int):
        if value <= 0:
            return False, None
        return True, str(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return False, None
        return True, stripped
    return False, None


def persist_boundary_receipt(
    verdict: SeatBoundaryVerdict,
    receipt_path: Path | str,
) -> Path:
    """Atomically write a ``SeatBoundaryVerdict`` receipt to ``receipt_path``."""
    target = Path(receipt_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, verdict.to_dict())
    return target


def verify_seat_boundary(
    *,
    leased_seat_id: str,
    leased_desktop_index: int | None,
    target_window_id: Any = None,
    target_seat_id: str | None = None,
    target_desktop_index: Any = None,
    require_isolated_desktop: bool = True,
    require_window_id: bool = True,
    action_kind: str = "",
    receipt_path: Path | str | None = None,
    clock: Callable[[], float] = time.time,
) -> SeatBoundaryVerdict:
    """Verify that a target window belongs to the leased virtual-desktop seat.

    Fails closed on:
    - Missing or blank ``leased_seat_id``.
    - Missing or invalid ``target_window_id`` (when ``require_window_id=True``).
    - Desktop-1 targeting (``desktop_index < 2``) when ``require_isolated_desktop=True``.
    - Cross-seat ownership mismatch (``target_seat_id != leased_seat_id``).
    - Cross-desktop mismatch (``target_desktop_index != leased_desktop_index``).
    """
    ts = float(clock())
    details: dict[str, Any] = {}
    if action_kind:
        details["action_kind"] = action_kind

    def _finish(
        *,
        allowed: bool,
        reason_code: str,
        message: str,
        norm_window_id: str | None = None,
        eff_target_seat: str | None = None,
        eff_target_desktop: int | None = None,
    ) -> SeatBoundaryVerdict:
        verdict = SeatBoundaryVerdict(
            allowed=allowed,
            reason_code=reason_code,
            message=message,
            leased_seat_id=str(leased_seat_id),
            leased_desktop_index=leased_desktop_index
            if _is_valid_desktop_index(leased_desktop_index)
            else None,
            target_window_id=norm_window_id,
            target_seat_id=eff_target_seat,
            target_desktop_index=eff_target_desktop,
            timestamp=ts,
            details=details,
        )
        if receipt_path is not None:
            persist_boundary_receipt(verdict, receipt_path)
        return verdict

    if not isinstance(leased_seat_id, str) or not leased_seat_id.strip():
        return _finish(
            allowed=False,
            reason_code=REASON_MISSING_SEAT_ID,
            message="leased_seat_id must be a non-empty string.",
        )

    if leased_desktop_index is not None:
        if not _is_valid_desktop_index(leased_desktop_index):
            return _finish(
                allowed=False,
                reason_code=REASON_INVALID_DESKTOP_INDEX,
                message=f"leased_desktop_index must be a non-bool integer (got {leased_desktop_index!r}).",
            )
        if require_isolated_desktop and leased_desktop_index < 2:
            return _finish(
                allowed=False,
                reason_code=REASON_DESKTOP_1_VIOLATION,
                message=(
                    f"Leased seat '{leased_seat_id}' cannot operate on desktop_index "
                    f"{leased_desktop_index}; isolated desktop >= 2 is required."
                ),
            )

    if target_window_id is None:
        if require_window_id:
            return _finish(
                allowed=False,
                reason_code=REASON_MISSING_WINDOW_ID,
                message="target_window_id is required to verify seat ownership.",
            )
        norm_win_id: str | None = None
    else:
        ok, norm_win_id = _normalize_window_id(target_window_id)
        if not ok:
            return _finish(
                allowed=False,
                reason_code=REASON_INVALID_WINDOW_ID,
                message=f"target_window_id is invalid (got {target_window_id!r}).",
            )

    eff_target_seat: str | None = (
        target_seat_id.strip() if isinstance(target_seat_id, str) and target_seat_id.strip() else None
    )
    if target_seat_id is not None and eff_target_seat is None:
        return _finish(
            allowed=False,
            reason_code=REASON_CROSS_SEAT_VIOLATION,
            message=f"target_seat_id must be a non-empty string (got {target_seat_id!r}).",
            norm_window_id=norm_win_id,
        )
    if eff_target_seat is not None and eff_target_seat != leased_seat_id.strip():
        return _finish(
            allowed=False,
            reason_code=REASON_CROSS_SEAT_VIOLATION,
            message=(
                f"Cross-seat boundary violation: target window owned by '{eff_target_seat}', "
                f"leased seat is '{leased_seat_id}'."
            ),
            norm_window_id=norm_win_id,
            eff_target_seat=eff_target_seat,
        )

    eff_target_desktop: int | None = None
    if target_desktop_index is not None:
        if not _is_valid_desktop_index(target_desktop_index):
            return _finish(
                allowed=False,
                reason_code=REASON_INVALID_DESKTOP_INDEX,
                message=(
                    f"target_desktop_index must be a non-bool integer "
                    f"(got {target_desktop_index!r})."
                ),
                norm_window_id=norm_win_id,
                eff_target_seat=eff_target_seat,
            )
        eff_target_desktop = int(target_desktop_index)
        if require_isolated_desktop and eff_target_desktop < 2:
            return _finish(
                allowed=False,
                reason_code=REASON_DESKTOP_1_VIOLATION,
                message=(
                    f"Desktop-1 boundary violation: target_desktop_index={eff_target_desktop} "
                    "is forbidden when an isolated virtual desktop >= 2 is required."
                ),
                norm_window_id=norm_win_id,
                eff_target_seat=eff_target_seat,
                eff_target_desktop=eff_target_desktop,
            )
        if (
            leased_desktop_index is not None
            and _is_valid_desktop_index(leased_desktop_index)
            and eff_target_desktop != leased_desktop_index
        ):
            return _finish(
                allowed=False,
                reason_code=REASON_CROSS_DESKTOP_VIOLATION,
                message=(
                    f"Cross-desktop boundary violation: target desktop is {eff_target_desktop}, "
                    f"leased desktop is {leased_desktop_index}."
                ),
                norm_window_id=norm_win_id,
                eff_target_seat=eff_target_seat,
                eff_target_desktop=eff_target_desktop,
            )

    return _finish(
        allowed=True,
        reason_code=REASON_OK,
        message=f"Target window satisfies seat boundary for '{leased_seat_id}'.",
        norm_window_id=norm_win_id,
        eff_target_seat=eff_target_seat,
        eff_target_desktop=eff_target_desktop,
    )


__all__ = [
    "REASON_CROSS_DESKTOP_VIOLATION",
    "REASON_CROSS_SEAT_VIOLATION",
    "REASON_DESKTOP_1_VIOLATION",
    "REASON_INVALID_DESKTOP_INDEX",
    "REASON_INVALID_WINDOW_ID",
    "REASON_MISSING_SEAT_ID",
    "REASON_MISSING_WINDOW_ID",
    "REASON_OK",
    "SeatBoundaryVerdict",
    "WindowOwnershipRecord",
    "persist_boundary_receipt",
    "verify_seat_boundary",
]
