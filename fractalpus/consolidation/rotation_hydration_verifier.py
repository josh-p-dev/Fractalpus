"""End-to-end prewarm-to-rotation lossless handoff hydration verifier (ZP-2 #7849).

Verifies that a rotated shift snapshot and card preserve:
  - active_mission (presence and required/expected fields)
  - open_lanes (every open lane preserved without dropping)
  - pending_receipts (preserved in full without truncation or dropping)
  - shift_budget_metadata (all metadata fields preserved without dropping)

Pure Python stdlib implementation with zero third-party dependencies.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = "RotationHydrationReceiptV1"
ORGAN_ID = "fractalpus.consolidation.rotation_hydration_verifier"

_TRUNCATION_MARKERS: tuple[str, ...] = (
    "...",
    "\u2026",
    "[truncated]",
    "<truncated>",
)


@dataclass(frozen=True)
class HydrationCategoryDiff:
    """Typed diff receipt for a single handoff continuity category."""

    category: str
    passed: bool
    missing_fields: tuple[str, ...] = ()
    dropped_entries: tuple[str, ...] = ()
    truncated_entries: tuple[str, ...] = ()
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "passed": self.passed,
            "missing_fields": list(self.missing_fields),
            "dropped_entries": list(self.dropped_entries),
            "truncated_entries": list(self.truncated_entries),
            "summary": self.summary,
        }


@dataclass(frozen=True)
class RotationHydrationReceipt:
    """Typed receipt returned by :func:`verify_rotation_hydration`."""

    schema_version: str = SCHEMA_VERSION
    passed: bool = True
    old_cid: str = ""
    new_cid: str = ""
    categories: tuple[HydrationCategoryDiff, ...] = field(default_factory=tuple)
    summary: str = ""

    @property
    def failed_categories(self) -> tuple[str, ...]:
        return tuple(cat.category for cat in self.categories if not cat.passed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "old_cid": self.old_cid,
            "new_cid": self.new_cid,
            "failed_categories": list(self.failed_categories),
            "categories": [cat.to_dict() for cat in self.categories],
            "summary": self.summary,
        }


class RotationHydrationError(ValueError):
    """Raised when prewarm-to-rotation hydration verification fails closed."""

    def __init__(self, receipt: RotationHydrationReceipt) -> None:
        self.receipt = receipt
        super().__init__(receipt.summary or "Rotation hydration verification failed")


def _extract_capsule(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    nested = payload.get("handoff_capsule")
    if isinstance(nested, Mapping):
        return nested
    return payload


def _lookup_field(
    primary: Mapping[str, Any],
    secondary: Mapping[str, Any],
    *keys: str,
) -> tuple[bool, Any]:
    for key in keys:
        if key in primary:
            return True, primary[key]
    for key in keys:
        if key in secondary:
            return True, secondary[key]
    return False, None


def _lane_key(entry: Any) -> str:
    if isinstance(entry, Mapping):
        for key in ("lane_id", "conversation_id", "cid", "slot", "id"):
            val = entry.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        return repr(sorted(entry.items()))
    return str(entry).strip()


def _receipt_key(entry: Any) -> str:
    if isinstance(entry, Mapping):
        for key in ("receipt_id", "id", "pr_url", "sha", "commit_sha"):
            val = entry.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        return repr(sorted(entry.items()))
    return str(entry).strip()


def _looks_truncated_string(source: str, target: str) -> bool:
    if target == source:
        return False
    if len(target) < len(source):
        return True
    return any(marker in target and marker not in source for marker in _TRUNCATION_MARKERS)


def _check_active_mission(
    source_capsule: Mapping[str, Any],
    source_root: Mapping[str, Any],
    rotated_capsule: Mapping[str, Any],
    rotated_root: Mapping[str, Any],
) -> HydrationCategoryDiff:
    src_present, src_val = _lookup_field(source_capsule, source_root, "active_mission", "mission")
    if not src_present or src_val is None:
        return HydrationCategoryDiff(
            category="active_mission",
            passed=True,
            summary="No active_mission in source handoff; nothing to drop.",
        )

    rot_present, rot_val = _lookup_field(rotated_capsule, rotated_root, "active_mission", "mission")
    if not rot_present or rot_val is None:
        return HydrationCategoryDiff(
            category="active_mission",
            passed=False,
            missing_fields=("active_mission",),
            summary="Active mission was dropped during rotation hydration.",
        )

    if isinstance(src_val, Mapping):
        if not isinstance(rot_val, Mapping):
            return HydrationCategoryDiff(
                category="active_mission",
                passed=False,
                missing_fields=tuple(sorted(str(k) for k in src_val)),
                summary="Active mission structure was lost during rotation hydration.",
            )
        missing: list[str] = []
        for key, expected in sorted(src_val.items(), key=lambda kv: str(kv[0])):
            if key not in rot_val or rot_val[key] is None or isinstance(expected, str) and expected and not str(rot_val[key]).strip():
                missing.append(str(key))
        if missing:
            return HydrationCategoryDiff(
                category="active_mission",
                passed=False,
                missing_fields=tuple(missing),
                summary=f"Active mission missing fields: {', '.join(missing)}.",
            )
        return HydrationCategoryDiff(
            category="active_mission",
            passed=True,
            summary=f"Active mission preserved ({len(src_val)} field(s)).",
        )

    if src_val != rot_val:
        return HydrationCategoryDiff(
            category="active_mission",
            passed=False,
            missing_fields=("active_mission",),
            summary="Active mission value changed or was cleared during rotation.",
        )
    return HydrationCategoryDiff(
        category="active_mission",
        passed=True,
        summary="Active mission preserved.",
    )


def _check_open_lanes(
    source_capsule: Mapping[str, Any],
    source_root: Mapping[str, Any],
    rotated_capsule: Mapping[str, Any],
    rotated_root: Mapping[str, Any],
) -> HydrationCategoryDiff:
    src_present, src_lanes = _lookup_field(source_capsule, source_root, "open_lanes")
    if not src_present or not src_lanes:
        return HydrationCategoryDiff(
            category="open_lanes",
            passed=True,
            summary="No open_lanes in source handoff; nothing to drop.",
        )
    if not isinstance(src_lanes, Sequence) or isinstance(src_lanes, (str, bytes)):
        return HydrationCategoryDiff(
            category="open_lanes",
            passed=False,
            dropped_entries=("open_lanes",),
            summary="Source open_lanes is not a sequence.",
        )

    rot_present, rot_lanes = _lookup_field(rotated_capsule, rotated_root, "open_lanes")
    if not rot_present or not isinstance(rot_lanes, Sequence) or isinstance(rot_lanes, (str, bytes)):
        dropped = tuple(_lane_key(lane) for lane in src_lanes)
        return HydrationCategoryDiff(
            category="open_lanes",
            passed=False,
            dropped_entries=dropped,
            summary=f"All {len(dropped)} open lane(s) dropped during rotation hydration.",
        )

    rot_by_key = {_lane_key(lane): lane for lane in rot_lanes}
    dropped_keys = [
        _lane_key(lane) for lane in src_lanes if _lane_key(lane) not in rot_by_key
    ]
    if dropped_keys:
        return HydrationCategoryDiff(
            category="open_lanes",
            passed=False,
            dropped_entries=tuple(dropped_keys),
            summary=f"Dropped {len(dropped_keys)} open lane(s): {', '.join(dropped_keys)}.",
        )
    return HydrationCategoryDiff(
        category="open_lanes",
        passed=True,
        summary=f"All {len(src_lanes)} open lane(s) preserved.",
    )


def _check_pending_receipts(
    source_capsule: Mapping[str, Any],
    source_root: Mapping[str, Any],
    rotated_capsule: Mapping[str, Any],
    rotated_root: Mapping[str, Any],
) -> HydrationCategoryDiff:
    src_present, src_receipts = _lookup_field(source_capsule, source_root, "pending_receipts")
    if not src_present or not src_receipts:
        return HydrationCategoryDiff(
            category="pending_receipts",
            passed=True,
            summary="No pending_receipts in source handoff; nothing to drop.",
        )
    if not isinstance(src_receipts, Sequence) or isinstance(src_receipts, (str, bytes)):
        return HydrationCategoryDiff(
            category="pending_receipts",
            passed=False,
            dropped_entries=("pending_receipts",),
            summary="Source pending_receipts is not a sequence.",
        )

    rot_present, rot_receipts = _lookup_field(rotated_capsule, rotated_root, "pending_receipts")
    if not rot_present or not isinstance(rot_receipts, Sequence) or isinstance(rot_receipts, (str, bytes)):
        dropped = tuple(_receipt_key(item) for item in src_receipts)
        return HydrationCategoryDiff(
            category="pending_receipts",
            passed=False,
            dropped_entries=dropped,
            summary=f"All {len(dropped)} pending receipt(s) dropped during rotation hydration.",
        )

    rot_by_key = {_receipt_key(item): item for item in rot_receipts}
    dropped_list: list[str] = []
    truncated_list: list[str] = []

    for src_item in src_receipts:
        key = _receipt_key(src_item)
        if key not in rot_by_key:
            dropped_list.append(key)
            continue
        rot_item = rot_by_key[key]
        if isinstance(src_item, Mapping) and isinstance(rot_item, Mapping):
            for field_name, expected_val in src_item.items():
                if field_name not in rot_item:
                    truncated_list.append(f"{key}.{field_name}")
                elif isinstance(expected_val, str) and isinstance(rot_item[field_name], str):
                    if _looks_truncated_string(expected_val, rot_item[field_name]):
                        truncated_list.append(f"{key}.{field_name}")
                elif rot_item[field_name] != expected_val:
                    truncated_list.append(f"{key}.{field_name}")
        elif isinstance(src_item, str) and isinstance(rot_item, str):
            if _looks_truncated_string(src_item, rot_item):
                truncated_list.append(key)
        elif src_item != rot_item:
            truncated_list.append(key)

    if dropped_list or truncated_list:
        parts: list[str] = []
        if dropped_list:
            parts.append(f"dropped: {', '.join(dropped_list)}")
        if truncated_list:
            parts.append(f"truncated: {', '.join(truncated_list)}")
        return HydrationCategoryDiff(
            category="pending_receipts",
            passed=False,
            dropped_entries=tuple(dropped_list),
            truncated_entries=tuple(truncated_list),
            summary=f"Pending receipts integrity failure ({'; '.join(parts)}).",
        )
    return HydrationCategoryDiff(
        category="pending_receipts",
        passed=True,
        summary=f"All {len(src_receipts)} pending receipt(s) preserved in full.",
    )


def _check_shift_budget_metadata(
    source_capsule: Mapping[str, Any],
    source_root: Mapping[str, Any],
    rotated_capsule: Mapping[str, Any],
    rotated_root: Mapping[str, Any],
) -> HydrationCategoryDiff:
    src_present, src_budget = _lookup_field(
        source_capsule,
        source_root,
        "shift_budget_metadata",
        "shift_budget",
    )
    if not src_present or src_budget is None:
        return HydrationCategoryDiff(
            category="shift_budget_metadata",
            passed=True,
            summary="No shift_budget_metadata in source handoff; nothing to drop.",
        )

    rot_present, rot_budget = _lookup_field(
        rotated_capsule,
        rotated_root,
        "shift_budget_metadata",
        "shift_budget",
    )
    if not rot_present or rot_budget is None:
        missing = (
            tuple(sorted(str(k) for k in src_budget))
            if isinstance(src_budget, Mapping)
            else ("shift_budget_metadata",)
        )
        return HydrationCategoryDiff(
            category="shift_budget_metadata",
            passed=False,
            missing_fields=missing,
            summary="Shift budget metadata was dropped during rotation hydration.",
        )

    if isinstance(src_budget, Mapping):
        if not isinstance(rot_budget, Mapping):
            return HydrationCategoryDiff(
                category="shift_budget_metadata",
                passed=False,
                missing_fields=tuple(sorted(str(k) for k in src_budget)),
                summary="Shift budget metadata structure was lost during rotation hydration.",
            )
        missing_fields = sorted(
            str(k) for k in src_budget if k not in rot_budget or rot_budget[k] is None
        )
        if missing_fields:
            return HydrationCategoryDiff(
                category="shift_budget_metadata",
                passed=False,
                missing_fields=tuple(missing_fields),
                summary=f"Shift budget metadata missing fields: {', '.join(missing_fields)}.",
            )
        return HydrationCategoryDiff(
            category="shift_budget_metadata",
            passed=True,
            summary=f"Shift budget metadata preserved ({len(src_budget)} field(s)).",
        )

    if src_budget != rot_budget:
        return HydrationCategoryDiff(
            category="shift_budget_metadata",
            passed=False,
            missing_fields=("shift_budget_metadata",),
            summary="Shift budget metadata value changed during rotation.",
        )
    return HydrationCategoryDiff(
        category="shift_budget_metadata",
        passed=True,
        summary="Shift budget metadata preserved.",
    )


def verify_rotation_hydration(
    source_handoff: Mapping[str, Any],
    rotated_snapshot: Mapping[str, Any],
    *,
    rotated_card: Mapping[str, Any] | None = None,
    old_cid: str = "",
    new_cid: str = "",
) -> RotationHydrationReceipt:
    """Verify lossless continuity from prewarm/source handoff to rotated snapshot."""
    src_capsule = _extract_capsule(source_handoff)
    rot_capsule = _extract_capsule(rotated_snapshot)
    rot_root: Mapping[str, Any] = rotated_snapshot
    if rotated_card is not None and not rot_capsule:
        rot_capsule = _extract_capsule(rotated_card)

    diffs = (
        _check_active_mission(src_capsule, source_handoff, rot_capsule, rot_root),
        _check_open_lanes(src_capsule, source_handoff, rot_capsule, rot_root),
        _check_pending_receipts(src_capsule, source_handoff, rot_capsule, rot_root),
        _check_shift_budget_metadata(src_capsule, source_handoff, rot_capsule, rot_root),
    )
    passed = all(diff.passed for diff in diffs)
    if passed:
        summary = "Rotation hydration verified: all handoff continuity checks passed."
    else:
        failed_names = ", ".join(diff.category for diff in diffs if not diff.passed)
        summary = f"Rotation hydration failed closed on: {failed_names}."

    return RotationHydrationReceipt(
        passed=passed,
        old_cid=old_cid or str(rotated_snapshot.get("old_cid", "")),
        new_cid=new_cid or str(rotated_snapshot.get("new_cid", "")),
        categories=diffs,
        summary=summary,
    )


__all__ = [
    "ORGAN_ID",
    "SCHEMA_VERSION",
    "HydrationCategoryDiff",
    "RotationHydrationError",
    "RotationHydrationReceipt",
    "verify_rotation_hydration",
]
