"""Cross-Seat Visual Landmark Graph & App-Agnostic UI Topology Cache.

Provides a thread-safe, in-memory (with optional JSON persistence) visual
landmark cache and topology graph shared across concurrent seats.
Strictly app-agnostic (normalized coordinates only, zero hardcoded app names,
window titles, selectors, or pixel coordinates) and read-only (Canon Law 1).
"""

from __future__ import annotations

import collections
import contextlib
import ctypes
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

VALID_EDGE_RELATIONS: frozenset[str] = frozenset(
    {"parent", "child", "sibling", "triggers", "contains"}
)

_PRIVACY_KEY_MARKERS: frozenset[str] = frozenset(
    {
        "screenshot",
        "image_bytes",
        "raw_image",
        "png_bytes",
        "jpeg_bytes",
        "webp_bytes",
        "image_b64",
        "base64_image",
        "screenshot_b64",
        "frame_bytes",
    }
)

_BASE64_IMAGE_PREFIX_RE = re.compile(
    r"^\s*data:image/[a-zA-Z0-9.+-]+;base64,",
    re.IGNORECASE,
)

_FALLBACK_AVAILABLE_MEMORY_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB fallback


def _now_ms() -> int:
    return int(time.time() * 1000)


def get_os_available_memory_bytes() -> int:
    """Return live OS available RAM in bytes using platform probes."""
    # 1. Try psutil if installed
    with contextlib.suppress(ImportError, OSError, AttributeError, ValueError):
        import psutil  # type: ignore[import-untyped]

        avail = int(psutil.virtual_memory().available)
        if avail > 0:
            return avail

    # 2. Windows GlobalMemoryStatusEx
    if sys.platform == "win32":
        with contextlib.suppress(OSError, AttributeError, ValueError):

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
                avail = int(stat.ullAvailPhys)
                if avail > 0:
                    return avail

    # 3. Linux /proc/meminfo
    if os.path.exists("/proc/meminfo"):
        with (
            contextlib.suppress(OSError, ValueError),
            open("/proc/meminfo", encoding="utf-8") as fh,
        ):
            for line in fh:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        avail = int(parts[1]) * 1024
                        if avail > 0:
                            return avail

    # 4. POSIX sysconf
    if hasattr(os, "sysconf"):
        with contextlib.suppress(OSError, ValueError, AttributeError):
            page_size = os.sysconf("SC_PAGE_SIZE")
            avail_pages = os.sysconf("SC_AVPHYS_PAGES")
            if isinstance(page_size, int) and isinstance(avail_pages, int):
                avail = page_size * avail_pages
                if avail > 0:
                    return avail

    return _FALLBACK_AVAILABLE_MEMORY_BYTES


def compute_dynamic_entry_budget(
    available_bytes: int | None = None,
    *,
    memory_fraction: float = 0.02,
    bytes_per_entry: int = 4096,
) -> int:
    """Derive dynamic entry budget from live OS memory headroom.

    No artificial hard caps are applied; the budget scales directly with
    available OS memory.
    """
    if memory_fraction <= 0.0 or not math.isfinite(memory_fraction):
        raise ValueError("memory_fraction must be a positive finite float")
    if bytes_per_entry <= 0:
        raise ValueError("bytes_per_entry must be positive")
    avail = (
        get_os_available_memory_bytes()
        if available_bytes is None
        else int(available_bytes)
    )
    if avail <= 0:
        return 1
    return max(1, int((avail * memory_fraction) // bytes_per_entry))


def _check_metadata_privacy(metadata: Mapping[str, Any]) -> None:
    """Enforce privacy rail: reject raw image bytes or base64 image markers."""
    for key, value in metadata.items():
        key_lower = str(key).lower()
        if key_lower in _PRIVACY_KEY_MARKERS:
            raise ValueError(
                f"Privacy rail violation: metadata key '{key}' is not allowed"
            )
        if isinstance(value, (bytes, bytearray, memoryview)):
            raise ValueError(  # noqa: TRY004
                f"Privacy rail violation: binary bytes forbidden in metadata key '{key}'"
            )
        if isinstance(value, str) and _BASE64_IMAGE_PREFIX_RE.match(value):
            raise ValueError(
                f"Privacy rail violation: base64 image marker forbidden in metadata key '{key}'"
            )
        if isinstance(value, Mapping):
            _check_metadata_privacy(value)


def _normalize_embedding(embedding: Sequence[float]) -> tuple[float, ...]:
    if not embedding:
        raise ValueError("embedding must be non-empty")
    out: list[float] = []
    for val in embedding:
        f = float(val)
        if not math.isfinite(f):
            raise ValueError("embedding values must be finite floats")
        out.append(f)
    return tuple(out)


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def _l2_distance(a: Sequence[float], b: Sequence[float]) -> float:
    s = 0.0
    for x, y in zip(a, b):
        d = x - y
        s += d * d
    return math.sqrt(s)


@dataclass(frozen=True)
class NormalizedBBox:
    """Axis-aligned bounding box in normalized [0.0, 1.0] coordinates."""

    x: float
    y: float
    w: float
    h: float

    def __post_init__(self) -> None:
        for name, val in (("x", self.x), ("y", self.y), ("w", self.w), ("h", self.h)):
            f = float(val)
            if not math.isfinite(f):
                raise ValueError(f"NormalizedBBox.{name} must be finite, got {val!r}")
            object.__setattr__(self, name, f)
        if self.x < 0.0 or self.x > 1.0:
            raise ValueError(f"NormalizedBBox.x out of [0, 1]: {self.x}")
        if self.y < 0.0 or self.y > 1.0:
            raise ValueError(f"NormalizedBBox.y out of [0, 1]: {self.y}")
        if self.w <= 0.0 or self.w > 1.0:
            raise ValueError(f"NormalizedBBox.w must be in (0, 1]: {self.w}")
        if self.h <= 0.0 or self.h > 1.0:
            raise ValueError(f"NormalizedBBox.h must be in (0, 1]: {self.h}")
        if self.x + self.w > 1.0 + 1e-6:
            raise ValueError(
                f"NormalizedBBox.x + w exceeds 1.0: {self.x} + {self.w}"
            )
        if self.y + self.h > 1.0 + 1e-6:
            raise ValueError(
                f"NormalizedBBox.y + h exceeds 1.0: {self.y} + {self.h}"
            )

    def center(self) -> tuple[float, float]:
        return (self.x + self.w * 0.5, self.y + self.h * 0.5)

    def iou(self, other: NormalizedBBox) -> float:
        x1 = max(self.x, other.x)
        y1 = max(self.y, other.y)
        x2 = min(self.x + self.w, other.x + other.w)
        y2 = min(self.y + self.h, other.y + other.h)
        iw = max(0.0, x2 - x1)
        ih = max(0.0, y2 - y1)
        inter = iw * ih
        if inter <= 0.0:
            return 0.0
        union = self.w * self.h + other.w * other.h - inter
        return inter / union if union > 0.0 else 0.0

    def intersects(self, other: NormalizedBBox) -> bool:
        return self.iou(other) > 0.0

    def to_dict(self) -> dict[str, float]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NormalizedBBox:
        return cls(
            x=float(data["x"]),
            y=float(data["y"]),
            w=float(data["w"]),
            h=float(data["h"]),
        )


def _coerce_bbox(
    bbox: NormalizedBBox | Mapping[str, Any] | Sequence[float],
) -> NormalizedBBox:
    if isinstance(bbox, NormalizedBBox):
        return bbox
    if isinstance(bbox, Mapping):
        return NormalizedBBox.from_dict(bbox)
    if isinstance(bbox, Sequence) and len(bbox) == 4:
        return NormalizedBBox(
            x=float(bbox[0]),
            y=float(bbox[1]),
            w=float(bbox[2]),
            h=float(bbox[3]),
        )
    raise ValueError(f"Unsupported bbox representation: {type(bbox).__name__}")


@dataclass(frozen=True)
class JevBoxGrounding:
    """Optional hosted Jev grounding metadata for a visual landmark."""

    model_slug: str = MODEL_SLUG_JEV_1_16_0
    label: str = ""
    confidence: float = 1.0
    box: NormalizedBBox | None = None
    raw_box_norm_milli: tuple[int, int, int, int] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_slug": self.model_slug,
            "label": self.label,
            "confidence": self.confidence,
            "box": self.box.to_dict() if self.box is not None else None,
            "raw_box_norm_milli": (
                list(self.raw_box_norm_milli)
                if self.raw_box_norm_milli is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> JevBoxGrounding:
        raw_box = data.get("raw_box_norm_milli")
        raw_tuple: tuple[int, int, int, int] | None = None
        if raw_box is not None:
            raw_tuple = (int(raw_box[0]), int(raw_box[1]), int(raw_box[2]), int(raw_box[3]))
        box_data = data.get("box")
        return cls(
            model_slug=str(data.get("model_slug", MODEL_SLUG_JEV_1_16_0)),
            label=str(data.get("label", "")),
            confidence=float(data.get("confidence", 1.0)),
            box=NormalizedBBox.from_dict(box_data) if box_data is not None else None,
            raw_box_norm_milli=raw_tuple,
        )


@dataclass
class LandmarkNode:
    """A single visual UI landmark stored in the cross-seat graph."""

    landmark_id: str
    role: str
    bbox: NormalizedBBox
    embedding: tuple[float, ...]
    frame_hash: str
    seat_id: str
    grounding: JevBoxGrounding | None = None
    visual_signature: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at_ms: int = 0
    updated_at_ms: int = 0
    hit_count: int = 0
    stale: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "landmark_id": self.landmark_id,
            "role": self.role,
            "bbox": self.bbox.to_dict(),
            "embedding": list(self.embedding),
            "frame_hash": self.frame_hash,
            "seat_id": self.seat_id,
            "grounding": (
                self.grounding.to_dict() if self.grounding is not None else None
            ),
            "visual_signature": self.visual_signature,
            "metadata": dict(self.metadata),
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
            "hit_count": self.hit_count,
            "stale": self.stale,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LandmarkNode:
        g_data = data.get("grounding")
        return cls(
            landmark_id=str(data["landmark_id"]),
            role=str(data["role"]),
            bbox=NormalizedBBox.from_dict(data["bbox"]),
            embedding=_normalize_embedding(data["embedding"]),
            frame_hash=str(data["frame_hash"]),
            seat_id=str(data["seat_id"]),
            grounding=(
                JevBoxGrounding.from_dict(g_data) if g_data is not None else None
            ),
            visual_signature=str(data.get("visual_signature", "")),
            metadata=dict(data.get("metadata", {})),
            created_at_ms=int(data.get("created_at_ms", 0)),
            updated_at_ms=int(data.get("updated_at_ms", 0)),
            hit_count=int(data.get("hit_count", 0)),
            stale=bool(data.get("stale", False)),
        )


@dataclass(frozen=True)
class TopologyEdge:
    """Directed relationship edge between two landmark nodes."""

    source_id: str
    target_id: str
    relation: str
    dx: float
    dy: float
    confidence: float = 1.0
    seat_id: str = ""
    updated_at_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "target_id": self.target_id,
            "relation": self.relation,
            "dx": self.dx,
            "dy": self.dy,
            "confidence": self.confidence,
            "seat_id": self.seat_id,
            "updated_at_ms": self.updated_at_ms,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TopologyEdge:
        rel = str(data["relation"])
        if rel not in VALID_EDGE_RELATIONS:
            raise ValueError(
                f"Invalid edge relation {rel!r}; expected one of {sorted(VALID_EDGE_RELATIONS)}"
            )
        return cls(
            source_id=str(data["source_id"]),
            target_id=str(data["target_id"]),
            relation=rel,
            dx=float(data["dx"]),
            dy=float(data["dy"]),
            confidence=float(data.get("confidence", 1.0)),
            seat_id=str(data.get("seat_id", "")),
            updated_at_ms=int(data.get("updated_at_ms", 0)),
        )


@dataclass
class LandmarkLookupHit:
    """Result item returned by VisualLandmarkGraph.lookup."""

    node: LandmarkNode
    similarity: float
    l2_distance: float
    inherited_from_seat: str
    lookup_latency_ms: float
    cost_usd: float = 0.0
    neighbors: list[TopologyEdge] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node": self.node.to_dict(),
            "similarity": self.similarity,
            "l2_distance": self.l2_distance,
            "inherited_from_seat": self.inherited_from_seat,
            "lookup_latency_ms": self.lookup_latency_ms,
            "cost_usd": self.cost_usd,
            "neighbors": [n.to_dict() for n in self.neighbors],
        }


@dataclass(frozen=True)
class GraphStats:
    """Telemetry snapshot of the VisualLandmarkGraph."""

    total_landmarks: int
    active_landmarks: int
    stale_landmarks: int
    total_edges: int
    distinct_seats: int
    lookups: int
    hits: int
    misses: int
    cross_seat_hits: int
    invalidations: int
    evictions: int
    hit_rate: float
    avg_lookup_ms: float
    os_available_memory_mb: float
    dynamic_entry_budget: int
    estimated_bytes: int
    grounding_model: str = MODEL_SLUG_JEV_1_16_0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_landmarks": self.total_landmarks,
            "active_landmarks": self.active_landmarks,
            "stale_landmarks": self.stale_landmarks,
            "total_edges": self.total_edges,
            "distinct_seats": self.distinct_seats,
            "lookups": self.lookups,
            "hits": self.hits,
            "misses": self.misses,
            "cross_seat_hits": self.cross_seat_hits,
            "invalidations": self.invalidations,
            "evictions": self.evictions,
            "hit_rate": self.hit_rate,
            "avg_lookup_ms": self.avg_lookup_ms,
            "os_available_memory_mb": self.os_available_memory_mb,
            "dynamic_entry_budget": self.dynamic_entry_budget,
            "estimated_bytes": self.estimated_bytes,
            "grounding_model": self.grounding_model,
        }


class VisualLandmarkGraph:
    """Thread-safe cross-seat visual landmark cache and topology graph."""

    def __init__(
        self,
        *,
        store_path: str | Path | None = None,
        memory_fraction: float = 0.02,
        bytes_per_entry: int = 4096,
        memory_probe: Callable[[], int] | None = None,
    ) -> None:
        if memory_fraction <= 0.0 or not math.isfinite(memory_fraction):
            raise ValueError("memory_fraction must be a positive finite float")
        if bytes_per_entry <= 0:
            raise ValueError("bytes_per_entry must be positive")
        self._store_path: Path | None = Path(store_path) if store_path is not None else None
        self._memory_fraction = float(memory_fraction)
        self._bytes_per_entry = int(bytes_per_entry)
        self._memory_probe = memory_probe or get_os_available_memory_bytes
        self._lock = threading.RLock()

        # OrderedDict preserves LRU order: oldest at front, most recently used at back
        self._nodes: collections.OrderedDict[str, LandmarkNode] = collections.OrderedDict()
        # Outgoing edges keyed by source_id -> list[TopologyEdge]
        self._edges: dict[str, list[TopologyEdge]] = {}

        # Counters
        self._lookups = 0
        self._hits = 0
        self._misses = 0
        self._cross_seat_hits = 0
        self._invalidations = 0
        self._evictions = 0
        self._total_lookup_ms = 0.0

        if self._store_path is not None and self._store_path.exists():
            self.load(self._store_path)

    def _current_budget(self) -> int:
        avail = self._memory_probe()
        return compute_dynamic_entry_budget(
            available_bytes=avail,
            memory_fraction=self._memory_fraction,
            bytes_per_entry=self._bytes_per_entry,
        )

    def _evict_lru_locked(self) -> None:
        budget = self._current_budget()
        while len(self._nodes) > budget:
            oldest_id, _ = self._nodes.popitem(last=False)
            self._remove_edges_for_node_locked(oldest_id)
            self._evictions += 1

    def _remove_edges_for_node_locked(self, landmark_id: str) -> None:
        self._edges.pop(landmark_id, None)
        for src_id in list(self._edges.keys()):
            filtered = [e for e in self._edges[src_id] if e.target_id != landmark_id]
            if filtered:
                self._edges[src_id] = filtered
            else:
                del self._edges[src_id]

    def record_landmark(
        self,
        *,
        landmark_id: str | None = None,
        role: str,
        bbox: NormalizedBBox | Mapping[str, Any] | Sequence[float],
        embedding: Sequence[float],
        frame_hash: str,
        seat_id: str,
        grounding: JevBoxGrounding | Mapping[str, Any] | None = None,
        visual_signature: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> LandmarkNode:
        norm_bbox = _coerce_bbox(bbox)
        norm_emb = _normalize_embedding(embedding)
        meta: dict[str, Any] = dict(metadata) if metadata is not None else {}
        _check_metadata_privacy(meta)

        if grounding is None:
            g_obj: JevBoxGrounding | None = None
        elif isinstance(grounding, JevBoxGrounding):
            g_obj = grounding
        elif isinstance(grounding, Mapping):
            g_obj = JevBoxGrounding.from_dict(grounding)
        else:
            raise ValueError(f"Unsupported grounding type: {type(grounding).__name__}")

        if not landmark_id:
            digest = hashlib.sha256(
                f"{seat_id}:{role}:{frame_hash}:{norm_bbox.x:.6f}:{norm_bbox.y:.6f}:{norm_bbox.w:.6f}:{norm_bbox.h:.6f}".encode()
            ).hexdigest()[:16]
            lid = f"lm_{digest}"
        else:
            lid = str(landmark_id)

        now = _now_ms()
        with self._lock:
            existing = self._nodes.get(lid)
            created_at = existing.created_at_ms if existing is not None else now
            hit_count = existing.hit_count if existing is not None else 0
            node = LandmarkNode(
                landmark_id=lid,
                role=str(role),
                bbox=norm_bbox,
                embedding=norm_emb,
                frame_hash=str(frame_hash),
                seat_id=str(seat_id),
                grounding=g_obj,
                visual_signature=str(visual_signature),
                metadata=meta,
                created_at_ms=created_at,
                updated_at_ms=now,
                hit_count=hit_count,
                stale=False,
            )
            self._nodes[lid] = node
            self._nodes.move_to_end(lid, last=True)
            self._evict_lru_locked()
            return node

    def add_edge(
        self,
        *,
        source_id: str,
        target_id: str,
        relation: str,
        confidence: float = 1.0,
        seat_id: str = "",
    ) -> TopologyEdge:
        if relation not in VALID_EDGE_RELATIONS:
            raise ValueError(
                f"Invalid edge relation {relation!r}; expected one of {sorted(VALID_EDGE_RELATIONS)}"
            )
        with self._lock:
            src = self._nodes.get(source_id)
            dst = self._nodes.get(target_id)
            if src is None:
                raise KeyError(f"Unknown source landmark_id: {source_id!r}")
            if dst is None:
                raise KeyError(f"Unknown target landmark_id: {target_id!r}")
            scx, scy = src.bbox.center()
            dcx, dcy = dst.bbox.center()
            edge = TopologyEdge(
                source_id=source_id,
                target_id=target_id,
                relation=relation,
                dx=dcx - scx,
                dy=dcy - scy,
                confidence=float(confidence),
                seat_id=seat_id or src.seat_id,
                updated_at_ms=_now_ms(),
            )
            bucket = self._edges.setdefault(source_id, [])
            # Replace existing edge with same (target_id, relation)
            bucket[:] = [
                e
                for e in bucket
                if not (e.target_id == target_id and e.relation == relation)
            ]
            bucket.append(edge)
            return edge

    def lookup(
        self,
        *,
        embedding: Sequence[float],
        seat_id: str,
        role: str | None = None,
        expected_frame_hash: str | None = None,
        metric: str = "cosine",
        min_similarity: float = 0.80,
        max_l2: float | None = None,
        top_k: int = 5,
        include_neighbors: bool = True,
    ) -> list[LandmarkLookupHit]:
        if metric not in ("cosine", "l2"):
            raise ValueError(f"Unsupported metric {metric!r}; expected 'cosine' or 'l2'")
        if top_k <= 0:
            return []
        query_emb = _normalize_embedding(embedding)
        t0 = time.perf_counter()

        candidates: list[tuple[float, float, LandmarkNode]] = []
        with self._lock:
            self._lookups += 1
            for node in self._nodes.values():
                if node.stale:
                    continue
                if role is not None and node.role != role:
                    continue
                if (
                    expected_frame_hash is not None
                    and node.frame_hash != expected_frame_hash
                ):
                    continue
                if len(node.embedding) != len(query_emb):
                    continue
                sim = _cosine_similarity(query_emb, node.embedding)
                dist = _l2_distance(query_emb, node.embedding)
                if metric == "cosine":
                    if sim < min_similarity:
                        continue
                    if max_l2 is not None and dist > max_l2:
                        continue
                else:
                    if max_l2 is not None and dist > max_l2:
                        continue
                candidates.append((sim, dist, node))

            if metric == "cosine":
                candidates.sort(key=lambda item: (-item[0], item[1]))
            else:
                candidates.sort(key=lambda item: (item[1], -item[0]))

            selected = candidates[:top_k]
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self._total_lookup_ms += elapsed_ms

            if not selected:
                self._misses += 1
                return []

            self._hits += 1
            hits: list[LandmarkLookupHit] = []
            for sim, dist, node in selected:
                node.hit_count += 1
                self._nodes.move_to_end(node.landmark_id, last=True)
                if node.seat_id != seat_id:
                    self._cross_seat_hits += 1
                neighbors = (
                    list(self._edges.get(node.landmark_id, ()))
                    if include_neighbors
                    else []
                )
                hits.append(
                    LandmarkLookupHit(
                        node=node,
                        similarity=sim,
                        l2_distance=dist,
                        inherited_from_seat=node.seat_id,
                        lookup_latency_ms=elapsed_ms,
                        cost_usd=0.0,
                        neighbors=neighbors,
                    )
                )
            return hits

    def get_neighbors(
        self, landmark_id: str, *, relation: str | None = None
    ) -> list[TopologyEdge]:
        if relation is not None and relation not in VALID_EDGE_RELATIONS:
            raise ValueError(
                f"Invalid edge relation {relation!r}; expected one of {sorted(VALID_EDGE_RELATIONS)}"
            )
        with self._lock:
            edges = self._edges.get(landmark_id, ())
            if relation is None:
                return list(edges)
            return [e for e in edges if e.relation == relation]

    def traverse_topology(
        self,
        start_id: str,
        *,
        max_depth: int = 2,
        relations: set[str] | None = None,
    ) -> list[tuple[LandmarkNode, int]]:
        if max_depth < 0:
            raise ValueError("max_depth must be >= 0")
        with self._lock:
            start_node = self._nodes.get(start_id)
            if start_node is None:
                return []
            visited: set[str] = {start_id}
            queue: collections.deque[tuple[str, int]] = collections.deque(
                [(start_id, 0)]
            )
            result: list[tuple[LandmarkNode, int]] = []
            while queue:
                curr_id, depth = queue.popleft()
                if depth >= max_depth:
                    continue
                for edge in self._edges.get(curr_id, ()):
                    if relations is not None and edge.relation not in relations:
                        continue
                    nxt_id = edge.target_id
                    if nxt_id in visited:
                        continue
                    nxt_node = self._nodes.get(nxt_id)
                    if nxt_node is None:
                        continue
                    visited.add(nxt_id)
                    result.append((nxt_node, depth + 1))
                    queue.append((nxt_id, depth + 1))
            return result

    def invalidate_on_visual_delta(
        self,
        *,
        old_frame_hash: str | None = None,
        new_frame_hash: str | None = None,
        landmark_ids: Sequence[str] | None = None,
        region: NormalizedBBox | None = None,
        purge: bool = False,
    ) -> int:
        id_set = set(landmark_ids) if landmark_ids is not None else None
        # If both old and new hashes are provided and identical, no visual delta occurred.
        if (
            old_frame_hash is not None
            and new_frame_hash is not None
            and old_frame_hash == new_frame_hash
            and id_set is None
            and region is None
        ):
            return 0

        to_invalidate: list[str] = []
        with self._lock:
            for lid, node in self._nodes.items():
                if (
                    (id_set is not None and lid in id_set)
                    or (old_frame_hash is not None and node.frame_hash == old_frame_hash)
                    or (region is not None and node.bbox.intersects(region))
                ):
                    to_invalidate.append(lid)

            for lid in to_invalidate:
                if purge:
                    self._nodes.pop(lid, None)
                    self._remove_edges_for_node_locked(lid)
                else:
                    node = self._nodes.get(lid)
                    if node is not None:
                        node.stale = True
                        node.updated_at_ms = _now_ms()
            count = len(to_invalidate)
            self._invalidations += count
            return count

    def stats(self) -> GraphStats:
        with self._lock:
            total = len(self._nodes)
            stale = sum(1 for n in self._nodes.values() if n.stale)
            active = total - stale
            total_edges = sum(len(v) for v in self._edges.values())
            distinct_seats = len({n.seat_id for n in self._nodes.values()})
            hit_rate = self._hits / self._lookups if self._lookups > 0 else 0.0
            avg_ms = (
                self._total_lookup_ms / self._lookups if self._lookups > 0 else 0.0
            )
            avail_bytes = self._memory_probe()
            budget = compute_dynamic_entry_budget(
                available_bytes=avail_bytes,
                memory_fraction=self._memory_fraction,
                bytes_per_entry=self._bytes_per_entry,
            )
            estimated_bytes = (total + total_edges) * self._bytes_per_entry
            return GraphStats(
                total_landmarks=total,
                active_landmarks=active,
                stale_landmarks=stale,
                total_edges=total_edges,
                distinct_seats=distinct_seats,
                lookups=self._lookups,
                hits=self._hits,
                misses=self._misses,
                cross_seat_hits=self._cross_seat_hits,
                invalidations=self._invalidations,
                evictions=self._evictions,
                hit_rate=hit_rate,
                avg_lookup_ms=avg_ms,
                os_available_memory_mb=avail_bytes / (1024.0 * 1024.0),
                dynamic_entry_budget=budget,
                estimated_bytes=estimated_bytes,
                grounding_model=MODEL_SLUG_JEV_1_16_0,
            )

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path is not None else self._store_path
        if target is None:
            raise ValueError("No store path configured or provided for save()")
        with self._lock:
            payload = {
                "grounding_model": MODEL_SLUG_JEV_1_16_0,
                "nodes": [n.to_dict() for n in self._nodes.values()],
                "edges": [
                    e.to_dict()
                    for edge_list in self._edges.values()
                    for e in edge_list
                ],
            }
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(target)
        return target

    def load(self, path: str | Path | None = None) -> int:
        target = Path(path) if path is not None else self._store_path
        if target is None:
            raise ValueError("No store path configured or provided for load()")
        data = json.loads(target.read_text(encoding="utf-8"))
        nodes_raw = data.get("nodes", [])
        edges_raw = data.get("edges", [])
        with self._lock:
            self._nodes.clear()
            self._edges.clear()
            for nd in nodes_raw:
                node = LandmarkNode.from_dict(nd)
                self._nodes[node.landmark_id] = node
            for ed in edges_raw:
                edge = TopologyEdge.from_dict(ed)
                if edge.source_id in self._nodes and edge.target_id in self._nodes:
                    self._edges.setdefault(edge.source_id, []).append(edge)
            self._evict_lru_locked()
            return len(self._nodes)
