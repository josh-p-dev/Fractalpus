"""Deterministic, pure-stdlib Multi-Monitor DPI-Aware Viewport Bounds Normalizer.

Provides bidirectional coordinate and bounding-box conversions between physical
pixels, DPI-scaled logical coordinates, and normalized ``[0.0, 1.0]`` viewport
coordinates for both ``window`` and ``client`` frames across negative monitor
origins and arbitrary positive DPIs.

Canon Law 1: Read-only coordinate math ONLY. Zero window mutations.
Zero app-specific hardcoding. Zero invented monitor/viewport caps.
"""

from __future__ import annotations

import math
from typing import Any

from fractalpus.world_fabric.native_hwnd_bounds_bridge import (
    DEFAULT_DPI,
    canonicalize_hwnd_bounds,
)

VALID_FRAMES = ("window", "client")
VALID_SPACES = ("physical", "logical")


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


def _validate_box(box: Any) -> tuple[tuple[float, float, float, float] | None, str | None]:
    if not isinstance(box, (tuple, list)) or len(box) != 4:
        return None, "INVALID_BOX"
    coords: list[float] = []
    for raw in box:
        val, err = _validate_number(raw, "INVALID_BOX")
        if err is not None or val is None:
            return None, err or "INVALID_BOX"
        coords.append(val)
    left, top, right, bottom = coords
    if right < left or bottom < top:
        return None, "INVERTED_BOX"
    if right == left or bottom == top:
        return None, "DEGENERATE_BOX"
    return (left, top, right, bottom), None


def _validate_viewport(raw_bounds: Any, frame: Any) -> tuple[dict[str, Any] | None, str | None]:
    if frame not in VALID_FRAMES:
        return None, "INVALID_FRAME"

    canon = canonicalize_hwnd_bounds(raw_bounds)
    if not isinstance(canon, dict) or not canon.get("ok"):
        code = canon.get("error") if isinstance(canon, dict) else None
        return None, str(code) if code else "CANONICALIZE_FAILED"

    flag_errors = (
        ("is_minimized", "VIEWPORT_MINIMIZED"),
        ("is_inverted", "VIEWPORT_INVERTED"),
        ("is_degenerate", "VIEWPORT_DEGENERATE"),
        ("is_offscreen", "VIEWPORT_OFFSCREEN"),
        ("is_stale_epoch", "VIEWPORT_STALE_EPOCH"),
    )
    for flag, err_code in flag_errors:
        if canon.get(flag):
            return None, err_code

    dpi, dpi_err = _validate_dpi(canon.get("dpi", DEFAULT_DPI))
    if dpi_err is not None or dpi is None:
        return None, dpi_err or "INVALID_DPI"

    if frame == "window":
        keys = ("physical_left", "physical_top", "physical_right", "physical_bottom")
    else:
        keys = ("client_left", "client_top", "client_right", "client_bottom")

    phys_vals: list[float] = []
    for key in keys:
        val, err = _validate_number(canon.get(key), "VIEWPORT_DEGENERATE")
        if err is not None or val is None:
            return None, err or "VIEWPORT_DEGENERATE"
        phys_vals.append(val)

    pl, pt, pr, pb = phys_vals
    if pr <= pl or pb <= pt:
        return None, "VIEWPORT_DEGENERATE"

    ll = pl * DEFAULT_DPI / dpi
    lt = pt * DEFAULT_DPI / dpi
    lr = pr * DEFAULT_DPI / dpi
    lb = pb * DEFAULT_DPI / dpi
    if not all(math.isfinite(v) for v in (ll, lt, lr, lb)):
        return None, "NON_FINITE_COORDINATE"
    if lr <= ll or lb <= lt:
        return None, "VIEWPORT_DEGENERATE"

    return {
        "dpi": dpi,
        "physical": (pl, pt, pr, pb),
        "logical": (ll, lt, lr, lb),
    }, None


def physical_to_logical_point(point: Any, dpi: Any = DEFAULT_DPI) -> dict[str, Any]:
    """Convert a physical-pixel ``(x, y)`` point to DPI-scaled logical coordinates."""
    dpi_f, err = _validate_dpi(dpi)
    if err is not None or dpi_f is None:
        return _err(err or "INVALID_DPI")
    pt, err = _validate_point(point)
    if err is not None or pt is None:
        return _err(err or "INVALID_POINT")
    lx = pt[0] * DEFAULT_DPI / dpi_f
    ly = pt[1] * DEFAULT_DPI / dpi_f
    if not (math.isfinite(lx) and math.isfinite(ly)):
        return _err("NON_FINITE_COORDINATE")
    return {
        "ok": True,
        "read_only": True,
        "dpi": dpi_f,
        "space": "logical",
        "point": (lx, ly),
    }


def logical_to_physical_point(point: Any, dpi: Any = DEFAULT_DPI) -> dict[str, Any]:
    """Convert a DPI-scaled logical ``(x, y)`` point to physical pixels."""
    dpi_f, err = _validate_dpi(dpi)
    if err is not None or dpi_f is None:
        return _err(err or "INVALID_DPI")
    pt, err = _validate_point(point)
    if err is not None or pt is None:
        return _err(err or "INVALID_POINT")
    px = pt[0] * dpi_f / DEFAULT_DPI
    py = pt[1] * dpi_f / DEFAULT_DPI
    if not (math.isfinite(px) and math.isfinite(py)):
        return _err("NON_FINITE_COORDINATE")
    return {
        "ok": True,
        "read_only": True,
        "dpi": dpi_f,
        "space": "physical",
        "point": (px, py),
    }


def physical_to_logical_box(box: Any, dpi: Any = DEFAULT_DPI) -> dict[str, Any]:
    """Convert a physical-pixel ``(left, top, right, bottom)`` box to logical coordinates."""
    dpi_f, err = _validate_dpi(dpi)
    if err is not None or dpi_f is None:
        return _err(err or "INVALID_DPI")
    bx, err = _validate_box(box)
    if err is not None or bx is None:
        return _err(err or "INVALID_BOX")
    ll = bx[0] * DEFAULT_DPI / dpi_f
    lt = bx[1] * DEFAULT_DPI / dpi_f
    lr = bx[2] * DEFAULT_DPI / dpi_f
    lb = bx[3] * DEFAULT_DPI / dpi_f
    if not all(math.isfinite(v) for v in (ll, lt, lr, lb)):
        return _err("NON_FINITE_COORDINATE")
    if lr < ll or lb < lt:
        return _err("INVERTED_BOX")
    if lr == ll or lb == lt:
        return _err("DEGENERATE_BOX")
    return {
        "ok": True,
        "read_only": True,
        "dpi": dpi_f,
        "space": "logical",
        "box": (ll, lt, lr, lb),
    }


def logical_to_physical_box(box: Any, dpi: Any = DEFAULT_DPI) -> dict[str, Any]:
    """Convert a logical ``(left, top, right, bottom)`` box to physical pixels."""
    dpi_f, err = _validate_dpi(dpi)
    if err is not None or dpi_f is None:
        return _err(err or "INVALID_DPI")
    bx, err = _validate_box(box)
    if err is not None or bx is None:
        return _err(err or "INVALID_BOX")
    pl = bx[0] * dpi_f / DEFAULT_DPI
    pt = bx[1] * dpi_f / DEFAULT_DPI
    pr = bx[2] * dpi_f / DEFAULT_DPI
    pb = bx[3] * dpi_f / DEFAULT_DPI
    if not all(math.isfinite(v) for v in (pl, pt, pr, pb)):
        return _err("NON_FINITE_COORDINATE")
    if pr < pl or pb < pt:
        return _err("INVERTED_BOX")
    if pr == pl or pb == pt:
        return _err("DEGENERATE_BOX")
    return {
        "ok": True,
        "read_only": True,
        "dpi": dpi_f,
        "space": "physical",
        "box": (pl, pt, pr, pb),
    }


def normalize_viewport_point(
    raw_bounds: Any,
    point: Any,
    *,
    frame: str = "window",
    space: str = "physical",
) -> dict[str, Any]:
    """Normalize a point into viewport-relative ``[0.0, 1.0]`` coordinates without clamping."""
    if space not in VALID_SPACES:
        return _err("INVALID_SPACE")
    vp, err = _validate_viewport(raw_bounds, frame)
    if err is not None or vp is None:
        return _err(err or "CANONICALIZE_FAILED")
    pt, err = _validate_point(point)
    if err is not None or pt is None:
        return _err(err or "INVALID_POINT")

    left, top, right, bottom = vp[space]
    width = right - left
    height = bottom - top
    nx = (pt[0] - left) / width
    ny = (pt[1] - top) / height
    if not (math.isfinite(nx) and math.isfinite(ny)):
        return _err("NON_FINITE_COORDINATE")
    if nx < 0.0 or nx > 1.0 or ny < 0.0 or ny > 1.0:
        return _err("OUT_OF_BOUNDS_POINT")

    return {
        "ok": True,
        "read_only": True,
        "frame": frame,
        "space": "normalized",
        "source_space": space,
        "dpi": vp["dpi"],
        "point": (nx, ny),
    }


def denormalize_viewport_point(
    raw_bounds: Any,
    norm_point: Any,
    *,
    frame: str = "window",
    space: str = "physical",
) -> dict[str, Any]:
    """Map a normalized ``[0.0, 1.0]`` point back into physical or logical viewport space."""
    if space not in VALID_SPACES:
        return _err("INVALID_SPACE")
    vp, err = _validate_viewport(raw_bounds, frame)
    if err is not None or vp is None:
        return _err(err or "CANONICALIZE_FAILED")
    pt, err = _validate_point(norm_point)
    if err is not None or pt is None:
        return _err(err or "INVALID_POINT")

    nx, ny = pt
    if nx < 0.0 or nx > 1.0 or ny < 0.0 or ny > 1.0:
        return _err("OUT_OF_BOUNDS_NORMALIZED")

    left, top, right, bottom = vp[space]
    x = left + nx * (right - left)
    y = top + ny * (bottom - top)
    if not (math.isfinite(x) and math.isfinite(y)):
        return _err("NON_FINITE_COORDINATE")

    return {
        "ok": True,
        "read_only": True,
        "frame": frame,
        "space": space,
        "dpi": vp["dpi"],
        "point": (x, y),
    }


def normalize_viewport_box(
    raw_bounds: Any,
    box: Any,
    *,
    frame: str = "window",
    space: str = "physical",
) -> dict[str, Any]:
    """Normalize a box into viewport-relative ``[0.0, 1.0]`` coordinates without clamping."""
    if space not in VALID_SPACES:
        return _err("INVALID_SPACE")
    vp, err = _validate_viewport(raw_bounds, frame)
    if err is not None or vp is None:
        return _err(err or "CANONICALIZE_FAILED")
    bx, err = _validate_box(box)
    if err is not None or bx is None:
        return _err(err or "INVALID_BOX")

    left, top, right, bottom = vp[space]
    width = right - left
    height = bottom - top
    nl = (bx[0] - left) / width
    nt = (bx[1] - top) / height
    nr = (bx[2] - left) / width
    nb = (bx[3] - top) / height
    if not all(math.isfinite(v) for v in (nl, nt, nr, nb)):
        return _err("NON_FINITE_COORDINATE")
    if nl < 0.0 or nl > 1.0 or nt < 0.0 or nt > 1.0 or nr < 0.0 or nr > 1.0 or nb < 0.0 or nb > 1.0:
        return _err("OUT_OF_BOUNDS_BOX")

    return {
        "ok": True,
        "read_only": True,
        "frame": frame,
        "space": "normalized",
        "source_space": space,
        "dpi": vp["dpi"],
        "box": (nl, nt, nr, nb),
    }


def denormalize_viewport_box(
    raw_bounds: Any,
    norm_box: Any,
    *,
    frame: str = "window",
    space: str = "physical",
) -> dict[str, Any]:
    """Map a normalized ``[0.0, 1.0]`` box back into physical or logical viewport space."""
    if space not in VALID_SPACES:
        return _err("INVALID_SPACE")
    vp, err = _validate_viewport(raw_bounds, frame)
    if err is not None or vp is None:
        return _err(err or "CANONICALIZE_FAILED")
    bx, err = _validate_box(norm_box)
    if err is not None or bx is None:
        return _err(err or "INVALID_BOX")

    nl, nt, nr, nb = bx
    if nl < 0.0 or nl > 1.0 or nt < 0.0 or nt > 1.0 or nr < 0.0 or nr > 1.0 or nb < 0.0 or nb > 1.0:
        return _err("OUT_OF_BOUNDS_NORMALIZED")

    left, top, right, bottom = vp[space]
    width = right - left
    height = bottom - top
    bl = left + nl * width
    bt = top + nt * height
    br = left + nr * width
    bb = top + nb * height
    if not all(math.isfinite(v) for v in (bl, bt, br, bb)):
        return _err("NON_FINITE_COORDINATE")

    return {
        "ok": True,
        "read_only": True,
        "frame": frame,
        "space": space,
        "dpi": vp["dpi"],
        "box": (bl, bt, br, bb),
    }


__all__ = [
    "VALID_FRAMES",
    "VALID_SPACES",
    "denormalize_viewport_box",
    "denormalize_viewport_point",
    "logical_to_physical_box",
    "logical_to_physical_point",
    "normalize_viewport_box",
    "normalize_viewport_point",
    "physical_to_logical_box",
    "physical_to_logical_point",
]
