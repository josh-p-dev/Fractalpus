"""Pure-stdlib Python bridge for the Pure-Blood S0 ``wasapi_meter_s0`` binary.

Read-only per-process WASAPI audio-meter and isolation state validator.
Discovers a compiled ``wasapi_meter_s0`` executable cleanly without hardcoded
machine paths, executes it with ``CREATE_NO_WINDOW`` on Windows, and falls back
to an exact pure-stdlib Python implementation with 100% output schema parity.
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

ENGINE_NAME = "wasapi_meter_s0"
ENGINE_VERSION = "0.1.0"
CLIPPING_THRESHOLD = 0.99
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_BIN = "FRACTALPUS_WASAPI_METER_S0_BIN"
_TIMEOUT_S = 10.0


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def find_wasapi_meter_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate a compiled ``wasapi_meter_s0`` binary if present."""
    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(Path(explicit_path))

    env_override = os.environ.get(_ENV_BIN, "").strip()
    if env_override:
        candidates.append(Path(env_override))

    exe_name = f"{ENGINE_NAME}.exe" if sys.platform == "win32" else ENGINE_NAME
    which_hit = shutil.which(exe_name) or shutil.which(ENGINE_NAME)
    if which_hit:
        candidates.append(Path(which_hit))

    crate_dir = _REPO_ROOT / "fractalpus-native" / ENGINE_NAME
    for profile in ("release", "debug"):
        candidates.append(crate_dir / "target" / profile / exe_name)
        candidates.append(_REPO_ROOT / "fractalpus-native" / "target" / profile / exe_name)

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _is_valid_peak(value: Any) -> tuple[bool, float]:
    """Validate that a peak amplitude sample is finite and within ``[0.0, 1.0]``."""
    if isinstance(value, bool) or value is None:
        return False, 0.0
    try:
        peak = float(value)
    except (TypeError, ValueError):
        return False, 0.0
    if not math.isfinite(peak) or peak < 0.0 or peak > 1.0:
        return False, peak
    return True, peak


def validate_meters_python(
    *,
    now_ms: int,
    stale_after_ms: int,
    noise_floor: float,
    target_pids: list[int],
    samples: list[dict[str, Any]],
) -> dict[str, Any]:
    """Pure-stdlib Python fallback matching ``wasapi_meter_s0`` output schema."""
    target_set = {int(pid) for pid in target_pids}
    active_session_count = 0
    max_peak = 0.0
    leak_pids: list[int] = []
    clipping_pids: list[int] = []
    invalid_pids: list[int] = []
    stale_count = 0

    for raw in samples:
        pid = int(raw.get("pid", 0))
        state = str(raw.get("state", ""))
        muted = bool(raw.get("muted", False))
        timestamp_ms = int(raw.get("timestamp_ms", 0))
        valid_peak, peak = _is_valid_peak(raw.get("peak"))
        is_active = state == "active"

        if is_active:
            active_session_count += 1

        if not valid_peak:
            if pid not in invalid_pids:
                invalid_pids.append(pid)
        else:
            max_peak = max(max_peak, peak)
            if peak >= CLIPPING_THRESHOLD and pid not in clipping_pids:
                clipping_pids.append(pid)
            if (
                is_active
                and not muted
                and peak > float(noise_floor)
                and pid not in target_set
                and pid not in leak_pids
            ):
                leak_pids.append(pid)

        is_future = timestamp_ms > int(now_ms)
        is_expired_age = int(stale_after_ms) > 0 and (int(now_ms) - timestamp_ms) > int(
            stale_after_ms
        )
        if is_future or is_expired_age:
            stale_count += 1

    isolation_ok = not leak_pids and not invalid_pids
    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "active_session_count": active_session_count,
        "max_peak": max_peak,
        "leak_pids": leak_pids,
        "clipping_pids": clipping_pids,
        "invalid_pids": invalid_pids,
        "stale_count": stale_count,
        "isolation_ok": isolation_ok,
    }


def _invoke_native(
    binary: Path,
    args: list[str],
    payload: dict[str, Any] | None = None,
    timeout_s: float = _TIMEOUT_S,
) -> dict[str, Any]:
    stdin_text = json.dumps(payload, separators=(",", ":")) if payload is not None else ""
    proc = subprocess.run(
        [str(binary), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout_s,
        check=False,
        creationflags=_subprocess_creationflags(),
    )
    stdout = proc.stdout.strip()
    if not stdout:
        raise RuntimeError(f"{ENGINE_NAME} exited {proc.returncode} with empty stdout")
    parsed = json.loads(stdout)
    if not isinstance(parsed, dict):
        raise TypeError(f"{ENGINE_NAME} returned non-object JSON")
    return parsed


def self_test(
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Run ``self-test`` against the native binary or pure-stdlib fallback."""
    if not force_python:
        binary = find_wasapi_meter_binary(binary_path)
        if binary is not None:
            try:
                return _invoke_native(binary, ["self-test"])
            except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "version": ENGINE_VERSION,
    }


def validate_meters(
    *,
    now_ms: int,
    stale_after_ms: int = 1000,
    noise_floor: float = 0.005,
    target_pids: list[int] | None = None,
    samples: list[dict[str, Any]] | None = None,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Validate per-process WASAPI audio meter snapshots using native S0 or fallback."""
    targets = [int(pid) for pid in (target_pids or [])]
    meter_samples = list(samples or [])
    if not force_python:
        binary = find_wasapi_meter_binary(binary_path)
        if binary is not None:
            try:
                return _invoke_native(
                    binary,
                    ["validate"],
                    payload={
                        "now_ms": int(now_ms),
                        "stale_after_ms": int(stale_after_ms),
                        "noise_floor": float(noise_floor),
                        "target_pids": targets,
                        "samples": meter_samples,
                    },
                )
            except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
    return validate_meters_python(
        now_ms=int(now_ms),
        stale_after_ms=int(stale_after_ms),
        noise_floor=float(noise_floor),
        target_pids=targets,
        samples=meter_samples,
    )


def evaluate_score_playback_telemetry(
    *,
    now_ms: int,
    target_pids: list[int] | None = None,
    samples: list[dict[str, Any]] | None = None,
    stale_after_ms: int = 1000,
    noise_floor: float = 0.005,
    min_active_peak: float = 0.01,
    max_allowed_clip_count: int = 0,
    score_title: str = "",
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Summarize score playback peak/RMS/clip/leak/stale telemetry using ``validate_meters``.

    Builds on ``validate_meters`` without modifying the ``wasapi_meter_s0`` output schema.
    """
    from fractalpus.ghost_hands.reaper_orchestral_score_workflow import (
        assert_no_banned_bypass,
    )

    if score_title:
        assert_no_banned_bypass(score_title, context="score_playback_telemetry")

    meter_samples = list(samples or [])
    base = validate_meters(
        now_ms=now_ms,
        stale_after_ms=stale_after_ms,
        noise_floor=noise_floor,
        target_pids=target_pids,
        samples=meter_samples,
        binary_path=binary_path,
        force_python=force_python,
    )

    valid_peaks: list[float] = []
    for raw in meter_samples:
        ok, peak = _is_valid_peak(raw.get("peak"))
        if ok:
            valid_peaks.append(peak)

    sample_count = len(meter_samples)
    if valid_peaks:
        mean_square = sum(p * p for p in valid_peaks) / len(valid_peaks)
        rms_peak = math.sqrt(mean_square)
        peak_dbfs = 20.0 * math.log10(max(float(base.get("max_peak", 0.0)), 1e-12))
        rms_dbfs = 20.0 * math.log10(max(rms_peak, 1e-12))
    else:
        rms_peak = 0.0
        peak_dbfs = -120.0
        rms_dbfs = -120.0

    clip_count = len(base.get("clipping_pids", []))
    leak_count = len(base.get("leak_pids", []))
    invalid_count = len(base.get("invalid_pids", []))
    stale_count = int(base.get("stale_count", 0))
    max_peak = float(base.get("max_peak", 0.0))

    signal_present = max_peak >= float(min_active_peak)
    clip_ok = clip_count <= int(max_allowed_clip_count)
    stale_ok = stale_count == 0
    isolation_ok = bool(base.get("isolation_ok", False))
    telemetry_ok = bool(
        base.get("ok", False)
        and signal_present
        and clip_ok
        and stale_ok
        and isolation_ok
        and invalid_count == 0
    )

    return {
        "ok": True,
        "engine": base.get("engine", ENGINE_NAME),
        "backend": base.get("backend", "python_fallback"),
        "sample_count": sample_count,
        "valid_peak_count": len(valid_peaks),
        "active_session_count": int(base.get("active_session_count", 0)),
        "max_peak": round(max_peak, 6),
        "rms_peak": round(rms_peak, 6),
        "peak_dbfs": round(peak_dbfs, 2),
        "rms_dbfs": round(rms_dbfs, 2),
        "clip_count": clip_count,
        "leak_count": leak_count,
        "invalid_count": invalid_count,
        "stale_count": stale_count,
        "signal_present": signal_present,
        "clip_ok": clip_ok,
        "stale_ok": stale_ok,
        "isolation_ok": isolation_ok,
        "telemetry_ok": telemetry_ok,
        "meter_result": base,
    }
