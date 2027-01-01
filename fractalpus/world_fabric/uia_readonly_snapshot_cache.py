"""Read-only UIA perception snapshot cache for multi-seat fanout reuse.

Canon Law 1: Strictly read-only perception caching. Zero mutation, click,
invoke, set-value, or OS input synthesis code lives in this module.
"""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from fractalpus.world_fabric.native_uia_cache_bridge import (
    DEFAULT_TTL_MS,
    evaluate_uia_cache,
)
from fractalpus.world_fabric.uia_pixel_fusion_matcher import (
    FusionMatchPolicy,
    FusionMatchVerdict,
    UIAElementObservation,
    match_element_observation,
)

DEFAULT_ESTIMATED_CAPTURE_COST_USD = 0.002


def _freeze_value(value: Any) -> Any:
    """Recursively convert nested containers into read-only immutable views."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, tuple):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, set):
        return frozenset(_freeze_value(v) for v in value)
    if isinstance(value, bytearray):
        return bytes(value)
    return copy.deepcopy(value)


@dataclass(frozen=True)
class _CachedSnapshotEntry:
    window_id: str
    tree_hash: str
    snapshot: MappingProxyType[str, Any]
    stored_monotonic_ms: int
    ttl_ms: int
    cache_epoch: int | None
    owner_seat_id: str
    backend: str


class UIAReadOnlySnapshotCache:
    """Thread-safe, strictly read-only UIA perception snapshot cache.

    Supports cross-seat ``<1ms / $0`` fanout reuse backed by
    ``native_uia_cache_bridge.evaluate_uia_cache(...)`` freshness validation.
    Zero invented concurrency or entry caps are enforced.
    """

    def __init__(
        self,
        *,
        default_ttl_ms: int = DEFAULT_TTL_MS,
        estimated_capture_cost_usd: float = DEFAULT_ESTIMATED_CAPTURE_COST_USD,
        clock_ms: Callable[[], int] | None = None,
        binary_path: str | None = None,
        timeout_s: float = 2.0,
        evaluator: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self._default_ttl_ms = default_ttl_ms if default_ttl_ms > 0 else DEFAULT_TTL_MS
        self._estimated_capture_cost_usd = max(0.0, float(estimated_capture_cost_usd))
        self._clock_ms = clock_ms or (lambda: int(time.monotonic_ns() // 1_000_000))
        self._binary_path = binary_path
        self._timeout_s = timeout_s
        self._evaluator = evaluator or evaluate_uia_cache

        self._lock = threading.RLock()
        self._entries: dict[str, _CachedSnapshotEntry] = {}

        # Measurable telemetry counters
        self._hits = 0
        self._misses = 0
        self._stale_invalidations = 0
        self._cross_seat_hits = 0
        self._total_hit_latency_ms = 0.0

    def put_snapshot(
        self,
        *,
        window_id: str,
        tree_hash: str,
        snapshot: Mapping[str, Any],
        seat_id: str = "default",
        ttl_ms: int | None = None,
        cache_epoch: int | None = None,
        backend: str = "read_only_snapshot_cache",
    ) -> MappingProxyType[str, Any]:
        """Store a defensive frozen copy of a read-only UIA perception snapshot."""
        win_key = str(window_id).strip()
        tree_key = str(tree_hash).strip()
        if not win_key or not tree_key:
            raise ValueError("window_id and tree_hash must be non-empty strings")

        effective_ttl = (
            int(ttl_ms) if (ttl_ms is not None and int(ttl_ms) > 0) else self._default_ttl_ms
        )
        frozen_snapshot = _freeze_value(dict(snapshot))
        entry = _CachedSnapshotEntry(
            window_id=win_key,
            tree_hash=tree_key,
            snapshot=frozen_snapshot,
            stored_monotonic_ms=int(self._clock_ms()),
            ttl_ms=effective_ttl,
            cache_epoch=int(cache_epoch) if cache_epoch is not None else None,
            owner_seat_id=str(seat_id),
            backend=str(backend),
        )
        with self._lock:
            self._entries[win_key] = entry
        return frozen_snapshot

    def get_snapshot(
        self,
        *,
        window_id: str,
        tree_hash: str,
        seat_id: str = "default",
        ttl_ms: int | None = None,
        focus_changed: bool = False,
        geometry_changed: bool = False,
        frame_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Retrieve a fresh immutable read-only snapshot or return a miss/stale result."""
        t0_ns = time.perf_counter_ns()
        win_key = str(window_id).strip()
        tree_key = str(tree_hash).strip()
        req_seat = str(seat_id)

        with self._lock:
            entry = self._entries.get(win_key)
            if entry is None:
                self._misses += 1
                elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
                return {
                    "ok": False,
                    "read_only": True,
                    "cost_usd": 0.0,
                    "latency_ms": elapsed_ms,
                    "cross_seat_reuse": False,
                    "cache_verdict": "miss",
                    "reason_codes": ["CACHE_MISS"],
                    "backend": "read_only_snapshot_cache",
                    "window_id": win_key,
                    "tree_hash": tree_key,
                    "snapshot": None,
                }

            now_ms = int(self._clock_ms())
            age_ms = now_ms - entry.stored_monotonic_ms
            effective_ttl = (
                int(ttl_ms) if (ttl_ms is not None and int(ttl_ms) > 0) else entry.ttl_ms
            )
            eval_payload = {
                "window_id": win_key,
                "tree_hash": tree_key,
                "cached_tree_hash": entry.tree_hash,
                "age_ms": age_ms,
                "ttl_ms": effective_ttl,
                "focus_changed": bool(focus_changed),
                "geometry_changed": bool(geometry_changed),
                "cache_epoch": entry.cache_epoch,
                "frame_epoch": int(frame_epoch) if frame_epoch is not None else None,
            }
            verdict_result = self._evaluator(
                eval_payload,
                binary_path=self._binary_path,
                timeout_s=self._timeout_s,
            )
            verdict = str(verdict_result.get("verdict", "miss"))
            reason_codes = list(verdict_result.get("reason_codes", []))
            backend = str(verdict_result.get("backend", entry.backend))

            if verdict == "hit" and bool(verdict_result.get("is_fresh", False)):
                elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
                cross_seat = req_seat != entry.owner_seat_id
                self._hits += 1
                self._total_hit_latency_ms += elapsed_ms
                if cross_seat:
                    self._cross_seat_hits += 1
                return {
                    "ok": True,
                    "read_only": True,
                    "cost_usd": 0.0,
                    "latency_ms": elapsed_ms,
                    "cross_seat_reuse": cross_seat,
                    "cache_verdict": "hit",
                    "reason_codes": reason_codes or ["FRESH"],
                    "backend": backend,
                    "window_id": win_key,
                    "tree_hash": entry.tree_hash,
                    "age_ms": age_ms,
                    "owner_seat_id": entry.owner_seat_id,
                    "snapshot": entry.snapshot,
                }

            # Invalidate stale entry so subsequent lookups do not reuse it
            if verdict == "stale":
                self._stale_invalidations += 1
                self._entries.pop(win_key, None)
            else:
                self._misses += 1

            elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            return {
                "ok": False,
                "read_only": True,
                "cost_usd": 0.0,
                "latency_ms": elapsed_ms,
                "cross_seat_reuse": False,
                "cache_verdict": verdict,
                "reason_codes": reason_codes or ["CACHE_MISS"],
                "backend": backend,
                "window_id": win_key,
                "tree_hash": tree_key,
                "age_ms": age_ms,
                "snapshot": None,
            }

    def get_or_capture(
        self,
        *,
        window_id: str,
        tree_hash: str,
        capture_fn: Callable[[], Mapping[str, Any]],
        seat_id: str = "default",
        ttl_ms: int | None = None,
        focus_changed: bool = False,
        geometry_changed: bool = False,
        frame_epoch: int | None = None,
        cache_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Return a fresh cached snapshot or invoke ``capture_fn`` on miss/stale."""
        cached = self.get_snapshot(
            window_id=window_id,
            tree_hash=tree_hash,
            seat_id=seat_id,
            ttl_ms=ttl_ms,
            focus_changed=focus_changed,
            geometry_changed=geometry_changed,
            frame_epoch=frame_epoch,
        )
        if cached["ok"]:
            return cached

        t0_ns = time.perf_counter_ns()
        fresh_data = capture_fn()
        effective_cache_epoch = cache_epoch if cache_epoch is not None else frame_epoch
        frozen = self.put_snapshot(
            window_id=window_id,
            tree_hash=tree_hash,
            snapshot=fresh_data,
            seat_id=seat_id,
            ttl_ms=ttl_ms,
            cache_epoch=effective_cache_epoch,
            backend=str(cached.get("backend", "read_only_snapshot_cache")),
        )
        elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
        return {
            "ok": True,
            "read_only": True,
            "cost_usd": self._estimated_capture_cost_usd,
            "latency_ms": elapsed_ms,
            "cross_seat_reuse": False,
            "cache_verdict": cached["cache_verdict"],
            "reason_codes": cached["reason_codes"],
            "backend": cached["backend"],
            "window_id": str(window_id).strip(),
            "tree_hash": str(tree_hash).strip(),
            "owner_seat_id": str(seat_id),
            "snapshot": frozen,
        }

    def invalidate(self, window_id: str) -> bool:
        """Explicitly remove a cached window snapshot."""
        with self._lock:
            return self._entries.pop(str(window_id).strip(), None) is not None

    def clear(self) -> None:
        """Remove all cached snapshots."""
        with self._lock:
            self._entries.clear()

    def validate_element_fusion(
        self,
        *,
        window_id: str,
        tree_hash: str,
        element_id: str,
        observed: UIAElementObservation | Mapping[str, Any] | None,
        seat_id: str = "default",
        ttl_ms: int | None = None,
        focus_changed: bool = False,
        geometry_changed: bool = False,
        frame_epoch: int | None = None,
        policy: FusionMatchPolicy | None = None,
    ) -> dict[str, Any]:
        """Validate a live read-only observation against a cached snapshot element."""
        win_key = str(window_id).strip()
        tree_key = str(tree_hash).strip()
        elem_key = str(element_id).strip()

        cached = self.get_snapshot(
            window_id=win_key,
            tree_hash=tree_key,
            seat_id=seat_id,
            ttl_ms=ttl_ms,
            focus_changed=focus_changed,
            geometry_changed=geometry_changed,
            frame_epoch=frame_epoch,
        )
        cache_verdict = str(cached.get("cache_verdict", "miss"))
        if not cached.get("ok"):
            status = "stale" if cache_verdict == "stale" else "missing"
            reasons = tuple(str(r) for r in cached.get("reason_codes", [])) or (
                "CACHE_STALE" if status == "stale" else "CACHE_MISS",
            )
            verdict = FusionMatchVerdict(
                ok=False,
                read_only=True,
                status=status,
                confidence=0.0,
                element_id=elem_key,
                reasons=reasons,
                position_delta_px=None,
                size_delta_px=None,
                iou=None,
                hamming_distance=None,
                hash_agreement=None,
                age_ms=cached.get("age_ms"),
            )
            return {
                "ok": False,
                "read_only": True,
                "status": verdict.status,
                "confidence": verdict.confidence,
                "reasons": list(verdict.reasons),
                "cache_verdict": cache_verdict,
                "window_id": win_key,
                "tree_hash": tree_key,
                "element_id": elem_key,
                "position_delta_px": None,
                "size_delta_px": None,
                "iou": None,
                "hamming_distance": None,
                "hash_agreement": None,
                "age_ms": cached.get("age_ms"),
                "receipt": verdict.to_dict(),
            }

        snapshot = cached.get("snapshot")
        expected_record: Any = None
        if isinstance(snapshot, Mapping):
            elements = snapshot.get("elements")
            if isinstance(elements, Mapping):
                expected_record = elements.get(elem_key)
            elif isinstance(elements, (list, tuple)):
                for item in elements:
                    if isinstance(item, Mapping) and str(item.get("element_id", "")).strip() == elem_key:
                        expected_record = item
                        break

        verdict = match_element_observation(
            expected_record,
            observed,
            policy=policy,
        )
        return {
            "ok": verdict.ok,
            "read_only": True,
            "status": verdict.status,
            "confidence": verdict.confidence,
            "reasons": list(verdict.reasons),
            "cache_verdict": cache_verdict,
            "window_id": win_key,
            "tree_hash": tree_key,
            "element_id": verdict.element_id or elem_key,
            "position_delta_px": (
                list(verdict.position_delta_px)
                if verdict.position_delta_px is not None
                else None
            ),
            "size_delta_px": (
                list(verdict.size_delta_px)
                if verdict.size_delta_px is not None
                else None
            ),
            "iou": verdict.iou,
            "hamming_distance": verdict.hamming_distance,
            "hash_agreement": verdict.hash_agreement,
            "age_ms": verdict.age_ms,
            "receipt": verdict.to_dict(),
        }

    def snapshot_stats(self) -> dict[str, Any]:
        """Return thread-safe telemetry counters for cache effectiveness."""
        with self._lock:
            total_lookups = self._hits + self._misses + self._stale_invalidations
            hit_rate = (self._hits / total_lookups) if total_lookups > 0 else 0.0
            mean_hit_latency_ms = (
                (self._total_hit_latency_ms / self._hits) if self._hits > 0 else 0.0
            )
            estimated_cost_saved_usd = round(
                self._hits * self._estimated_capture_cost_usd, 6
            )
            return {
                "read_only": True,
                "hits": self._hits,
                "misses": self._misses,
                "stale_invalidations": self._stale_invalidations,
                "hit_rate": round(hit_rate, 6),
                "cross_seat_hits": self._cross_seat_hits,
                "mean_hit_latency_ms": round(mean_hit_latency_ms, 6),
                "estimated_cost_saved_usd": estimated_cost_saved_usd,
                "entries": len(self._entries),
            }
