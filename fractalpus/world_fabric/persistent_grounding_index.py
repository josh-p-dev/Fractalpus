"""Persistent cross-seat perceptual tile & UIA grounding index.

Pure Python 3.10+ stdlib implementation providing crash-safe atomic JSON
persistence with canonical SHA-256 integrity verification, fail-closed
hydration, and TTL-based expiration across process restarts.

Thread-safe via ``threading.RLock``. Zero invented entry-count caps: entries
are evicted strictly by TTL, explicit deletion/clear, or fail-closed
integrity rejection.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "SCHEMA_VERSION",
    "HydrateResult",
    "PersistentGroundingEntry",
    "PersistentGroundingIndex",
]

SCHEMA_VERSION = 1


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _compute_entries_sha256(entries: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256(_canonical_json(entries).encode("utf-8"))
    return digest.hexdigest()


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _compose_key(surface_id: str, box_id: str) -> tuple[str, str]:
    return (surface_id, box_id)


@dataclass(frozen=True)
class PersistentGroundingEntry:
    """Single persisted perceptual tile / UIA grounding box record."""

    surface_id: str
    box_id: str
    bbox: tuple[int, int, int, int]
    source: str
    label: str
    confidence: float
    agent_id: str
    frame_version: int
    tile_digest: str | None = None
    cached_at: float = 0.0
    ttl_seconds: float = 300.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, now_ts: float) -> bool:
        """Return True if this entry's TTL has elapsed at ``now_ts``."""
        if self.ttl_seconds <= 0.0:
            return True
        return (float(now_ts) - self.cached_at) >= self.ttl_seconds

    def to_dict(self) -> dict[str, Any]:
        """Serialize this entry to a JSON-safe dictionary."""
        return {
            "surface_id": self.surface_id,
            "box_id": self.box_id,
            "bbox": [int(self.bbox[0]), int(self.bbox[1]), int(self.bbox[2]), int(self.bbox[3])],
            "source": self.source,
            "label": self.label,
            "confidence": float(self.confidence),
            "agent_id": self.agent_id,
            "frame_version": int(self.frame_version),
            "tile_digest": self.tile_digest,
            "cached_at": float(self.cached_at),
            "ttl_seconds": float(self.ttl_seconds),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PersistentGroundingEntry:
        """Validate and deserialize an entry dictionary fail-closed."""
        if not isinstance(data, dict):
            raise TypeError("entry must be a dict")

        surface_id = data.get("surface_id")
        box_id = data.get("box_id")
        if not _is_non_empty_str(surface_id):
            raise ValueError(f"invalid surface_id: {surface_id!r}")
        if not _is_non_empty_str(box_id):
            raise ValueError(f"invalid box_id: {box_id!r}")

        raw_bbox = data.get("bbox")
        if not isinstance(raw_bbox, (list, tuple)) or len(raw_bbox) != 4:
            raise ValueError(f"bbox must be a 4-element sequence, got {raw_bbox!r}")
        if not all(_is_real_int(v) for v in raw_bbox):
            raise ValueError(f"bbox elements must be ints, got {raw_bbox!r}")
        bbox = (int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3]))

        source = data.get("source")
        if not _is_non_empty_str(source):
            raise ValueError(f"invalid source: {source!r}")

        label = data.get("label", "")
        if not isinstance(label, str):
            raise TypeError(f"invalid label: {label!r}")

        confidence = data.get("confidence")
        if not _is_finite_number(confidence):
            raise ValueError(f"invalid confidence: {confidence!r}")

        agent_id = data.get("agent_id")
        if not _is_non_empty_str(agent_id):
            raise ValueError(f"invalid agent_id: {agent_id!r}")

        frame_version = data.get("frame_version", 0)
        if not _is_real_int(frame_version):
            raise ValueError(f"invalid frame_version: {frame_version!r}")

        tile_digest = data.get("tile_digest")
        if tile_digest is not None and not isinstance(tile_digest, str):
            raise ValueError(f"invalid tile_digest: {tile_digest!r}")

        cached_at = data.get("cached_at")
        if not _is_finite_number(cached_at):
            raise ValueError(f"invalid cached_at: {cached_at!r}")

        ttl_seconds = data.get("ttl_seconds")
        if not _is_finite_number(ttl_seconds):
            raise ValueError(f"invalid ttl_seconds: {ttl_seconds!r}")

        metadata = data.get("metadata", {})
        if not isinstance(metadata, dict):
            raise TypeError(f"invalid metadata: {metadata!r}")

        return cls(
            surface_id=surface_id.strip(),
            box_id=box_id.strip(),
            bbox=bbox,
            source=source.strip(),
            label=label,
            confidence=float(confidence),
            agent_id=agent_id.strip(),
            frame_version=int(frame_version),
            tile_digest=tile_digest,
            cached_at=float(cached_at),
            ttl_seconds=float(ttl_seconds),
            metadata=dict(metadata),
        )


@dataclass(frozen=True)
class HydrateResult:
    """Outcome of loading and validating a persisted grounding index file."""

    loaded_entries: int
    rejected_expired: int
    rejected_corrupt: int
    reason: str
    integrity_ok: bool


def _validate_envelope(raw: Any) -> tuple[bool, str, list[Any]]:
    """Validate the top-level JSON envelope and SHA-256 digest."""
    if not isinstance(raw, dict):
        return (False, "invalid_envelope_type", [])
    if raw.get("schema_version") != SCHEMA_VERSION:
        return (False, "schema_version_mismatch", [])
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return (False, "invalid_entries_type", [])
    expected_sha = raw.get("sha256")
    if not _is_non_empty_str(expected_sha):
        return (False, "missing_sha256", [])
    try:
        actual_sha = _compute_entries_sha256(entries)
    except (TypeError, ValueError):
        return (False, "uncanonical_entries", [])
    if actual_sha != expected_sha:
        return (False, "sha256_mismatch", [])
    return (True, "ok", entries)


class PersistentGroundingIndex:
    """Thread-safe, atomically persisted grounding index with SHA-256 integrity."""

    def __init__(
        self,
        index_path: str | Path,
        *,
        default_ttl_seconds: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not _is_finite_number(default_ttl_seconds) or float(default_ttl_seconds) <= 0.0:
            raise ValueError(
                f"default_ttl_seconds must be a positive finite number, got {default_ttl_seconds!r}"
            )
        self._index_path = Path(index_path)
        self._default_ttl_seconds = float(default_ttl_seconds)
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str], PersistentGroundingEntry] = {}

    @property
    def index_path(self) -> Path:
        """Return the target persistence file path."""
        return self._index_path

    @property
    def default_ttl_seconds(self) -> float:
        """Return the default entry TTL in seconds."""
        return self._default_ttl_seconds

    @property
    def clock(self) -> Callable[[], float]:
        """Return the clock callable used for TTL evaluation."""
        return self._clock

    def put(self, entry: PersistentGroundingEntry) -> None:
        """Insert or replace an entry in the in-memory index."""
        if not isinstance(entry, PersistentGroundingEntry):
            raise TypeError(f"entry must be PersistentGroundingEntry, got {type(entry).__name__}")
        with self._lock:
            self._entries[_compose_key(entry.surface_id, entry.box_id)] = entry

    def delete(self, surface_id: str, box_id: str) -> bool:
        """Remove an entry if present and return True if deleted."""
        with self._lock:
            return self._entries.pop(_compose_key(surface_id, box_id), None) is not None

    def clear(self) -> None:
        """Remove all entries from the in-memory index."""
        with self._lock:
            self._entries.clear()

    def get(
        self,
        surface_id: str,
        box_id: str,
        *,
        now_ts: float | None = None,
    ) -> PersistentGroundingEntry | None:
        """Return a fresh entry for ``(surface_id, box_id)`` or None if missing/expired."""
        ts = self._clock() if now_ts is None else float(now_ts)
        with self._lock:
            key = _compose_key(surface_id, box_id)
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.is_expired(ts):
                self._entries.pop(key, None)
                return None
            return entry

    def list_valid(self, *, now_ts: float | None = None) -> list[PersistentGroundingEntry]:
        """Return all non-expired entries, pruning expired ones."""
        ts = self._clock() if now_ts is None else float(now_ts)
        with self._lock:
            valid: list[PersistentGroundingEntry] = []
            expired_keys: list[tuple[str, str]] = []
            for key, entry in self._entries.items():
                if entry.is_expired(ts):
                    expired_keys.append(key)
                else:
                    valid.append(entry)
            for key in expired_keys:
                self._entries.pop(key, None)
            return valid

    def save(self) -> str:
        """Atomically write the index with a canonical SHA-256 envelope."""
        with self._lock:
            serialized = [
                self._entries[key].to_dict() for key in sorted(self._entries.keys())
            ]
            sha256_hex = _compute_entries_sha256(serialized)
            envelope = {
                "schema_version": SCHEMA_VERSION,
                "entries": serialized,
                "sha256": sha256_hex,
            }
            payload = _canonical_json(envelope).encode("utf-8")

            parent = self._index_path.parent
            parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".pgi-", suffix=".tmp", dir=str(parent))
            try:
                try:
                    os.write(fd, payload)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.replace(tmp_path, str(self._index_path))
            except BaseException:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
            return sha256_hex

    def verify_file(self) -> tuple[bool, str]:
        """Read-only integrity check of the persisted index file."""
        if not self._index_path.exists():
            return (True, "missing")
        try:
            raw_text = self._index_path.read_text(encoding="utf-8")
            raw = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return (False, "malformed_json")
        ok, reason, _ = _validate_envelope(raw)
        return (ok, reason)

    def load(self, *, now_ts: float | None = None) -> HydrateResult:
        """Fail-closed load from disk, rejecting corrupt envelopes and expired entries."""
        ts = self._clock() if now_ts is None else float(now_ts)
        with self._lock:
            if not self._index_path.exists():
                self._entries.clear()
                return HydrateResult(
                    loaded_entries=0,
                    rejected_expired=0,
                    rejected_corrupt=0,
                    reason="missing",
                    integrity_ok=True,
                )

            try:
                raw_text = self._index_path.read_text(encoding="utf-8")
                raw = json.loads(raw_text)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                self._entries.clear()
                return HydrateResult(
                    loaded_entries=0,
                    rejected_expired=0,
                    rejected_corrupt=1,
                    reason="malformed_json",
                    integrity_ok=False,
                )

            ok, reason, raw_entries = _validate_envelope(raw)
            if not ok:
                self._entries.clear()
                return HydrateResult(
                    loaded_entries=0,
                    rejected_expired=0,
                    rejected_corrupt=len(raw_entries) if raw_entries else 1,
                    reason=reason,
                    integrity_ok=False,
                )

            loaded: dict[tuple[str, str], PersistentGroundingEntry] = {}
            rejected_expired = 0
            rejected_corrupt = 0
            for item in raw_entries:
                try:
                    entry = PersistentGroundingEntry.from_dict(item)
                except (TypeError, ValueError):
                    rejected_corrupt += 1
                    continue
                if entry.is_expired(ts):
                    rejected_expired += 1
                    continue
                loaded[_compose_key(entry.surface_id, entry.box_id)] = entry

            self._entries = loaded
            return HydrateResult(
                loaded_entries=len(loaded),
                rejected_expired=rejected_expired,
                rejected_corrupt=rejected_corrupt,
                reason="ok",
                integrity_ok=True,
            )

    def warm_seat(
        self,
        seat_id: str,
        target_cache: Any | None = None,
        *,
        surface_ids: list[str] | tuple[str, ...] | set[str] | None = None,
        receipt_path: str | Path | None = None,
        now_ts: float | None = None,
        source_model: str = "jev-1.16.0",
        estimated_call_latency_ms: float = 350.0,
    ) -> tuple[Any, Any]:
        """Warm-start a newly spawned seat cache from this persistent index."""
        from fractalpus.world_fabric.grounding_cache_warmer import (
            warm_seat_grounding_cache,
        )

        return warm_seat_grounding_cache(
            self,
            seat_id,
            target_cache=target_cache,
            surface_ids=surface_ids,
            receipt_path=receipt_path,
            now_ts=now_ts,
            source_model=source_model,
            estimated_call_latency_ms=estimated_call_latency_ms,
        )
