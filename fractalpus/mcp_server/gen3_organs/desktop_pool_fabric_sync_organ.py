"""Gen-3 organ cell: ``desktop_pool_fabric_sync`` — multi-seat World-Fabric cache bridge."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.fabric_sync_bridge import (
    DesktopPoolFabricSyncBridge,
    verify_witness_receipt,
)
from fractalpus.world_fabric.freshness_decay import FreshnessSignals

ORGAN_META: dict[str, Any] = {
    "name": "desktop_pool_fabric_sync",
    "description": (
        "Multi-seat Desktop Pool World-Fabric cache bridge organ "
        "(write-back, O(1) dirty-tile read-share, freshness decay, compounding witness)"
    ),
    "priority": 57,
    "tags": ("desktop_pool", "world_fabric", "fabric_sync", "read_share"),
}

_REGISTRY_LOCK = threading.RLock()
_BRIDGES: dict[tuple[str, str], DesktopPoolFabricSyncBridge] = {}


def _get_bridge(
    repo_root: Path,
    pool_id: str,
    *,
    reset: bool = False,
    tile_size: int = 64,
) -> DesktopPoolFabricSyncBridge:
    key = (str(repo_root), pool_id)
    with _REGISTRY_LOCK:
        if reset or key not in _BRIDGES:
            _BRIDGES[key] = DesktopPoolFabricSyncBridge(tile_size=tile_size)
        return _BRIDGES[key]


def _parse_bbox(raw: Any) -> tuple[int, int, int, int] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    coords: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            return None
        coords.append(item)
    return (coords[0], coords[1], coords[2], coords[3])


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch Desktop Pool World-Fabric cache bridge actions."""
    action = str(args.get("action", "status") or "status").strip().lower()
    pool_id = str(args.get("pool_id", "default") or "default")
    reset = bool(args.get("reset", False))
    tile_size = int(args.get("tile_size", 64))
    bridge = _get_bridge(repo_root, pool_id, reset=reset, tile_size=tile_size)

    if action == "status":
        metrics = bridge.get_metrics()
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "status",
            "pool_id": pool_id,
            "active_seats": metrics.active_seats,
            "boxes_cached": metrics.index_stats["boxes_cached"],
            "total_lookups": metrics.scaling.total_lookups,
            "coherency_verified": metrics.scaling.coherency_verified,
            "repo_root": str(repo_root),
        }

    if action == "publish":
        seat_id = args.get("seat_id")
        box_id = args.get("box_id")
        bbox = _parse_bbox(args.get("bbox"))
        if not isinstance(seat_id, str) or not seat_id.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "seat_id must be a non-empty string",
                "repo_root": str(repo_root),
            }
        if not isinstance(box_id, str) or not box_id.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "box_id must be a non-empty string",
                "repo_root": str(repo_root),
            }
        if bbox is None:
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "bbox must be a 4-element integer sequence [x, y, w, h]",
                "repo_root": str(repo_root),
            }

        entry = bridge.publish_grounding(
            seat_id,
            box_id,
            bbox,
            source=str(args.get("source", "uia") or "uia"),
            label=str(args.get("label", "") or ""),
            confidence=float(args.get("confidence", 1.0)),
            cached_at=(
                float(args["cached_at"]) if args.get("cached_at") is not None else None
            ),
            metadata=(
                dict(args["metadata"]) if isinstance(args.get("metadata"), dict) else None
            ),
        )
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "publish",
            "pool_id": pool_id,
            "entry": entry.to_dict(),
            "repo_root": str(repo_root),
        }

    if action == "lookup":
        seat_id = args.get("seat_id")
        box_id = args.get("box_id")
        if not isinstance(seat_id, str) or not seat_id.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "seat_id must be a non-empty string",
                "repo_root": str(repo_root),
            }
        if not isinstance(box_id, str) or not box_id.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "box_id must be a non-empty string",
                "repo_root": str(repo_root),
            }

        signals_raw = args.get("signals")
        signals = (
            FreshnessSignals.from_mapping(signals_raw)
            if isinstance(signals_raw, dict)
            else None
        )
        now_ts = float(args["now_ts"]) if args.get("now_ts") is not None else None
        result = bridge.lookup_grounding(
            seat_id,
            box_id,
            signals=signals,
            now_ts=now_ts,
        )
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "lookup",
            "pool_id": pool_id,
            "result": result.to_dict(),
            "repo_root": str(repo_root),
        }

    if action == "invalidate":
        region = _parse_bbox(args.get("region"))
        if region is None:
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "region must be a 4-element integer sequence [x, y, w, h]",
                "repo_root": str(repo_root),
            }
        reason = str(args.get("reason", "region_mutation") or "region_mutation")
        invalidation = bridge.invalidate_dirty_tiles(
            region[0],
            region[1],
            region[2],
            region[3],
            reason=reason,
        )
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "invalidate",
            "pool_id": pool_id,
            "region": list(invalidation.region),
            "reason": invalidation.reason,
            "invalidated_box_ids": list(invalidation.invalidated_box_ids),
            "remaining_box_count": invalidation.remaining_box_count,
            "repo_root": str(repo_root),
        }

    if action == "metrics":
        verification_level = str(
            args.get("verification_level", "unit_verified") or "unit_verified"
        )
        metrics = bridge.get_metrics(verification_level=verification_level)
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "metrics",
            "pool_id": pool_id,
            "metrics": metrics.to_dict(),
            "witness_valid": verify_witness_receipt(metrics.witness_receipt),
            "repo_root": str(repo_root),
        }

    return {
        "ok": False,
        "organ": ORGAN_META["name"],
        "error": f"Unknown desktop_pool_fabric_sync action: {action!r}",
        "repo_root": str(repo_root),
    }
