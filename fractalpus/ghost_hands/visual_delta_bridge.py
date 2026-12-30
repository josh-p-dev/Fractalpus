"""Python bridge and fail-closed parity layer for the Blood Visual Delta Cache (#4762).

Provides 64x64 FNV-1a dirty-tile hashing, localized region invalidation,
multi-agent deduplication via ``SharedWorldStateFabric``, and native Blood
binary dispatch with deterministic pure-Python parity fallback.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

__all__ = [
    "DEFAULT_TTL_MS",
    "DIRTY_TILE_S0_ENV_VAR",
    "TILE_SIZE",
    "VISUAL_DELTA_ENV_VAR",
    "CachedTileHit",
    "DirtyRegion",
    "DirtyTile",
    "DirtyWindowEntry",
    "TileDeltaResult",
    "TileHash",
    "VisualDeltaCache",
    "VisualDeltaTelemetry",
    "WindowCaptureIndexer",
    "WindowCaptureRegion",
    "WindowIndexResult",
    "compute_dirty_bboxes",
    "compute_tile_hash",
    "slice_frame_to_tiles",
]

TILE_SIZE: int = 64
DEFAULT_TTL_MS: int = 30_000
DIRTY_TILE_S0_ENV_VAR: str = "FRACTALPUS_DIRTY_TILE_S0_BIN"
VISUAL_DELTA_ENV_VAR: str = "FRACTALPUS_VISUAL_DELTA_CACHE_BIN"

_FNV1A_OFFSET_BASIS: int = 0xCBF29CE484222325
_FNV1A_PRIME: int = 0x100000001B3
_FNV1A_MASK_64: int = 0xFFFFFFFFFFFFFFFF
_ATLAS_KIND: str = "visual_delta_tile"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _dirty_tile_s0_binary_path() -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    exe = "dirty_tile_s0.exe" if os.name == "nt" else "dirty_tile_s0"
    return repo_root / "fractalpus-native" / "dirty_tile_s0" / "build" / exe


def _default_binary_path() -> Path:
    s0_path = _dirty_tile_s0_binary_path()
    if s0_path.is_file():
        return s0_path
    repo_root = Path(__file__).resolve().parents[2]
    exe = "visual_delta_cache.exe" if os.name == "nt" else "visual_delta_cache"
    return repo_root / "native" / "visual_delta_cache" / "target" / "release" / exe


def _resolve_binary_path_candidates(binary_path: str | Path | None = None) -> Path:
    """Resolve dirty-tile native binary in strict precedence order:
    a) explicit binary_path arg
    b) FRACTALPUS_DIRTY_TILE_S0_BIN env var
    c) fractalpus-native/dirty_tile_s0/build/dirty_tile_s0(.exe)
    d) FRACTALPUS_VISUAL_DELTA_CACHE_BIN env var
    e) legacy native/visual_delta_cache/target/release/visual_delta_cache(.exe)
    """
    if binary_path is not None:
        return Path(binary_path)
    s0_env = os.environ.get(DIRTY_TILE_S0_ENV_VAR, "").strip()
    if s0_env:
        return Path(s0_env)
    s0_path = _dirty_tile_s0_binary_path()
    if s0_path.is_file():
        return s0_path
    legacy_env = os.environ.get(VISUAL_DELTA_ENV_VAR, "").strip()
    if legacy_env:
        return Path(legacy_env)
    return _default_binary_path()


def _compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atlas_key(surface_id: str, col: int, row: int) -> str:
    return f"visual_delta:{surface_id}:{col}:{row}"


def compute_tile_hash(data: bytes | bytearray | memoryview) -> str:
    """Compute exact 64-bit FNV-1a hash as 16-char lowercase hex (matches Blood crate)."""
    h = _FNV1A_OFFSET_BASIS
    for byte in data:
        h ^= byte
        h = (h * _FNV1A_PRIME) & _FNV1A_MASK_64
    return f"{h:016x}"


@dataclass(slots=True)
class TileHash:
    col: int
    row: int
    hash: str


@dataclass(slots=True)
class DirtyTile:
    col: int
    row: int
    hash: str
    reason: str


@dataclass(slots=True)
class CachedTileHit:
    col: int
    row: int
    hash: str
    age_ms: int
    grounding_json: str


@dataclass(slots=True)
class DirtyRegion:
    x: int
    y: int
    w: int
    h: int


def compute_dirty_bboxes(
    dirty_tiles: Sequence[DirtyTile],
    tile_size: int = TILE_SIZE,
) -> list[DirtyRegion]:
    """Merge horizontally contiguous dirty tiles per row into ``DirtyRegion`` boxes sorted by ``(y, x)``."""
    if not dirty_tiles:
        return []
    if tile_size <= 0:
        raise ValueError(f"tile_size must be positive, got {tile_size}")

    rows: dict[int, list[int]] = {}
    for dt in dirty_tiles:
        rows.setdefault(int(dt.row), []).append(int(dt.col))

    regions: list[DirtyRegion] = []
    for row in sorted(rows):
        cols = sorted(set(rows[row]))
        col_start = cols[0]
        col_end = cols[0]
        for col in cols[1:]:
            if col == col_end + 1:
                col_end = col
            else:
                regions.append(
                    DirtyRegion(
                        x=col_start * tile_size,
                        y=row * tile_size,
                        w=(col_end - col_start + 1) * tile_size,
                        h=tile_size,
                    )
                )
                col_start = col
                col_end = col
        regions.append(
            DirtyRegion(
                x=col_start * tile_size,
                y=row * tile_size,
                w=(col_end - col_start + 1) * tile_size,
                h=tile_size,
            )
        )

    regions.sort(key=lambda r: (r.y, r.x))
    return regions


@dataclass(slots=True)
class TileDeltaResult:
    surface_id: str
    total_tiles: int
    cache_hits: int
    cache_misses: int
    dirty_tiles: list[DirtyTile]
    cached_hits: list[CachedTileHit]
    hit_rate: float
    vision_calls_saved: int
    elapsed_ms: float
    used_native: bool
    fallback_reason: str
    vision_model: str
    dirty_bboxes: list[DirtyRegion] = field(default_factory=list)


@dataclass(slots=True)
class WindowCaptureRegion:
    window_id: str
    x: int
    y: int
    w: int
    h: int
    frame_hash: str


@dataclass(slots=True)
class DirtyWindowEntry:
    window_id: str
    x: int
    y: int
    w: int
    h: int
    frame_hash: str
    reason: str


@dataclass(slots=True)
class WindowIndexResult:
    dirty_windows: list[DirtyWindowEntry]
    unchanged_windows: list[str]
    total_windows: int
    skipped_count: int
    elapsed_ms: float
    used_native: bool
    fallback_reason: str


@dataclass(slots=True)
class VisualDeltaTelemetry:
    frames_processed: int
    total_tiles: int
    cache_hits: int
    cache_misses: int
    vision_calls_saved: int
    hit_rate: float
    used_native: bool
    binary_sha256: str
    fallback_reason: str
    vision_model: str


@dataclass(slots=True)
class _CachedTileEntry:
    col: int
    row: int
    hash: str
    updated_at_ms: int
    ttl_ms: int
    vision_model: str
    grounding_json: str


def slice_frame_to_tiles(
    frame_bytes: bytes | bytearray | memoryview,
    width: int,
    height: int,
    *,
    channels: int = 4,
    tile_size: int = TILE_SIZE,
) -> list[TileHash]:
    """Slice a raw row-major pixel buffer into ``tile_size x tile_size`` FNV-1a tile hashes."""
    if width <= 0 or height <= 0:
        raise ValueError(f"width and height must be positive, got ({width}, {height})")
    if channels <= 0:
        raise ValueError(f"channels must be positive, got {channels}")
    if tile_size <= 0:
        raise ValueError(f"tile_size must be positive, got {tile_size}")

    expected_len = width * height * channels
    buf = memoryview(frame_bytes)
    if len(buf) < expected_len:
        raise ValueError(
            f"frame_bytes length {len(buf)} is smaller than expected {expected_len} "
            f"({width}x{height}x{channels})"
        )

    row_stride = width * channels
    cols = (width + tile_size - 1) // tile_size
    rows = (height + tile_size - 1) // tile_size
    tiles: list[TileHash] = []

    for row in range(rows):
        y0 = row * tile_size
        y1 = min(y0 + tile_size, height)
        for col in range(cols):
            x0 = col * tile_size
            x1 = min(x0 + tile_size, width)
            x0_off = x0 * channels
            x1_off = x1 * channels
            chunks = [
                buf[y * row_stride + x0_off : y * row_stride + x1_off]
                for y in range(y0, y1)
            ]
            tile_bytes = b"".join(chunks)
            tiles.append(TileHash(col=col, row=row, hash=compute_tile_hash(tile_bytes)))

    return tiles


def _extract_grounding_json(
    callback_result: Any,
    col: int,
    row: int,
) -> str:
    """Normalize a ``vision_callback`` return value for a specific tile into JSON."""
    if callback_result is None:
        return "{}"
    if isinstance(callback_result, str):
        return callback_result
    if isinstance(callback_result, dict):
        val = callback_result.get((col, row))
        if val is None:
            val = callback_result.get(f"{col}:{row}")
        if val is None:
            return "{}"
        if isinstance(val, str):
            return val
        return json.dumps(val, separators=(",", ":"))
    return json.dumps(callback_result, separators=(",", ":"))


class VisualDeltaCache:
    """64x64 dirty-tile visual delta cache with native Blood dispatch and Python parity.

    Integrates optionally with ``SharedWorldStateFabric`` to share deduplicated
    tile hashes and vision groundings across concurrent agents under
    ``visual_delta:<surface_id>:<col>:<row>``.
    """

    def __init__(
        self,
        *,
        fabric: SharedWorldStateFabric | None = None,
        binary_path: str | Path | None = None,
        expected_sha256: str | None = None,
        prefer_native: bool = True,
        default_ttl_ms: int = DEFAULT_TTL_MS,
        tile_size: int = TILE_SIZE,
        vision_model: str = MODEL_SLUG_JEV_1_16_0,
    ) -> None:
        if tile_size <= 0:
            raise ValueError(f"tile_size must be positive, got {tile_size}")
        if default_ttl_ms < 0:
            raise ValueError(f"default_ttl_ms must be non-negative, got {default_ttl_ms}")

        self._lock = threading.RLock()
        self._fabric = fabric
        self._default_ttl_ms = int(default_ttl_ms)
        self._tile_size = int(tile_size)
        self._vision_model = str(vision_model)

        # Per-surface local tile cache: surface_id -> {(col, row): _CachedTileEntry}
        self._cache: dict[str, dict[tuple[int, int], _CachedTileEntry]] = {}

        # Cumulative telemetry counters
        self._frames_processed: int = 0
        self._total_tiles: int = 0
        self._cache_hits: int = 0
        self._cache_misses: int = 0
        self._vision_calls_saved: int = 0

        # Native binary state
        self._binary_path: Path | None = None
        self._used_native: bool = False
        self._binary_sha256: str = ""
        self._fallback_reason: str = ""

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

    @property
    def vision_model(self) -> str:
        return self._vision_model

    def _resolve_binary_path(self, binary_path: str | Path | None) -> Path:
        return _resolve_binary_path_candidates(binary_path)

    def _init_native(
        self,
        *,
        binary_path: str | Path | None,
        expected_sha256: str | None,
        prefer_native: bool,
    ) -> None:
        if not prefer_native:
            self._used_native = False
            self._fallback_reason = "prefer_native=False"
            return

        resolved = self._resolve_binary_path(binary_path)
        if not resolved.is_file():
            self._used_native = False
            self._fallback_reason = f"native binary not found: {resolved}"
            return

        try:
            sha256 = _compute_sha256(resolved)
        except OSError as exc:
            self._used_native = False
            self._fallback_reason = f"failed to hash native binary: {exc}"
            return

        self._binary_sha256 = sha256
        if expected_sha256 and sha256.lower() != expected_sha256.lower():
            self._used_native = False
            self._fallback_reason = (
                f"binary sha256 mismatch: expected {expected_sha256}, got {sha256}"
            )
            return

        self._binary_path = resolved
        probe = self._invoke_native({"op": "self_test"})
        if probe is not None and probe.get("ok") is True:
            self._used_native = True
            self._fallback_reason = ""
        else:
            self._used_native = False
            if not self._fallback_reason:
                self._fallback_reason = "native self_test failed"

    def _invoke_native(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self._binary_path is None:
            return None
        try:
            proc = subprocess.run(
                [str(self._binary_path)],
                input=json.dumps(payload, separators=(",", ":")),
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._used_native = False
            self._fallback_reason = f"native invocation error: {exc}"
            return None

        if proc.returncode != 0:
            self._used_native = False
            stderr = (proc.stderr or "").strip()
            self._fallback_reason = (
                f"native exited with code {proc.returncode}: {stderr}"
                if stderr
                else f"native exited with code {proc.returncode}"
            )
            return None

        stdout = (proc.stdout or "").strip()
        if not stdout:
            self._used_native = False
            self._fallback_reason = "native returned empty stdout"
            return None

        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError as exc:
            self._used_native = False
            self._fallback_reason = f"native returned invalid JSON: {exc}"
            return None

        if not isinstance(parsed, dict):
            self._used_native = False
            self._fallback_reason = "native returned non-object JSON"
            return None
        return parsed

    def _hydrate_from_fabric(
        self,
        surface_id: str,
        tiles: list[TileHash],
        surface_cache: dict[tuple[int, int], _CachedTileEntry],
        now_ms: int,
    ) -> None:
        if self._fabric is None:
            return
        for tile in tiles:
            coord = (tile.col, tile.row)
            local = surface_cache.get(coord)
            if (
                local is not None
                and local.hash == tile.hash
                and (now_ms - local.updated_at_ms) <= local.ttl_ms
            ):
                continue
            lookup = self._fabric.get_atlas(
                _atlas_key(surface_id, tile.col, tile.row),
                expected_dirty_hash=tile.hash,
                now_ms=now_ms,
            )
            if lookup.ok and lookup.entry is not None:
                entry = lookup.entry
                surface_cache[coord] = _CachedTileEntry(
                    col=tile.col,
                    row=tile.row,
                    hash=entry.dirty_hash,
                    updated_at_ms=entry.updated_at_ms,
                    ttl_ms=entry.ttl_ms,
                    vision_model=self._vision_model,
                    grounding_json=entry.payload_json,
                )

    def _python_diff_frame(
        self,
        tiles: list[TileHash],
        surface_cache: dict[tuple[int, int], _CachedTileEntry],
        now_ms: int,
    ) -> tuple[list[DirtyTile], list[CachedTileHit]]:
        dirty_tiles: list[DirtyTile] = []
        cached_hits: list[CachedTileHit] = []

        for tile in tiles:
            coord = (tile.col, tile.row)
            cached = surface_cache.get(coord)
            if cached is None:
                dirty_tiles.append(
                    DirtyTile(col=tile.col, row=tile.row, hash=tile.hash, reason="new")
                )
                continue

            age_ms = now_ms - cached.updated_at_ms
            if age_ms > cached.ttl_ms:
                dirty_tiles.append(
                    DirtyTile(col=tile.col, row=tile.row, hash=tile.hash, reason="expired")
                )
                continue

            if cached.hash != tile.hash:
                dirty_tiles.append(
                    DirtyTile(col=tile.col, row=tile.row, hash=tile.hash, reason="mutated")
                )
                continue

            cached_hits.append(
                CachedTileHit(
                    col=tile.col,
                    row=tile.row,
                    hash=tile.hash,
                    age_ms=max(0, age_ms),
                    grounding_json=cached.grounding_json,
                )
            )

        return dirty_tiles, cached_hits

    def _native_diff_frame(
        self,
        tiles: list[TileHash],
        surface_cache: dict[tuple[int, int], _CachedTileEntry],
        now_ms: int,
    ) -> tuple[list[DirtyTile], list[CachedTileHit], list[DirtyRegion] | None] | None:
        payload = {
            "op": "diff_frame",
            "now_ms": now_ms,
            "tile_size": self._tile_size,
            "tiles": [{"col": t.col, "row": t.row, "hash": t.hash} for t in tiles],
            "cached_tiles": [
                {
                    "col": entry.col,
                    "row": entry.row,
                    "hash": entry.hash,
                    "updated_at_ms": entry.updated_at_ms,
                    "ttl_ms": entry.ttl_ms,
                    "vision_model": entry.vision_model,
                    "grounding_json": entry.grounding_json,
                }
                for entry in surface_cache.values()
            ],
        }
        resp = self._invoke_native(payload)
        if resp is None or not resp.get("ok", True):
            return None

        raw_dirty = resp.get("dirty_tiles")
        raw_hits = resp.get("cached_hits")
        if not isinstance(raw_dirty, list) or not isinstance(raw_hits, list):
            self._used_native = False
            self._fallback_reason = "native diff_frame missing dirty_tiles/cached_hits lists"
            return None

        try:
            dirty_tiles = [
                DirtyTile(
                    col=int(item["col"]),
                    row=int(item["row"]),
                    hash=str(item["hash"]),
                    reason=str(item["reason"]),
                )
                for item in raw_dirty
            ]
            cached_hits = [
                CachedTileHit(
                    col=int(item["col"]),
                    row=int(item["row"]),
                    hash=str(item["hash"]),
                    age_ms=int(item.get("age_ms", 0)),
                    grounding_json=str(item.get("grounding_json", "{}")),
                )
                for item in raw_hits
            ]
            raw_bboxes = resp.get("dirty_bboxes")
            dirty_bboxes: list[DirtyRegion] | None = None
            if isinstance(raw_bboxes, list):
                dirty_bboxes = [
                    DirtyRegion(
                        x=int(item["x"]),
                        y=int(item["y"]),
                        w=int(item["w"]),
                        h=int(item["h"]),
                    )
                    for item in raw_bboxes
                ]
        except (KeyError, TypeError, ValueError) as exc:
            self._used_native = False
            self._fallback_reason = f"native diff_frame malformed tile item: {exc}"
            return None

        return dirty_tiles, cached_hits, dirty_bboxes

    def process_frame(
        self,
        surface_id: str,
        frame_bytes: bytes | bytearray | memoryview,
        width: int,
        height: int,
        *,
        agent_id: str = "agent",
        channels: int = 4,
        now_ms: int | None = None,
        ttl_ms: int | None = None,
        vision_callback: Callable[[str, list[DirtyTile]], Any] | None = None,
    ) -> TileDeltaResult:
        """Diff an incoming frame against the tile cache and invoke vision only on dirty tiles."""
        t0 = time.perf_counter()
        ts = _now_ms() if now_ms is None else int(now_ms)
        effective_ttl = self._default_ttl_ms if ttl_ms is None else int(ttl_ms)
        tiles = slice_frame_to_tiles(
            frame_bytes,
            width,
            height,
            channels=channels,
            tile_size=self._tile_size,
        )

        with self._lock:
            surface_cache = self._cache.setdefault(surface_id, {})
            self._hydrate_from_fabric(surface_id, tiles, surface_cache, ts)

            diff_out: (
                tuple[list[DirtyTile], list[CachedTileHit], list[DirtyRegion] | None] | None
            ) = None
            if self._used_native:
                diff_out = self._native_diff_frame(tiles, surface_cache, ts)
            if diff_out is None:
                py_dirty, py_hits = self._python_diff_frame(tiles, surface_cache, ts)
                dirty_tiles, cached_hits, dirty_bboxes = py_dirty, py_hits, None
            else:
                dirty_tiles, cached_hits, dirty_bboxes = diff_out

            if dirty_bboxes is None:
                dirty_bboxes = compute_dirty_bboxes(dirty_tiles, tile_size=self._tile_size)

            if dirty_tiles:
                callback_result = (
                    vision_callback(surface_id, dirty_tiles)
                    if vision_callback is not None
                    else None
                )
                for dt in dirty_tiles:
                    grounding_json = _extract_grounding_json(callback_result, dt.col, dt.row)
                    surface_cache[(dt.col, dt.row)] = _CachedTileEntry(
                        col=dt.col,
                        row=dt.row,
                        hash=dt.hash,
                        updated_at_ms=ts,
                        ttl_ms=effective_ttl,
                        vision_model=self._vision_model,
                        grounding_json=grounding_json,
                    )
                    if self._fabric is not None:
                        self._fabric.put_atlas(
                            key=_atlas_key(surface_id, dt.col, dt.row),
                            kind=_ATLAS_KIND,
                            payload_json=grounding_json,
                            dirty_hash=dt.hash,
                            author_agent_id=agent_id,
                            ttl_ms=effective_ttl,
                            now_ms=ts,
                        )

            total_tiles = len(tiles)
            cache_hits = len(cached_hits)
            cache_misses = len(dirty_tiles)
            vision_calls_saved = cache_hits
            hit_rate = (cache_hits / total_tiles) if total_tiles > 0 else 0.0

            self._frames_processed += 1
            self._total_tiles += total_tiles
            self._cache_hits += cache_hits
            self._cache_misses += cache_misses
            self._vision_calls_saved += vision_calls_saved

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return TileDeltaResult(
                surface_id=surface_id,
                total_tiles=total_tiles,
                cache_hits=cache_hits,
                cache_misses=cache_misses,
                dirty_tiles=dirty_tiles,
                cached_hits=cached_hits,
                hit_rate=hit_rate,
                vision_calls_saved=vision_calls_saved,
                elapsed_ms=elapsed_ms,
                used_native=self._used_native,
                fallback_reason=self._fallback_reason,
                vision_model=self._vision_model,
                dirty_bboxes=dirty_bboxes,
            )

    def _python_invalidated_coords(
        self,
        regions: Sequence[DirtyRegion],
    ) -> list[tuple[int, int]]:
        coords: set[tuple[int, int]] = set()
        ts = self._tile_size
        for region in regions:
            if region.w <= 0 or region.h <= 0:
                continue
            col_start = max(0, region.x // ts)
            col_end = max(0, (region.x + region.w - 1) // ts)
            row_start = max(0, region.y // ts)
            row_end = max(0, (region.y + region.h - 1) // ts)
            for row in range(row_start, row_end + 1):
                for col in range(col_start, col_end + 1):
                    coords.add((col, row))
        return sorted(coords)

    def invalidate_regions(
        self,
        surface_id: str,
        regions: Sequence[DirtyRegion],
        *,
        now_ms: int | None = None,
    ) -> list[tuple[int, int]]:
        """Invalidate all cached tiles overlapping ``regions`` for ``surface_id``."""
        _ = now_ms
        with self._lock:
            coords: list[tuple[int, int]] | None = None
            if self._used_native:
                resp = self._invoke_native(
                    {
                        "op": "invalidate",
                        "tile_size": self._tile_size,
                        "regions": [
                            {"x": r.x, "y": r.y, "w": r.w, "h": r.h} for r in regions
                        ],
                    }
                )
                if resp is not None and isinstance(resp.get("invalidated_tiles"), list):
                    try:
                        coords = sorted(
                            {
                                (int(item["col"]), int(item["row"]))
                                for item in resp["invalidated_tiles"]
                            }
                        )
                    except (KeyError, TypeError, ValueError):
                        coords = None

            if coords is None:
                coords = self._python_invalidated_coords(regions)

            surface_cache = self._cache.get(surface_id)
            for col, row in coords:
                if surface_cache is not None:
                    surface_cache.pop((col, row), None)
                if self._fabric is not None:
                    self._fabric.invalidate_atlas(_atlas_key(surface_id, col, row))

            return coords

    def invalidate_surface(self, surface_id: str) -> int:
        """Invalidate all cached tiles for ``surface_id`` and return the count removed."""
        with self._lock:
            surface_cache = self._cache.pop(surface_id, None)
            if not surface_cache:
                return 0
            count = len(surface_cache)
            if self._fabric is not None:
                for col, row in surface_cache:
                    self._fabric.invalidate_atlas(_atlas_key(surface_id, col, row))
            return count

    def telemetry(self) -> VisualDeltaTelemetry:
        """Return cumulative delta-cache telemetry."""
        with self._lock:
            hit_rate = (
                (self._cache_hits / self._total_tiles) if self._total_tiles > 0 else 0.0
            )
            return VisualDeltaTelemetry(
                frames_processed=self._frames_processed,
                total_tiles=self._total_tiles,
                cache_hits=self._cache_hits,
                cache_misses=self._cache_misses,
                vision_calls_saved=self._vision_calls_saved,
                hit_rate=hit_rate,
                used_native=self._used_native,
                binary_sha256=self._binary_sha256,
                fallback_reason=self._fallback_reason,
                vision_model=self._vision_model,
            )


class WindowCaptureIndexer:
    """Thread-safe per-window capture region indexer with native Blood S0 dispatch."""

    def __init__(
        self,
        *,
        binary_path: str | Path | None = None,
        prefer_native: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._state: dict[str, WindowCaptureRegion] = {}
        self._binary_path: Path | None = None
        self._used_native: bool = False
        self._fallback_reason: str = ""

        if not prefer_native:
            self._fallback_reason = "prefer_native=False"
            return

        resolved = _resolve_binary_path_candidates(binary_path)
        if not resolved.is_file():
            self._fallback_reason = f"native binary not found: {resolved}"
            return

        self._binary_path = resolved
        probe = self._invoke_native({"op": "self_test"})
        if probe is not None and probe.get("ok") is True:
            self._used_native = True
            self._fallback_reason = ""
        else:
            self._used_native = False
            if not self._fallback_reason:
                self._fallback_reason = "native self_test failed"

    @property
    def used_native(self) -> bool:
        return self._used_native

    @property
    def fallback_reason(self) -> str:
        return self._fallback_reason

    def _invoke_native(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self._binary_path is None:
            return None
        try:
            proc = subprocess.run(
                [str(self._binary_path)],
                input=json.dumps(payload, separators=(",", ":")),
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._used_native = False
            self._fallback_reason = f"native invocation error: {exc}"
            return None

        if proc.returncode != 0:
            self._used_native = False
            self._fallback_reason = f"native exited with code {proc.returncode}"
            return None

        stdout = (proc.stdout or "").strip()
        if not stdout:
            self._used_native = False
            self._fallback_reason = "native returned empty stdout"
            return None

        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError as exc:
            self._used_native = False
            self._fallback_reason = f"native returned invalid JSON: {exc}"
            return None

        if not isinstance(parsed, dict):
            self._used_native = False
            self._fallback_reason = "native returned non-object JSON"
            return None
        return parsed

    def _python_index_windows(
        self,
        windows: Sequence[WindowCaptureRegion],
    ) -> tuple[list[DirtyWindowEntry], list[str]]:
        dirty: list[DirtyWindowEntry] = []
        unchanged: list[str] = []

        for win in windows:
            prev = self._state.get(win.window_id)
            if prev is None:
                dirty.append(
                    DirtyWindowEntry(
                        window_id=win.window_id,
                        x=win.x,
                        y=win.y,
                        w=win.w,
                        h=win.h,
                        frame_hash=win.frame_hash,
                        reason="new",
                    )
                )
            elif (prev.x, prev.y, prev.w, prev.h) != (win.x, win.y, win.w, win.h):
                dirty.append(
                    DirtyWindowEntry(
                        window_id=win.window_id,
                        x=win.x,
                        y=win.y,
                        w=win.w,
                        h=win.h,
                        frame_hash=win.frame_hash,
                        reason="moved_or_resized",
                    )
                )
            elif prev.frame_hash != win.frame_hash:
                dirty.append(
                    DirtyWindowEntry(
                        window_id=win.window_id,
                        x=win.x,
                        y=win.y,
                        w=win.w,
                        h=win.h,
                        frame_hash=win.frame_hash,
                        reason="mutated",
                    )
                )
            else:
                unchanged.append(win.window_id)

        return dirty, unchanged

    def _native_index_windows(
        self,
        windows: Sequence[WindowCaptureRegion],
    ) -> tuple[list[DirtyWindowEntry], list[str]] | None:
        payload = {
            "op": "index_windows",
            "windows": [
                {
                    "window_id": w.window_id,
                    "x": w.x,
                    "y": w.y,
                    "w": w.w,
                    "h": w.h,
                    "frame_hash": w.frame_hash,
                }
                for w in windows
            ],
            "previous_windows": [
                {
                    "window_id": w.window_id,
                    "x": w.x,
                    "y": w.y,
                    "w": w.w,
                    "h": w.h,
                    "frame_hash": w.frame_hash,
                }
                for w in self._state.values()
            ],
        }
        resp = self._invoke_native(payload)
        if resp is None or not resp.get("ok", True):
            return None

        raw_dirty = resp.get("dirty_windows")
        raw_unchanged = resp.get("unchanged_windows")
        if not isinstance(raw_dirty, list) or not isinstance(raw_unchanged, list):
            self._used_native = False
            self._fallback_reason = "native index_windows missing dirty_windows/unchanged_windows"
            return None

        try:
            dirty = [
                DirtyWindowEntry(
                    window_id=str(item["window_id"]),
                    x=int(item["x"]),
                    y=int(item["y"]),
                    w=int(item["w"]),
                    h=int(item["h"]),
                    frame_hash=str(item["frame_hash"]),
                    reason=str(item["reason"]),
                )
                for item in raw_dirty
            ]
            unchanged = [str(wid) for wid in raw_unchanged]
        except (KeyError, TypeError, ValueError) as exc:
            self._used_native = False
            self._fallback_reason = f"native index_windows malformed entry: {exc}"
            return None

        return dirty, unchanged

    def index_windows(
        self,
        windows: Sequence[WindowCaptureRegion],
    ) -> WindowIndexResult:
        """Index a batch of window capture regions, identifying dirty vs unchanged windows."""
        t0 = time.perf_counter()
        with self._lock:
            out: tuple[list[DirtyWindowEntry], list[str]] | None = None
            if self._used_native:
                out = self._native_index_windows(windows)
            if out is None:
                out = self._python_index_windows(windows)

            dirty, unchanged = out
            for win in windows:
                self._state[win.window_id] = win

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return WindowIndexResult(
                dirty_windows=dirty,
                unchanged_windows=unchanged,
                total_windows=len(windows),
                skipped_count=len(unchanged),
                elapsed_ms=elapsed_ms,
                used_native=self._used_native,
                fallback_reason=self._fallback_reason,
            )
