"""Unified Browser/Desktop Surface-Handoff State Broker.

Thread-safe, pure-Python stdlib broker preserving coherent logical surface
identity, DPI-aware viewport geometry, read-only grounding context, and full
provenance chains across ``browser`` <-> ``desktop`` handoffs.

Canon Law 1: Strictly data/receipt-plane transitions. Zero OS window focus
theft, zero window-handle mutations, zero invented concurrency caps.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import math
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.world_fabric.native_hwnd_bounds_bridge import DEFAULT_DPI
from fractalpus.world_fabric.perceptual_dedup_broker import DEFAULT_HOSTED_JEV_MODEL
from fractalpus.world_fabric.viewport_bounds_normalizer import (
    VALID_FRAMES,
    VALID_SPACES,
)

VALID_SURFACE_KINDS: tuple[str, ...] = ("browser", "desktop")


def _validate_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _validate_surface_kind(name: str, value: Any) -> str:
    kind = _validate_non_empty_str(name, value).lower()
    if kind not in VALID_SURFACE_KINDS:
        raise ValueError(
            f"{name} must be one of {VALID_SURFACE_KINDS}, got {value!r}"
        )
    return kind


def _validate_non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    return value


def _validate_non_negative_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{name} must be a finite non-negative number, got {type(value).__name__}"
        )
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return result


def _validate_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return result


def _snapshot_context(context: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return an isolated deep copy of read-only grounding context."""
    if context is None:
        return {}
    if not isinstance(context, Mapping):
        raise TypeError(
            f"grounding_context must be a mapping or None, got {type(context).__name__}"
        )
    return copy.deepcopy(dict(context))


def _compute_content_hash(
    logical_surface_id: str,
    surface_kind: str,
    seat_id: str,
    epoch: int,
    viewport: ViewportGeometry,
    grounding_context: Mapping[str, Any],
) -> str:
    payload = {
        "logical_surface_id": logical_surface_id,
        "surface_kind": surface_kind,
        "seat_id": seat_id,
        "epoch": epoch,
        "viewport": viewport.to_dict(),
        "grounding_context": dict(grounding_context),
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclasses.dataclass(frozen=True)
class ViewportGeometry:
    """Immutable validated viewport geometry snapshot (read-only math only)."""

    box: tuple[float, float, float, float]
    origin: tuple[float, float] = (0.0, 0.0)
    dpi: float = DEFAULT_DPI
    frame: str = "client"
    space: str = "physical"

    def __post_init__(self) -> None:
        if not isinstance(self.box, (tuple, list)) or len(self.box) != 4:
            raise ValueError("box must be a 4-tuple of (left, top, right, bottom)")
        left, top, right, bottom = (
            _validate_finite_float("box.left", self.box[0]),
            _validate_finite_float("box.top", self.box[1]),
            _validate_finite_float("box.right", self.box[2]),
            _validate_finite_float("box.bottom", self.box[3]),
        )
        if right < left or bottom < top:
            raise ValueError(f"box is inverted: {(left, top, right, bottom)!r}")
        if right == left or bottom == top:
            raise ValueError(f"box is degenerate: {(left, top, right, bottom)!r}")
        object.__setattr__(self, "box", (left, top, right, bottom))

        if not isinstance(self.origin, (tuple, list)) or len(self.origin) != 2:
            raise ValueError("origin must be a 2-tuple of (x, y)")
        ox = _validate_finite_float("origin.x", self.origin[0])
        oy = _validate_finite_float("origin.y", self.origin[1])
        object.__setattr__(self, "origin", (ox, oy))

        dpi_val = _validate_finite_float("dpi", self.dpi)
        if dpi_val <= 0.0:
            raise ValueError(f"dpi must be positive, got {self.dpi!r}")
        object.__setattr__(self, "dpi", dpi_val)

        if self.frame not in VALID_FRAMES:
            raise ValueError(f"frame must be one of {VALID_FRAMES}, got {self.frame!r}")
        if self.space not in VALID_SPACES:
            raise ValueError(f"space must be one of {VALID_SPACES}, got {self.space!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "box": list(self.box),
            "origin": list(self.origin),
            "dpi": self.dpi,
            "frame": self.frame,
            "space": self.space,
        }


@dataclasses.dataclass(frozen=True)
class HandoffProvenance:
    """Immutable provenance entry for a single surface handoff hop."""

    source_surface_kind: str
    target_surface_kind: str
    source_seat_id: str
    target_seat_id: str
    epoch: int
    content_hash: str
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class HandoffState:
    """Read-only snapshot of a tracked logical surface."""

    logical_surface_id: str
    surface_kind: str
    seat_id: str
    epoch: int
    viewport: ViewportGeometry
    grounding_context: dict[str, Any]
    content_hash: str
    provenance_chain: tuple[HandoffProvenance, ...]
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "logical_surface_id": self.logical_surface_id,
            "surface_kind": self.surface_kind,
            "seat_id": self.seat_id,
            "epoch": self.epoch,
            "viewport": self.viewport.to_dict(),
            "grounding_context": copy.deepcopy(self.grounding_context),
            "content_hash": self.content_hash,
            "provenance_chain": [entry.to_dict() for entry in self.provenance_chain],
            "timestamp": self.timestamp,
        }


@dataclasses.dataclass(frozen=True)
class HandoffReceipt:
    """Atomic, verifiable receipt for a surface handoff attempt."""

    ok: bool
    stale_dropped: bool
    error: str | None
    logical_surface_id: str
    expected_surface_id: str | None
    source_surface_kind: str | None
    target_surface_kind: str | None
    source_seat_id: str | None
    target_seat_id: str | None
    epoch: int
    expected_epoch: int | None
    content_hash: str | None
    focus_stolen: bool
    provenance: HandoffProvenance | None
    jev_model: str
    timestamp: float
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stale_dropped": self.stale_dropped,
            "error": self.error,
            "logical_surface_id": self.logical_surface_id,
            "expected_surface_id": self.expected_surface_id,
            "source_surface_kind": self.source_surface_kind,
            "target_surface_kind": self.target_surface_kind,
            "source_seat_id": self.source_seat_id,
            "target_seat_id": self.target_seat_id,
            "epoch": self.epoch,
            "expected_epoch": self.expected_epoch,
            "content_hash": self.content_hash,
            "focus_stolen": self.focus_stolen,
            "provenance": None if self.provenance is None else self.provenance.to_dict(),
            "jev_model": self.jev_model,
            "timestamp": self.timestamp,
            "receipt_path": self.receipt_path,
        }


@dataclasses.dataclass(frozen=True)
class HandoffBrokerSnapshot:
    """Thread-safe aggregate metrics for :class:`SurfaceHandoffBroker`."""

    tracked_surfaces: int
    handoffs_completed: int
    stale_drops: int
    mismatched_surface_drops: int
    unknown_surface_drops: int
    jev_model: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class SurfaceHandoffBroker:
    """Thread-safe broker for coherent ``browser`` <-> ``desktop`` handoffs."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        receipt_path: Path | str | None = None,
        jev_model: str = DEFAULT_HOSTED_JEV_MODEL,
    ) -> None:
        self._clock = clock
        self._receipt_path = None if receipt_path is None else Path(receipt_path)
        self._jev_model = _validate_non_empty_str("jev_model", jev_model)

        self._lock = threading.RLock()
        self._surfaces: dict[str, HandoffState] = {}
        self._history: list[HandoffReceipt] = []
        self._handoffs_completed = 0
        self._stale_drops = 0
        self._mismatched_surface_drops = 0
        self._unknown_surface_drops = 0

    def _now(self, timestamp: float | None = None) -> float:
        if timestamp is not None:
            return _validate_non_negative_float("timestamp", timestamp)
        return float(self._clock())

    def _persist_receipt(
        self, receipt: HandoffReceipt, override_path: Path | str | None
    ) -> HandoffReceipt:
        target = self._receipt_path if override_path is None else Path(override_path)
        if target is None:
            return receipt
        persisted = dataclasses.replace(receipt, receipt_path=str(target))
        atomic_write_json(target, persisted.to_dict())
        return persisted

    def register_surface(
        self,
        logical_surface_id: str,
        surface_kind: str,
        seat_id: str,
        viewport: ViewportGeometry,
        *,
        grounding_context: Mapping[str, Any] | None = None,
        epoch: int = 0,
        content_hash: str | None = None,
        timestamp: float | None = None,
    ) -> HandoffState:
        """Register initial state for a logical surface."""
        s_id = _validate_non_empty_str("logical_surface_id", logical_surface_id)
        kind = _validate_surface_kind("surface_kind", surface_kind)
        seat = _validate_non_empty_str("seat_id", seat_id)
        if not isinstance(viewport, ViewportGeometry):
            raise TypeError(
                f"viewport must be a ViewportGeometry, got {type(viewport).__name__}"
            )
        ep = _validate_non_negative_int("epoch", epoch)
        ctx = _snapshot_context(grounding_context)
        ts = self._now(timestamp)
        c_hash = (
            _validate_non_empty_str("content_hash", content_hash)
            if content_hash is not None
            else _compute_content_hash(s_id, kind, seat, ep, viewport, ctx)
        )
        state = HandoffState(
            logical_surface_id=s_id,
            surface_kind=kind,
            seat_id=seat,
            epoch=ep,
            viewport=viewport,
            grounding_context=ctx,
            content_hash=c_hash,
            provenance_chain=(),
            timestamp=ts,
        )
        with self._lock:
            self._surfaces[s_id] = state
        return self._copy_state(state)

    @staticmethod
    def _copy_state(state: HandoffState) -> HandoffState:
        return dataclasses.replace(
            state,
            grounding_context=copy.deepcopy(state.grounding_context),
        )

    def get_state(self, logical_surface_id: str) -> HandoffState | None:
        """Return a read-only copy of the tracked state for ``logical_surface_id``."""
        s_id = _validate_non_empty_str("logical_surface_id", logical_surface_id)
        with self._lock:
            state = self._surfaces.get(s_id)
            return None if state is None else self._copy_state(state)

    def handoff(
        self,
        logical_surface_id: str,
        target_surface_kind: str,
        target_seat_id: str,
        *,
        expected_surface_id: str,
        expected_epoch: int,
        viewport: ViewportGeometry | None = None,
        grounding_context: Mapping[str, Any] | None = None,
        content_hash: str | None = None,
        receipt_path: Path | str | None = None,
        timestamp: float | None = None,
    ) -> HandoffReceipt:
        """Execute a fail-closed, zero-focus-theft surface handoff."""
        s_id = _validate_non_empty_str("logical_surface_id", logical_surface_id)
        exp_id = _validate_non_empty_str("expected_surface_id", expected_surface_id)
        tgt_kind = _validate_surface_kind("target_surface_kind", target_surface_kind)
        tgt_seat = _validate_non_empty_str("target_seat_id", target_seat_id)
        exp_epoch = _validate_non_negative_int("expected_epoch", expected_epoch)
        if viewport is not None and not isinstance(viewport, ViewportGeometry):
            raise TypeError(
                f"viewport must be a ViewportGeometry or None, got {type(viewport).__name__}"
            )
        override_ctx = (
            None if grounding_context is None else _snapshot_context(grounding_context)
        )
        ts = self._now(timestamp)

        with self._lock:
            current = self._surfaces.get(s_id)
            if current is None:
                self._unknown_surface_drops += 1
                self._stale_drops += 1
                receipt = HandoffReceipt(
                    ok=False,
                    stale_dropped=True,
                    error="UNKNOWN_SURFACE",
                    logical_surface_id=s_id,
                    expected_surface_id=exp_id,
                    source_surface_kind=None,
                    target_surface_kind=tgt_kind,
                    source_seat_id=None,
                    target_seat_id=tgt_seat,
                    epoch=0,
                    expected_epoch=exp_epoch,
                    content_hash=None,
                    focus_stolen=False,
                    provenance=None,
                    jev_model=self._jev_model,
                    timestamp=ts,
                )
                receipt = self._persist_receipt(receipt, receipt_path)
                self._history.append(receipt)
                return receipt

            if exp_id != current.logical_surface_id:
                self._mismatched_surface_drops += 1
                self._stale_drops += 1
                receipt = HandoffReceipt(
                    ok=False,
                    stale_dropped=True,
                    error="SURFACE_ID_MISMATCH",
                    logical_surface_id=s_id,
                    expected_surface_id=exp_id,
                    source_surface_kind=current.surface_kind,
                    target_surface_kind=tgt_kind,
                    source_seat_id=current.seat_id,
                    target_seat_id=tgt_seat,
                    epoch=current.epoch,
                    expected_epoch=exp_epoch,
                    content_hash=current.content_hash,
                    focus_stolen=False,
                    provenance=None,
                    jev_model=self._jev_model,
                    timestamp=ts,
                )
                receipt = self._persist_receipt(receipt, receipt_path)
                self._history.append(receipt)
                return receipt

            if exp_epoch < current.epoch:
                self._stale_drops += 1
                receipt = HandoffReceipt(
                    ok=False,
                    stale_dropped=True,
                    error="STALE_EPOCH",
                    logical_surface_id=s_id,
                    expected_surface_id=exp_id,
                    source_surface_kind=current.surface_kind,
                    target_surface_kind=tgt_kind,
                    source_seat_id=current.seat_id,
                    target_seat_id=tgt_seat,
                    epoch=current.epoch,
                    expected_epoch=exp_epoch,
                    content_hash=current.content_hash,
                    focus_stolen=False,
                    provenance=None,
                    jev_model=self._jev_model,
                    timestamp=ts,
                )
                receipt = self._persist_receipt(receipt, receipt_path)
                self._history.append(receipt)
                return receipt

            next_epoch = max(current.epoch, exp_epoch) + 1
            next_viewport = current.viewport if viewport is None else viewport
            next_ctx = (
                copy.deepcopy(current.grounding_context)
                if override_ctx is None
                else override_ctx
            )
            c_hash = (
                _validate_non_empty_str("content_hash", content_hash)
                if content_hash is not None
                else _compute_content_hash(
                    s_id, tgt_kind, tgt_seat, next_epoch, next_viewport, next_ctx
                )
            )
            provenance = HandoffProvenance(
                source_surface_kind=current.surface_kind,
                target_surface_kind=tgt_kind,
                source_seat_id=current.seat_id,
                target_seat_id=tgt_seat,
                epoch=next_epoch,
                content_hash=c_hash,
                timestamp=ts,
            )
            updated = HandoffState(
                logical_surface_id=s_id,
                surface_kind=tgt_kind,
                seat_id=tgt_seat,
                epoch=next_epoch,
                viewport=next_viewport,
                grounding_context=next_ctx,
                content_hash=c_hash,
                provenance_chain=(*current.provenance_chain, provenance),
                timestamp=ts,
            )
            self._surfaces[s_id] = updated
            self._handoffs_completed += 1

            receipt = HandoffReceipt(
                ok=True,
                stale_dropped=False,
                error=None,
                logical_surface_id=s_id,
                expected_surface_id=exp_id,
                source_surface_kind=current.surface_kind,
                target_surface_kind=tgt_kind,
                source_seat_id=current.seat_id,
                target_seat_id=tgt_seat,
                epoch=next_epoch,
                expected_epoch=exp_epoch,
                content_hash=c_hash,
                focus_stolen=False,
                provenance=provenance,
                jev_model=self._jev_model,
                timestamp=ts,
            )
            receipt = self._persist_receipt(receipt, receipt_path)
            self._history.append(receipt)
            return receipt

    def history(self) -> tuple[HandoffReceipt, ...]:
        """Return a tuple of recorded handoff receipts."""
        with self._lock:
            return tuple(self._history)

    def snapshot(self) -> HandoffBrokerSnapshot:
        """Return a thread-safe aggregate snapshot of broker counters."""
        with self._lock:
            return HandoffBrokerSnapshot(
                tracked_surfaces=len(self._surfaces),
                handoffs_completed=self._handoffs_completed,
                stale_drops=self._stale_drops,
                mismatched_surface_drops=self._mismatched_surface_drops,
                unknown_surface_drops=self._unknown_surface_drops,
                jev_model=self._jev_model,
            )
