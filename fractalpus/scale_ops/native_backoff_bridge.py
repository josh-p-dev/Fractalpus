"""Native Pure-Blood S0 backoff and pressure window bridge.

Discovers the compiled ``backoff_window_s0`` native binary when available and
falls back honestly to a deterministic pure-Python parity implementation when
absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented concurrency caps.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.scale_ops.provider_backoff import (
    parse_retry_after as _py_parse_retry_after,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_BACKOFF_WINDOW_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_BACKOFF_WINDOW_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0
_ENGINE_NAME = "backoff_window_s0"


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def resolve_backoff_window_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``backoff_window_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("backoff_window_s0.exe", "backoff_window_s0")
        if sys.platform == "win32"
        else ("backoff_window_s0", "backoff_window_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "backoff_window_s0" / "target" / "release",
        Path("fractalpus-native") / "backoff_window_s0" / "build",
        Path("fractalpus-native") / "backoff_window_s0" / "target",
        Path("fractalpus-native") / "backoff_window_s0",
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    else:
        here = Path(__file__).resolve()
        if len(here.parents) >= 3:
            search_roots.append(here.parents[2])
        cwd = Path.cwd().resolve()
        if cwd not in search_roots:
            search_roots.append(cwd)

    for root in search_roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                cand = root / rel_dir / name
                if cand.is_file():
                    return cand
    return None


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _compute_window_python_reference(
    *,
    consecutive_failures: int = 0,
    base_delay_seconds: float = 1.0,
    max_delay_seconds: float = 60.0,
    retry_after: str | float | None = None,
    now_wall: float | None = None,
    ram_pressure: float = 0.0,
    cpu_pressure: float = 0.0,
    latency_ratio: float = 1.0,
    http_429: bool = False,
    fallback_reason: str | None = None,
    t0_ns: int,
) -> dict[str, Any]:
    """Deterministic pure-Python parity implementation of ``backoff_window_s0``."""
    base = max(0.0, float(base_delay_seconds))
    max_d = max(base, float(max_delay_seconds))
    ram = _clamp(float(ram_pressure), 0.0, 1.0)
    cpu = _clamp(float(cpu_pressure), 0.0, 1.0)
    lat = max(0.0, float(latency_ratio))
    failures = max(0, int(consecutive_failures))

    peak_pressure = max(ram, cpu)
    pressure_mult = 1.0
    if peak_pressure >= 0.9:
        pressure_mult = 4.0
    elif peak_pressure >= 0.75:
        pressure_mult = 2.0
    elif peak_pressure >= 0.5:
        pressure_mult = 1.5
    if lat > 2.0:
        pressure_mult *= min(lat, 4.0)

    parsed_retry = _py_parse_retry_after(retry_after, now_wall=now_wall)
    retry_used = parsed_retry is not None
    delay = 0.0
    if parsed_retry is not None:
        delay = parsed_retry
    elif http_429 or failures > 0:
        eff_failures = failures if failures > 0 else 1
        exp = min(eff_failures - 1, 62)
        raw = min(max_d, base * (2.0**exp))
        delay = min(max_d, raw * pressure_mult)
    elif peak_pressure >= 0.75:
        delay = min(max_d, base * (pressure_mult - 1.0))

    if http_429 or retry_used:
        state = "rate_limited"
    elif peak_pressure >= 0.85 or lat >= 3.0:
        state = "backpressure"
    elif peak_pressure >= 0.5 or lat > 1.5:
        state = "elevated"
    else:
        state = "clear"

    should_shed = bool(http_429) or peak_pressure >= 0.9 or lat >= 4.0
    if should_shed:
        scale_factor = 0.25
    elif state == "backpressure":
        scale_factor = 0.5
    elif state == "elevated":
        scale_factor = 0.75
    else:
        scale_factor = 1.0

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": True,
        "engine": _ENGINE_NAME,
        "backend": "python_fallback",
        "used_native": False,
        "delay_seconds": float(delay),
        "retry_after_used": retry_used,
        "pressure_multiplier": float(pressure_mult),
        "pressure_state": state,
        "should_shed": should_shed,
        "recommended_scale_factor": float(scale_factor),
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
    }


def _invoke_native_backoff(
    binary: Path,
    payload: dict[str, Any],
    *,
    t0_ns: int,
) -> tuple[dict[str, Any] | None, str | None]:
    request_payload = json.dumps(payload, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [str(binary)],
            input=request_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"native_exec_error:{type(exc).__name__}:{exc}"

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_empty_stdout(rc={proc.returncode}):{err_snip}"

    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        if proc.returncode != 0:
            err_snip = (proc.stderr or raw_out).strip()[:200]
            return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"
        return None, f"native_invalid_json:{exc}"

    if not isinstance(parsed, dict):
        return None, "native_non_object_json"

    if proc.returncode != 0:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"

    if parsed.get("ok") is not True:
        err_code = str(parsed.get("error_code") or "NATIVE_ERROR")
        return None, f"native_failed:{err_code}"

    delay = parsed.get("delay_seconds")
    mult = parsed.get("pressure_multiplier")
    scale = parsed.get("recommended_scale_factor")
    if (
        not isinstance(delay, (int, float))
        or not math.isfinite(float(delay))
        or not isinstance(mult, (int, float))
        or not math.isfinite(float(mult))
        or not isinstance(scale, (int, float))
        or not math.isfinite(float(scale))
        or not isinstance(parsed.get("retry_after_used"), bool)
        or not isinstance(parsed.get("pressure_state"), str)
        or not isinstance(parsed.get("should_shed"), bool)
    ):
        return None, "native_missing_required_fields"

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": True,
        "engine": _ENGINE_NAME,
        "backend": "native_blood_s0",
        "used_native": True,
        "delay_seconds": float(delay),
        "retry_after_used": bool(parsed["retry_after_used"]),
        "pressure_multiplier": float(mult),
        "pressure_state": str(parsed["pressure_state"]),
        "should_shed": bool(parsed["should_shed"]),
        "recommended_scale_factor": float(scale),
        "fallback_reason": None,
        "elapsed_ms": elapsed_ms,
    }, None


def compute_backoff_window(
    *,
    consecutive_failures: int = 0,
    base_delay_seconds: float = 1.0,
    max_delay_seconds: float = 60.0,
    retry_after: str | float | None = None,
    now_wall: float | None = None,
    ram_pressure: float = 0.0,
    cpu_pressure: float = 0.0,
    latency_ratio: float = 1.0,
    http_429: bool = False,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Compute a 429/Retry-After + RAM/CPU pressure backoff window receipt."""
    t0_ns = time.perf_counter_ns()
    fallback_reason: str | None = None

    # HTTP-date Retry-After headers are parsed via email.utils in Python fallback.
    is_http_date = False
    retry_str: str | None = None
    if retry_after is not None and not isinstance(retry_after, bool):
        if isinstance(retry_after, (int, float)):
            if math.isfinite(float(retry_after)):
                retry_str = str(retry_after)
        else:
            retry_str = str(retry_after).strip()
            if retry_str:
                try:
                    float(retry_str)
                except ValueError:
                    is_http_date = True

    if force_python:
        fallback_reason = "force_python"
    elif _env_disabled():
        fallback_reason = "disabled_by_env"
    elif is_http_date:
        fallback_reason = "http_date_retry_after"
    else:
        binary = resolve_backoff_window_s0_binary(binary_path=binary_path)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            payload: dict[str, Any] = {
                "op": "compute_window",
                "consecutive_failures": max(0, int(consecutive_failures)),
                "base_delay_seconds": float(base_delay_seconds),
                "max_delay_seconds": float(max_delay_seconds),
                "ram_pressure": float(ram_pressure),
                "cpu_pressure": float(cpu_pressure),
                "latency_ratio": float(latency_ratio),
                "http_429": bool(http_429),
            }
            if retry_str is not None:
                payload["retry_after"] = retry_str
            if now_wall is not None:
                payload["now_wall"] = float(now_wall)
            native_res, err = _invoke_native_backoff(binary, payload, t0_ns=t0_ns)
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_invocation_failed"

    return _compute_window_python_reference(
        consecutive_failures=consecutive_failures,
        base_delay_seconds=base_delay_seconds,
        max_delay_seconds=max_delay_seconds,
        retry_after=retry_after,
        now_wall=now_wall,
        ram_pressure=ram_pressure,
        cpu_pressure=cpu_pressure,
        latency_ratio=latency_ratio,
        http_429=http_429,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


def parse_retry_after_window(
    value: str | float | None,
    *,
    now_wall: float | None = None,
) -> float | None:
    """Parse an HTTP ``Retry-After`` header value via shared provider_backoff parity."""
    return _py_parse_retry_after(value, now_wall=now_wall)


__all__ = [
    "compute_backoff_window",
    "parse_retry_after_window",
    "resolve_backoff_window_s0_binary",
]
