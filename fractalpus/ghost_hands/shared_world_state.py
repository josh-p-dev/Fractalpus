"""Python bridge and fail-closed parity layer for the S0 Shared World-State Fabric."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import random
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self, TypeVar

from fractalpus.ghost_hands.world_merkle_bridge import fnv1a_64_hex
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_T = TypeVar("_T")

_SQLITE_LOCK_MAX_ATTEMPTS = 20


def _is_sqlite_lock_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _sqlite_retry(fn: Callable[[], _T], *, max_attempts: int = _SQLITE_LOCK_MAX_ATTEMPTS) -> _T:
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_lock_error(exc) or attempt >= max_attempts:
                raise
            time.sleep(0.005 * attempt + random.uniform(0.0, 0.005))
    raise RuntimeError("unreachable")

__all__ = [
    "WORLD_DELTA_INDEX_S0_ENV_VAR",
    "WORLD_STATE_DELTA_S0_ENV_VAR",
    "AtlasEntry",
    "AtlasLookupResult",
    "FabricMetrics",
    "GroundingCacheEntry",
    "GroundingCacheMetrics",
    "GroundingLookupResult",
    "LeaseResult",
    "ResourceLease",
    "SharedWorldStateFabric",
    "SpatialBBox",
    "SpatialTileEntry",
    "batch_query_spatial_dirty_tiles",
    "compute_dynamic_cache_budget",
    "diff_dirty_tiles",
    "discover_delta_s0_binary",
    "discover_spatial_index_s0_binary",
    "lookup_frame_delta",
    "query_spatial_dirty_tiles",
]

WORLD_STATE_DELTA_S0_ENV_VAR: str = "FRACTALPUS_WORLD_STATE_DELTA_S0_BIN"
WORLD_DELTA_INDEX_S0_ENV_VAR: str = "FRACTALPUS_WORLD_DELTA_INDEX_S0_BIN"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_binary_path() -> Path:
    exe = "world_state_s0.exe" if os.name == "nt" else "world_state_s0"
    return _repo_root() / "native" / "world_state_s0" / "target" / "release" / exe


def discover_delta_s0_binary() -> Path | None:
    """Dynamically locate the compiled ``world_state_delta_s0`` native binary if available.

    Search order:
    1. ``FRACTALPUS_WORLD_STATE_DELTA_S0_BIN`` environment variable
    2. ``fractalpus-native/world_state_delta_s0/{target/release,target/debug,target,build/release,build/debug,build,.}``
    3. ``shutil.which("world_state_delta_s0")``
    """
    env_override = os.environ.get(WORLD_STATE_DELTA_S0_ENV_VAR, "").strip()
    if env_override:
        cand = Path(env_override)
        if cand.is_file():
            return cand

    exe_names = (
        ("world_state_delta_s0.exe", "world_state_delta_s0")
        if os.name == "nt"
        else ("world_state_delta_s0",)
    )
    base = _repo_root() / "fractalpus-native" / "world_state_delta_s0"
    subdirs = (
        Path("target") / "release",
        Path("target") / "debug",
        Path("target"),
        Path("build") / "release",
        Path("build") / "debug",
        Path("build"),
        Path("."),
    )
    for subdir in subdirs:
        for exe in exe_names:
            cand = base / subdir / exe
            if cand.is_file():
                return cand

    which_hit = shutil.which("world_state_delta_s0")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand
    return None


def _invoke_delta_s0(payload: dict[str, Any], *, timeout_s: float = 10.0) -> dict[str, Any] | None:
    binary = discover_delta_s0_binary()
    if binary is None:
        return None
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(payload, separators=(",", ":")),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        data = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("ok") is not True:
        return None
    data.setdefault("backend", "blood_s0")
    return data


def _normalize_delta_tiles(raw_tiles: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if isinstance(raw_tiles, Mapping):
        for tile_id, tile_hash in raw_tiles.items():
            items.append({"tile_id": str(tile_id), "hash": str(tile_hash)})
    elif isinstance(raw_tiles, Sequence) and not isinstance(raw_tiles, (str, bytes)):
        for tile in raw_tiles:
            if isinstance(tile, Mapping):
                items.append(
                    {
                        "tile_id": str(tile.get("tile_id", "")),
                        "hash": str(tile.get("hash", "")),
                    }
                )
    items.sort(key=lambda t: t["tile_id"])
    return items


def diff_dirty_tiles(
    prev_tiles: Any,
    curr_tiles: Any,
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Diff two tile snapshots via ``world_state_delta_s0`` (op ``diff_tiles``) with <1ms Python fallback."""
    norm_prev = _normalize_delta_tiles(prev_tiles)
    norm_curr = _normalize_delta_tiles(curr_tiles)
    if prefer_native:
        native = _invoke_delta_s0(
            {"op": "diff_tiles", "prev_tiles": norm_prev, "curr_tiles": norm_curr}
        )
        if native is not None:
            return native

    start_ns = time.perf_counter_ns()
    prev_map = {t["tile_id"]: t["hash"] for t in norm_prev}
    curr_map = {t["tile_id"]: t["hash"] for t in norm_curr}

    dirty_tiles: list[str] = []
    unchanged_count = 0
    for tid in sorted(curr_map):
        if tid in prev_map and prev_map[tid] == curr_map[tid]:
            unchanged_count += 1
        else:
            dirty_tiles.append(tid)

    removed_tiles = [tid for tid in sorted(prev_map) if tid not in curr_map]
    total_tiles = len(curr_map)
    dirty_count = len(dirty_tiles)
    dirty_ratio = 0.0 if total_tiles == 0 else dirty_count / total_tiles

    dirty_part = ",".join(f"{tid}={curr_map[tid]}" for tid in dirty_tiles)
    removed_part = ",".join(removed_tiles)
    delta_hash = fnv1a_64_hex(f"dirty:{dirty_part}|removed:{removed_part}")

    return {
        "ok": True,
        "op": "diff_tiles",
        "backend": "python_fallback",
        "dirty_tiles": dirty_tiles,
        "removed_tiles": removed_tiles,
        "unchanged_count": unchanged_count,
        "dirty_count": dirty_count,
        "total_tiles": total_tiles,
        "dirty_ratio": dirty_ratio,
        "delta_hash": delta_hash,
        "elapsed_ms": round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 4),
    }


def _normalize_frame_delta_entry(entry: Any) -> dict[str, Any]:
    if isinstance(entry, Mapping):
        return {
            "content_key": str(entry.get("content_key", "")),
            "dirty_hash": str(entry.get("dirty_hash", "")),
            "payload_json": str(entry.get("payload_json", "")),
            "updated_at_ms": int(entry.get("updated_at_ms", 0)),
            "ttl_ms": int(entry.get("ttl_ms", 0)),
        }
    return {
        "content_key": str(getattr(entry, "content_key", "")),
        "dirty_hash": str(getattr(entry, "dirty_hash", "")),
        "payload_json": str(getattr(entry, "payload_json", "")),
        "updated_at_ms": int(getattr(entry, "updated_at_ms", 0)),
        "ttl_ms": int(getattr(entry, "ttl_ms", 0)),
    }


def lookup_frame_delta(
    entries: Sequence[Any],
    content_key: str,
    dirty_hash: str,
    now_ms: int | None = None,
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Lookup cached frame delta via ``world_state_delta_s0`` (op ``frame_delta_lookup``) with <1ms Python fallback."""
    key = str(content_key)
    expected_hash = str(dirty_hash)
    ts = _now_ms() if now_ms is None else int(now_ms)
    norm_entries = [_normalize_frame_delta_entry(e) for e in entries]

    if prefer_native:
        native = _invoke_delta_s0(
            {
                "op": "frame_delta_lookup",
                "entries": norm_entries,
                "content_key": key,
                "dirty_hash": expected_hash,
                "now_ms": ts,
            }
        )
        if native is not None:
            return native

    start_ns = time.perf_counter_ns()
    by_key: dict[str, dict[str, Any]] = {}
    for item in norm_entries:
        by_key[item["content_key"]] = item

    found = by_key.get(key)
    if found is None:
        return {
            "ok": True,
            "op": "frame_delta_lookup",
            "backend": "python_fallback",
            "status": "miss",
            "hit": False,
            "payload_json": "",
            "age_ms": 0,
            "elapsed_ms": round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 4),
        }

    age_ms = ts - found["updated_at_ms"] if ts >= found["updated_at_ms"] else 0
    if found["dirty_hash"] != expected_hash:
        status = "stale_dirty_hash"
        hit = False
        payload_json = ""
    elif found["ttl_ms"] > 0 and age_ms >= found["ttl_ms"]:
        status = "expired"
        hit = False
        payload_json = ""
    else:
        status = "hit"
        hit = True
        payload_json = found["payload_json"]

    return {
        "ok": True,
        "op": "frame_delta_lookup",
        "backend": "python_fallback",
        "status": status,
        "hit": hit,
        "payload_json": payload_json,
        "age_ms": age_ms,
        "elapsed_ms": round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 4),
    }


def discover_spatial_index_s0_binary() -> Path | None:
    """Dynamically locate the compiled ``world_delta_index_s0`` native binary if available.

    Search order:
    1. ``FRACTALPUS_WORLD_DELTA_INDEX_S0_BIN`` environment variable
    2. ``fractalpus-native/world_delta_index_s0/{target/release,target/debug,target,build/release,build/debug,build,.}``
    3. ``shutil.which("world_delta_index_s0")``
    """
    env_override = os.environ.get(WORLD_DELTA_INDEX_S0_ENV_VAR, "").strip()
    if env_override:
        cand = Path(env_override)
        return cand if cand.is_file() else None

    exe_names = (
        ("world_delta_index_s0.exe", "world_delta_index_s0")
        if os.name == "nt"
        else ("world_delta_index_s0",)
    )
    base = _repo_root() / "fractalpus-native" / "world_delta_index_s0"
    subdirs = (
        Path("target") / "release",
        Path("target") / "debug",
        Path("target"),
        Path("build") / "release",
        Path("build") / "debug",
        Path("build"),
        Path("."),
    )
    for subdir in subdirs:
        for exe in exe_names:
            cand = base / subdir / exe
            if cand.is_file():
                return cand

    which_hit = shutil.which("world_delta_index_s0")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand
    return None


def _invoke_spatial_index_s0(
    payload: dict[str, Any], *, timeout_s: float = 10.0
) -> dict[str, Any] | None:
    binary = discover_spatial_index_s0_binary()
    if binary is None:
        return None
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(payload, separators=(",", ":")),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        data = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("ok") is not True:
        return None
    data.setdefault("backend", "blood_s0")
    return data


@dataclass(slots=True)
class SpatialBBox:
    x0: int
    y0: int
    x1: int
    y1: int

    def to_dict(self) -> dict[str, int]:
        return {"x0": int(self.x0), "y0": int(self.y0), "x1": int(self.x1), "y1": int(self.y1)}


@dataclass(slots=True)
class SpatialTileEntry:
    tile_id: str
    x0: int
    y0: int
    x1: int
    y1: int
    dirty_hash: str
    payload_json: str = ""
    updated_at_ms: int = 0
    ttl_ms: int = 0
    author_agent_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tile_id": str(self.tile_id),
            "x0": int(self.x0),
            "y0": int(self.y0),
            "x1": int(self.x1),
            "y1": int(self.y1),
            "dirty_hash": str(self.dirty_hash),
            "payload_json": str(self.payload_json),
            "updated_at_ms": int(self.updated_at_ms),
            "ttl_ms": int(self.ttl_ms),
            "author_agent_id": str(self.author_agent_id),
        }


def _normalize_spatial_bbox(bbox: SpatialBBox | Mapping[str, Any]) -> dict[str, int]:
    if isinstance(bbox, SpatialBBox):
        return bbox.to_dict()
    if isinstance(bbox, Mapping):
        return {
            "x0": int(bbox.get("x0", 0)),
            "y0": int(bbox.get("y0", 0)),
            "x1": int(bbox.get("x1", 0)),
            "y1": int(bbox.get("y1", 0)),
        }
    return {
        "x0": int(getattr(bbox, "x0", 0)),
        "y0": int(getattr(bbox, "y0", 0)),
        "x1": int(getattr(bbox, "x1", 0)),
        "y1": int(getattr(bbox, "y1", 0)),
    }


def _normalize_spatial_tile(tile: Any) -> dict[str, Any]:
    if isinstance(tile, SpatialTileEntry):
        return tile.to_dict()
    if isinstance(tile, Mapping):
        return {
            "tile_id": str(tile.get("tile_id", "")),
            "x0": int(tile.get("x0", 0)),
            "y0": int(tile.get("y0", 0)),
            "x1": int(tile.get("x1", 0)),
            "y1": int(tile.get("y1", 0)),
            "dirty_hash": str(tile.get("dirty_hash", "")),
            "payload_json": str(tile.get("payload_json", "")),
            "updated_at_ms": int(tile.get("updated_at_ms", 0)),
            "ttl_ms": int(tile.get("ttl_ms", 0)),
            "author_agent_id": str(tile.get("author_agent_id", "")),
        }
    return {
        "tile_id": str(getattr(tile, "tile_id", "")),
        "x0": int(getattr(tile, "x0", 0)),
        "y0": int(getattr(tile, "y0", 0)),
        "x1": int(getattr(tile, "x1", 0)),
        "y1": int(getattr(tile, "y1", 0)),
        "dirty_hash": str(getattr(tile, "dirty_hash", "")),
        "payload_json": str(getattr(tile, "payload_json", "")),
        "updated_at_ms": int(getattr(tile, "updated_at_ms", 0)),
        "ttl_ms": int(getattr(tile, "ttl_ms", 0)),
        "author_agent_id": str(getattr(tile, "author_agent_id", "")),
    }


def _dedup_spatial_tiles(norm_tiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for tile in norm_tiles:
        tid = tile["tile_id"]
        prev = by_id.get(tid)
        if prev is None or tile["updated_at_ms"] >= prev["updated_at_ms"]:
            by_id[tid] = tile
    return [by_id[tid] for tid in sorted(by_id)]


def _eval_spatial_query_python(
    deduped_tiles: list[dict[str, Any]],
    norm_bbox: dict[str, int],
    ts: int,
    min_freshness: float,
) -> dict[str, Any]:
    qx0 = norm_bbox["x0"]
    qy0 = norm_bbox["y0"]
    qx1 = norm_bbox["x1"]
    qy1 = norm_bbox["y1"]
    qw = qx1 - qx0
    qh = qy1 - qy0

    hits: list[dict[str, Any]] = []
    matched_count = 0
    fresh_hit_count = 0
    expired_count = 0
    stale_count = 0
    freshness_sum = 0.0

    for tile in deduped_tiles:
        tw = tile["x1"] - tile["x0"]
        th = tile["y1"] - tile["y0"]
        if not (
            tw > 0
            and th > 0
            and qw > 0
            and qh > 0
            and tile["x0"] < qx1
            and tile["x1"] > qx0
            and tile["y0"] < qy1
            and tile["y1"] > qy0
        ):
            continue
        matched_count += 1
        age_ms = ts - tile["updated_at_ms"] if ts >= tile["updated_at_ms"] else 0
        ttl_ms = tile["ttl_ms"]
        if ttl_ms == 0:
            freshness = 1.0
        elif age_ms >= ttl_ms:
            freshness = 0.0
        else:
            freshness = 1.0 - (float(age_ms) / float(ttl_ms))

        if ttl_ms > 0 and age_ms >= ttl_ms:
            expired_count += 1
            continue
        if freshness < min_freshness:
            stale_count += 1
            continue

        fresh_hit_count += 1
        freshness_sum += freshness
        ox1 = max(tile["x0"], qx0)
        oy1 = max(tile["y0"], qy0)
        ox2 = min(tile["x1"], qx1)
        oy2 = min(tile["y1"], qy1)
        overlap_area = (ox2 - ox1) * (oy2 - oy1)
        hits.append(
            {
                "tile_id": tile["tile_id"],
                "dirty_hash": tile["dirty_hash"],
                "payload_json": tile["payload_json"],
                "author_agent_id": tile["author_agent_id"],
                "age_ms": age_ms,
                "freshness": freshness,
                "overlap_area": overlap_area,
            }
        )

    hit_rate = 0.0 if matched_count == 0 else float(fresh_hit_count) / float(matched_count)
    mean_freshness = 0.0 if fresh_hit_count == 0 else freshness_sum / float(fresh_hit_count)
    spatial_hash = fnv1a_64_hex(",".join(f"{h['tile_id']}={h['dirty_hash']}" for h in hits))
    return {
        "hits": hits,
        "hit_count": fresh_hit_count,
        "matched_count": matched_count,
        "fresh_hit_count": fresh_hit_count,
        "expired_count": expired_count,
        "stale_count": stale_count,
        "hit_rate": hit_rate,
        "mean_freshness": mean_freshness,
        "spatial_hash": spatial_hash,
    }


def _to_native_spatial_tile(tile: dict[str, Any]) -> dict[str, Any]:
    return {
        "tile_id": tile["tile_id"],
        "x": tile["x0"],
        "y": tile["y0"],
        "w": tile["x1"] - tile["x0"],
        "h": tile["y1"] - tile["y0"],
        "dirty_hash": tile["dirty_hash"],
        "payload_json": tile["payload_json"],
        "author_agent_id": tile["author_agent_id"],
        "updated_at_ms": tile["updated_at_ms"],
        "ttl_ms": tile["ttl_ms"],
    }


def _to_native_query_bbox(bbox: dict[str, int]) -> dict[str, int]:
    return {
        "x": bbox["x0"],
        "y": bbox["y0"],
        "w": bbox["x1"] - bbox["x0"],
        "h": bbox["y1"] - bbox["y0"],
    }


def query_spatial_dirty_tiles(
    tiles: Sequence[Any],
    query_bbox: SpatialBBox | Mapping[str, Any],
    now_ms: int | None = None,
    min_freshness: float = 0.0,
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Query intersecting fresh dirty tiles via ``world_delta_index_s0`` (op ``spatial_query``) with <1ms Python fallback."""
    ts = _now_ms() if now_ms is None else int(now_ms)
    norm_tiles = [_normalize_spatial_tile(t) for t in tiles]
    norm_bbox = _normalize_spatial_bbox(query_bbox)
    min_fresh = float(min_freshness)

    if prefer_native:
        native = _invoke_spatial_index_s0(
            {
                "op": "spatial_query",
                "tiles": [_to_native_spatial_tile(t) for t in norm_tiles],
                "query_bbox": _to_native_query_bbox(norm_bbox),
                "now_ms": ts,
                "min_freshness": min_fresh,
            }
        )
        if native is not None:
            native.setdefault("hit_count", int(native.get("fresh_hit_count", len(native.get("hits", ())))))
            return native

    start_ns = time.perf_counter_ns()
    deduped = _dedup_spatial_tiles(norm_tiles)
    eval_res = _eval_spatial_query_python(deduped, norm_bbox, ts, min_fresh)
    return {
        "ok": True,
        "op": "spatial_query",
        "backend": "python_fallback",
        "hits": eval_res["hits"],
        "hit_count": eval_res["hit_count"],
        "matched_count": eval_res["matched_count"],
        "fresh_hit_count": eval_res["fresh_hit_count"],
        "expired_count": eval_res["expired_count"],
        "stale_count": eval_res["stale_count"],
        "total_indexed": len(deduped),
        "total_tiles": len(deduped),
        "hit_rate": eval_res["hit_rate"],
        "mean_freshness": eval_res["mean_freshness"],
        "spatial_hash": eval_res["spatial_hash"],
        "elapsed_ms": round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 4),
    }


def batch_query_spatial_dirty_tiles(
    tiles: Sequence[Any],
    queries: Sequence[Any],
    now_ms: int | None = None,
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Batch-query spatial dirty tiles via ``world_delta_index_s0`` (op ``batch_spatial_lookup``) with <1ms Python fallback."""
    ts = _now_ms() if now_ms is None else int(now_ms)
    norm_tiles = [_normalize_spatial_tile(t) for t in tiles]
    norm_queries: list[dict[str, Any]] = []
    for idx, q in enumerate(queries):
        if isinstance(q, Mapping) and "query_bbox" in q:
            norm_queries.append(
                {
                    "query_id": str(q.get("query_id", f"q-{idx}")),
                    "query_bbox": _normalize_spatial_bbox(q["query_bbox"]),
                    "min_freshness": float(q.get("min_freshness", 0.0)),
                }
            )
        else:
            norm_queries.append(
                {
                    "query_id": str(q.get("query_id", f"q-{idx}")) if isinstance(q, Mapping) else f"q-{idx}",
                    "query_bbox": _normalize_spatial_bbox(q),
                    "min_freshness": float(q.get("min_freshness", 0.0)) if isinstance(q, Mapping) else 0.0,
                }
            )

    if prefer_native:
        native_queries = [
            {
                "query_id": q["query_id"],
                "x": q["query_bbox"]["x0"],
                "y": q["query_bbox"]["y0"],
                "w": q["query_bbox"]["x1"] - q["query_bbox"]["x0"],
                "h": q["query_bbox"]["y1"] - q["query_bbox"]["y0"],
                "min_freshness": q["min_freshness"],
            }
            for q in norm_queries
        ]
        native = _invoke_spatial_index_s0(
            {
                "op": "batch_spatial_lookup",
                "tiles": [_to_native_spatial_tile(t) for t in norm_tiles],
                "queries": native_queries,
                "now_ms": ts,
            }
        )
        if native is not None:
            native.setdefault("query_count", int(native.get("total_queries", len(native.get("results", ())))))
            for item in native.get("results", ()):
                if isinstance(item, dict):
                    item.setdefault("hit_count", int(item.get("fresh_hit_count", 0)))
            return native

    start_ns = time.perf_counter_ns()
    deduped = _dedup_spatial_tiles(norm_tiles)
    results: list[dict[str, Any]] = []
    total_hits = 0
    total_matched = 0
    freshness_weighted_sum = 0.0
    for q in norm_queries:
        eval_res = _eval_spatial_query_python(
            deduped, q["query_bbox"], ts, q["min_freshness"]
        )
        total_hits += eval_res["fresh_hit_count"]
        total_matched += eval_res["matched_count"]
        freshness_weighted_sum += eval_res["mean_freshness"] * eval_res["fresh_hit_count"]
        results.append(
            {
                "query_id": q["query_id"],
                "hits": eval_res["hits"],
                "hit_count": eval_res["hit_count"],
                "matched_count": eval_res["matched_count"],
                "fresh_hit_count": eval_res["fresh_hit_count"],
                "expired_count": eval_res["expired_count"],
                "stale_count": eval_res["stale_count"],
                "hit_rate": eval_res["hit_rate"],
                "mean_freshness": eval_res["mean_freshness"],
                "spatial_hash": eval_res["spatial_hash"],
            }
        )

    aggregate_hit_rate = 0.0 if total_matched == 0 else float(total_hits) / float(total_matched)
    mean_freshness = 0.0 if total_hits == 0 else freshness_weighted_sum / float(total_hits)
    return {
        "ok": True,
        "op": "batch_spatial_lookup",
        "backend": "python_fallback",
        "results": results,
        "query_count": len(results),
        "total_queries": len(results),
        "total_hits": total_hits,
        "total_matched": total_matched,
        "aggregate_hit_rate": aggregate_hit_rate,
        "mean_freshness": mean_freshness,
        "total_tiles": len(deduped),
        "elapsed_ms": round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 4),
    }


def _read_os_memory_bytes() -> tuple[int, int, str]:
    """Return ``(total_bytes, available_bytes, source)`` from live OS telemetry."""
    if os.name == "nt":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return int(stat.ullTotalPhys), int(stat.ullAvailPhys), "windows_global_memory_status_ex"
        except (AttributeError, OSError, ValueError):
            pass
    else:
        try:
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            total_pages = int(os.sysconf("SC_PHYS_PAGES"))
            total_bytes = page_size * total_pages
            try:
                avail_pages = int(os.sysconf("SC_AVPHYS_PAGES"))
                avail_bytes = page_size * avail_pages
            except (OSError, ValueError):
                avail_bytes = total_bytes // 2
            if total_bytes > 0:
                return total_bytes, max(0, avail_bytes), "posix_sysconf"
        except (AttributeError, OSError, ValueError):
            pass
    return 0, 0, "unavailable"


def compute_dynamic_cache_budget(
    *,
    memory_fraction: float = 0.15,
    avg_entry_bytes: int = 4096,
) -> dict[str, Any]:
    """Advise world-state cache budget from live OS RAM and CPU headroom (no static caps)."""
    if memory_fraction <= 0.0 or memory_fraction > 1.0:
        raise ValueError("memory_fraction must be in (0.0, 1.0]")
    if avg_entry_bytes <= 0:
        raise ValueError("avg_entry_bytes must be positive")

    cpu_count = int(os.cpu_count() or 1)
    total_ram_bytes, available_ram_bytes, source = _read_os_memory_bytes()
    headroom_bytes = available_ram_bytes if available_ram_bytes > 0 else total_ram_bytes
    budget_bytes = int(headroom_bytes * memory_fraction) if headroom_bytes > 0 else 0
    recommended_entries = (budget_bytes // avg_entry_bytes) if budget_bytes > 0 else 0
    return {
        "cpu_count": cpu_count,
        "total_ram_bytes": total_ram_bytes,
        "available_ram_bytes": available_ram_bytes,
        "memory_fraction": memory_fraction,
        "avg_entry_bytes": avg_entry_bytes,
        "budget_bytes": budget_bytes,
        "recommended_entries": recommended_entries,
        "telemetry_source": source,
    }


def _compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(slots=True)
class ResourceLease:
    resource_kind: str
    resource_id: str
    agent_id: str
    lease_token: str
    generation: int
    acquired_at_ms: int
    expires_at_ms: int


@dataclass(slots=True)
class AtlasEntry:
    key: str
    kind: str
    payload_json: str
    dirty_hash: str
    author_agent_id: str
    generation: int
    updated_at_ms: int
    ttl_ms: int


@dataclass(slots=True)
class FabricMetrics:
    active_leases: int
    leases_granted: int
    lease_conflicts: int
    atlas_entries: int
    atlas_hits: int
    atlas_misses: int
    atlas_hit_rate: float
    generation: int
    used_native: bool
    binary_sha256: str
    fallback_reason: str


@dataclass(slots=True)
class LeaseResult:
    ok: bool
    status: str
    lease: ResourceLease | None = None
    holder_agent_id: str = ""
    expires_at_ms: int = 0
    generation: int = 0


@dataclass(slots=True)
class AtlasLookupResult:
    ok: bool
    status: str
    entry: AtlasEntry | None = None
    age_ms: int = 0


@dataclass(slots=True)
class GroundingCacheEntry:
    content_key: str
    dirty_hash: str
    payload_json: str
    model_slug: str
    author_agent_id: str
    confidence: float
    grounding_cost_usd: float
    grounding_latency_ms: float
    generation: int
    updated_at_ms: int
    ttl_ms: int


@dataclass(slots=True)
class GroundingLookupResult:
    ok: bool
    status: str
    entry: GroundingCacheEntry | None = None
    cost_usd: float = 0.0
    age_ms: int = 0
    lookup_latency_ms: float = 0.0


@dataclass(slots=True)
class GroundingCacheMetrics:
    entries: int
    hits: int
    misses: int
    stale_invalidations: int
    hit_rate: float
    saved_cost_usd: float
    mean_hit_latency_ms: float
    mean_age_ms: float
    generation: int


class SharedWorldStateFabric:
    """Shared multi-agent world-state fabric with native S0 dispatch and pure-Python parity.

    Supports both in-memory thread-safe mode (``db_path=None``) and multi-process
    SQLite WAL mode (``db_path=<path>``) with zero artificial concurrency caps.
    """

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        binary_path: str | Path | None = None,
        expected_sha256: str | None = None,
        prefer_native: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._db_path: Path | None = Path(db_path) if db_path is not None else None
        self._conn: sqlite3.Connection | None = None

        # In-memory parity state (used when db_path is None)
        self._leases: dict[tuple[str, str], ResourceLease] = {}
        self._atlas: dict[str, AtlasEntry] = {}
        self._spatial_tiles: dict[str, SpatialTileEntry] = {}
        self._generation: int = 0
        self._leases_granted: int = 0
        self._lease_conflicts: int = 0
        self._atlas_hits: int = 0
        self._atlas_misses: int = 0

        # In-memory grounding cache state (used when db_path is None)
        self._grounding: dict[str, GroundingCacheEntry] = {}
        self._grounding_hits: int = 0
        self._grounding_misses: int = 0
        self._grounding_stale_invalidations: int = 0
        self._grounding_saved_cost_usd: float = 0.0
        self._grounding_hit_latency_sum_ms: float = 0.0
        self._grounding_age_sum_ms: float = 0.0
        self._grounding_generation: int = 0

        # Native backend state
        self._proc: subprocess.Popen[str] | None = None
        self._used_native: bool = False
        self._binary_sha256: str = ""
        self._fallback_reason: str = ""

        if self._db_path is not None:
            self._init_sqlite(self._db_path)

        self._init_native(
            binary_path=binary_path,
            expected_sha256=expected_sha256,
            prefer_native=prefer_native,
        )

    @property
    def used_native(self) -> bool:
        return self._used_native

    @property
    def binary_sha256(self) -> str:
        return self._binary_sha256

    @property
    def fallback_reason(self) -> str:
        return self._fallback_reason

    def _init_sqlite(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute("PRAGMA busy_timeout = 30000")

        def _init_schema() -> None:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leases (
                    resource_kind TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    acquired_at_ms INTEGER NOT NULL,
                    expires_at_ms INTEGER NOT NULL,
                    PRIMARY KEY (resource_kind, resource_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS atlas (
                    key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    dirty_hash TEXT NOT NULL,
                    author_agent_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL,
                    ttl_ms INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS counters (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    generation INTEGER NOT NULL,
                    leases_granted INTEGER NOT NULL,
                    lease_conflicts INTEGER NOT NULL,
                    atlas_hits INTEGER NOT NULL,
                    atlas_misses INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO counters
                    (id, generation, leases_granted, lease_conflicts, atlas_hits, atlas_misses)
                VALUES (1, 0, 0, 0, 0, 0)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS grounding_cache (
                    content_key TEXT PRIMARY KEY,
                    dirty_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    model_slug TEXT NOT NULL,
                    author_agent_id TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    grounding_cost_usd REAL NOT NULL,
                    grounding_latency_ms REAL NOT NULL,
                    generation INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL,
                    ttl_ms INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS grounding_counters (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    generation INTEGER NOT NULL,
                    hits INTEGER NOT NULL,
                    misses INTEGER NOT NULL,
                    stale_invalidations INTEGER NOT NULL,
                    saved_cost_usd REAL NOT NULL,
                    hit_latency_sum_ms REAL NOT NULL,
                    age_sum_ms REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO grounding_counters
                    (id, generation, hits, misses, stale_invalidations, saved_cost_usd, hit_latency_sum_ms, age_sum_ms)
                VALUES (1, 0, 0, 0, 0, 0.0, 0.0, 0.0)
                """
            )

        _sqlite_retry(_init_schema)
        self._conn = conn

    def _sqlite_tx(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        assert self._conn is not None
        conn = self._conn

        def _attempt() -> _T:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return _sqlite_retry(_attempt)

    def _init_native(
        self,
        *,
        binary_path: str | Path | None,
        expected_sha256: str | None,
        prefer_native: bool,
    ) -> None:
        if not prefer_native:
            self._used_native = False
            self._binary_sha256 = ""
            self._fallback_reason = "native_disabled"
            return

        candidate = Path(binary_path) if binary_path is not None else _default_binary_path()
        if not candidate.is_file():
            self._used_native = False
            self._binary_sha256 = ""
            self._fallback_reason = "binary_not_found"
            return

        actual_sha256 = _compute_sha256(candidate)
        self._binary_sha256 = actual_sha256

        if expected_sha256 is not None and actual_sha256.lower() != expected_sha256.strip().lower():
            self._used_native = False
            self._fallback_reason = "sha256_mismatch"
            return

        try:
            proc = subprocess.Popen(
                [str(candidate)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                **windows_silent_subprocess_kwargs(),
            )
        except OSError as exc:
            self._used_native = False
            self._fallback_reason = f"native_spawn_error:{exc}"
            return

        self._proc = proc
        self._used_native = True
        self._fallback_reason = ""

    def _native_call(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            return None
        try:
            proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                raise BrokenPipeError("native process closed stdout")
            data = json.loads(line)
            if not isinstance(data, dict):
                raise TypeError("native response was not a JSON object")
            return data
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            self._disable_native("native_io_error")
            return None

    def _disable_native(self, reason: str) -> None:
        self._used_native = False
        self._fallback_reason = reason
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass

    def acquire_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        ttl_ms: int,
        now_ms: int | None = None,
    ) -> LeaseResult:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "acquire_lease",
                        "resource_kind": resource_kind,
                        "resource_id": resource_id,
                        "agent_id": agent_id,
                        "ttl_ms": int(ttl_ms),
                        "now_ms": ts,
                    }
                )
                if resp is not None:
                    lease_data = resp.get("lease")
                    lease = ResourceLease(**lease_data) if isinstance(lease_data, dict) else None
                    return LeaseResult(
                        ok=bool(resp.get("ok", False)),
                        status=str(resp.get("status", "UNKNOWN")),
                        lease=lease,
                        holder_agent_id=str(resp.get("holder_agent_id", "")),
                        expires_at_ms=int(resp.get("expires_at_ms", 0)),
                        generation=int(resp.get("generation", 0)),
                    )

            if self._conn is not None:
                return self._sqlite_acquire_lease(resource_kind, resource_id, agent_id, int(ttl_ms), ts)
            return self._mem_acquire_lease(resource_kind, resource_id, agent_id, int(ttl_ms), ts)

    def _mem_acquire_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        ttl_ms: int,
        now_ms: int,
    ) -> LeaseResult:
        key = (resource_kind, resource_id)
        existing = self._leases.get(key)
        if existing is not None and now_ms < existing.expires_at_ms and existing.agent_id != agent_id:
            self._lease_conflicts += 1
            return LeaseResult(
                ok=False,
                status="LEASE_CONFLICT",
                lease=None,
                holder_agent_id=existing.agent_id,
                expires_at_ms=existing.expires_at_ms,
                generation=existing.generation,
            )

        self._generation += 1
        self._leases_granted += 1
        token = existing.lease_token if (existing is not None and existing.agent_id == agent_id) else uuid.uuid4().hex
        lease = ResourceLease(
            resource_kind=resource_kind,
            resource_id=resource_id,
            agent_id=agent_id,
            lease_token=token,
            generation=self._generation,
            acquired_at_ms=now_ms,
            expires_at_ms=now_ms + ttl_ms,
        )
        self._leases[key] = lease
        return LeaseResult(
            ok=True,
            status="LEASE_GRANTED",
            lease=lease,
            holder_agent_id=agent_id,
            expires_at_ms=lease.expires_at_ms,
            generation=lease.generation,
        )

    def _sqlite_acquire_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        ttl_ms: int,
        now_ms: int,
    ) -> LeaseResult:
        def _tx(conn: sqlite3.Connection) -> LeaseResult:
            row = conn.execute(
                """
                SELECT agent_id, lease_token, generation, acquired_at_ms, expires_at_ms
                FROM leases
                WHERE resource_kind = ? AND resource_id = ?
                """,
                (resource_kind, resource_id),
            ).fetchone()

            if row is not None:
                holder, existing_token, existing_gen, _, expires_at = row
                if now_ms < expires_at and holder != agent_id:
                    conn.execute(
                        "UPDATE counters SET lease_conflicts = lease_conflicts + 1 WHERE id = 1"
                    )
                    return LeaseResult(
                        ok=False,
                        status="LEASE_CONFLICT",
                        lease=None,
                        holder_agent_id=holder,
                        expires_at_ms=expires_at,
                        generation=existing_gen,
                    )
                token = existing_token if holder == agent_id else uuid.uuid4().hex
            else:
                token = uuid.uuid4().hex

            conn.execute(
                """
                UPDATE counters
                SET generation = generation + 1, leases_granted = leases_granted + 1
                WHERE id = 1
                """
            )
            gen = int(conn.execute("SELECT generation FROM counters WHERE id = 1").fetchone()[0])
            expires_at_ms = now_ms + ttl_ms
            conn.execute(
                """
                INSERT INTO leases
                    (resource_kind, resource_id, agent_id, lease_token, generation, acquired_at_ms, expires_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(resource_kind, resource_id) DO UPDATE SET
                    agent_id = excluded.agent_id,
                    lease_token = excluded.lease_token,
                    generation = excluded.generation,
                    acquired_at_ms = excluded.acquired_at_ms,
                    expires_at_ms = excluded.expires_at_ms
                """,
                (resource_kind, resource_id, agent_id, token, gen, now_ms, expires_at_ms),
            )
            lease = ResourceLease(
                resource_kind=resource_kind,
                resource_id=resource_id,
                agent_id=agent_id,
                lease_token=token,
                generation=gen,
                acquired_at_ms=now_ms,
                expires_at_ms=expires_at_ms,
            )
            return LeaseResult(
                ok=True,
                status="LEASE_GRANTED",
                lease=lease,
                holder_agent_id=agent_id,
                expires_at_ms=expires_at_ms,
                generation=gen,
            )

        return self._sqlite_tx(_tx)

    def renew_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
        ttl_ms: int,
        now_ms: int | None = None,
    ) -> LeaseResult:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "renew_lease",
                        "resource_kind": resource_kind,
                        "resource_id": resource_id,
                        "agent_id": agent_id,
                        "lease_token": lease_token,
                        "ttl_ms": int(ttl_ms),
                        "now_ms": ts,
                    }
                )
                if resp is not None:
                    lease_data = resp.get("lease")
                    lease = ResourceLease(**lease_data) if isinstance(lease_data, dict) else None
                    return LeaseResult(
                        ok=bool(resp.get("ok", False)),
                        status=str(resp.get("status", "UNKNOWN")),
                        lease=lease,
                        holder_agent_id=str(resp.get("holder_agent_id", "")),
                        expires_at_ms=int(resp.get("expires_at_ms", 0)),
                        generation=int(resp.get("generation", 0)),
                    )

            if self._conn is not None:
                return self._sqlite_renew_lease(
                    resource_kind, resource_id, agent_id, lease_token, int(ttl_ms), ts
                )
            return self._mem_renew_lease(
                resource_kind, resource_id, agent_id, lease_token, int(ttl_ms), ts
            )

    def _mem_renew_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
        ttl_ms: int,
        now_ms: int,
    ) -> LeaseResult:
        key = (resource_kind, resource_id)
        existing = self._leases.get(key)
        if existing is None:
            return LeaseResult(ok=False, status="LEASE_NOT_FOUND")
        if now_ms >= existing.expires_at_ms:
            self._leases.pop(key, None)
            return LeaseResult(
                ok=False,
                status="LEASE_EXPIRED",
                holder_agent_id=existing.agent_id,
                expires_at_ms=existing.expires_at_ms,
                generation=existing.generation,
            )
        if existing.agent_id != agent_id or existing.lease_token != lease_token:
            return LeaseResult(
                ok=False,
                status="LEASE_CONFLICT",
                holder_agent_id=existing.agent_id,
                expires_at_ms=existing.expires_at_ms,
                generation=existing.generation,
            )

        self._generation += 1
        lease = ResourceLease(
            resource_kind=resource_kind,
            resource_id=resource_id,
            agent_id=agent_id,
            lease_token=lease_token,
            generation=self._generation,
            acquired_at_ms=now_ms,
            expires_at_ms=now_ms + ttl_ms,
        )
        self._leases[key] = lease
        return LeaseResult(
            ok=True,
            status="LEASE_RENEWED",
            lease=lease,
            holder_agent_id=agent_id,
            expires_at_ms=lease.expires_at_ms,
            generation=lease.generation,
        )

    def _sqlite_renew_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
        ttl_ms: int,
        now_ms: int,
    ) -> LeaseResult:
        def _tx(conn: sqlite3.Connection) -> LeaseResult:
            row = conn.execute(
                """
                SELECT agent_id, lease_token, generation, expires_at_ms
                FROM leases
                WHERE resource_kind = ? AND resource_id = ?
                """,
                (resource_kind, resource_id),
            ).fetchone()
            if row is None:
                return LeaseResult(ok=False, status="LEASE_NOT_FOUND")

            holder, existing_token, existing_gen, expires_at = row
            if now_ms >= expires_at:
                conn.execute(
                    "DELETE FROM leases WHERE resource_kind = ? AND resource_id = ?",
                    (resource_kind, resource_id),
                )
                return LeaseResult(
                    ok=False,
                    status="LEASE_EXPIRED",
                    holder_agent_id=holder,
                    expires_at_ms=expires_at,
                    generation=existing_gen,
                )
            if holder != agent_id or existing_token != lease_token:
                return LeaseResult(
                    ok=False,
                    status="LEASE_CONFLICT",
                    holder_agent_id=holder,
                    expires_at_ms=expires_at,
                    generation=existing_gen,
                )

            conn.execute("UPDATE counters SET generation = generation + 1 WHERE id = 1")
            gen = int(conn.execute("SELECT generation FROM counters WHERE id = 1").fetchone()[0])
            new_expires = now_ms + ttl_ms
            conn.execute(
                """
                UPDATE leases
                SET generation = ?, acquired_at_ms = ?, expires_at_ms = ?
                WHERE resource_kind = ? AND resource_id = ?
                """,
                (gen, now_ms, new_expires, resource_kind, resource_id),
            )
            lease = ResourceLease(
                resource_kind=resource_kind,
                resource_id=resource_id,
                agent_id=agent_id,
                lease_token=lease_token,
                generation=gen,
                acquired_at_ms=now_ms,
                expires_at_ms=new_expires,
            )
            return LeaseResult(
                ok=True,
                status="LEASE_RENEWED",
                lease=lease,
                holder_agent_id=agent_id,
                expires_at_ms=new_expires,
                generation=gen,
            )

        return self._sqlite_tx(_tx)

    def release_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
    ) -> LeaseResult:
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "release_lease",
                        "resource_kind": resource_kind,
                        "resource_id": resource_id,
                        "agent_id": agent_id,
                        "lease_token": lease_token,
                    }
                )
                if resp is not None:
                    lease_data = resp.get("lease")
                    lease = ResourceLease(**lease_data) if isinstance(lease_data, dict) else None
                    return LeaseResult(
                        ok=bool(resp.get("ok", False)),
                        status=str(resp.get("status", "UNKNOWN")),
                        lease=lease,
                        holder_agent_id=str(resp.get("holder_agent_id", "")),
                        expires_at_ms=int(resp.get("expires_at_ms", 0)),
                        generation=int(resp.get("generation", 0)),
                    )

            if self._conn is not None:
                return self._sqlite_release_lease(resource_kind, resource_id, agent_id, lease_token)
            return self._mem_release_lease(resource_kind, resource_id, agent_id, lease_token)

    def _mem_release_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
    ) -> LeaseResult:
        key = (resource_kind, resource_id)
        existing = self._leases.get(key)
        if existing is None:
            return LeaseResult(ok=False, status="LEASE_NOT_FOUND")
        if existing.agent_id != agent_id or existing.lease_token != lease_token:
            return LeaseResult(
                ok=False,
                status="LEASE_CONFLICT",
                holder_agent_id=existing.agent_id,
                expires_at_ms=existing.expires_at_ms,
                generation=existing.generation,
            )
        self._leases.pop(key, None)
        return LeaseResult(
            ok=True,
            status="LEASE_RELEASED",
            lease=None,
            holder_agent_id=agent_id,
            expires_at_ms=existing.expires_at_ms,
            generation=existing.generation,
        )

    def _sqlite_release_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
    ) -> LeaseResult:
        def _tx(conn: sqlite3.Connection) -> LeaseResult:
            row = conn.execute(
                """
                SELECT agent_id, lease_token, generation, expires_at_ms
                FROM leases
                WHERE resource_kind = ? AND resource_id = ?
                """,
                (resource_kind, resource_id),
            ).fetchone()
            if row is None:
                return LeaseResult(ok=False, status="LEASE_NOT_FOUND")

            holder, existing_token, existing_gen, expires_at = row
            if holder != agent_id or existing_token != lease_token:
                return LeaseResult(
                    ok=False,
                    status="LEASE_CONFLICT",
                    holder_agent_id=holder,
                    expires_at_ms=expires_at,
                    generation=existing_gen,
                )

            conn.execute(
                "DELETE FROM leases WHERE resource_kind = ? AND resource_id = ?",
                (resource_kind, resource_id),
            )
            return LeaseResult(
                ok=True,
                status="LEASE_RELEASED",
                lease=None,
                holder_agent_id=agent_id,
                expires_at_ms=expires_at,
                generation=existing_gen,
            )

        return self._sqlite_tx(_tx)

    def put_atlas(
        self,
        key: str,
        kind: str,
        payload_json: str,
        dirty_hash: str,
        author_agent_id: str,
        ttl_ms: int,
        now_ms: int | None = None,
    ) -> AtlasEntry:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "put_atlas",
                        "key": key,
                        "kind": kind,
                        "payload_json": payload_json,
                        "dirty_hash": dirty_hash,
                        "author_agent_id": author_agent_id,
                        "ttl_ms": int(ttl_ms),
                        "now_ms": ts,
                    }
                )
                if resp is not None and isinstance(resp.get("entry"), dict):
                    return AtlasEntry(**resp["entry"])

            if self._conn is not None:
                return self._sqlite_put_atlas(
                    key, kind, payload_json, dirty_hash, author_agent_id, int(ttl_ms), ts
                )
            return self._mem_put_atlas(
                key, kind, payload_json, dirty_hash, author_agent_id, int(ttl_ms), ts
            )

    def _mem_put_atlas(
        self,
        key: str,
        kind: str,
        payload_json: str,
        dirty_hash: str,
        author_agent_id: str,
        ttl_ms: int,
        now_ms: int,
    ) -> AtlasEntry:
        self._generation += 1
        entry = AtlasEntry(
            key=key,
            kind=kind,
            payload_json=payload_json,
            dirty_hash=dirty_hash,
            author_agent_id=author_agent_id,
            generation=self._generation,
            updated_at_ms=now_ms,
            ttl_ms=ttl_ms,
        )
        self._atlas[key] = entry
        return entry

    def _sqlite_put_atlas(
        self,
        key: str,
        kind: str,
        payload_json: str,
        dirty_hash: str,
        author_agent_id: str,
        ttl_ms: int,
        now_ms: int,
    ) -> AtlasEntry:
        def _tx(conn: sqlite3.Connection) -> AtlasEntry:
            conn.execute("UPDATE counters SET generation = generation + 1 WHERE id = 1")
            gen = int(conn.execute("SELECT generation FROM counters WHERE id = 1").fetchone()[0])
            conn.execute(
                """
                INSERT INTO atlas
                    (key, kind, payload_json, dirty_hash, author_agent_id, generation, updated_at_ms, ttl_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    kind = excluded.kind,
                    payload_json = excluded.payload_json,
                    dirty_hash = excluded.dirty_hash,
                    author_agent_id = excluded.author_agent_id,
                    generation = excluded.generation,
                    updated_at_ms = excluded.updated_at_ms,
                    ttl_ms = excluded.ttl_ms
                """,
                (key, kind, payload_json, dirty_hash, author_agent_id, gen, now_ms, ttl_ms),
            )
            return AtlasEntry(
                key=key,
                kind=kind,
                payload_json=payload_json,
                dirty_hash=dirty_hash,
                author_agent_id=author_agent_id,
                generation=gen,
                updated_at_ms=now_ms,
                ttl_ms=ttl_ms,
            )

        return self._sqlite_tx(_tx)

    def get_atlas(
        self,
        key: str,
        expected_dirty_hash: str = "",
        now_ms: int | None = None,
    ) -> AtlasLookupResult:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "get_atlas",
                        "key": key,
                        "expected_dirty_hash": expected_dirty_hash,
                        "now_ms": ts,
                    }
                )
                if resp is not None:
                    entry_data = resp.get("entry")
                    entry = AtlasEntry(**entry_data) if isinstance(entry_data, dict) else None
                    return AtlasLookupResult(
                        ok=bool(resp.get("ok", False)),
                        status=str(resp.get("status", "UNKNOWN")),
                        entry=entry,
                        age_ms=int(resp.get("age_ms", 0)),
                    )

            if self._conn is not None:
                return self._sqlite_get_atlas(key, expected_dirty_hash, ts)
            return self._mem_get_atlas(key, expected_dirty_hash, ts)

    def _mem_get_atlas(
        self,
        key: str,
        expected_dirty_hash: str,
        now_ms: int,
    ) -> AtlasLookupResult:
        entry = self._atlas.get(key)
        if entry is None:
            self._atlas_misses += 1
            return AtlasLookupResult(ok=False, status="ATLAS_MISS", entry=None, age_ms=0)

        age_ms = now_ms - entry.updated_at_ms
        if age_ms > entry.ttl_ms:
            self._atlas.pop(key, None)
            self._atlas_misses += 1
            return AtlasLookupResult(ok=False, status="ATLAS_EXPIRED", entry=None, age_ms=age_ms)

        if expected_dirty_hash and expected_dirty_hash != entry.dirty_hash:
            self._atlas_misses += 1
            return AtlasLookupResult(
                ok=False,
                status="DIRTY_HASH_MISMATCH",
                entry=None,
                age_ms=age_ms,
            )

        self._atlas_hits += 1
        return AtlasLookupResult(ok=True, status="ATLAS_HIT", entry=entry, age_ms=age_ms)

    def _sqlite_get_atlas(
        self,
        key: str,
        expected_dirty_hash: str,
        now_ms: int,
    ) -> AtlasLookupResult:
        def _tx(conn: sqlite3.Connection) -> AtlasLookupResult:
            row = conn.execute(
                """
                SELECT key, kind, payload_json, dirty_hash, author_agent_id, generation, updated_at_ms, ttl_ms
                FROM atlas
                WHERE key = ?
                """,
                (key,),
            ).fetchone()
            if row is None:
                conn.execute("UPDATE counters SET atlas_misses = atlas_misses + 1 WHERE id = 1")
                return AtlasLookupResult(ok=False, status="ATLAS_MISS", entry=None, age_ms=0)

            entry = AtlasEntry(*row)
            age_ms = now_ms - entry.updated_at_ms
            if age_ms > entry.ttl_ms:
                conn.execute("DELETE FROM atlas WHERE key = ?", (key,))
                conn.execute("UPDATE counters SET atlas_misses = atlas_misses + 1 WHERE id = 1")
                return AtlasLookupResult(ok=False, status="ATLAS_EXPIRED", entry=None, age_ms=age_ms)

            if expected_dirty_hash and expected_dirty_hash != entry.dirty_hash:
                conn.execute("UPDATE counters SET atlas_misses = atlas_misses + 1 WHERE id = 1")
                return AtlasLookupResult(
                    ok=False,
                    status="DIRTY_HASH_MISMATCH",
                    entry=None,
                    age_ms=age_ms,
                )

            conn.execute("UPDATE counters SET atlas_hits = atlas_hits + 1 WHERE id = 1")
            return AtlasLookupResult(ok=True, status="ATLAS_HIT", entry=entry, age_ms=age_ms)

        return self._sqlite_tx(_tx)

    def invalidate_atlas(self, key_or_dirty_hash: str) -> int:
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "invalidate_atlas",
                        "key_or_dirty_hash": key_or_dirty_hash,
                    }
                )
                if resp is not None:
                    return int(resp.get("removed_count", 0))

            if self._conn is not None:
                return self._sqlite_invalidate_atlas(key_or_dirty_hash)
            return self._mem_invalidate_atlas(key_or_dirty_hash)

    def _mem_invalidate_atlas(self, key_or_dirty_hash: str) -> int:
        to_delete = [
            k
            for k, entry in self._atlas.items()
            if k == key_or_dirty_hash or entry.dirty_hash == key_or_dirty_hash
        ]
        for k in to_delete:
            self._atlas.pop(k, None)
        return len(to_delete)

    def _sqlite_invalidate_atlas(self, key_or_dirty_hash: str) -> int:
        def _tx(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                "DELETE FROM atlas WHERE key = ? OR dirty_hash = ?",
                (key_or_dirty_hash, key_or_dirty_hash),
            )
            return int(cur.rowcount or 0)

        return self._sqlite_tx(_tx)

    def metrics(self) -> FabricMetrics:
        with self._lock:
            if self._used_native:
                resp = self._native_call({"op": "metrics"})
                if resp is not None:
                    m = resp.get("metrics") if isinstance(resp.get("metrics"), dict) else resp
                    hits = int(m.get("atlas_hits", 0))
                    misses = int(m.get("atlas_misses", 0))
                    total = hits + misses
                    hit_rate = float(hits / total) if total > 0 else 0.0
                    return FabricMetrics(
                        active_leases=int(m.get("active_leases", 0)),
                        leases_granted=int(m.get("leases_granted", 0)),
                        lease_conflicts=int(m.get("lease_conflicts", 0)),
                        atlas_entries=int(m.get("atlas_entries", 0)),
                        atlas_hits=hits,
                        atlas_misses=misses,
                        atlas_hit_rate=hit_rate,
                        generation=int(m.get("generation", 0)),
                        used_native=self._used_native,
                        binary_sha256=self._binary_sha256,
                        fallback_reason=self._fallback_reason,
                    )

            if self._conn is not None:
                return self._sqlite_metrics()
            return self._mem_metrics()

    def _mem_metrics(self) -> FabricMetrics:
        total = self._atlas_hits + self._atlas_misses
        hit_rate = float(self._atlas_hits / total) if total > 0 else 0.0
        return FabricMetrics(
            active_leases=len(self._leases),
            leases_granted=self._leases_granted,
            lease_conflicts=self._lease_conflicts,
            atlas_entries=len(self._atlas),
            atlas_hits=self._atlas_hits,
            atlas_misses=self._atlas_misses,
            atlas_hit_rate=hit_rate,
            generation=self._generation,
            used_native=self._used_native,
            binary_sha256=self._binary_sha256,
            fallback_reason=self._fallback_reason,
        )

    def _sqlite_metrics(self) -> FabricMetrics:
        def _tx(conn: sqlite3.Connection) -> FabricMetrics:
            active_leases = int(conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0])
            atlas_entries = int(conn.execute("SELECT COUNT(*) FROM atlas").fetchone()[0])
            generation, leases_granted, lease_conflicts, atlas_hits, atlas_misses = conn.execute(
                """
                SELECT generation, leases_granted, lease_conflicts, atlas_hits, atlas_misses
                FROM counters
                WHERE id = 1
                """
            ).fetchone()
            total = atlas_hits + atlas_misses
            hit_rate = float(atlas_hits / total) if total > 0 else 0.0
            return FabricMetrics(
                active_leases=active_leases,
                leases_granted=int(leases_granted),
                lease_conflicts=int(lease_conflicts),
                atlas_entries=atlas_entries,
                atlas_hits=int(atlas_hits),
                atlas_misses=int(atlas_misses),
                atlas_hit_rate=hit_rate,
                generation=int(generation),
                used_native=self._used_native,
                binary_sha256=self._binary_sha256,
                fallback_reason=self._fallback_reason,
            )

        return self._sqlite_tx(_tx)

    def put_grounding(
        self,
        content_key: str,
        dirty_hash: str,
        payload_json: str,
        author_agent_id: str,
        ttl_ms: int = 60_000,
        *,
        model_slug: str = "jev-1.16.0",
        confidence: float = 0.99,
        grounding_cost_usd: float = 0.0025,
        grounding_latency_ms: float = 18.0,
        now_ms: int | None = None,
    ) -> GroundingCacheEntry:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._conn is not None:
                return self._sqlite_put_grounding(
                    content_key=content_key,
                    dirty_hash=dirty_hash,
                    payload_json=payload_json,
                    author_agent_id=author_agent_id,
                    ttl_ms=int(ttl_ms),
                    model_slug=model_slug,
                    confidence=float(confidence),
                    grounding_cost_usd=float(grounding_cost_usd),
                    grounding_latency_ms=float(grounding_latency_ms),
                    now_ms=ts,
                )
            return self._mem_put_grounding(
                content_key=content_key,
                dirty_hash=dirty_hash,
                payload_json=payload_json,
                author_agent_id=author_agent_id,
                ttl_ms=int(ttl_ms),
                model_slug=model_slug,
                confidence=float(confidence),
                grounding_cost_usd=float(grounding_cost_usd),
                grounding_latency_ms=float(grounding_latency_ms),
                now_ms=ts,
            )

    def _mem_put_grounding(
        self,
        *,
        content_key: str,
        dirty_hash: str,
        payload_json: str,
        author_agent_id: str,
        ttl_ms: int,
        model_slug: str,
        confidence: float,
        grounding_cost_usd: float,
        grounding_latency_ms: float,
        now_ms: int,
    ) -> GroundingCacheEntry:
        self._grounding_generation += 1
        entry = GroundingCacheEntry(
            content_key=content_key,
            dirty_hash=dirty_hash,
            payload_json=payload_json,
            model_slug=model_slug,
            author_agent_id=author_agent_id,
            confidence=confidence,
            grounding_cost_usd=grounding_cost_usd,
            grounding_latency_ms=grounding_latency_ms,
            generation=self._grounding_generation,
            updated_at_ms=now_ms,
            ttl_ms=ttl_ms,
        )
        self._grounding[content_key] = entry
        return entry

    def _sqlite_put_grounding(
        self,
        *,
        content_key: str,
        dirty_hash: str,
        payload_json: str,
        author_agent_id: str,
        ttl_ms: int,
        model_slug: str,
        confidence: float,
        grounding_cost_usd: float,
        grounding_latency_ms: float,
        now_ms: int,
    ) -> GroundingCacheEntry:
        def _tx(conn: sqlite3.Connection) -> GroundingCacheEntry:
            conn.execute("UPDATE grounding_counters SET generation = generation + 1 WHERE id = 1")
            gen = int(conn.execute("SELECT generation FROM grounding_counters WHERE id = 1").fetchone()[0])
            conn.execute(
                """
                INSERT INTO grounding_cache
                    (content_key, dirty_hash, payload_json, model_slug, author_agent_id, confidence,
                     grounding_cost_usd, grounding_latency_ms, generation, updated_at_ms, ttl_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(content_key) DO UPDATE SET
                    dirty_hash = excluded.dirty_hash,
                    payload_json = excluded.payload_json,
                    model_slug = excluded.model_slug,
                    author_agent_id = excluded.author_agent_id,
                    confidence = excluded.confidence,
                    grounding_cost_usd = excluded.grounding_cost_usd,
                    grounding_latency_ms = excluded.grounding_latency_ms,
                    generation = excluded.generation,
                    updated_at_ms = excluded.updated_at_ms,
                    ttl_ms = excluded.ttl_ms
                """,
                (
                    content_key,
                    dirty_hash,
                    payload_json,
                    model_slug,
                    author_agent_id,
                    confidence,
                    grounding_cost_usd,
                    grounding_latency_ms,
                    gen,
                    now_ms,
                    ttl_ms,
                ),
            )
            return GroundingCacheEntry(
                content_key=content_key,
                dirty_hash=dirty_hash,
                payload_json=payload_json,
                model_slug=model_slug,
                author_agent_id=author_agent_id,
                confidence=confidence,
                grounding_cost_usd=grounding_cost_usd,
                grounding_latency_ms=grounding_latency_ms,
                generation=gen,
                updated_at_ms=now_ms,
                ttl_ms=ttl_ms,
            )

        return self._sqlite_tx(_tx)

    def get_grounding(
        self,
        content_key: str,
        expected_dirty_hash: str = "",
        *,
        now_ms: int | None = None,
    ) -> GroundingLookupResult:
        t0 = time.perf_counter()
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._conn is not None:
                return self._sqlite_get_grounding(content_key, expected_dirty_hash, ts, t0)
            return self._mem_get_grounding(content_key, expected_dirty_hash, ts, t0)

    def _mem_get_grounding(
        self,
        content_key: str,
        expected_dirty_hash: str,
        now_ms: int,
        t0: float,
    ) -> GroundingLookupResult:
        entry = self._grounding.get(content_key)
        if entry is None:
            self._grounding_misses += 1
            return GroundingLookupResult(
                ok=False,
                status="MISS",
                entry=None,
                cost_usd=0.0,
                age_ms=0,
                lookup_latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        age_ms = now_ms - entry.updated_at_ms
        if age_ms > entry.ttl_ms:
            self._grounding.pop(content_key, None)
            self._grounding_misses += 1
            return GroundingLookupResult(
                ok=False,
                status="EXPIRED",
                entry=None,
                cost_usd=0.0,
                age_ms=age_ms,
                lookup_latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if expected_dirty_hash and expected_dirty_hash != entry.dirty_hash:
            self._grounding_misses += 1
            self._grounding_stale_invalidations += 1
            return GroundingLookupResult(
                ok=False,
                status="STALE_DIRTY_HASH",
                entry=None,
                cost_usd=0.0,
                age_ms=age_ms,
                lookup_latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        lookup_latency_ms = (time.perf_counter() - t0) * 1000.0
        self._grounding_hits += 1
        self._grounding_saved_cost_usd += entry.grounding_cost_usd
        self._grounding_hit_latency_sum_ms += lookup_latency_ms
        self._grounding_age_sum_ms += max(0, age_ms)
        return GroundingLookupResult(
            ok=True,
            status="HIT",
            entry=entry,
            cost_usd=0.0,
            age_ms=age_ms,
            lookup_latency_ms=lookup_latency_ms,
        )

    def _sqlite_get_grounding(
        self,
        content_key: str,
        expected_dirty_hash: str,
        now_ms: int,
        t0: float,
    ) -> GroundingLookupResult:
        def _tx(conn: sqlite3.Connection) -> GroundingLookupResult:
            row = conn.execute(
                """
                SELECT content_key, dirty_hash, payload_json, model_slug, author_agent_id,
                       confidence, grounding_cost_usd, grounding_latency_ms, generation,
                       updated_at_ms, ttl_ms
                FROM grounding_cache
                WHERE content_key = ?
                """,
                (content_key,),
            ).fetchone()
            if row is None:
                conn.execute("UPDATE grounding_counters SET misses = misses + 1 WHERE id = 1")
                return GroundingLookupResult(
                    ok=False,
                    status="MISS",
                    entry=None,
                    cost_usd=0.0,
                    age_ms=0,
                    lookup_latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

            entry = GroundingCacheEntry(*row)
            age_ms = now_ms - entry.updated_at_ms
            if age_ms > entry.ttl_ms:
                conn.execute("DELETE FROM grounding_cache WHERE content_key = ?", (content_key,))
                conn.execute("UPDATE grounding_counters SET misses = misses + 1 WHERE id = 1")
                return GroundingLookupResult(
                    ok=False,
                    status="EXPIRED",
                    entry=None,
                    cost_usd=0.0,
                    age_ms=age_ms,
                    lookup_latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

            if expected_dirty_hash and expected_dirty_hash != entry.dirty_hash:
                conn.execute(
                    """
                    UPDATE grounding_counters
                    SET misses = misses + 1, stale_invalidations = stale_invalidations + 1
                    WHERE id = 1
                    """
                )
                return GroundingLookupResult(
                    ok=False,
                    status="STALE_DIRTY_HASH",
                    entry=None,
                    cost_usd=0.0,
                    age_ms=age_ms,
                    lookup_latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

            lookup_latency_ms = (time.perf_counter() - t0) * 1000.0
            conn.execute(
                """
                UPDATE grounding_counters
                SET hits = hits + 1,
                    saved_cost_usd = saved_cost_usd + ?,
                    hit_latency_sum_ms = hit_latency_sum_ms + ?,
                    age_sum_ms = age_sum_ms + ?
                WHERE id = 1
                """,
                (entry.grounding_cost_usd, lookup_latency_ms, max(0, age_ms)),
            )
            return GroundingLookupResult(
                ok=True,
                status="HIT",
                entry=entry,
                cost_usd=0.0,
                age_ms=age_ms,
                lookup_latency_ms=lookup_latency_ms,
            )

        return self._sqlite_tx(_tx)

    def grounding_metrics(self) -> GroundingCacheMetrics:
        with self._lock:
            if self._conn is not None:
                return self._sqlite_grounding_metrics()
            return self._mem_grounding_metrics()

    def _mem_grounding_metrics(self) -> GroundingCacheMetrics:
        total = self._grounding_hits + self._grounding_misses
        hit_rate = float(self._grounding_hits / total) if total > 0 else 0.0
        mean_hit_latency_ms = (
            float(self._grounding_hit_latency_sum_ms / self._grounding_hits)
            if self._grounding_hits > 0
            else 0.0
        )
        mean_age_ms = (
            float(self._grounding_age_sum_ms / self._grounding_hits)
            if self._grounding_hits > 0
            else 0.0
        )
        return GroundingCacheMetrics(
            entries=len(self._grounding),
            hits=self._grounding_hits,
            misses=self._grounding_misses,
            stale_invalidations=self._grounding_stale_invalidations,
            hit_rate=hit_rate,
            saved_cost_usd=self._grounding_saved_cost_usd,
            mean_hit_latency_ms=mean_hit_latency_ms,
            mean_age_ms=mean_age_ms,
            generation=self._grounding_generation,
        )

    def _sqlite_grounding_metrics(self) -> GroundingCacheMetrics:
        def _tx(conn: sqlite3.Connection) -> GroundingCacheMetrics:
            entries = int(conn.execute("SELECT COUNT(*) FROM grounding_cache").fetchone()[0])
            (
                generation,
                hits,
                misses,
                stale_invalidations,
                saved_cost_usd,
                hit_latency_sum_ms,
                age_sum_ms,
            ) = conn.execute(
                """
                SELECT generation, hits, misses, stale_invalidations,
                       saved_cost_usd, hit_latency_sum_ms, age_sum_ms
                FROM grounding_counters
                WHERE id = 1
                """
            ).fetchone()
            hits_i = int(hits)
            misses_i = int(misses)
            total = hits_i + misses_i
            hit_rate = float(hits_i / total) if total > 0 else 0.0
            mean_hit_latency_ms = float(hit_latency_sum_ms / hits_i) if hits_i > 0 else 0.0
            mean_age_ms = float(age_sum_ms / hits_i) if hits_i > 0 else 0.0
            return GroundingCacheMetrics(
                entries=entries,
                hits=hits_i,
                misses=misses_i,
                stale_invalidations=int(stale_invalidations),
                hit_rate=hit_rate,
                saved_cost_usd=float(saved_cost_usd),
                mean_hit_latency_ms=mean_hit_latency_ms,
                mean_age_ms=mean_age_ms,
                generation=int(generation),
            )

        return self._sqlite_tx(_tx)

    def put_spatial_tile(
        self,
        tile_id: str,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        dirty_hash: str,
        *,
        payload_json: str = "",
        ttl_ms: int = 60_000,
        author_agent_id: str = "",
        updated_at_ms: int | None = None,
    ) -> SpatialTileEntry:
        """Store or update a spatial dirty tile in-memory under the fabric lock."""
        ts = _now_ms() if updated_at_ms is None else int(updated_at_ms)
        entry = SpatialTileEntry(
            tile_id=str(tile_id),
            x0=int(x0),
            y0=int(y0),
            x1=int(x1),
            y1=int(y1),
            dirty_hash=str(dirty_hash),
            payload_json=str(payload_json),
            updated_at_ms=ts,
            ttl_ms=int(ttl_ms),
            author_agent_id=str(author_agent_id),
        )
        with self._lock:
            self._spatial_tiles[entry.tile_id] = entry
        return entry

    def query_spatial_region(
        self,
        query_bbox: SpatialBBox | Mapping[str, Any],
        *,
        now_ms: int | None = None,
        min_freshness: float = 0.0,
        prefer_native: bool = True,
    ) -> dict[str, Any]:
        """Query intersecting spatial tiles in this fabric via ``query_spatial_dirty_tiles``."""
        with self._lock:
            tiles = list(self._spatial_tiles.values())
        return query_spatial_dirty_tiles(
            tiles,
            query_bbox,
            now_ms=now_ms,
            min_freshness=min_freshness,
            prefer_native=prefer_native,
        )

    def close(self) -> None:
        with self._lock:
            self._disable_native(self._fallback_reason)
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
