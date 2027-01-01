"""Role-Scoped Selective Context Budget Packer & Overflow-Guard Verifier (GE-1 #9087).

Pure Python 3.10+ stdlib module that deterministically packs role-scoped memory
chunks within a caller-supplied budget ceiling:
- Retains 100% of eligible mandatory anchors first.
- Packs optional items greedily by value-density (priority / size) with
  deterministic tie-breaking so output is invariant to input ordering.
- Cleanly omits lower-value optional items with exact ``dropped_ids`` telemetry.
- Fails closed (``ok=False``) when mandatory anchors alone exceed ``budget`` or
  when ``budget`` / item dimensions are invalid.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.memory_cells.anchor_priority_fidelity_verifier import (
    AnchorFidelityVerdict,
    ShiftPackingSnapshot,
    verify_cross_shift_anchor_fidelity,
)

__all__ = [
    "SELECTIVE_BUDGET_PACKER_SCHEMA_VERSION",
    "MemoryPackItem",
    "PackedContextReceipt",
    "format_packed_context",
    "pack_selective_context_budget",
    "verify_shift_packing_chain",
]

SELECTIVE_BUDGET_PACKER_SCHEMA_VERSION = "ge1.selective_budget_packer.v1"
_UNSCOPED_ROLES: frozenset[str] = frozenset({"", "*", "all"})


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalize_role(role: str | None) -> str:
    if not isinstance(role, str):
        return ""
    return role.strip().lower()


@dataclass(frozen=True)
class MemoryPackItem:
    """A single role-scoped memory chunk candidate for budget packing."""

    id: str
    content: str
    role: str = ""
    size: int | None = None
    priority: float = 0.0
    mandatory: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def resolved_size(self) -> int:
        """Return explicit ``size`` when provided, else UTF-8 byte length of ``content``."""
        if self.size is not None:
            return self.size
        raw = self.content if isinstance(self.content, str) else ""
        return len(raw.encode("utf-8"))

    def to_dict(self) -> dict[str, Any]:
        """Serialize this item to a JSON-compatible dictionary."""
        return {
            "id": self.id,
            "content": self.content,
            "role": self.role,
            "size": self.resolved_size(),
            "priority": self.priority,
            "mandatory": self.mandatory,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class PackedContextReceipt:
    """Deterministic receipt produced by ``pack_selective_context_budget``."""

    schema_version: str
    ok: bool
    status: str
    budget: int
    total_size: int
    remaining_budget: int
    target_role: str | None
    packed_items: tuple[MemoryPackItem, ...]
    packed_ids: tuple[str, ...]
    dropped_ids: tuple[str, ...]
    role_filtered_ids: tuple[str, ...]
    mandatory_retained: tuple[str, ...]
    mandatory_total: int
    all_mandatory_retained: bool
    error: str
    reason: str
    diagnostics: tuple[str, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "status": self.status,
            "budget": self.budget,
            "total_size": self.total_size,
            "remaining_budget": self.remaining_budget,
            "target_role": self.target_role,
            "packed_items": [item.to_dict() for item in self.packed_items],
            "packed_ids": list(self.packed_ids),
            "dropped_ids": list(self.dropped_ids),
            "role_filtered_ids": list(self.role_filtered_ids),
            "mandatory_retained": list(self.mandatory_retained),
            "mandatory_total": self.mandatory_total,
            "all_mandatory_retained": self.all_mandatory_retained,
            "error": self.error,
            "reason": self.reason,
            "diagnostics": list(self.diagnostics),
            "created_at": self.created_at,
        }


def _fail_receipt(
    *,
    status: str,
    budget: int,
    target_role: str | None,
    error: str,
    reason: str,
    dropped_ids: tuple[str, ...] = (),
    role_filtered_ids: tuple[str, ...] = (),
    mandatory_total: int = 0,
    diagnostics: tuple[str, ...] = (),
) -> PackedContextReceipt:
    return PackedContextReceipt(
        schema_version=SELECTIVE_BUDGET_PACKER_SCHEMA_VERSION,
        ok=False,
        status=status,
        budget=budget,
        total_size=0,
        remaining_budget=max(budget, 0) if _is_valid_int(budget) else 0,
        target_role=target_role,
        packed_items=(),
        packed_ids=(),
        dropped_ids=dropped_ids,
        role_filtered_ids=role_filtered_ids,
        mandatory_retained=(),
        mandatory_total=mandatory_total,
        all_mandatory_retained=False,
        error=error,
        reason=reason,
        diagnostics=diagnostics,
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def _matches_role(
    item: MemoryPackItem,
    normalized_target: str,
    *,
    include_unscoped: bool,
) -> bool:
    if not normalized_target:
        return True
    item_role = _normalize_role(item.role)
    if item_role == normalized_target:
        return True
    return include_unscoped and item_role in _UNSCOPED_ROLES


def _optional_sort_key(item: MemoryPackItem) -> tuple[Any, ...]:
    size = item.resolved_size()
    priority = float(item.priority)
    if size == 0:
        tier = 0 if priority >= 0.0 else 2
        neg_density = 0.0
    else:
        tier = 1
        neg_density = -(priority / size)
    return (tier, neg_density, -priority, size, item.id, item.role, item.content)


def _mandatory_sort_key(item: MemoryPackItem) -> tuple[Any, ...]:
    return (-float(item.priority), item.id, item.role, item.resolved_size(), item.content)


def pack_selective_context_budget(
    items: Iterable[MemoryPackItem],
    budget: int,
    *,
    target_role: str | None = None,
    include_unscoped: bool = True,
) -> PackedContextReceipt:
    """Deterministically pack role-scoped memory items within ``budget``.

    - All eligible mandatory items are retained first; if their combined size
      exceeds ``budget``, packing fails closed with ``status="overflow"``.
    - Optional items are packed greedily by descending value density
      (``priority / size``) with deterministic tie-breaking by priority, size,
      id, role, and content.
    - Lower-value or oversized optional items are omitted and reported in
      ``dropped_ids``.
    """
    normalized_target = _normalize_role(target_role)
    receipt_target_role = normalized_target if normalized_target else None

    if not _is_valid_int(budget) or budget < 0:
        reason = f"Budget must be a non-negative integer, got {budget!r}."
        return _fail_receipt(
            status="invalid_budget",
            budget=budget if _is_valid_int(budget) else 0,
            target_role=receipt_target_role,
            error="invalid_budget",
            reason=reason,
            diagnostics=(reason,),
        )

    materialized: list[MemoryPackItem] = []
    for raw in items:
        if not isinstance(raw, MemoryPackItem):
            reason = f"Expected MemoryPackItem instance, got {type(raw).__name__}."
            return _fail_receipt(
                status="invalid_item",
                budget=budget,
                target_role=receipt_target_role,
                error="invalid_item",
                reason=reason,
                diagnostics=(reason,),
            )
        if raw.size is not None and (not _is_valid_int(raw.size) or raw.size < 0):
            reason = f"Item {raw.id!r} has invalid negative or non-integer size {raw.size!r}."
            return _fail_receipt(
                status="invalid_item",
                budget=budget,
                target_role=receipt_target_role,
                error="invalid_item",
                reason=reason,
                diagnostics=(reason,),
            )
        if not isinstance(raw.priority, (int, float)) or isinstance(raw.priority, bool):
            reason = f"Item {raw.id!r} has invalid non-numeric priority {raw.priority!r}."
            return _fail_receipt(
                status="invalid_item",
                budget=budget,
                target_role=receipt_target_role,
                error="invalid_item",
                reason=reason,
                diagnostics=(reason,),
            )
        if not math.isfinite(float(raw.priority)):
            reason = f"Item {raw.id!r} has non-finite priority {raw.priority!r}."
            return _fail_receipt(
                status="invalid_item",
                budget=budget,
                target_role=receipt_target_role,
                error="invalid_item",
                reason=reason,
                diagnostics=(reason,),
            )
        materialized.append(raw)

    eligible: list[MemoryPackItem] = []
    role_filtered_ids: list[str] = []
    for item in materialized:
        if _matches_role(item, normalized_target, include_unscoped=include_unscoped):
            eligible.append(item)
        else:
            role_filtered_ids.append(item.id)
    role_filtered_ids_tuple = tuple(sorted(role_filtered_ids))

    mandatory_items = sorted(
        (item for item in eligible if item.mandatory),
        key=_mandatory_sort_key,
    )
    optional_items = sorted(
        (item for item in eligible if not item.mandatory),
        key=_optional_sort_key,
    )

    mandatory_size = sum(item.resolved_size() for item in mandatory_items)
    if mandatory_size > budget:
        all_dropped = tuple(
            item.id for item in (*mandatory_items, *optional_items)
        )
        reason = (
            f"Mandatory anchors require {mandatory_size} bytes, "
            f"exceeding budget {budget}."
        )
        return _fail_receipt(
            status="overflow",
            budget=budget,
            target_role=receipt_target_role,
            error="mandatory_budget_overflow",
            reason=reason,
            dropped_ids=all_dropped,
            role_filtered_ids=role_filtered_ids_tuple,
            mandatory_total=len(mandatory_items),
            diagnostics=(reason,),
        )

    packed: list[MemoryPackItem] = list(mandatory_items)
    total_size = mandatory_size
    dropped: list[str] = []
    diagnostics: list[str] = []

    for item in optional_items:
        item_size = item.resolved_size()
        if total_size + item_size <= budget:
            packed.append(item)
            total_size += item_size
        else:
            dropped.append(item.id)
            diagnostics.append(
                f"dropped optional item {item.id!r} (size={item_size}, remaining={budget - total_size})"
            )

    mandatory_retained = tuple(item.id for item in mandatory_items)
    packed_tuple = tuple(packed)
    packed_ids = tuple(item.id for item in packed_tuple)

    return PackedContextReceipt(
        schema_version=SELECTIVE_BUDGET_PACKER_SCHEMA_VERSION,
        ok=True,
        status="ok",
        budget=budget,
        total_size=total_size,
        remaining_budget=budget - total_size,
        target_role=receipt_target_role,
        packed_items=packed_tuple,
        packed_ids=packed_ids,
        dropped_ids=tuple(dropped),
        role_filtered_ids=role_filtered_ids_tuple,
        mandatory_retained=mandatory_retained,
        mandatory_total=len(mandatory_items),
        all_mandatory_retained=True,
        error="",
        reason="",
        diagnostics=tuple(diagnostics),
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def format_packed_context(
    receipt: PackedContextReceipt,
    *,
    separator: str = "\n\n",
) -> str:
    """Join packed item contents in deterministic receipt order."""
    return separator.join(item.content for item in receipt.packed_items if item.content)


def verify_shift_packing_chain(
    receipts: Sequence[PackedContextReceipt],
    *,
    mandatory_anchor_ids: Iterable[str] | None = None,
) -> AnchorFidelityVerdict:
    """Verify cross-shift anchor survival and priority stability across receipts."""
    snapshots = [
        ShiftPackingSnapshot.from_receipt(shift_index, receipt)
        for shift_index, receipt in enumerate(receipts)
    ]
    return verify_cross_shift_anchor_fidelity(
        snapshots,
        mandatory_anchor_ids=mandatory_anchor_ids,
    )
