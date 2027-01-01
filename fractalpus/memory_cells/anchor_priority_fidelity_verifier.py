"""Cross-Shift Anchor-Priority Fidelity Regression Verifier (GP-1 #9160).

Pure Python 3.10+ stdlib module that verifies selective context packing
fidelity across consecutive shift snapshots:
- Fails closed on empty/invalid inputs, negative budgets, or ``total_size > budget``.
- Verifies 100% of mandatory anchors survive every shift (exact ``dropped_anchor_ids``).
- Verifies monotonic priority stability and relative ordering preservation across
  shifts for mandatory anchors (exact ``demoted_anchor_ids``).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.memory_cells.compression_ratio_drift_verifier import (
    COMPRESSION_RATIO_DRIFT_SCHEMA_VERSION,
    CompressionDriftVerdict,
    CompressionWindowSample,
    verify_compression_ratio_drift,
)

__all__ = [
    "ANCHOR_PRIORITY_FIDELITY_SCHEMA_VERSION",
    "COMPRESSION_RATIO_DRIFT_SCHEMA_VERSION",
    "AnchorFidelityVerdict",
    "CompressionDriftVerdict",
    "CompressionWindowSample",
    "ShiftPackingSnapshot",
    "verify_compression_ratio_drift",
    "verify_cross_shift_anchor_fidelity",
]

ANCHOR_PRIORITY_FIDELITY_SCHEMA_VERSION = "gp1.anchor_priority_fidelity_verifier.v1"


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dedupe_str_tuple(values: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            continue
        if raw not in seen:
            seen.add(raw)
            ordered.append(raw)
    return tuple(ordered)


@dataclass(frozen=True)
class ShiftPackingSnapshot:
    """Captured packing state for a single shift."""

    shift_index: int
    budget: int
    total_size: int
    mandatory_ids: tuple[str, ...]
    packed_ids: tuple[str, ...]
    priorities: Mapping[str, float] = field(default_factory=dict)
    timestamp: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this snapshot to a JSON-compatible dictionary."""
        return {
            "shift_index": self.shift_index,
            "budget": self.budget,
            "total_size": self.total_size,
            "mandatory_ids": list(self.mandatory_ids),
            "packed_ids": list(self.packed_ids),
            "priorities": {str(k): float(v) for k, v in self.priorities.items()},
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_receipt(
        cls,
        shift_index: int,
        receipt: Any,
        *,
        mandatory_ids: Iterable[str] | None = None,
        priorities: Mapping[str, float] | None = None,
        timestamp: str = "",
    ) -> ShiftPackingSnapshot:
        """Construct a snapshot from a ``PackedContextReceipt``-like object."""
        budget = getattr(receipt, "budget", -1)
        total_size = getattr(receipt, "total_size", -1)
        raw_packed_ids = getattr(receipt, "packed_ids", ())
        packed_ids = tuple(str(item_id) for item_id in raw_packed_ids)

        packed_items = getattr(receipt, "packed_items", ())

        if mandatory_ids is not None:
            resolved_mandatory = _dedupe_str_tuple(mandatory_ids)
        else:
            raw_mandatory = getattr(receipt, "mandatory_retained", ())
            if raw_mandatory:
                resolved_mandatory = _dedupe_str_tuple(str(item_id) for item_id in raw_mandatory)
            else:
                resolved_mandatory = _dedupe_str_tuple(
                    str(item.id)
                    for item in packed_items
                    if getattr(item, "mandatory", False)
                )

        if priorities is not None:
            resolved_priorities: dict[str, float] = {
                str(k): float(v) for k, v in priorities.items()
            }
        else:
            resolved_priorities = {}
            for item in packed_items:
                item_id = getattr(item, "id", None)
                item_prio = getattr(item, "priority", None)
                if item_id is not None and _is_valid_finite_number(item_prio):
                    resolved_priorities[str(item_id)] = float(item_prio)

        resolved_ts = timestamp or str(getattr(receipt, "created_at", "") or _utc_now_iso())

        return cls(
            shift_index=shift_index,
            budget=budget,
            total_size=total_size,
            mandatory_ids=resolved_mandatory,
            packed_ids=packed_ids,
            priorities=resolved_priorities,
            timestamp=resolved_ts,
        )


@dataclass(frozen=True)
class AnchorFidelityVerdict:
    """Fail-closed verdict returned by ``verify_cross_shift_anchor_fidelity``."""

    schema_version: str
    fidelity_ok: bool
    status: str
    shifts_checked: int
    failing_shift_index: int | None
    dropped_anchor_ids: tuple[str, ...]
    demoted_anchor_ids: tuple[str, ...]
    budget_overflow_shifts: tuple[int, ...]
    errors: tuple[str, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this verdict to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "fidelity_ok": self.fidelity_ok,
            "status": self.status,
            "shifts_checked": self.shifts_checked,
            "failing_shift_index": self.failing_shift_index,
            "dropped_anchor_ids": list(self.dropped_anchor_ids),
            "demoted_anchor_ids": list(self.demoted_anchor_ids),
            "budget_overflow_shifts": list(self.budget_overflow_shifts),
            "errors": list(self.errors),
            "created_at": self.created_at,
        }


def _fail_verdict(
    *,
    status: str,
    shifts_checked: int,
    failing_shift_index: int | None,
    dropped_anchor_ids: tuple[str, ...] = (),
    demoted_anchor_ids: tuple[str, ...] = (),
    budget_overflow_shifts: tuple[int, ...] = (),
    errors: tuple[str, ...] = (),
) -> AnchorFidelityVerdict:
    return AnchorFidelityVerdict(
        schema_version=ANCHOR_PRIORITY_FIDELITY_SCHEMA_VERSION,
        fidelity_ok=False,
        status=status,
        shifts_checked=shifts_checked,
        failing_shift_index=failing_shift_index,
        dropped_anchor_ids=dropped_anchor_ids,
        demoted_anchor_ids=demoted_anchor_ids,
        budget_overflow_shifts=budget_overflow_shifts,
        errors=errors,
        created_at=_utc_now_iso(),
    )


def _record_first_failure(current: int | None, candidate: int) -> int:
    if current is None:
        return candidate
    return current


def _resolve_status(
    *,
    has_invalid: bool,
    has_overflow: bool,
    has_dropped: bool,
    has_demoted: bool,
) -> str:
    categories = sum((has_invalid, has_overflow, has_dropped, has_demoted))
    if categories == 0:
        return "ok"
    if categories > 1:
        return "fidelity_failed"
    if has_invalid:
        return "invalid_input"
    if has_overflow:
        return "budget_overflow"
    if has_dropped:
        return "anchor_dropped"
    return "priority_demoted"


def verify_cross_shift_anchor_fidelity(
    snapshots: Sequence[ShiftPackingSnapshot],
    *,
    mandatory_anchor_ids: Iterable[str] | None = None,
    compression_samples: Sequence[CompressionWindowSample] | None = None,
) -> AnchorFidelityVerdict:
    """Verify anchor survival, budget integrity, and priority stability across shifts.

    Fails closed on empty/invalid inputs, negative budgets, budget overflows
    (``total_size > budget``), missing mandatory anchors, or priority/ordering
    demotions of mandatory anchors relative to baseline or previous shift.
    When ``compression_samples`` is provided, also runs
    ``verify_compression_ratio_drift`` and fails closed on ratio bloat,
    anchor-retention drops, or gradual bloat trends.
    """
    if isinstance(snapshots, (str, bytes)) or not isinstance(snapshots, Sequence):
        return _fail_verdict(
            status="invalid_input",
            shifts_checked=0,
            failing_shift_index=None,
            errors=(f"Expected a sequence of ShiftPackingSnapshot, got {type(snapshots).__name__}.",),
        )

    if len(snapshots) == 0:
        return _fail_verdict(
            status="empty_snapshots",
            shifts_checked=0,
            failing_shift_index=None,
            errors=("At least one ShiftPackingSnapshot is required.",),
        )

    explicit_mandatory: tuple[str, ...] | None = None
    if mandatory_anchor_ids is not None:
        if isinstance(mandatory_anchor_ids, (str, bytes)) or not isinstance(
            mandatory_anchor_ids, Iterable
        ):
            return _fail_verdict(
                status="invalid_input",
                shifts_checked=0,
                failing_shift_index=None,
                errors=(
                    (
                        "mandatory_anchor_ids must be an iterable of strings, "
                        f"got {type(mandatory_anchor_ids).__name__}."
                    ),
                ),
            )
        explicit_mandatory = _dedupe_str_tuple(mandatory_anchor_ids)

    dropped_anchors: list[str] = []
    dropped_seen: set[str] = set()
    demoted_anchors: list[str] = []
    demoted_seen: set[str] = set()
    overflow_shifts: list[int] = []
    errors: list[str] = []

    has_invalid = False
    failing_shift_index: int | None = None
    baseline_mandatory: tuple[str, ...] = ()
    baseline_priorities: dict[str, float] = {}
    prev_priorities: dict[str, float] = {}

    for pos, snap in enumerate(snapshots):
        if not isinstance(snap, ShiftPackingSnapshot):
            has_invalid = True
            failing_shift_index = _record_first_failure(failing_shift_index, pos)
            errors.append(
                f"Shift position {pos}: expected ShiftPackingSnapshot, got {type(snap).__name__}."
            )
            continue

        if not _is_valid_int(snap.shift_index) or snap.shift_index < 0:
            has_invalid = True
            failing_shift_index = _record_first_failure(failing_shift_index, pos)
            errors.append(
                f"Shift position {pos}: shift_index must be a non-negative integer, "
                f"got {snap.shift_index!r}."
            )
            continue

        shift_idx = snap.shift_index

        if not _is_valid_int(snap.budget) or snap.budget < 0:
            has_invalid = True
            failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
            errors.append(
                f"Shift {shift_idx}: budget must be a non-negative integer, got {snap.budget!r}."
            )
            continue

        if not _is_valid_int(snap.total_size) or snap.total_size < 0:
            has_invalid = True
            failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
            errors.append(
                f"Shift {shift_idx}: total_size must be a non-negative integer, "
                f"got {snap.total_size!r}."
            )
            continue

        if snap.total_size > snap.budget:
            overflow_shifts.append(shift_idx)
            failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
            errors.append(
                f"Shift {shift_idx}: budget overflow (total_size={snap.total_size} > budget={snap.budget})."
            )

        if pos == 0:
            baseline_mandatory = (
                explicit_mandatory
                if explicit_mandatory is not None
                else _dedupe_str_tuple(snap.mandatory_ids)
            )
        elif not baseline_mandatory and explicit_mandatory is not None:
            baseline_mandatory = explicit_mandatory

        required_this_shift = _dedupe_str_tuple((*baseline_mandatory, *snap.mandatory_ids))
        packed_set = set(snap.packed_ids)

        for anchor_id in required_this_shift:
            if anchor_id not in packed_set:
                failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
                if anchor_id not in dropped_seen:
                    dropped_seen.add(anchor_id)
                    dropped_anchors.append(anchor_id)
                errors.append(
                    f"Shift {shift_idx}: mandatory anchor {anchor_id!r} missing from packed_ids."
                )

        if not isinstance(snap.priorities, Mapping):
            has_invalid = True
            failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
            errors.append(
                f"Shift {shift_idx}: priorities must be a mapping, got {type(snap.priorities).__name__}."
            )
            continue

        cur_priorities: dict[str, float] = {}
        priority_invalid = False
        for key, val in snap.priorities.items():
            if not isinstance(key, str) or not _is_valid_finite_number(val):
                has_invalid = True
                priority_invalid = True
                failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
                errors.append(
                    f"Shift {shift_idx}: invalid priority entry ({key!r}: {val!r})."
                )
            else:
                cur_priorities[key] = float(val)

        if priority_invalid:
            continue

        for anchor_id in required_this_shift:
            if anchor_id not in cur_priorities:
                continue
            cur_prio = cur_priorities[anchor_id]
            base_prio = baseline_priorities.get(anchor_id)
            prev_prio = prev_priorities.get(anchor_id)

            if base_prio is not None and cur_prio < base_prio:
                failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
                if anchor_id not in demoted_seen:
                    demoted_seen.add(anchor_id)
                    demoted_anchors.append(anchor_id)
                errors.append(
                    f"Shift {shift_idx}: mandatory anchor {anchor_id!r} priority demoted "
                    f"relative to baseline ({cur_prio} < {base_prio})."
                )
            elif prev_prio is not None and cur_prio < prev_prio:
                failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
                if anchor_id not in demoted_seen:
                    demoted_seen.add(anchor_id)
                    demoted_anchors.append(anchor_id)
                errors.append(
                    f"Shift {shift_idx}: mandatory anchor {anchor_id!r} priority demoted "
                    f"relative to previous shift ({cur_prio} < {prev_prio})."
                )

        # Check relative ordering inversion between mandatory anchors.
        shared_anchors = [
            anchor_id
            for anchor_id in required_this_shift
            if anchor_id in cur_priorities and anchor_id in prev_priorities
        ]
        for i, anchor_a in enumerate(shared_anchors):
            for anchor_b in shared_anchors[i + 1 :]:
                prev_a = prev_priorities[anchor_a]
                prev_b = prev_priorities[anchor_b]
                cur_a = cur_priorities[anchor_a]
                cur_b = cur_priorities[anchor_b]
                if prev_a > prev_b and cur_a < cur_b:
                    failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
                    if anchor_a not in demoted_seen:
                        demoted_seen.add(anchor_a)
                        demoted_anchors.append(anchor_a)
                    errors.append(
                        f"Shift {shift_idx}: mandatory anchor ordering inverted "
                        f"({anchor_a!r} > {anchor_b!r} became {cur_a} < {cur_b})."
                    )
                elif prev_a < prev_b and cur_a > cur_b:
                    failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
                    if anchor_b not in demoted_seen:
                        demoted_seen.add(anchor_b)
                        demoted_anchors.append(anchor_b)
                    errors.append(
                        f"Shift {shift_idx}: mandatory anchor ordering inverted "
                        f"({anchor_b!r} > {anchor_a!r} became {cur_b} < {cur_a})."
                    )

        for anchor_id in required_this_shift:
            if anchor_id in cur_priorities:
                if anchor_id not in baseline_priorities:
                    baseline_priorities[anchor_id] = cur_priorities[anchor_id]
                prev_priorities[anchor_id] = cur_priorities[anchor_id]

    dropped_tuple = tuple(sorted(dropped_anchors))
    demoted_tuple = tuple(sorted(demoted_anchors))
    overflow_tuple = tuple(overflow_shifts)
    drift_failed = False
    if compression_samples is not None:
        drift_verdict = verify_compression_ratio_drift(compression_samples)
        if not drift_verdict.ok:
            drift_failed = True
            if drift_verdict.failing_shift_index is not None:
                failing_shift_index = _record_first_failure(
                    failing_shift_index, drift_verdict.failing_shift_index
                )
            errors.extend(drift_verdict.errors)

    status = _resolve_status(
        has_invalid=has_invalid,
        has_overflow=bool(overflow_tuple),
        has_dropped=bool(dropped_tuple),
        has_demoted=bool(demoted_tuple),
    )
    if drift_failed and status == "ok":
        status = "compression_drift"
    elif drift_failed and status != "ok":
        status = "fidelity_failed"

    if status == "ok":
        return AnchorFidelityVerdict(
            schema_version=ANCHOR_PRIORITY_FIDELITY_SCHEMA_VERSION,
            fidelity_ok=True,
            status="ok",
            shifts_checked=len(snapshots),
            failing_shift_index=None,
            dropped_anchor_ids=(),
            demoted_anchor_ids=(),
            budget_overflow_shifts=(),
            errors=(),
            created_at=_utc_now_iso(),
        )

    return _fail_verdict(
        status=status,
        shifts_checked=len(snapshots),
        failing_shift_index=failing_shift_index,
        dropped_anchor_ids=dropped_tuple,
        demoted_anchor_ids=demoted_tuple,
        budget_overflow_shifts=overflow_tuple,
        errors=tuple(errors),
    )
