"""Deterministic, pure-stdlib Multi-Monitor DPI Viewport Router.

Routes physical and logical points/boxes across arbitrary monitor topologies
(including negative virtual-screen offsets and heterogeneous per-monitor DPIs)
and performs bidirectional coordinate/box conversions.

Canon Law 1: Read-only coordinate math ONLY. Zero window mutations.
Zero app-specific hardcoding. Zero invented monitor/viewport caps.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from fractalpus.world_fabric.native_hwnd_bounds_bridge import DEFAULT_DPI

VALID_SPACES = ("physical", "logical")


@dataclass(frozen=True)
class MonitorDescriptor:
    """Immutable descriptor for a single physical monitor and its DPI."""

    monitor_id: str
    left: float
    top: float
    right: float
    bottom: float
    dpi: float
    is_primary: bool = False
    logical_bounds_override: tuple[float, float, float, float] | None = None

    @property
    def scale_factor(self) -> float:
        """DPI scale factor relative to ``DEFAULT_DPI`` (96)."""
        return self.dpi / DEFAULT_DPI

    @property
    def physical_bounds(self) -> tuple[float, float, float, float]:
        """Physical pixel bounds ``(left, top, right, bottom)``."""
        return (self.left, self.top, self.right, self.bottom)

    @property
    def physical_width(self) -> float:
        """Width in physical pixels."""
        return self.right - self.left

    @property
    def physical_height(self) -> float:
        """Height in physical pixels."""
        return self.bottom - self.top

    @property
    def logical_bounds(self) -> tuple[float, float, float, float]:
        """Logical bounds ``(left, top, right, bottom)`` for this monitor."""
        if self.logical_bounds_override is not None:
            return self.logical_bounds_override
        return (
            self.left,
            self.top,
            self.left + (self.right - self.left) * DEFAULT_DPI / self.dpi,
            self.top + (self.bottom - self.top) * DEFAULT_DPI / self.dpi,
        )


def _err(code: str) -> dict[str, Any]:
    return {
        "ok": False,
        "read_only": True,
        "error": code,
    }


def _validate_number(value: Any, invalid_code: str) -> tuple[float | None, str | None]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, invalid_code
    num = float(value)
    if not math.isfinite(num):
        return None, "NON_FINITE_COORDINATE"
    return num, None


def _validate_dpi(dpi: Any) -> tuple[float | None, str | None]:
    if isinstance(dpi, bool) or not isinstance(dpi, (int, float)):
        return None, "INVALID_DPI"
    val = float(dpi)
    if not math.isfinite(val) or val <= 0.0:
        return None, "INVALID_DPI"
    return val, None


def _validate_point(point: Any) -> tuple[tuple[float, float] | None, str | None]:
    if not isinstance(point, (tuple, list)) or len(point) != 2:
        return None, "INVALID_POINT"
    x, err = _validate_number(point[0], "INVALID_POINT")
    if err is not None or x is None:
        return None, err or "INVALID_POINT"
    y, err = _validate_number(point[1], "INVALID_POINT")
    if err is not None or y is None:
        return None, err or "INVALID_POINT"
    return (x, y), None


def _validate_box(
    box: Any,
    *,
    invalid_code: str = "INVALID_BOX",
    inverted_code: str = "INVERTED_BOX",
    degenerate_code: str = "DEGENERATE_BOX",
) -> tuple[tuple[float, float, float, float] | None, str | None]:
    if not isinstance(box, (tuple, list)) or len(box) != 4:
        return None, invalid_code
    coords: list[float] = []
    for raw in box:
        val, err = _validate_number(raw, invalid_code)
        if err is not None or val is None:
            return None, err or invalid_code
        coords.append(val)
    left, top, right, bottom = coords
    if right < left or bottom < top:
        return None, inverted_code
    if right == left or bottom == top:
        return None, degenerate_code
    return (left, top, right, bottom), None


def validate_monitor(
    monitor: Any,
    *,
    default_id: str = "monitor-0",
) -> tuple[MonitorDescriptor | None, str | None]:
    """Validate a ``MonitorDescriptor`` or dict into a canonical descriptor."""
    raw_logical_override: Any = None

    if isinstance(monitor, MonitorDescriptor):
        raw_id = monitor.monitor_id
        raw_left = monitor.left
        raw_top = monitor.top
        raw_right = monitor.right
        raw_bottom = monitor.bottom
        raw_dpi = monitor.dpi
        raw_is_primary = monitor.is_primary
        raw_logical_override = monitor.logical_bounds_override
    elif isinstance(monitor, dict):
        required_bounds = ("left", "top", "right", "bottom")
        if any(key not in monitor for key in required_bounds):
            return None, "INVALID_MONITOR"
        raw_id = monitor.get("monitor_id")
        raw_left = monitor["left"]
        raw_top = monitor["top"]
        raw_right = monitor["right"]
        raw_bottom = monitor["bottom"]
        raw_dpi = monitor.get("dpi")
        raw_is_primary = monitor.get("is_primary", False)

        if monitor.get("logical_bounds_override") is not None:
            raw_logical_override = monitor["logical_bounds_override"]
        elif monitor.get("logical_bounds") is not None:
            raw_logical_override = monitor["logical_bounds"]
        else:
            logical_keys = (
                "logical_left",
                "logical_top",
                "logical_right",
                "logical_bottom",
            )
            if any(key in monitor for key in logical_keys):
                if any(key not in monitor for key in logical_keys):
                    return None, "INVALID_MONITOR"
                raw_logical_override = (
                    monitor["logical_left"],
                    monitor["logical_top"],
                    monitor["logical_right"],
                    monitor["logical_bottom"],
                )
    else:
        return None, "INVALID_MONITOR"

    dpi_f, dpi_err = _validate_dpi(raw_dpi)
    if dpi_err is not None or dpi_f is None:
        return None, dpi_err or "INVALID_DPI"

    bounds, bounds_err = _validate_box(
        (raw_left, raw_top, raw_right, raw_bottom),
        invalid_code="INVALID_MONITOR",
        inverted_code="INVERTED_MONITOR_BOUNDS",
        degenerate_code="DEGENERATE_MONITOR_BOUNDS",
    )
    if bounds_err is not None or bounds is None:
        return None, bounds_err or "INVALID_MONITOR"

    if not isinstance(raw_is_primary, bool):
        return None, "INVALID_MONITOR"

    logical_override: tuple[float, float, float, float] | None = None
    if raw_logical_override is not None:
        override_box, override_err = _validate_box(
            raw_logical_override,
            invalid_code="INVALID_MONITOR",
            inverted_code="INVERTED_MONITOR_BOUNDS",
            degenerate_code="DEGENERATE_MONITOR_BOUNDS",
        )
        if override_err is not None or override_box is None:
            return None, override_err or "INVALID_MONITOR"
        logical_override = override_box

    monitor_id = (
        raw_id if isinstance(raw_id, str) and raw_id.strip() else default_id
    )
    left, top, right, bottom = bounds
    return (
        MonitorDescriptor(
            monitor_id=monitor_id,
            left=left,
            top=top,
            right=right,
            bottom=bottom,
            dpi=dpi_f,
            is_primary=raw_is_primary,
            logical_bounds_override=logical_override,
        ),
        None,
    )


def validate_monitors(
    monitors: Any,
) -> tuple[tuple[MonitorDescriptor, ...] | None, str | None]:
    """Validate a non-empty sequence of monitors (arbitrary length)."""
    if not isinstance(monitors, (list, tuple)):
        return None, "INVALID_MONITOR_LIST"
    if len(monitors) == 0:
        return None, "EMPTY_MONITOR_LIST"

    validated: list[MonitorDescriptor] = []
    for idx, item in enumerate(monitors):
        desc, err = validate_monitor(item, default_id=f"monitor-{idx}")
        if err is not None or desc is None:
            return None, err or "INVALID_MONITOR"
        validated.append(desc)
    return tuple(validated), None


def _convert_point_for_monitor(
    mon: MonitorDescriptor,
    x: float,
    y: float,
    *,
    target_space: str,
) -> tuple[float, float]:
    if mon.logical_bounds_override is not None:
        ll, lt, lr, lb = mon.logical_bounds_override
        pw = mon.right - mon.left
        ph = mon.bottom - mon.top
        lw = lr - ll
        lh = lb - lt
        if target_space == "logical":
            return (
                ll + (x - mon.left) * lw / pw,
                lt + (y - mon.top) * lh / ph,
            )
        return (
            mon.left + (x - ll) * pw / lw,
            mon.top + (y - lt) * ph / lh,
        )

    if target_space == "logical":
        return (
            mon.left + (x - mon.left) * DEFAULT_DPI / mon.dpi,
            mon.top + (y - mon.top) * DEFAULT_DPI / mon.dpi,
        )
    return (
        mon.left + (x - mon.left) * mon.dpi / DEFAULT_DPI,
        mon.top + (y - mon.top) * mon.dpi / DEFAULT_DPI,
    )


def scale_point_by_dpi(
    point: Any,
    dpi: Any = DEFAULT_DPI,
    *,
    target_space: str = "logical",
) -> dict[str, Any]:
    """Origin-0 DPI scaling for a 2D point matching ``viewport_bounds_normalizer``."""
    dpi_f, dpi_err = _validate_dpi(dpi)
    if dpi_err is not None or dpi_f is None:
        return _err(dpi_err or "INVALID_DPI")
    if target_space not in VALID_SPACES:
        return _err("INVALID_SPACE")
    pt, pt_err = _validate_point(point)
    if pt_err is not None or pt is None:
        return _err(pt_err or "INVALID_POINT")

    x, y = pt
    if target_space == "logical":
        rx = x * DEFAULT_DPI / dpi_f
        ry = y * DEFAULT_DPI / dpi_f
    else:
        rx = x * dpi_f / DEFAULT_DPI
        ry = y * dpi_f / DEFAULT_DPI

    return {
        "ok": True,
        "read_only": True,
        "dpi": dpi_f,
        "scale_factor": dpi_f / DEFAULT_DPI,
        "space": target_space,
        "point": (rx, ry),
    }


def scale_box_by_dpi(
    box: Any,
    dpi: Any = DEFAULT_DPI,
    *,
    target_space: str = "logical",
) -> dict[str, Any]:
    """Origin-0 DPI scaling for a ``(left, top, right, bottom)`` box."""
    dpi_f, dpi_err = _validate_dpi(dpi)
    if dpi_err is not None or dpi_f is None:
        return _err(dpi_err or "INVALID_DPI")
    if target_space not in VALID_SPACES:
        return _err("INVALID_SPACE")
    validated_box, box_err = _validate_box(box)
    if box_err is not None or validated_box is None:
        return _err(box_err or "INVALID_BOX")

    left, top, right, bottom = validated_box
    if target_space == "logical":
        rl = left * DEFAULT_DPI / dpi_f
        rt = top * DEFAULT_DPI / dpi_f
        rr = right * DEFAULT_DPI / dpi_f
        rb = bottom * DEFAULT_DPI / dpi_f
    else:
        rl = left * dpi_f / DEFAULT_DPI
        rt = top * dpi_f / DEFAULT_DPI
        rr = right * dpi_f / DEFAULT_DPI
        rb = bottom * dpi_f / DEFAULT_DPI

    return {
        "ok": True,
        "read_only": True,
        "dpi": dpi_f,
        "scale_factor": dpi_f / DEFAULT_DPI,
        "space": target_space,
        "box": (rl, rt, rr, rb),
    }


def monitor_physical_to_logical_point(monitor: Any, point: Any) -> dict[str, Any]:
    """Convert a physical point into logical coordinates relative to ``monitor``."""
    mon, mon_err = validate_monitor(monitor)
    if mon_err is not None or mon is None:
        return _err(mon_err or "INVALID_MONITOR")
    pt, pt_err = _validate_point(point)
    if pt_err is not None or pt is None:
        return _err(pt_err or "INVALID_POINT")

    lx, ly = _convert_point_for_monitor(mon, pt[0], pt[1], target_space="logical")
    return {
        "ok": True,
        "read_only": True,
        "monitor_id": mon.monitor_id,
        "dpi": mon.dpi,
        "scale_factor": mon.scale_factor,
        "space": "logical",
        "point": (lx, ly),
    }


def monitor_logical_to_physical_point(monitor: Any, point: Any) -> dict[str, Any]:
    """Convert a logical point into physical coordinates relative to ``monitor``."""
    mon, mon_err = validate_monitor(monitor)
    if mon_err is not None or mon is None:
        return _err(mon_err or "INVALID_MONITOR")
    pt, pt_err = _validate_point(point)
    if pt_err is not None or pt is None:
        return _err(pt_err or "INVALID_POINT")

    px, py = _convert_point_for_monitor(mon, pt[0], pt[1], target_space="physical")
    return {
        "ok": True,
        "read_only": True,
        "monitor_id": mon.monitor_id,
        "dpi": mon.dpi,
        "scale_factor": mon.scale_factor,
        "space": "physical",
        "point": (px, py),
    }


def monitor_physical_to_logical_box(monitor: Any, box: Any) -> dict[str, Any]:
    """Convert a physical bounding box into logical coordinates relative to ``monitor``."""
    mon, mon_err = validate_monitor(monitor)
    if mon_err is not None or mon is None:
        return _err(mon_err or "INVALID_MONITOR")
    validated_box, box_err = _validate_box(box)
    if box_err is not None or validated_box is None:
        return _err(box_err or "INVALID_BOX")

    bl, bt, br, bb = validated_box
    ll, lt = _convert_point_for_monitor(mon, bl, bt, target_space="logical")
    lr, lb = _convert_point_for_monitor(mon, br, bb, target_space="logical")
    return {
        "ok": True,
        "read_only": True,
        "monitor_id": mon.monitor_id,
        "dpi": mon.dpi,
        "scale_factor": mon.scale_factor,
        "space": "logical",
        "box": (ll, lt, lr, lb),
    }


def monitor_logical_to_physical_box(monitor: Any, box: Any) -> dict[str, Any]:
    """Convert a logical bounding box into physical coordinates relative to ``monitor``."""
    mon, mon_err = validate_monitor(monitor)
    if mon_err is not None or mon is None:
        return _err(mon_err or "INVALID_MONITOR")
    validated_box, box_err = _validate_box(box)
    if box_err is not None or validated_box is None:
        return _err(box_err or "INVALID_BOX")

    bl, bt, br, bb = validated_box
    pl, pt = _convert_point_for_monitor(mon, bl, bt, target_space="physical")
    pr, pb = _convert_point_for_monitor(mon, br, bb, target_space="physical")
    return {
        "ok": True,
        "read_only": True,
        "monitor_id": mon.monitor_id,
        "dpi": mon.dpi,
        "scale_factor": mon.scale_factor,
        "space": "physical",
        "box": (pl, pt, pr, pb),
    }


def _route_point(monitors: Any, point: Any, *, space: str) -> dict[str, Any]:
    mons, mons_err = validate_monitors(monitors)
    if mons_err is not None or mons is None:
        return _err(mons_err or "INVALID_MONITOR_LIST")
    pt, pt_err = _validate_point(point)
    if pt_err is not None or pt is None:
        return _err(pt_err or "INVALID_POINT")

    x, y = pt
    matches: list[tuple[tuple[bool, bool, str, int], MonitorDescriptor, int, bool]] = []
    for idx, mon in enumerate(mons):
        ml, mt, mr, mb = mon.physical_bounds if space == "physical" else mon.logical_bounds
        if ml <= x <= mr and mt <= y <= mb:
            is_boundary = x == ml or x == mr or y == mt or y == mb
            key = (not mon.is_primary, is_boundary, mon.monitor_id, idx)
            matches.append((key, mon, idx, is_boundary))

    if not matches:
        return _err("POINT_OFF_ALL_MONITORS")

    _, winner, winner_idx, on_boundary = min(matches, key=lambda item: item[0])
    return {
        "ok": True,
        "read_only": True,
        "space": space,
        "monitor": winner,
        "monitor_id": winner.monitor_id,
        "monitor_index": winner_idx,
        "dpi": winner.dpi,
        "scale_factor": winner.scale_factor,
        "is_primary": winner.is_primary,
        "on_boundary": on_boundary,
        "candidate_count": len(matches),
        "point": (x, y),
    }


def route_physical_point(monitors: Any, point: Any) -> dict[str, Any]:
    """Select the owning monitor for a point in physical pixel space."""
    return _route_point(monitors, point, space="physical")


def route_logical_point(monitors: Any, point: Any) -> dict[str, Any]:
    """Select the owning monitor for a point in logical coordinate space."""
    return _route_point(monitors, point, space="logical")


def _route_box(monitors: Any, box: Any, *, space: str) -> dict[str, Any]:
    mons, mons_err = validate_monitors(monitors)
    if mons_err is not None or mons is None:
        return _err(mons_err or "INVALID_MONITOR_LIST")
    validated_box, box_err = _validate_box(box)
    if box_err is not None or validated_box is None:
        return _err(box_err or "INVALID_BOX")

    bl, bt, br, bb = validated_box
    box_area = (br - bl) * (bb - bt)

    overlaps: list[
        tuple[tuple[bool, float, bool, str, int], MonitorDescriptor, int, float, bool]
    ] = []
    for idx, mon in enumerate(mons):
        ml, mt, mr, mb = mon.physical_bounds if space == "physical" else mon.logical_bounds
        ox1 = max(bl, ml)
        oy1 = max(bt, mt)
        ox2 = min(br, mr)
        oy2 = min(bb, mb)
        ow = ox2 - ox1
        oh = oy2 - oy1
        if ow > 0.0 and oh > 0.0:
            area = ow * oh
            is_fully_contained = ml <= bl and mt <= bt and br <= mr and bb <= mb
            key = (not is_fully_contained, -area, not mon.is_primary, mon.monitor_id, idx)
            overlaps.append((key, mon, idx, area, is_fully_contained))

    if not overlaps:
        return _err("BOX_OFF_ALL_MONITORS")

    overlaps.sort(key=lambda item: item[0])
    _, winner, winner_idx, area, is_fully_contained = overlaps[0]
    overlapping_monitor_ids = tuple(item[1].monitor_id for item in overlaps)

    return {
        "ok": True,
        "read_only": True,
        "space": space,
        "monitor": winner,
        "monitor_id": winner.monitor_id,
        "monitor_index": winner_idx,
        "dpi": winner.dpi,
        "scale_factor": winner.scale_factor,
        "is_primary": winner.is_primary,
        "overlap_area": area,
        "overlap_ratio": area / box_area,
        "fully_contained": is_fully_contained,
        "spans_monitors": len(overlaps) > 1,
        "overlapping_monitor_ids": overlapping_monitor_ids,
        "box": (bl, bt, br, bb),
    }


def route_physical_box(monitors: Any, box: Any) -> dict[str, Any]:
    """Select the owning monitor for a bounding box in physical pixel space."""
    return _route_box(monitors, box, space="physical")


def route_logical_box(monitors: Any, box: Any) -> dict[str, Any]:
    """Select the owning monitor for a bounding box in logical coordinate space."""
    return _route_box(monitors, box, space="logical")


def route_and_convert_point(
    monitors: Any,
    point: Any,
    *,
    source_space: str = "physical",
    target_space: str = "logical",
) -> dict[str, Any]:
    """Route a point in ``source_space`` and convert it to ``target_space``."""
    if source_space not in VALID_SPACES or target_space not in VALID_SPACES:
        return _err("INVALID_SPACE")

    routed = _route_point(monitors, point, space=source_space)
    if not routed.get("ok"):
        return routed

    src_x, src_y = routed["point"]
    if source_space == target_space:
        out_point = (src_x, src_y)
    else:
        out_point = _convert_point_for_monitor(
            routed["monitor"],
            src_x,
            src_y,
            target_space=target_space,
        )

    return {
        "ok": True,
        "read_only": True,
        "monitor_id": routed["monitor_id"],
        "monitor_index": routed["monitor_index"],
        "dpi": routed["dpi"],
        "scale_factor": routed["scale_factor"],
        "source_space": source_space,
        "space": target_space,
        "point": out_point,
        "source_point": routed["point"],
        "on_boundary": routed["on_boundary"],
        "candidate_count": routed["candidate_count"],
    }


def route_and_convert_box(
    monitors: Any,
    box: Any,
    *,
    source_space: str = "physical",
    target_space: str = "logical",
) -> dict[str, Any]:
    """Route a bounding box in ``source_space`` and convert it to ``target_space``."""
    if source_space not in VALID_SPACES or target_space not in VALID_SPACES:
        return _err("INVALID_SPACE")

    routed = _route_box(monitors, box, space=source_space)
    if not routed.get("ok"):
        return routed

    bl, bt, br, bb = routed["box"]
    if source_space == target_space:
        out_box = (bl, bt, br, bb)
    else:
        mon = routed["monitor"]
        ol, ot = _convert_point_for_monitor(mon, bl, bt, target_space=target_space)
        or_, ob = _convert_point_for_monitor(mon, br, bb, target_space=target_space)
        out_box = (ol, ot, or_, ob)

    return {
        "ok": True,
        "read_only": True,
        "spans_monitors": routed["spans_monitors"],
        "fully_contained": routed["fully_contained"],
        "overlap_area": routed["overlap_area"],
        "overlap_ratio": routed["overlap_ratio"],
        "overlapping_monitor_ids": routed["overlapping_monitor_ids"],
        "box": out_box,
        "source_box": routed["box"],
        "source_space": source_space,
        "space": target_space,
        "monitor_id": routed["monitor_id"],
        "monitor_index": routed["monitor_index"],
        "dpi": routed["dpi"],
        "scale_factor": routed["scale_factor"],
    }


def resolve_viewport_dpi_bounds(
    physical_bounds: Any,
    dpi: Any,
    monitor_bounds: Any = None,
) -> dict[str, Any]:
    """Resolve physical viewport bounds and DPI into origin-0 and monitor-logical frames."""
    phys_box, phys_err = _validate_box(physical_bounds)
    if phys_err is not None or phys_box is None:
        return _err(phys_err or "INVALID_BOX")

    dpi_f, dpi_err = _validate_dpi(dpi)
    if dpi_err is not None or dpi_f is None:
        return _err(dpi_err or "INVALID_DPI")

    if monitor_bounds is not None:
        mon_box, mon_err = _validate_box(
            monitor_bounds,
            invalid_code="INVALID_MONITOR",
            inverted_code="INVERTED_MONITOR_BOUNDS",
            degenerate_code="DEGENERATE_MONITOR_BOUNDS",
        )
        if mon_err is not None or mon_box is None:
            return _err(mon_err or "INVALID_MONITOR")
        ml, mt, mr, mb = mon_box
    else:
        ml, mt, mr, mb = phys_box

    mon = MonitorDescriptor(
        monitor_id="monitor-0",
        left=ml,
        top=mt,
        right=mr,
        bottom=mb,
        dpi=dpi_f,
        is_primary=True,
    )

    pl, pt, pr, pb = phys_box
    ll = pl * DEFAULT_DPI / dpi_f
    lt = pt * DEFAULT_DPI / dpi_f
    lr = pr * DEFAULT_DPI / dpi_f
    lb = pb * DEFAULT_DPI / dpi_f

    return {
        "ok": True,
        "read_only": True,
        "dpi": dpi_f,
        "scale_factor": dpi_f / DEFAULT_DPI,
        "physical": (pl, pt, pr, pb),
        "logical": (ll, lt, lr, lb),
        "monitor_logical": mon.logical_bounds,
        "monitor": mon,
        "monitor_id": mon.monitor_id,
    }


__all__ = [
    "VALID_SPACES",
    "MonitorDescriptor",
    "monitor_logical_to_physical_box",
    "monitor_logical_to_physical_point",
    "monitor_physical_to_logical_box",
    "monitor_physical_to_logical_point",
    "resolve_viewport_dpi_bounds",
    "route_and_convert_box",
    "route_and_convert_point",
    "route_logical_box",
    "route_logical_point",
    "route_physical_box",
    "route_physical_point",
    "scale_box_by_dpi",
    "scale_point_by_dpi",
    "validate_monitor",
    "validate_monitors",
]
