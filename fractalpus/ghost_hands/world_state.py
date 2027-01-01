"""Shared world-state fabric for Ghost Hands Gear-0 lookups.

Stores discovered UI targets and runtime smartscripts in a thread-safe
SQLite (WAL mode) backing store with an in-memory index, with optional
readiness probing for a native ``fractalpus-native`` binary.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.studio_world_state_sync import (
    StudioWorldStateSync,
    SyncReceipt,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_TRACKED_SOURCE_DIRS = frozenset(
    {"fractalpus", "scripts", "tests", "crates", "docker", ".github"}
)
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _validate_bbox_int(name: str, value: Any) -> int:
    """Validate a bounding box coordinate is a finite numeric value (not bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"Bounding box coordinate '{name}' must be int or float, got {type(value).__name__}"
        )
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"Bounding box coordinate '{name}' must be finite, got {value!r}")
    return int(value)


def _validate_non_empty_str(name: str, value: Any) -> str:
    """Validate that *value* is a non-empty, non-whitespace string."""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be str, got {type(value).__name__}")
    if not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_finite_float(
    name: str,
    value: Any,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    """Validate *value* is a finite float (not bool) within optional bounds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be int or float, got {type(value).__name__}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if min_value is not None and fval < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {fval!r}")
    if max_value is not None and fval > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {fval!r}")
    return fval


def _normalize_bbox(
    bbox: Sequence[int] | Mapping[str, Any],
) -> tuple[int, int, int, int]:
    """Normalize a bounding box sequence or mapping into (x1, y1, x2, y2)."""
    if isinstance(bbox, Mapping):
        if all(k in bbox for k in ("x1", "y1", "x2", "y2")):
            return (
                _validate_bbox_int("x1", bbox["x1"]),
                _validate_bbox_int("y1", bbox["y1"]),
                _validate_bbox_int("x2", bbox["x2"]),
                _validate_bbox_int("y2", bbox["y2"]),
            )
        if all(k in bbox for k in ("x", "y", "w", "h")):
            x = _validate_bbox_int("x", bbox["x"])
            y = _validate_bbox_int("y", bbox["y"])
            w = _validate_bbox_int("w", bbox["w"])
            h = _validate_bbox_int("h", bbox["h"])
            return (x, y, x + w, y + h)
        if all(k in bbox for k in ("left", "top", "right", "bottom")):
            return (
                _validate_bbox_int("left", bbox["left"]),
                _validate_bbox_int("top", bbox["top"]),
                _validate_bbox_int("right", bbox["right"]),
                _validate_bbox_int("bottom", bbox["bottom"]),
            )
        raise ValueError(f"Unsupported bounding box mapping keys: {sorted(bbox)}")
    if isinstance(bbox, Sequence) and not isinstance(bbox, (str, bytes)):
        if len(bbox) != 4:
            raise ValueError(f"Bounding box sequence must have length 4, got {len(bbox)}")
        return (
            _validate_bbox_int("bbox[0]", bbox[0]),
            _validate_bbox_int("bbox[1]", bbox[1]),
            _validate_bbox_int("bbox[2]", bbox[2]),
            _validate_bbox_int("bbox[3]", bbox[3]),
        )
    raise TypeError(f"Unsupported bounding box type: {type(bbox).__name__}")


def _is_valid_epoch(value: Any) -> bool:
    """Return True iff *value* is a finite, non-negative numeric epoch (not bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fval = float(value)
    return math.isfinite(fval) and fval >= 0.0


def _sanitize_name(name: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", name.strip()).strip("._-")
    if not cleaned:
        raise ValueError("Smartscript name must contain at least one alphanumeric character")
    return cleaned


def _percentile_95(samples: Sequence[float]) -> float:
    if not samples:
        return 0.0
    validated = [
        _validate_finite_float(f"samples[{i}]", s) for i, s in enumerate(samples)
    ]
    ordered = sorted(validated)
    idx = math.ceil(0.95 * len(ordered)) - 1
    idx = max(0, min(idx, len(ordered) - 1))
    return float(ordered[idx])


def _probe_native_backend(native_binary: str | Path | None = None) -> str | None:
    """Probe for the optional native binary without failing if absent."""
    candidates: list[str] = []
    if native_binary is not None:
        candidates.append(str(native_binary))
    else:
        for name in ("fractalpus-native", "fractalpus-nativew"):
            found = shutil.which(name)
            if found:
                candidates.append(found)

    for candidate in candidates:
        path = Path(candidate)
        if not path.exists() and shutil.which(candidate) is None:
            continue
        try:
            completed = subprocess.run(
                [candidate, "--version"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if completed.returncode == 0:
                return candidate
        except (OSError, subprocess.SubprocessError):
            continue
    return None


@dataclass
class WorldStateEntry:
    """A cached target discovery entry in the shared world-state fabric."""

    surface_key: str
    intent: str
    target_bbox: tuple[int, int, int, int]
    action_spec: dict[str, Any]
    agent_id: str
    source_gear: str
    confidence: float
    pixel_delta: float
    frame_hash: str | None
    metadata: dict[str, Any]
    created_at: float
    updated_at: float
    expires_at: float | None
    hits: int = 0
    stale: bool = False
    epoch: int = 0

    def is_expired(self, now: float | None = None) -> bool:
        """Return True if entry is expired or carries corrupted/invalid epoch timestamps."""
        if not _is_valid_epoch(self.created_at) or not _is_valid_epoch(self.updated_at):
            return True
        if self.expires_at is None:
            return False
        if not _is_valid_epoch(self.expires_at):
            return True
        ts = time.time() if now is None else now
        if not _is_valid_epoch(ts):
            return True
        return float(ts) >= float(self.expires_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_key": self.surface_key,
            "intent": self.intent,
            "target_bbox": list(self.target_bbox),
            "action_spec": dict(self.action_spec),
            "agent_id": self.agent_id,
            "source_gear": self.source_gear,
            "confidence": self.confidence,
            "pixel_delta": self.pixel_delta,
            "frame_hash": self.frame_hash,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "hits": self.hits,
            "stale": self.stale,
            "epoch": self.epoch,
        }


@dataclass
class WorldStateTelemetry:
    """Telemetry snapshot for Gear-0 shared world-state operations."""

    total_lookups: int
    gear0_hits: int
    misses: int
    writes: int
    invalidations: int
    hit_rate: float
    avg_lookup_ms: float
    p95_lookup_ms: float
    freshness_age_s: float
    estimated_cost_saved_usd: float
    distinct_agents: int
    per_agent_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    backend: str = "sqlite-wal"

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_lookups": self.total_lookups,
            "gear0_hits": self.gear0_hits,
            "misses": self.misses,
            "writes": self.writes,
            "invalidations": self.invalidations,
            "hit_rate": self.hit_rate,
            "avg_lookup_ms": self.avg_lookup_ms,
            "p95_lookup_ms": self.p95_lookup_ms,
            "freshness_age_s": self.freshness_age_s,
            "estimated_cost_saved_usd": self.estimated_cost_saved_usd,
            "distinct_agents": self.distinct_agents,
            "per_agent_stats": {
                k: dict(v) for k, v in self.per_agent_stats.items()
            },
            "backend": self.backend,
        }


class WorldStateFabric:
    """Thread-safe shared world-state store with SQLite WAL persistence."""

    def __init__(
        self,
        *,
        storage_dir: str | Path | None = None,
        repo_root: str | Path | None = None,
        default_ttl_s: float = 300.0,
        estimated_hosted_cost_usd: float = 0.002,
        native_binary: str | Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._repo_root = (
            Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        )
        if storage_dir is None:
            self._storage_dir = (
                self._repo_root / ".ops" / "ghost_hands" / "world_state"
            ).resolve()
        else:
            self._storage_dir = Path(storage_dir).resolve()
        self._storage_dir.mkdir(parents=True, exist_ok=True)
        self._smartscripts_dir = self._storage_dir / "smartscripts"
        self._smartscripts_dir.mkdir(parents=True, exist_ok=True)

        self._default_ttl_s = _validate_finite_float(
            "default_ttl_s", default_ttl_s, min_value=0.0
        )
        self._estimated_hosted_cost_usd = _validate_finite_float(
            "estimated_hosted_cost_usd", estimated_hosted_cost_usd, min_value=0.0
        )

        detected_native = _probe_native_backend(native_binary)
        self._native_binary = detected_native
        self._backend = "native+sqlite-wal" if detected_native else "sqlite-wal"

        self._db_path = self._storage_dir / "world_state.sqlite3"
        self._conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

        self._index: dict[tuple[str, str], WorldStateEntry] = {}
        self._monotonic_epoch = 0
        self._load_index()

        self._total_lookups = 0
        self._gear0_hits = 0
        self._misses = 0
        self._writes = 0
        self._invalidations = 0
        self._lookup_latencies_ms: list[float] = []
        self._per_agent_stats: dict[str, dict[str, Any]] = {}

    def _init_schema(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS world_state_entries (
                surface_key TEXT NOT NULL,
                intent TEXT NOT NULL,
                target_bbox TEXT NOT NULL,
                action_spec TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                source_gear TEXT NOT NULL,
                confidence REAL NOT NULL,
                pixel_delta REAL NOT NULL,
                frame_hash TEXT,
                metadata TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                expires_at REAL,
                hits INTEGER NOT NULL DEFAULT 0,
                stale INTEGER NOT NULL DEFAULT 0,
                epoch INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (surface_key, intent)
            )
            """
        )
        cols = {
            row["name"]
            for row in self._conn.execute(
                "PRAGMA table_info(world_state_entries)"
            ).fetchall()
        }
        if "epoch" not in cols:
            self._conn.execute(
                "ALTER TABLE world_state_entries ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0"
            )

    def _load_index(self) -> None:
        rows = self._conn.execute("SELECT * FROM world_state_entries").fetchall()
        for row in rows:
            try:
                created_at = float(row["created_at"])
                updated_at = float(row["updated_at"])
                expires_at = (
                    float(row["expires_at"]) if row["expires_at"] is not None else None
                )
            except (TypeError, ValueError):
                continue
            if not _is_valid_epoch(created_at) or not _is_valid_epoch(updated_at):
                continue
            if expires_at is not None and not _is_valid_epoch(expires_at):
                continue
            try:
                bbox_raw = json.loads(row["target_bbox"])
                if not isinstance(bbox_raw, Sequence) or isinstance(
                    bbox_raw, (str, bytes)
                ) or len(bbox_raw) != 4:
                    continue
                target_bbox = (
                    _validate_bbox_int("target_bbox[0]", bbox_raw[0]),
                    _validate_bbox_int("target_bbox[1]", bbox_raw[1]),
                    _validate_bbox_int("target_bbox[2]", bbox_raw[2]),
                    _validate_bbox_int("target_bbox[3]", bbox_raw[3]),
                )
                confidence = _validate_finite_float("confidence", row["confidence"])
                pixel_delta = _validate_finite_float("pixel_delta", row["pixel_delta"])
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            entry = WorldStateEntry(
                surface_key=row["surface_key"],
                intent=row["intent"],
                target_bbox=target_bbox,
                action_spec=json.loads(row["action_spec"]),
                agent_id=row["agent_id"],
                source_gear=row["source_gear"],
                confidence=confidence,
                pixel_delta=pixel_delta,
                frame_hash=row["frame_hash"],
                metadata=json.loads(row["metadata"]),
                created_at=created_at,
                updated_at=updated_at,
                expires_at=expires_at,
                hits=int(row["hits"]),
                stale=bool(row["stale"]),
                epoch=int(row["epoch"]) if "epoch" in row.keys() and row["epoch"] is not None else 0,  # noqa: SIM118
            )
            self._monotonic_epoch = max(self._monotonic_epoch, entry.epoch)
            self._index[(entry.surface_key, entry.intent)] = entry

    def _ensure_agent_stats(self, agent_id: str) -> dict[str, Any]:
        stats = self._per_agent_stats.get(agent_id)
        if stats is None:
            stats = {
                "lookups": 0,
                "hits": 0,
                "gear0_hits": 0,
                "misses": 0,
                "writes": 0,
                "invalidations": 0,
            }
            self._per_agent_stats[agent_id] = stats
        return stats

    def _persist_entry(self, entry: WorldStateEntry) -> None:
        self._conn.execute(
            """
            INSERT INTO world_state_entries (
                surface_key, intent, target_bbox, action_spec,
                agent_id, source_gear, confidence, pixel_delta,
                frame_hash, metadata, created_at, updated_at,
                expires_at, hits, stale, epoch
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(surface_key, intent) DO UPDATE SET
                target_bbox = excluded.target_bbox,
                action_spec = excluded.action_spec,
                agent_id = excluded.agent_id,
                source_gear = excluded.source_gear,
                confidence = excluded.confidence,
                pixel_delta = excluded.pixel_delta,
                frame_hash = excluded.frame_hash,
                metadata = excluded.metadata,
                updated_at = excluded.updated_at,
                expires_at = excluded.expires_at,
                hits = excluded.hits,
                stale = excluded.stale,
                epoch = excluded.epoch
            """,
            (
                entry.surface_key,
                entry.intent,
                json.dumps(list(entry.target_bbox)),
                json.dumps(entry.action_spec),
                entry.agent_id,
                entry.source_gear,
                entry.confidence,
                entry.pixel_delta,
                entry.frame_hash,
                json.dumps(entry.metadata),
                entry.created_at,
                entry.updated_at,
                entry.expires_at,
                entry.hits,
                1 if entry.stale else 0,
                entry.epoch,
            ),
        )

    def lookup(
        self,
        surface_key: str,
        intent: str,
        frame_hash: str | None = None,
        *,
        agent_id: str = "default",
        max_age_s: float | None = None,
        min_epoch: int | None = None,
    ) -> WorldStateEntry | None:
        """Look up a fresh, non-stale entry for (surface_key, intent)."""
        validated_max_age_s = (
            _validate_finite_float("max_age_s", max_age_s, min_value=0.0)
            if max_age_s is not None
            else None
        )
        started = time.perf_counter()
        now = time.time()
        key = (surface_key, intent)
        with self._lock:
            self._total_lookups += 1
            agent_stats = self._ensure_agent_stats(agent_id)
            agent_stats["lookups"] += 1

            entry = self._index.get(key)
            if (
                entry is not None
                and min_epoch is not None
                and (isinstance(min_epoch, bool) or entry.epoch < min_epoch)
            ):
                self._misses += 1
                agent_stats["misses"] += 1
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                self._lookup_latencies_ms.append(elapsed_ms)
                return None

            invalid = False
            if entry is not None and (
                entry.stale
                or not _is_valid_epoch(entry.created_at)
                or not _is_valid_epoch(entry.updated_at)
                or (entry.expires_at is not None and not _is_valid_epoch(entry.expires_at))
                or entry.is_expired(now)
                or (
                    validated_max_age_s is not None
                    and (now - entry.updated_at) > validated_max_age_s
                )
                or (
                    frame_hash is not None
                    and entry.frame_hash is not None
                    and entry.frame_hash != frame_hash
                )
            ):
                invalid = True

            if entry is None or invalid:
                if invalid and entry is not None:
                    entry.stale = True
                    self._index.pop(key, None)
                    self._conn.execute(
                        "DELETE FROM world_state_entries WHERE surface_key = ? AND intent = ?",
                        key,
                    )
                    self._invalidations += 1
                    agent_stats["invalidations"] += 1
                self._misses += 1
                agent_stats["misses"] += 1
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                self._lookup_latencies_ms.append(elapsed_ms)
                return None

            entry.hits += 1
            self._conn.execute(
                "UPDATE world_state_entries SET hits = ? WHERE surface_key = ? AND intent = ?",
                (entry.hits, surface_key, intent),
            )
            self._gear0_hits += 1
            agent_stats["hits"] += 1
            agent_stats["gear0_hits"] = agent_stats["hits"]
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            self._lookup_latencies_ms.append(elapsed_ms)
            return entry

    def record_discovery(
        self,
        surface_key: str,
        intent: str,
        target_bbox: Sequence[int] | Mapping[str, Any],
        action_spec: Mapping[str, Any],
        *,
        agent_id: str = "default",
        source_gear: str = "gear2",
        confidence: float = 0.9,
        pixel_delta: float = 0.0,
        frame_hash: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        ttl_s: float | None = None,
        epoch: int | None = None,
    ) -> WorldStateEntry:
        """Persist a newly discovered UI target and index it for Gear-0 lookup."""
        surface_key = _validate_non_empty_str("surface_key", surface_key)
        intent = _validate_non_empty_str("intent", intent)
        agent_id = _validate_non_empty_str("agent_id", agent_id)
        now = time.time()
        bbox = _normalize_bbox(target_bbox)
        validated_confidence = _validate_finite_float(
            "confidence", confidence, min_value=0.0, max_value=1.0
        )
        validated_pixel_delta = _validate_finite_float(
            "pixel_delta", pixel_delta, min_value=0.0
        )
        effective_ttl = (
            self._default_ttl_s
            if ttl_s is None
            else _validate_finite_float("ttl_s", ttl_s)
        )
        expires_at = (now + effective_ttl) if effective_ttl > 0 else None

        with self._lock:
            existing = self._index.get((surface_key, intent))
            if epoch is not None:
                if isinstance(epoch, bool) or not isinstance(epoch, int):
                    raise TypeError(f"epoch must be an int, got {type(epoch).__name__}")
                if existing is not None and not existing.stale and epoch < existing.epoch:
                    self._invalidations += 1
                    return existing
                next_epoch = epoch
                self._monotonic_epoch = max(self._monotonic_epoch, next_epoch)
            else:
                self._monotonic_epoch += 1
                next_epoch = self._monotonic_epoch
            created_at = existing.created_at if existing is not None else now
            entry = WorldStateEntry(
                surface_key=surface_key,
                intent=intent,
                target_bbox=bbox,
                action_spec=dict(action_spec),
                agent_id=agent_id,
                source_gear=source_gear,
                confidence=validated_confidence,
                pixel_delta=validated_pixel_delta,
                frame_hash=frame_hash,
                metadata=dict(metadata) if metadata is not None else {},
                created_at=created_at,
                updated_at=now,
                expires_at=expires_at,
                hits=0,
                stale=False,
                epoch=next_epoch,
            )
            self._index[(surface_key, intent)] = entry
            self._persist_entry(entry)
            self._writes += 1
            agent_stats = self._ensure_agent_stats(agent_id)
            agent_stats["writes"] += 1
            return entry

    def invalidate(
        self,
        surface_key: str,
        intent: str | None = None,
        *,
        reason: str = "stale",
    ) -> int:
        """Invalidate a specific entry or all entries for a surface_key."""
        _ = reason
        removed = 0
        with self._lock:
            if intent is not None:
                key = (surface_key, intent)
                if key in self._index:
                    entry = self._index.pop(key)
                    entry.stale = True
                    removed = 1
                self._conn.execute(
                    "DELETE FROM world_state_entries WHERE surface_key = ? AND intent = ?",
                    key,
                )
            else:
                keys = [k for k in self._index if k[0] == surface_key]
                for key in keys:
                    entry = self._index.pop(key)
                    entry.stale = True
                    removed += 1
                self._conn.execute(
                    "DELETE FROM world_state_entries WHERE surface_key = ?",
                    (surface_key,),
                )
            self._invalidations += removed
        return removed

    def evict_expired(self, now: float | None = None) -> int:
        """Evict all entries whose TTL has expired."""
        ts = time.time() if now is None else now
        evicted = 0
        with self._lock:
            expired_keys = [
                k for k, entry in self._index.items() if entry.stale or entry.is_expired(ts)
            ]
            for key in expired_keys:
                self._index.pop(key, None)
                self._conn.execute(
                    "DELETE FROM world_state_entries WHERE surface_key = ? AND intent = ?",
                    key,
                )
                evicted += 1
            self._invalidations += evicted
        return evicted

    def _validate_smartscript_dir(self, target_dir: str | Path | None) -> Path:
        if target_dir is None:
            resolved = self._smartscripts_dir.resolve()
        else:
            raw = Path(target_dir)
            resolved = raw.resolve()

        # Always reject tracked source dir names anywhere in the path unless inside `.ops`.
        if ".ops" not in resolved.parts:
            for part in resolved.parts:
                if part in _TRACKED_SOURCE_DIRS:
                    raise ValueError(
                        f"Refusing to write runtime smartscript into tracked source directory '{part}': {resolved}"
                    )

        # Disallow writing directly into repo_root or cwd.
        cwd = Path.cwd().resolve()
        if resolved in (self._repo_root, cwd):
            raise ValueError(
                f"Refusing to write runtime smartscript directly into repo root: {resolved}"
            )

        for base in (self._repo_root, cwd):
            try:
                rel = resolved.relative_to(base)
            except ValueError:
                continue
            parts = rel.parts
            if parts and parts[0] in _TRACKED_SOURCE_DIRS:
                raise ValueError(
                    f"Refusing to write runtime smartscript into tracked source directory '{parts[0]}': {resolved}"
                )
            if parts and parts[0] == ".ops":
                return resolved

        return resolved

    def save_runtime_smartscript(
        self,
        name: str,
        recipe: Mapping[str, Any],
        *,
        target_dir: str | Path | None = None,
    ) -> Path:
        """Save a runtime smartscript JSON file outside tracked repo source."""
        dest_dir = self._validate_smartscript_dir(target_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        safe_name = _sanitize_name(name)
        dest_path = dest_dir / f"{safe_name}.json"
        payload = json.dumps(dict(recipe), indent=2, sort_keys=True) + "\n"
        dest_path.write_text(payload, encoding="utf-8", newline="\n")
        return dest_path

    def load_runtime_smartscript(
        self,
        name: str,
        *,
        target_dir: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """Load a previously saved runtime smartscript JSON file, if present."""
        dest_dir = self._validate_smartscript_dir(target_dir)
        safe_name = _sanitize_name(name)
        dest_path = dest_dir / f"{safe_name}.json"
        if not dest_path.is_file():
            return None
        data = json.loads(dest_path.read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, Mapping) else None

    def telemetry_snapshot(self) -> WorldStateTelemetry:
        """Return a snapshot of Gear-0 hit/miss, latency, and cost telemetry."""
        now = time.time()
        with self._lock:
            total = self._total_lookups
            hits = self._gear0_hits
            misses = self._misses
            hit_rate = (hits / total) if total > 0 else 0.0
            avg_ms = (
                sum(self._lookup_latencies_ms) / len(self._lookup_latencies_ms)
                if self._lookup_latencies_ms
                else 0.0
            )
            p95_ms = _percentile_95(self._lookup_latencies_ms)
            if self._index:
                ages = [
                    max(0.0, now - e.updated_at)
                    for e in self._index.values()
                    if _is_valid_epoch(e.updated_at)
                ]
                freshness_age_s = sum(ages) / len(ages) if ages else 0.0
            else:
                freshness_age_s = 0.0
            cost_saved = hits * self._estimated_hosted_cost_usd
            return WorldStateTelemetry(
                total_lookups=total,
                gear0_hits=hits,
                misses=misses,
                writes=self._writes,
                invalidations=self._invalidations,
                hit_rate=hit_rate,
                avg_lookup_ms=avg_ms,
                p95_lookup_ms=p95_ms,
                freshness_age_s=freshness_age_s,
                estimated_cost_saved_usd=cost_saved,
                distinct_agents=len(self._per_agent_stats),
                per_agent_stats={
                    k: dict(v) for k, v in self._per_agent_stats.items()
                },
                backend=self._backend,
            )

    _GROUNDING_SNAPSHOT_INTENT = "__grounding_snapshot__"

    def broadcast_grounding_snapshot(
        self,
        surface_key: str,
        frame_hash: str,
        elements: Sequence[Mapping[str, Any]],
        *,
        agent_id: str = "default",
        source_gear: str = "jev_vision",
        confidence: float = 1.0,
        pixel_delta: float = 0.0,
        metadata: Mapping[str, Any] | None = None,
        ttl_s: float | None = None,
        epoch: int | None = None,
    ) -> WorldStateEntry:
        """Broadcast a packed read-only UIA/Jev Vision grounding snapshot for cross-agent reuse."""
        packed = [dict(item) for item in elements]
        meta = dict(metadata) if metadata is not None else {}
        meta["grounding_kind"] = "packed_snapshot"
        meta["element_count"] = len(packed)
        return self.record_discovery(
            surface_key,
            self._GROUNDING_SNAPSHOT_INTENT,
            target_bbox=(0, 0, 0, 0),
            action_spec={"elements": packed, "read_only": True},
            agent_id=agent_id,
            source_gear=source_gear,
            confidence=confidence,
            pixel_delta=pixel_delta,
            frame_hash=frame_hash,
            metadata=meta,
            ttl_s=ttl_s,
            epoch=epoch,
        )

    def lookup_grounding_snapshot(
        self,
        surface_key: str,
        frame_hash: str | None = None,
        *,
        agent_id: str = "default",
        max_age_s: float | None = None,
        max_pixel_delta: float | None = None,
        min_epoch: int | None = None,
    ) -> dict[str, Any] | None:
        """Look up a fresh packed grounding snapshot with staleness gating."""
        entry = self.lookup(
            surface_key,
            self._GROUNDING_SNAPSHOT_INTENT,
            frame_hash=frame_hash,
            agent_id=agent_id,
            max_age_s=max_age_s,
            min_epoch=min_epoch,
        )
        if entry is None:
            return None
        if max_pixel_delta is not None:
            delta_limit = _validate_finite_float(
                "max_pixel_delta", max_pixel_delta, min_value=0.0
            )
            if entry.pixel_delta > delta_limit:
                self.invalidate(
                    surface_key,
                    self._GROUNDING_SNAPSHOT_INTENT,
                    reason="pixel_delta_exceeded",
                )
                return None
        raw_elements = entry.action_spec.get("elements", ())
        elements = [dict(item) for item in raw_elements if isinstance(item, Mapping)]
        return {
            "surface_key": entry.surface_key,
            "frame_hash": entry.frame_hash,
            "elements": elements,
            "source_gear": entry.source_gear,
            "agent_id": entry.agent_id,
            "confidence": entry.confidence,
            "pixel_delta": entry.pixel_delta,
            "updated_at": entry.updated_at,
            "hits": entry.hits,
            "epoch": entry.epoch,
            "reused": True,
        }

    def sync_studio_observations(
        self,
        sync: StudioWorldStateSync,
        *,
        surface_id: str | None = None,
        now_ms: int | None = None,
        agent_id: str = "studio_sync",
    ) -> SyncReceipt:
        """Opt-in bridge syncing validated read-only studio observations into this store."""
        if not isinstance(sync, StudioWorldStateSync):
            raise TypeError(
                f"sync must be a StudioWorldStateSync, got {type(sync).__name__}"
            )
        receipt = sync.sync_to_world_state(
            self,
            surface_id=surface_id,
            now_ms=now_ms,
            agent_id=agent_id,
        )
        if not isinstance(receipt, SyncReceipt):
            raise TypeError(
                f"sync_to_world_state must return a SyncReceipt, got {type(receipt).__name__}"
            )
        return receipt

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()


def _extract_snapshot_elements(
    snapshot: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Extract a list of element dicts from a read-only grounding snapshot."""
    if snapshot is None:
        return []
    if isinstance(snapshot, Mapping):
        raw = snapshot.get("elements", ())
    elif isinstance(snapshot, Sequence) and not isinstance(snapshot, (str, bytes)):
        raw = snapshot
    else:
        raise TypeError(
            f"Grounding snapshot must be a mapping, sequence, or None, got {type(snapshot).__name__}"
        )
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise TypeError(
            f"Grounding snapshot elements must be a sequence, got {type(raw).__name__}"
        )
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _element_diff_key(element: Mapping[str, Any], index: int) -> str:
    """Compute a generic, app-agnostic identity key for a grounding element."""
    for field_name in ("id", "key", "name", "label"):
        val = element.get(field_name)
        if isinstance(val, str) and val.strip():
            return f"{field_name}:{val}"
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return f"{field_name}:{val}"
    return f"__index__:{index}"


def _index_snapshot_elements(
    elements: Sequence[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Index snapshot elements by generic key with deterministic duplicate suffixes."""
    indexed: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    for idx, elem in enumerate(elements):
        base_key = _element_diff_key(elem, idx)
        occ = counts.get(base_key, 0)
        counts[base_key] = occ + 1
        key = base_key if occ == 0 else f"{base_key}#{occ}"
        indexed[key] = elem
    return indexed


def diff_grounding_snapshots(
    before: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    after: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Compute added, removed, and changed elements between two read-only snapshots."""
    before_index = _index_snapshot_elements(_extract_snapshot_elements(before))
    after_index = _index_snapshot_elements(_extract_snapshot_elements(after))

    added = [elem for key, elem in after_index.items() if key not in before_index]
    removed = [elem for key, elem in before_index.items() if key not in after_index]
    changed: list[dict[str, Any]] = []
    unchanged_count = 0

    for key, before_elem in before_index.items():
        if key not in after_index:
            continue
        after_elem = after_index[key]
        if before_elem == after_elem:
            unchanged_count += 1
        else:
            changed_fields = sorted(
                k
                for k in set(before_elem) | set(after_elem)
                if before_elem.get(k) != after_elem.get(k)
            )
            changed.append(
                {
                    "key": key,
                    "before": before_elem,
                    "after": after_elem,
                    "changed_fields": changed_fields,
                }
            )

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged_count": unchanged_count,
        "has_changes": bool(added or removed or changed),
    }


SharedWorldState = WorldStateFabric

__all__ = [
    "SharedWorldState",
    "WorldStateEntry",
    "WorldStateFabric",
    "WorldStateTelemetry",
    "diff_grounding_snapshots",
]
