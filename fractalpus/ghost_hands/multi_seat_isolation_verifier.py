"""Multi-Seat Canon Law 1 Hardware-Isolation & Seat-Collision Verifier (GQ-1, #9161).

Verifies that concurrent multi-seat leases hold strictly disjoint:
- ``seat_id``
- ``display_id`` (monitor/display identifier)
- ``window_handle`` (OS window handle / HWND)
- ``input_device_id`` (hardware input device identifier)

and enforces Canon Law 1 hardware-only write mode fail-closed.
Every verification emits an immutable ``MultiSeatIsolationReceipt`` sealed with a
canonical ``SHA-384`` digest and UTC ISO-8601 timestamp (``datetime.timezone.utc``).
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "ALLOWED_HARDWARE_MODES",
    "MultiSeatIsolationReceipt",
    "SeatCollisionRecord",
    "SeatLeaseRecord",
    "verify_multi_seat_isolation",
]

ALLOWED_HARDWARE_MODES: frozenset[str] = frozenset(
    {
        "os_hardware_input",
        "hardware_only",
        "hardware_hid",
        "hardware",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_id(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _sha384_hex(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SeatLeaseRecord:
    """Immutable lease record binding one seat to its hardware-isolation resources."""

    seat_id: str
    display_id: str = ""
    window_handle: str = ""
    input_device_id: str = ""
    hardware_mode: str = "os_hardware_input"
    canon_law_1_hardware_only: bool = True
    leased_at: str = field(default_factory=_utc_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "display_id": self.display_id,
            "window_handle": self.window_handle,
            "input_device_id": self.input_device_id,
            "hardware_mode": self.hardware_mode,
            "canon_law_1_hardware_only": self.canon_law_1_hardware_only,
            "leased_at": self.leased_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SeatCollisionRecord:
    """Structured collision record identifying overlapping resource ownership across seats."""

    resource_type: str
    resource_id: str
    seat_ids: tuple[str, ...]
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "seat_ids": list(self.seat_ids),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class MultiSeatIsolationReceipt:
    """Fail-closed isolation verification receipt sealed with a SHA-384 digest."""

    isolated: bool
    seat_count: int
    collisions: tuple[SeatCollisionRecord, ...]
    canon_law_violations: tuple[str, ...]
    missing_field_violations: tuple[str, ...]
    checked_at: str
    receipt_sha384: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "isolated": self.isolated,
            "seat_count": self.seat_count,
            "collisions": [c.to_dict() for c in self.collisions],
            "canon_law_violations": list(self.canon_law_violations),
            "missing_field_violations": list(self.missing_field_violations),
            "checked_at": self.checked_at,
            "receipt_sha384": self.receipt_sha384,
        }


def verify_multi_seat_isolation(
    leases: Sequence[SeatLeaseRecord],
    *,
    checked_at: str | None = None,
) -> MultiSeatIsolationReceipt:
    """Verify multi-seat hardware isolation and Canon Law 1 compliance fail-closed.

    Checks:
    1. Non-empty, valid ``seat_id`` and required hardware-isolation fields
       (``display_id``, ``window_handle``, ``input_device_id``).
    2. Strict Canon Law 1 hardware-only enforcement (``canon_law_1_hardware_only=True``
       and ``hardware_mode`` in ``ALLOWED_HARDWARE_MODES``).
    3. Disjoint ownership of ``seat_id``, ``display_id``, ``window_handle``, and
       ``input_device_id`` across all active leases.
    """
    ts = checked_at if checked_at is not None else _utc_now_iso()
    collisions: list[SeatCollisionRecord] = []
    canon_law_violations: list[str] = []
    missing_field_violations: list[str] = []

    seat_id_counts: dict[str, int] = defaultdict(int)
    display_owners: dict[str, list[str]] = defaultdict(list)
    window_owners: dict[str, list[str]] = defaultdict(list)
    input_owners: dict[str, list[str]] = defaultdict(list)

    for idx, lease in enumerate(leases):
        seat_id = _normalize_id(lease.seat_id)
        label = seat_id or f"<index:{idx}>"

        if not seat_id:
            missing_field_violations.append(f"lease[{idx}]: missing or empty seat_id")
        else:
            seat_id_counts[seat_id] += 1

        display_id = _normalize_id(lease.display_id)
        if not display_id:
            missing_field_violations.append(f"seat '{label}': missing display_id")
        else:
            display_owners[display_id].append(label)

        window_handle = _normalize_id(lease.window_handle)
        if not window_handle:
            missing_field_violations.append(f"seat '{label}': missing window_handle")
        else:
            window_owners[window_handle].append(label)

        input_device_id = _normalize_id(lease.input_device_id)
        if not input_device_id:
            missing_field_violations.append(f"seat '{label}': missing input_device_id")
        else:
            input_owners[input_device_id].append(label)

        if not lease.canon_law_1_hardware_only:
            canon_law_violations.append(
                f"seat '{label}': canon_law_1_hardware_only must be True"
            )

        mode = _normalize_id(lease.hardware_mode).lower()
        if mode not in ALLOWED_HARDWARE_MODES:
            canon_law_violations.append(
                f"seat '{label}': non-hardware mode '{lease.hardware_mode}' violates Canon Law 1"
            )

    for seat_id, count in sorted(seat_id_counts.items()):
        if count > 1:
            collisions.append(
                SeatCollisionRecord(
                    resource_type="seat_id",
                    resource_id=seat_id,
                    seat_ids=tuple(seat_id for _ in range(count)),
                    reason=f"duplicate seat_id '{seat_id}' leased {count} times",
                )
            )

    for resource_type, owners_map in (
        ("display_id", display_owners),
        ("window_handle", window_owners),
        ("input_device_id", input_owners),
    ):
        for resource_id, owners in sorted(owners_map.items()):
            unique_owners = sorted(set(owners))
            if len(owners) > 1:
                collisions.append(
                    SeatCollisionRecord(
                        resource_type=resource_type,
                        resource_id=resource_id,
                        seat_ids=tuple(unique_owners),
                        reason=(
                            f"{resource_type} '{resource_id}' claimed by multiple seats: "
                            f"{', '.join(unique_owners)}"
                        ),
                    )
                )

    isolated = (
        len(collisions) == 0
        and len(canon_law_violations) == 0
        and len(missing_field_violations) == 0
    )

    collisions_tuple = tuple(collisions)
    canon_tuple = tuple(canon_law_violations)
    missing_tuple = tuple(missing_field_violations)

    digest_payload: dict[str, Any] = {
        "isolated": isolated,
        "seat_count": len(leases),
        "collisions": [c.to_dict() for c in collisions_tuple],
        "canon_law_violations": list(canon_tuple),
        "missing_field_violations": list(missing_tuple),
        "checked_at": ts,
    }
    receipt_sha384 = _sha384_hex(digest_payload)

    return MultiSeatIsolationReceipt(
        isolated=isolated,
        seat_count=len(leases),
        collisions=collisions_tuple,
        canon_law_violations=canon_tuple,
        missing_field_violations=missing_tuple,
        checked_at=ts,
        receipt_sha384=receipt_sha384,
    )
