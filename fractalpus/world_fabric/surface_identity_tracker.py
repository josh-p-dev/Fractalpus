"""Read-only, deterministic cross-seat and cross-frame Surface Identity Tracker.

Tracks logical surface identity across frames, monitors, DPI changes,
native handle rebinds/recycling, and concurrent seats using pure Python
stdlib and the canonicalization primitives in
:mod:`fractalpus.world_fabric.native_surface_id_bridge`.
"""

from __future__ import annotations

import math
from typing import Any

from fractalpus.world_fabric.native_surface_id_bridge import (
    FALLBACK_ENGINE,
    PACKAGE_NAME,
    _fnv1a_64_hex,
    _normalize_surface_id,
    canonicalize,
)

DEFAULT_BOUNDS_JITTER_PX: float = 2.0

_COORD_KEYS = ("x1", "y1", "x2", "y2")


def _error_receipt(code: str, detail: str = "") -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "ok": False,
        "read_only": True,
        "package": PACKAGE_NAME,
        "engine": FALLBACK_ENGINE,
        "error": code,
        "unsafe_used": False,
        "crypto_std_used": False,
    }
    if detail:
        receipt["detail"] = detail
    return receipt


def _is_real_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _validate_jitter_px(value: Any) -> float:
    if not _is_real_number(value):
        raise ValueError("jitter_px must be a finite non-negative number")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError("jitter_px must be a finite non-negative number")
    return 0.0 if fval == 0.0 else fval


def _validate_ttl_seconds(value: Any) -> float | None:
    if value is None:
        return None
    if not _is_real_number(value):
        raise ValueError("ttl_seconds must be None or a finite positive number")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError("ttl_seconds must be None or a finite positive number")
    return fval


def _pick_field(
    observation: dict[str, Any], primary: str, alias: str
) -> tuple[bool, Any]:
    if primary in observation and observation[primary] is not None:
        return True, observation[primary]
    if alias in observation:
        return True, observation[alias]
    if primary in observation:
        return True, observation[primary]
    return False, None


def _parse_optional_id(
    value: Any, error_code: str, *, lowercase: bool = True
) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, error_code
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
        if lowercase:
            text = text.lower()
    else:
        return None, error_code
    return (text if text else None), None


def _parse_optional_str(value: Any, error_code: str) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, error_code
    text = value.strip().lower()
    return (text if text else None), None


def _parse_ancestry(value: Any) -> tuple[list[str], str | None]:
    if value is None:
        return [], None
    if not isinstance(value, (list, tuple)):
        return [], "invalid_ancestry"
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return [], "invalid_ancestry"
        norm = item.strip().lower()
        if norm:
            out.append(norm)
    return out, None


def _parse_optional_float(
    value: Any, error_code: str, *, positive: bool = False
) -> tuple[float | None, str | None]:
    if value is None:
        return None, None
    if not _is_real_number(value):
        return None, error_code
    fval = float(value)
    if not math.isfinite(fval):
        return None, "non_finite_numeric_field"
    if positive and fval <= 0.0:
        return None, error_code
    return (0.0 if fval == 0.0 else fval), None


def _parse_optional_bool(value: Any, error_code: str) -> tuple[bool | None, str | None]:
    if value is None:
        return None, None
    if not isinstance(value, bool):
        return None, error_code
    return value, None


def _make_logical_surface_id(structural_fingerprint: str, epoch: int) -> str:
    if epoch == 1:
        return f"lsurf_{_fnv1a_64_hex(structural_fingerprint)}"
    return f"lsurf_{_fnv1a_64_hex(f'{structural_fingerprint}|epoch:{epoch}')}"


def _clone_receipt(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "read_only": True,
        "package": entry["package"],
        "engine": entry["engine"],
        "logical_surface_id": entry["logical_surface_id"],
        "previous_logical_surface_id": entry["previous_logical_surface_id"],
        "surface_id": entry["surface_id"],
        "fingerprint": entry["fingerprint"],
        "structural_fingerprint": entry["structural_fingerprint"],
        "epoch": entry["epoch"],
        "seat_id": entry["seat_id"],
        "active_seats": list(entry["active_seats"]),
        "cross_seat_match": entry["cross_seat_match"],
        "continuity_state": entry["continuity_state"],
        "changes": list(entry["changes"]),
        "bounds": dict(entry["bounds"]),
        "dirty_regions": [dict(r) for r in entry["dirty_regions"]],
        "native_handle": entry["native_handle"],
        "monitor_id": entry["monitor_id"],
        "dpi": entry["dpi"],
        "z_order": entry["z_order"],
        "focused": entry["focused"],
        "frame_id": entry["frame_id"],
        "observed_at": entry["observed_at"],
        "unsafe_used": False,
        "crypto_std_used": False,
    }


def _max_bounds_delta(a: dict[str, float], b: dict[str, float]) -> float:
    return max(abs(a[k] - b[k]) for k in _COORD_KEYS)


class SurfaceIdentityTracker:
    """Tracks logical surface identity across seats, frames, and handle lifecycles."""

    def __init__(
        self,
        jitter_px: float = DEFAULT_BOUNDS_JITTER_PX,
        ttl_seconds: float | None = None,
    ) -> None:
        self.jitter_px: float = _validate_jitter_px(jitter_px)
        self.ttl_seconds: float | None = _validate_ttl_seconds(ttl_seconds)
        self._entries: dict[str, dict[str, Any]] = {}
        self._by_structural: dict[str, str] = {}
        self._by_handle: dict[str, str] = {}
        self._max_epoch_by_structural: dict[str, int] = {}

    def observe(self, observation: dict[str, Any]) -> dict[str, Any]:
        """Observe a surface snapshot dict and return a JSON-serializable receipt."""
        if not isinstance(observation, dict):
            return _error_receipt("invalid_observation")

        if "seat_id" not in observation:
            seat_id = "default"
        else:
            raw_seat = observation["seat_id"]
            if not isinstance(raw_seat, str):
                return _error_receipt("invalid_seat_id")
            seat_id = raw_seat.strip().lower() or "default"

        norm_surface_id = _normalize_surface_id(observation.get("surface_id"))
        if norm_surface_id is None:
            return _error_receipt("empty_surface_id")

        canon_payload: dict[str, Any] = {
            "surface_id": norm_surface_id,
            "bounds": observation.get("bounds"),
            "dirty_regions": observation.get("dirty_regions", []),
        }

        canon = canonicalize(canon_payload)
        if not canon.get("ok"):
            err_code = str(canon.get("error") or "invalid_observation")
            detail = str(canon.get("detail") or "")
            return _error_receipt(err_code, detail)

        _, raw_handle = _pick_field(observation, "native_handle", "hwnd")
        native_handle, err = _parse_optional_id(
            raw_handle, "invalid_native_handle", lowercase=True
        )
        if err is not None:
            return _error_receipt(err)

        _, raw_ancestry = _pick_field(observation, "ancestry", "window_ancestry")
        ancestry, err = _parse_ancestry(raw_ancestry)
        if err is not None:
            return _error_receipt(err)

        _, raw_class = _pick_field(observation, "class_name", "window_class")
        class_name, err = _parse_optional_str(raw_class, "invalid_class_name")
        if err is not None:
            return _error_receipt(err)

        role, err = _parse_optional_str(observation.get("role"), "invalid_role")
        if err is not None:
            return _error_receipt(err)

        monitor_id, err = _parse_optional_id(
            observation.get("monitor_id"), "invalid_monitor_id", lowercase=True
        )
        if err is not None:
            return _error_receipt(err)

        dpi, err = _parse_optional_float(
            observation.get("dpi"), "invalid_dpi", positive=True
        )
        if err is not None:
            return _error_receipt(err)

        z_order, err = _parse_optional_float(
            observation.get("z_order"), "invalid_z_order"
        )
        if err is not None:
            return _error_receipt(err)

        _, raw_focused = _pick_field(observation, "focused", "has_focus")
        focused, err = _parse_optional_bool(raw_focused, "invalid_focused")
        if err is not None:
            return _error_receipt(err)

        _, raw_timestamp = _pick_field(observation, "timestamp", "observed_at")
        observed_at, err = _parse_optional_float(raw_timestamp, "invalid_timestamp")
        if err is not None:
            return _error_receipt(err)

        _, raw_frame_id = _pick_field(observation, "frame_id", "frame_seq")
        frame_id, err = _parse_optional_id(
            raw_frame_id, "invalid_frame_id", lowercase=False
        )
        if err is not None:
            return _error_receipt(err)

        surface_id = str(canon["surface_id"])
        bounds = {k: float(canon["bounds"][k]) for k in _COORD_KEYS}
        dirty_regions = [
            {k: float(r[k]) for k in _COORD_KEYS} for r in canon["dirty_regions"]
        ]
        fingerprint = str(canon["fingerprint"])
        package = str(canon.get("package") or PACKAGE_NAME)
        engine = str(canon.get("engine") or FALLBACK_ENGINE)

        structural_input = (
            f"{surface_id}|{'/'.join(ancestry)}|{class_name or ''}|{role or ''}"
        )
        structural_fingerprint = _fnv1a_64_hex(structural_input)

        # 1. Handle recycled: same native_handle now maps to a different structure.
        if native_handle is not None and native_handle in self._by_handle:
            prev_lid = self._by_handle[native_handle]
            prev_entry = self._entries.get(prev_lid)
            if (
                prev_entry is not None
                and prev_entry["structural_fingerprint"] != structural_fingerprint
            ):
                prev_struct_epoch = self._max_epoch_by_structural.get(
                    structural_fingerprint, 0
                )
                epoch = max(prev_entry["epoch"], prev_struct_epoch) + 1
                logical_surface_id = _make_logical_surface_id(
                    structural_fingerprint, epoch
                )
                entry = {
                    "package": package,
                    "engine": engine,
                    "logical_surface_id": logical_surface_id,
                    "previous_logical_surface_id": prev_lid,
                    "surface_id": surface_id,
                    "fingerprint": fingerprint,
                    "structural_fingerprint": structural_fingerprint,
                    "epoch": epoch,
                    "seat_id": seat_id,
                    "active_seats": [seat_id],
                    "cross_seat_match": False,
                    "continuity_state": "recycled",
                    "changes": ["native_handle_recycled"],
                    "bounds": bounds,
                    "dirty_regions": dirty_regions,
                    "native_handle": native_handle,
                    "monitor_id": monitor_id,
                    "dpi": dpi,
                    "z_order": z_order,
                    "focused": focused,
                    "frame_id": frame_id,
                    "observed_at": observed_at,
                }
                self._entries[logical_surface_id] = entry
                self._by_handle[native_handle] = logical_surface_id
                self._by_structural[structural_fingerprint] = logical_surface_id
                self._max_epoch_by_structural[structural_fingerprint] = epoch
                return _clone_receipt(entry)

        # 2. Existing structural match.
        existing_lid = self._by_structural.get(structural_fingerprint)
        if existing_lid is not None and existing_lid in self._entries:
            entry = self._entries[existing_lid]
            old_seats = set(entry["active_seats"])
            active_seats = sorted(old_seats | {seat_id})
            cross_seat_match = len(active_seats) > 1
            changes: list[str] = []

            if seat_id not in old_seats:
                changes.append("seat_joined")

            old_handle = entry["native_handle"]
            handle_rebound = False
            if (
                old_handle is not None
                and native_handle is not None
                and old_handle != native_handle
            ):
                changes.append("native_handle")
                handle_rebound = True
                if self._by_handle.get(old_handle) == existing_lid:
                    del self._by_handle[old_handle]

            old_dpi = entry["dpi"]
            dpi_changed = False
            if dpi is not None and old_dpi is not None and dpi != old_dpi:
                changes.append("dpi")
                dpi_changed = True

            old_monitor = entry["monitor_id"]
            monitor_changed = False
            if (
                monitor_id is not None
                and old_monitor is not None
                and monitor_id != old_monitor
            ):
                changes.append("monitor_id")
                monitor_changed = True

            delta = _max_bounds_delta(bounds, entry["bounds"])
            bounds_moved = False
            if delta > self.jitter_px:
                changes.append("bounds")
                bounds_moved = True
            elif delta > 0.0:
                changes.append("bounds_jitter")

            if (
                z_order is not None
                and entry["z_order"] is not None
                and z_order != entry["z_order"]
            ):
                changes.append("z_order")

            if (
                focused is not None
                and entry["focused"] is not None
                and focused != entry["focused"]
            ):
                changes.append("focus")

            if handle_rebound:
                continuity_state = "rebound"
            elif dpi_changed:
                continuity_state = "dpi_changed"
            elif bounds_moved or monitor_changed:
                continuity_state = "moved"
            else:
                continuity_state = "stable"

            entry["package"] = package
            entry["engine"] = engine
            entry["previous_logical_surface_id"] = None
            entry["surface_id"] = surface_id
            entry["fingerprint"] = fingerprint
            entry["seat_id"] = seat_id
            entry["active_seats"] = active_seats
            entry["cross_seat_match"] = cross_seat_match
            entry["continuity_state"] = continuity_state
            entry["changes"] = changes
            entry["bounds"] = bounds
            entry["dirty_regions"] = dirty_regions
            if native_handle is not None:
                entry["native_handle"] = native_handle
                self._by_handle[native_handle] = existing_lid
            if monitor_id is not None:
                entry["monitor_id"] = monitor_id
            if dpi is not None:
                entry["dpi"] = dpi
            if z_order is not None:
                entry["z_order"] = z_order
            if focused is not None:
                entry["focused"] = focused
            if frame_id is not None:
                entry["frame_id"] = frame_id
            if observed_at is not None:
                entry["observed_at"] = observed_at

            return _clone_receipt(entry)

        # 3. Brand new surface.
        epoch = 1
        logical_surface_id = _make_logical_surface_id(structural_fingerprint, epoch)
        entry = {
            "package": package,
            "engine": engine,
            "logical_surface_id": logical_surface_id,
            "previous_logical_surface_id": None,
            "surface_id": surface_id,
            "fingerprint": fingerprint,
            "structural_fingerprint": structural_fingerprint,
            "epoch": epoch,
            "seat_id": seat_id,
            "active_seats": [seat_id],
            "cross_seat_match": False,
            "continuity_state": "new",
            "changes": [],
            "bounds": bounds,
            "dirty_regions": dirty_regions,
            "native_handle": native_handle,
            "monitor_id": monitor_id,
            "dpi": dpi,
            "z_order": z_order,
            "focused": focused,
            "frame_id": frame_id,
            "observed_at": observed_at,
        }
        self._entries[logical_surface_id] = entry
        self._by_structural[structural_fingerprint] = logical_surface_id
        if native_handle is not None:
            self._by_handle[native_handle] = logical_surface_id
        self._max_epoch_by_structural[structural_fingerprint] = max(
            epoch, self._max_epoch_by_structural.get(structural_fingerprint, 0)
        )
        return _clone_receipt(entry)

    def track(self, observation: dict[str, Any]) -> dict[str, Any]:
        """Alias for :meth:`observe`."""
        return self.observe(observation)

    def get(self, logical_surface_id: str) -> dict[str, Any] | None:
        """Return the latest receipt for ``logical_surface_id``, if known."""
        entry = self._entries.get(logical_surface_id)
        if entry is None:
            return None
        return _clone_receipt(entry)

    def list_surfaces(self, seat_id: str | None = None) -> list[dict[str, Any]]:
        """Return tracked surface receipts, optionally filtered by ``seat_id``."""
        norm_seat: str | None = None
        if seat_id is not None:
            norm_seat = seat_id.strip().lower() or "default"
        items = [
            _clone_receipt(entry)
            for entry in self._entries.values()
            if norm_seat is None or norm_seat in entry["active_seats"]
        ]
        items.sort(key=lambda item: item["logical_surface_id"])
        return items

    def evict_stale(self, now: float, ttl_seconds: float | None = None) -> int:
        """Evict surfaces whose ``observed_at`` is older than the effective TTL."""
        if not _is_real_number(now) or not math.isfinite(float(now)):
            raise ValueError("now must be a finite number")
        now_f = float(now)

        effective_ttl = (
            self.ttl_seconds
            if ttl_seconds is None
            else _validate_ttl_seconds(ttl_seconds)
        )
        if effective_ttl is None:
            return 0

        to_evict = [
            lid
            for lid, entry in self._entries.items()
            if entry["observed_at"] is not None
            and (now_f - entry["observed_at"]) > effective_ttl
        ]
        for lid in to_evict:
            entry = self._entries.pop(lid)
            sfp = entry["structural_fingerprint"]
            if self._by_structural.get(sfp) == lid:
                del self._by_structural[sfp]
            handle = entry["native_handle"]
            if handle is not None and self._by_handle.get(handle) == lid:
                del self._by_handle[handle]
        return len(to_evict)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of all currently tracked surfaces."""
        surfaces = self.list_surfaces()
        return {
            "ok": True,
            "read_only": True,
            "package": PACKAGE_NAME,
            "engine": FALLBACK_ENGINE,
            "jitter_px": self.jitter_px,
            "ttl_seconds": self.ttl_seconds,
            "surface_count": len(surfaces),
            "surfaces": surfaces,
            "unsafe_used": False,
            "crypto_std_used": False,
        }
