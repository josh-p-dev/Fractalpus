"""Gen-3 organ cell: ``world_fabric_dirty_tile`` — spatial dirty-tile grounding cache."""

from __future__ import annotations

import base64
import threading
from pathlib import Path
from typing import Any

from fractalpus.world_fabric.dirty_tile_index import DirtyTileIndex

ORGAN_META: dict[str, Any] = {
    "name": "world_fabric_dirty_tile",
    "description": "Thread-safe dirty-tile frame hasher and UIA/SoM/Jev grounding box spatial cache",
    "priority": 54,
    "tags": ("world_fabric", "dirty_tile", "grounding_cache"),
}

_STORE_LOCK = threading.RLock()
_INDEX_STORE: dict[str, DirtyTileIndex] = {}


def _get_index(index_key: str, tile_size: int | None = None) -> DirtyTileIndex:
    with _STORE_LOCK:
        existing = _INDEX_STORE.get(index_key)
        if existing is not None:
            return existing
        resolved_tile_size = 64 if tile_size is None else int(tile_size)
        created = DirtyTileIndex(tile_size=resolved_tile_size)
        _INDEX_STORE[index_key] = created
        return created


def _decode_frame_bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return base64.b64decode(value)
    raise ValueError(
        f"frame_bytes must be bytes, bytearray, or base64 str, got {type(value).__name__}"
    )


def _as_bbox_tuple(value: Any) -> tuple[int, int, int, int]:
    if isinstance(value, (list, tuple)) and len(value) == 4:
        return (int(value[0]), int(value[1]), int(value[2]), int(value[3]))
    raise ValueError(f"bbox/region must be a 4-element list or tuple, got {value!r}")


def _error(message: str, repo_root: Path) -> dict[str, Any]:
    return {
        "ok": False,
        "organ": ORGAN_META["name"],
        "error": message,
        "repo_root": str(repo_root),
    }


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch dirty-tile spatial cache operations."""
    action = str(args.get("action", "status") or "status").strip().lower()
    index_key = str(args.get("index_key", "default") or "default")

    try:
        tile_size_arg = args.get("tile_size")
        tile_size = int(tile_size_arg) if tile_size_arg is not None else None
        idx = _get_index(index_key, tile_size=tile_size)

        if action == "status":
            return {
                "ok": True,
                "organ": ORGAN_META["name"],
                "action": "status",
                "index_key": index_key,
                "stats": idx.snapshot_stats(),
                "repo_root": str(repo_root),
            }

        if action == "update_frame":
            frame_bytes = _decode_frame_bytes(args["frame_bytes"])
            width = int(args["width"])
            height = int(args["height"])
            channels = int(args.get("channels", 4))
            frame_id = args.get("frame_id")
            diff = idx.update_frame(
                frame_bytes,
                width,
                height,
                channels=channels,
                frame_id=str(frame_id) if frame_id is not None else None,
            )
            registered_boxes: list[dict[str, Any]] = []
            for box_spec in args.get("register_boxes") or ():
                entry = idx.register_box(
                    str(box_spec["box_id"]),
                    _as_bbox_tuple(box_spec["bbox"]),
                    source=str(box_spec.get("source", "uia")),
                    label=str(box_spec.get("label", "")),
                    confidence=float(box_spec.get("confidence", 1.0)),
                    metadata=box_spec.get("metadata"),
                )
                registered_boxes.append(entry.to_dict())

            return {
                "ok": True,
                "organ": ORGAN_META["name"],
                "action": "update_frame",
                "index_key": index_key,
                "frame_id": diff.frame_id,
                "frame_version": diff.frame_version,
                "width": diff.width,
                "height": diff.height,
                "tile_size": diff.tile_size,
                "total_tiles": diff.total_tiles,
                "dirty_tiles": [list(t) for t in diff.dirty_tiles],
                "clean_tiles_count": diff.clean_tiles_count,
                "invalidated_box_ids": list(diff.invalidated_box_ids),
                "preserved_box_count": diff.preserved_box_count,
                "registered_boxes": registered_boxes,
                "stats": idx.snapshot_stats(),
                "repo_root": str(repo_root),
            }

        if action in {"register_box", "put_box"}:
            entry = idx.register_box(
                str(args["box_id"]),
                _as_bbox_tuple(args["bbox"]),
                source=str(args.get("source", "uia")),
                label=str(args.get("label", "")),
                confidence=float(args.get("confidence", 1.0)),
                metadata=args.get("metadata"),
            )
            return {
                "ok": True,
                "organ": ORGAN_META["name"],
                "action": action,
                "index_key": index_key,
                "box": entry.to_dict(),
                "stats": idx.snapshot_stats(),
                "repo_root": str(repo_root),
            }

        if action == "query_box":
            box_id = args.get("box_id")
            region_arg = args.get("region")
            point_arg = args.get("point")
            source_arg = args.get("source")
            region = _as_bbox_tuple(region_arg) if region_arg is not None else None
            point = (
                (int(point_arg[0]), int(point_arg[1]))
                if point_arg is not None
                else None
            )
            result = idx.query_box(
                box_id=str(box_id) if box_id is not None else None,
                region=region,
                point=point,
                source=str(source_arg) if source_arg is not None else None,
            )
            if box_id is not None:
                return {
                    "ok": True,
                    "organ": ORGAN_META["name"],
                    "action": "query_box",
                    "index_key": index_key,
                    "box": result.to_dict() if result is not None else None,
                    "stats": idx.snapshot_stats(),
                    "repo_root": str(repo_root),
                }
            return {
                "ok": True,
                "organ": ORGAN_META["name"],
                "action": "query_box",
                "index_key": index_key,
                "boxes": [item.to_dict() for item in result],  # type: ignore[union-attr]
                "stats": idx.snapshot_stats(),
                "repo_root": str(repo_root),
            }

        if action == "invalidate_region":
            if "region" in args and args["region"] is not None:
                x, y, w, h = _as_bbox_tuple(args["region"])
            else:
                x = int(args["x"])
                y = int(args["y"])
                w = int(args["width"])
                h = int(args["height"])
            reason = str(args.get("reason", "region_mutation"))
            res = idx.invalidate_region(x, y, w, h, reason=reason)
            return {
                "ok": True,
                "organ": ORGAN_META["name"],
                "action": "invalidate_region",
                "index_key": index_key,
                "region": list(res.region),
                "reason": res.reason,
                "touched_tiles": [list(t) for t in res.touched_tiles],
                "invalidated_box_ids": list(res.invalidated_box_ids),
                "remaining_box_count": res.remaining_box_count,
                "stats": idx.snapshot_stats(),
                "repo_root": str(repo_root),
            }

        return _error(f"Unknown world_fabric_dirty_tile action: {action!r}", repo_root)
    except (KeyError, TypeError, ValueError) as exc:
        return _error(str(exc), repo_root)
