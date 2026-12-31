"""Gen-3 organ cell: ``ghost_hands_seat_perception`` — seat runtime & pixel-delta perception."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.perception import (
    build_som_index,
    compute_pixel_delta,
    dispatch_perception,
)
from fractalpus.ghost_hands.seat_runtime import (
    SeatRuntimeManager,
    dispatch_seat_runtime,
)

ORGAN_META: dict[str, Any] = {
    "name": "ghost_hands_seat_perception",
    "description": "Unified Ghost Hands dual-surface seat runtime & real pixel-delta perception organ",
    "priority": 52,
    "tags": ("ghost_hands", "seat_runtime", "perception"),
}

_SEAT_ACTIONS = frozenset({"status", "probe", "list-surfaces"})


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch Ghost Hands seat runtime and pixel-delta perception actions."""
    action = str(args.get("action", "status") or "status").strip().lower()

    if action in _SEAT_ACTIONS:
        result = dispatch_seat_runtime(action)
        manager = SeatRuntimeManager()
        return {
            **result,
            "organ": ORGAN_META["name"],
            "active_seats": manager.list_seats(),
            "repo_root": str(repo_root),
        }

    if action == "perception-status":
        result = dispatch_perception("status")
        return {
            **result,
            "organ": ORGAN_META["name"],
            "som_indexer": build_som_index.__name__,
            "repo_root": str(repo_root),
        }

    if action == "pixel-delta":
        before = args.get("before")
        after = args.get("after")
        if isinstance(before, (bytes, bytearray)) and isinstance(after, (bytes, bytearray)):
            delta = compute_pixel_delta(bytes(before), bytes(after))
            return {
                "ok": True,
                "organ": ORGAN_META["name"],
                "action": "pixel-delta",
                "changed_pixels": delta.changed_pixels,
                "total_pixels": delta.total_pixels,
                "changed_ratio": delta.changed_ratio,
                "changed_bbox": delta.changed_bbox,
                "before_sha256": delta.before_sha256,
                "after_sha256": delta.after_sha256,
                "repo_root": str(repo_root),
            }
        result = dispatch_perception("pixel-delta", before=before, after=after)
        return {
            **result,
            "organ": ORGAN_META["name"],
            "repo_root": str(repo_root),
        }

    return {
        "ok": False,
        "organ": ORGAN_META["name"],
        "error": f"Unknown ghost_hands_seat_perception action: {action!r}",
        "repo_root": str(repo_root),
    }
