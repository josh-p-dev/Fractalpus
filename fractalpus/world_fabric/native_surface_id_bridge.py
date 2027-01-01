"""Read-only bridge for the ``surface_id_s0`` native Blood package.

Provides deterministic surface identity normalization, bounds validation,
dirty-region clamping/coalescing/sorting, and FNV-1a 64-bit fingerprinting.

When a compiled ``surface_id_s0`` binary is available on ``PATH`` or in the
sibling ``fractalpus-native/surface_id_s0`` build directory, commands are
delegated to it (with ``CREATE_NO_WINDOW`` on Windows). Otherwise a
parity-equivalent pure Python stdlib implementation is used.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

PACKAGE_NAME = "surface_id_s0"
FALLBACK_ENGINE = "python_stdlib_fallback"
FNV1A_64_OFFSET_BASIS = 14695981039346656037
FNV1A_64_PRIME = 1099511628211
FNV1A_64_MASK = (1 << 64) - 1


def _find_native_binary() -> str | None:
    """Locate a compiled ``surface_id_s0`` executable if present."""
    found = shutil.which(PACKAGE_NAME)
    if found:
        return found

    exe_name = f"{PACKAGE_NAME}.exe" if sys.platform == "win32" else PACKAGE_NAME
    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root / "fractalpus-native" / PACKAGE_NAME / "target" / "release" / exe_name,
        repo_root / "fractalpus-native" / PACKAGE_NAME / "target" / "debug" / exe_name,
        repo_root / "fractalpus-native" / PACKAGE_NAME / exe_name,
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _run_native(args: list[str], stdin_data: str | None = None) -> dict[str, Any] | None:
    """Invoke the native ``surface_id_s0`` binary and parse its JSON receipt."""
    binary = _find_native_binary()
    if not binary:
        return None

    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "check": False,
    }
    if stdin_data is not None:
        kwargs["input"] = stdin_data
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    try:
        proc = subprocess.run([binary, *args], check=False, **kwargs)
    except OSError:
        return None

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return None
    try:
        parsed = json.loads(stdout)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _error_receipt(code: str, detail: str = "") -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "ok": False,
        "package": PACKAGE_NAME,
        "engine": FALLBACK_ENGINE,
        "error": code,
        "unsafe_used": False,
        "crypto_std_used": False,
    }
    if detail:
        receipt["detail"] = detail
    return receipt


def _normalize_surface_id(raw: Any) -> str | None:
    """Trim, collapse internal whitespace runs to a single space, lowercase ASCII."""
    if not isinstance(raw, str):
        return None
    collapsed = " ".join(raw.split())
    if not collapsed:
        return None
    out: list[str] = []
    for ch in collapsed:
        code = ord(ch)
        if 65 <= code <= 90:
            out.append(chr(code + 32))
        else:
            out.append(ch)
    return "".join(out)


def _parse_rect(raw: Any) -> tuple[dict[str, float] | None, str | None]:
    if not isinstance(raw, dict):
        return None, "invalid_bounds"
    keys = ("x1", "y1", "x2", "y2")
    values: dict[str, float] = {}
    for key in keys:
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None, "invalid_bounds"
        fval = float(val)
        if not math.isfinite(fval):
            return None, "non_finite_numeric_field"
        if fval < 0.0:
            return None, "negative_coord"
        if fval == 0.0:
            fval = 0.0
        values[key] = fval
    if values["x2"] <= values["x1"] or values["y2"] <= values["y1"]:
        return None, "invalid_bounds"
    return values, None


def _rects_overlap_or_touch(a: dict[str, float], b: dict[str, float]) -> bool:
    return (
        a["x1"] <= b["x2"]
        and b["x1"] <= a["x2"]
        and a["y1"] <= b["y2"]
        and b["y1"] <= a["y2"]
    )


def _coalesce_rects(rects: list[dict[str, float]]) -> list[dict[str, float]]:
    if not rects:
        return []
    key = lambda r: (r["y1"], r["x1"], r["y2"], r["x2"])
    current = sorted(rects, key=key)
    changed = True
    while changed:
        changed = False
        next_rects: list[dict[str, float]] = []
        used = [False] * len(current)
        for i, rect in enumerate(current):
            if used[i]:
                continue
            merged = dict(rect)
            used[i] = True
            for j in range(i + 1, len(current)):
                if used[j]:
                    continue
                other = current[j]
                if _rects_overlap_or_touch(merged, other):
                    merged = {
                        "x1": min(merged["x1"], other["x1"]),
                        "y1": min(merged["y1"], other["y1"]),
                        "x2": max(merged["x2"], other["x2"]),
                        "y2": max(merged["y2"], other["y2"]),
                    }
                    used[j] = True
                    changed = True
            next_rects.append(merged)
        current = sorted(next_rects, key=key)
    return current


def _fnv1a_64_hex(text: str) -> str:
    h = FNV1A_64_OFFSET_BASIS
    for byte in text.encode("utf-8"):
        h ^= byte
        h = (h * FNV1A_64_PRIME) & FNV1A_64_MASK
    return f"{h:016x}"


def _canonicalize_fallback(payload: dict[str, Any]) -> dict[str, Any]:
    surface_id = _normalize_surface_id(payload.get("surface_id"))
    if surface_id is None:
        return _error_receipt("empty_surface_id")

    bounds, err = _parse_rect(payload.get("bounds"))
    if err is not None or bounds is None:
        return _error_receipt(err or "invalid_bounds")

    raw_regions = payload.get("dirty_regions", [])
    if not isinstance(raw_regions, list):
        return _error_receipt("invalid_bounds")

    clamped: list[dict[str, float]] = []
    for raw_rect in raw_regions:
        rect, r_err = _parse_rect(raw_rect)
        if r_err is not None or rect is None:
            return _error_receipt(r_err or "invalid_bounds")
        cx1 = max(rect["x1"], bounds["x1"])
        cy1 = max(rect["y1"], bounds["y1"])
        cx2 = min(rect["x2"], bounds["x2"])
        cy2 = min(rect["y2"], bounds["y2"])
        if cx2 > cx1 and cy2 > cy1:
            clamped.append({"x1": cx1, "y1": cy1, "x2": cx2, "y2": cy2})

    dirty_regions = _coalesce_rects(clamped)
    fingerprint_input = (
        f"{surface_id}|{bounds['x1']},{bounds['y1']},{bounds['x2']},{bounds['y2']}|"
        + ";".join(
            f"{r['x1']},{r['y1']},{r['x2']},{r['y2']}" for r in dirty_regions
        )
    )
    fingerprint = _fnv1a_64_hex(fingerprint_input)

    return {
        "ok": True,
        "package": PACKAGE_NAME,
        "engine": FALLBACK_ENGINE,
        "surface_id": surface_id,
        "bounds": bounds,
        "dirty_regions": dirty_regions,
        "fingerprint": fingerprint,
        "unsafe_used": False,
        "crypto_std_used": False,
    }


def health() -> dict[str, Any]:
    """Return a health receipt from the native binary or stdlib fallback."""
    native = _run_native(["--health"])
    if native is not None:
        return native
    return {
        "ok": True,
        "package": PACKAGE_NAME,
        "engine": FALLBACK_ENGINE,
        "unsafe_used": False,
        "crypto_std_used": False,
    }


def canonicalize(payload: dict[str, Any]) -> dict[str, Any]:
    """Canonicalize a surface identity payload dict."""
    if not isinstance(payload, dict):
        return _error_receipt("malformed_json")
    try:
        encoded = json.dumps(payload, allow_nan=True)
    except (TypeError, ValueError):
        return _error_receipt("malformed_json")
    native = _run_native(["canonicalize", encoded])
    if native is not None:
        return native
    return _canonicalize_fallback(payload)


def canonicalize_json(raw_json: str) -> dict[str, Any]:
    """Parse ``raw_json`` and canonicalize the resulting surface payload."""
    if not isinstance(raw_json, str):
        return _error_receipt("malformed_json")
    native = _run_native(["canonicalize", raw_json])
    if native is not None:
        return native
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return _error_receipt("malformed_json")
    if not isinstance(parsed, dict):
        return _error_receipt("malformed_json")
    return _canonicalize_fallback(parsed)


def track_surface_observation(
    observation: dict[str, Any],
    tracker: Any | None = None,
) -> dict[str, Any]:
    """Track a read-only surface observation via ``SurfaceIdentityTracker``.

    When ``tracker`` is omitted, a fresh ephemeral tracker is created so calls
    remain stateless. Uses a lazy import to avoid circular module dependencies.
    """
    if tracker is None:
        from fractalpus.world_fabric.surface_identity_tracker import (
            SurfaceIdentityTracker,
        )

        tracker = SurfaceIdentityTracker()
    return tracker.observe(observation)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``surface_id_s0`` bridge."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("--health", "health", "--version"):
        receipt = health()
    elif args[0] == "canonicalize":
        if len(args) >= 2:
            raw_json = args[1]
        else:
            raw_json = sys.stdin.read()
        receipt = canonicalize_json(raw_json)
    else:
        receipt = _error_receipt("unknown_command", args[0])

    sys.stdout.write(json.dumps(receipt, sort_keys=False) + "\n")
    return 0 if receipt.get("ok") is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
