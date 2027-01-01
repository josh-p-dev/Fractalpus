"""Pure-stdlib bridge for the ``hwnd_bounds_s0`` Blood S0 coordinate canonicalizer.

Provides binary discovery, JSON stdin/stdout IPC to the compiled ``hwnd_bounds_s0``
binary when present (with ``CREATE_NO_WINDOW`` on Windows), and a deterministic
pure-stdlib fallback with identical contract and parity when the native binary
is unavailable.

Canon Law 1: Read-only perception/coordinate math ONLY. Zero window mutations.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_DPI = 96
MINIMIZED_SENTINEL = -32000
_BIN_NAME = "hwnd_bounds_s0.exe" if os.name == "nt" else "hwnd_bounds_s0"


def find_hwnd_bounds_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate the compiled ``hwnd_bounds_s0`` binary if installed or built locally."""
    if explicit_path is not None:
        candidate = Path(explicit_path)
        return candidate if candidate.is_file() else None

    env_path = os.environ.get("FRACTALPUS_HWND_BOUNDS_S0_BIN")
    if env_path:
        candidate = Path(env_path)
        if candidate.is_file():
            return candidate

    which_hit = shutil.which("hwnd_bounds_s0")
    if which_hit:
        return Path(which_hit)

    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root / "fractalpus-native" / "hwnd_bounds_s0" / "target" / "release" / _BIN_NAME,
        repo_root / "fractalpus-native" / "hwnd_bounds_s0" / "target" / "debug" / _BIN_NAME,
        repo_root / "fractalpus-native" / "target" / "release" / _BIN_NAME,
        repo_root / "fractalpus-native" / "target" / "debug" / _BIN_NAME,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _trunc_div(num: int, den: int) -> int:
    """Integer division truncating toward zero to match Blood ``i64`` division."""
    return math.trunc(num / den)


def _normalize_payload(payload: dict[str, Any]) -> dict[str, int]:
    return {
        "left": int(payload.get("left", 0)),
        "top": int(payload.get("top", 0)),
        "right": int(payload.get("right", 0)),
        "bottom": int(payload.get("bottom", 0)),
        "client_offset_x": int(payload.get("client_offset_x", 0)),
        "client_offset_y": int(payload.get("client_offset_y", 0)),
        "client_width": int(payload.get("client_width", 0)),
        "client_height": int(payload.get("client_height", 0)),
        "dpi": int(payload.get("dpi", DEFAULT_DPI)),
        "monitor_left": int(payload.get("monitor_left", 0)),
        "monitor_top": int(payload.get("monitor_top", 0)),
        "monitor_right": int(payload.get("monitor_right", 0)),
        "monitor_bottom": int(payload.get("monitor_bottom", 0)),
    }


def _fail_safe_error(
    code: str,
    *,
    backend: str = "stdlib_fallback",
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "backend": backend,
        "read_only": True,
        "fallback_reason": fallback_reason,
        "error": code,
    }


def canonicalize_hwnd_bounds_stdlib(
    raw_input: dict[str, Any] | str | bytes,
) -> dict[str, Any]:
    """Deterministic pure-stdlib HWND bounds & DPI coordinate canonicalizer."""
    if isinstance(raw_input, (str, bytes)):
        text = (
            raw_input.decode("utf-8", errors="replace")
            if isinstance(raw_input, bytes)
            else raw_input
        )
        if not text.strip():
            return _fail_safe_error("EMPTY_INPUT")
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            return _fail_safe_error("MALFORMED_INPUT")
        if not isinstance(decoded, dict):
            return _fail_safe_error("MALFORMED_INPUT")
        payload = decoded
    elif isinstance(raw_input, dict):
        payload = raw_input
    else:
        return _fail_safe_error("MALFORMED_INPUT")

    try:
        inp = _normalize_payload(payload)
    except (TypeError, ValueError):
        return _fail_safe_error("MALFORMED_INPUT")

    flags: list[str] = []
    eff_dpi = inp["dpi"] if inp["dpi"] > 0 else DEFAULT_DPI
    dpi_scale_pct = _trunc_div(eff_dpi * 100 + 48, DEFAULT_DPI)

    is_minimized = inp["left"] <= MINIMIZED_SENTINEL and inp["top"] <= MINIMIZED_SENTINEL
    is_inverted = inp["right"] < inp["left"] or inp["bottom"] < inp["top"]
    raw_w = inp["right"] - inp["left"]
    raw_h = inp["bottom"] - inp["top"]
    is_degenerate = raw_w <= 0 or raw_h <= 0

    if is_minimized:
        flags.append("MINIMIZED")
    if is_inverted:
        flags.append("INVERTED")
    if is_degenerate:
        flags.append("DEGENERATE")

    phys_w = max(0, raw_w)
    phys_h = max(0, raw_h)

    log_left = _trunc_div(inp["left"] * DEFAULT_DPI, eff_dpi)
    log_top = _trunc_div(inp["top"] * DEFAULT_DPI, eff_dpi)
    log_right = _trunc_div(inp["right"] * DEFAULT_DPI, eff_dpi)
    log_bottom = _trunc_div(inp["bottom"] * DEFAULT_DPI, eff_dpi)
    log_w = log_right - log_left if log_right > log_left else 0
    log_h = log_bottom - log_top if log_bottom > log_top else 0

    c_left = inp["left"] + inp["client_offset_x"]
    c_top = inp["top"] + inp["client_offset_y"]
    c_w = inp["client_width"] if inp["client_width"] > 0 else phys_w
    c_h = inp["client_height"] if inp["client_height"] > 0 else phys_h
    c_right = c_left + c_w
    c_bottom = c_top + c_h

    has_monitor = (
        inp["monitor_right"] > inp["monitor_left"]
        and inp["monitor_bottom"] > inp["monitor_top"]
    )
    vis_left = inp["left"]
    vis_top = inp["top"]
    vis_right = inp["right"]
    vis_bottom = inp["bottom"]
    is_offscreen = False

    if is_minimized or is_degenerate:
        vis_left = 0
        vis_top = 0
        vis_right = 0
        vis_bottom = 0
        is_offscreen = True
    elif has_monitor:
        vis_left = max(inp["left"], inp["monitor_left"])
        vis_top = max(inp["top"], inp["monitor_top"])
        vis_right = min(inp["right"], inp["monitor_right"])
        vis_bottom = min(inp["bottom"], inp["monitor_bottom"])
        if vis_right <= vis_left or vis_bottom <= vis_top:
            vis_left = 0
            vis_top = 0
            vis_right = 0
            vis_bottom = 0
            is_offscreen = True
        elif (
            vis_left != inp["left"]
            or vis_top != inp["top"]
            or vis_right != inp["right"]
            or vis_bottom != inp["bottom"]
        ):
            flags.append("CLAMPED")

    if is_offscreen:
        flags.append("OFFSCREEN")
    raw_cache_epoch = payload.get("cache_epoch")
    raw_frame_epoch = payload.get("frame_epoch")
    is_stale_epoch = False
    if raw_cache_epoch is not None or raw_frame_epoch is not None:
        try:
            cache_epoch = int(raw_cache_epoch) if raw_cache_epoch is not None else None
            frame_epoch = int(raw_frame_epoch) if raw_frame_epoch is not None else None
        except (TypeError, ValueError):
            return _fail_safe_error("MALFORMED_INPUT")
        if (cache_epoch is not None and cache_epoch < 0) or (
            frame_epoch is not None and frame_epoch < 0
        ):
            flags.append("INVALID_EPOCH")
            is_stale_epoch = True
        elif cache_epoch is None or frame_epoch is None:
            flags.append("EPOCH_MISMATCH")
            is_stale_epoch = True
        elif cache_epoch > frame_epoch:
            flags.append("OUT_OF_ORDER_EPOCH")
            is_stale_epoch = True
        elif cache_epoch < frame_epoch:
            flags.append("STALE_EPOCH")
            is_stale_epoch = True
    if not flags:
        flags.append("OK")

    vis_w = vis_right - vis_left if vis_right > vis_left else 0
    vis_h = vis_bottom - vis_top if vis_bottom > vis_top else 0

    return {
        "ok": True,
        "backend": "stdlib_fallback",
        "read_only": True,
        "fallback_reason": None,
        "dpi": eff_dpi,
        "dpi_scale_pct": dpi_scale_pct,
        "physical_left": inp["left"],
        "physical_top": inp["top"],
        "physical_right": inp["right"],
        "physical_bottom": inp["bottom"],
        "physical_width": phys_w,
        "physical_height": phys_h,
        "logical_left": log_left,
        "logical_top": log_top,
        "logical_right": log_right,
        "logical_bottom": log_bottom,
        "logical_width": log_w,
        "logical_height": log_h,
        "client_left": c_left,
        "client_top": c_top,
        "client_right": c_right,
        "client_bottom": c_bottom,
        "visible_left": vis_left,
        "visible_top": vis_top,
        "visible_right": vis_right,
        "visible_bottom": vis_bottom,
        "visible_width": vis_w,
        "visible_height": vis_h,
        "is_degenerate": is_degenerate,
        "is_minimized": is_minimized,
        "is_offscreen": is_offscreen,
        "is_inverted": is_inverted,
        "is_stale_epoch": is_stale_epoch,
        "flags": flags,
    }


def _with_fallback_reason(result: dict[str, Any], reason: str) -> dict[str, Any]:
    result["fallback_reason"] = reason
    result["read_only"] = True
    return result


def canonicalize_hwnd_bounds(
    raw_input: dict[str, Any] | str | bytes,
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Canonicalize HWND bounds using the native ``hwnd_bounds_s0`` binary if present.

    Falls back deterministically to ``canonicalize_hwnd_bounds_stdlib`` when the
    native binary is unavailable or fails to return valid JSON.
    """
    bin_path = find_hwnd_bounds_binary(binary_path)
    if bin_path is None:
        return _with_fallback_reason(canonicalize_hwnd_bounds_stdlib(raw_input), "binary_not_found")

    if isinstance(raw_input, dict):
        try:
            payload_str = json.dumps(_normalize_payload(raw_input))
        except (TypeError, ValueError):
            return _fail_safe_error("MALFORMED_INPUT", backend="native_blood_s0")
    elif isinstance(raw_input, bytes):
        payload_str = raw_input.decode("utf-8", errors="replace")
    elif isinstance(raw_input, str):
        payload_str = raw_input
    else:
        return _fail_safe_error("MALFORMED_INPUT", backend="native_blood_s0")

    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            [str(bin_path), "canonicalize"],
            input=payload_str,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            creationflags=creationflags,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return _with_fallback_reason(canonicalize_hwnd_bounds_stdlib(raw_input), "subprocess_error")

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return _with_fallback_reason(canonicalize_hwnd_bounds_stdlib(raw_input), "empty_stdout")

    try:
        result = json.loads(stdout)
    except json.JSONDecodeError:
        return _with_fallback_reason(canonicalize_hwnd_bounds_stdlib(raw_input), "invalid_json")

    if not isinstance(result, dict) or "ok" not in result:
        return _with_fallback_reason(canonicalize_hwnd_bounds_stdlib(raw_input), "invalid_schema")
    result.setdefault("read_only", True)
    result.setdefault("fallback_reason", None)
    return result


def normalize_viewport_box(
    raw_bounds: dict[str, Any] | str | bytes,
    box: tuple[float, float, float, float] | list[float],
    *,
    frame: str = "window",
    space: str = "physical",
) -> dict[str, Any]:
    """Normalize a viewport box into ``[0.0, 1.0]`` grounding coordinates."""
    from fractalpus.world_fabric.viewport_bounds_normalizer import (
        normalize_viewport_box as _normalize_viewport_box,
    )

    return _normalize_viewport_box(raw_bounds, box, frame=frame, space=space)


def denormalize_viewport_point(
    raw_bounds: dict[str, Any] | str | bytes,
    norm_point: tuple[float, float] | list[float],
    *,
    frame: str = "window",
    space: str = "physical",
) -> dict[str, Any]:
    """Denormalize a ``[0.0, 1.0]`` grounding point back to viewport coordinates."""
    from fractalpus.world_fabric.viewport_bounds_normalizer import (
        denormalize_viewport_point as _denormalize_viewport_point,
    )

    return _denormalize_viewport_point(raw_bounds, norm_point, frame=frame, space=space)


__all__ = [
    "DEFAULT_DPI",
    "MINIMIZED_SENTINEL",
    "canonicalize_hwnd_bounds",
    "canonicalize_hwnd_bounds_stdlib",
    "denormalize_viewport_point",
    "find_hwnd_bounds_binary",
    "normalize_viewport_box",
]
