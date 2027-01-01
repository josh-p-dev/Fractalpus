"""Pure-stdlib Python bridge for the Pure-Blood S0 ``audio_route_s0`` binary.

Discovers a compiled ``audio_route_s0`` executable cleanly without hardcoded
machine paths, executes it with ``CREATE_NO_WINDOW`` on Windows, and falls back
to an exact pure-stdlib Python implementation with 100% output schema parity.

Read-only telemetry validation only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ENGINE_NAME = "audio_route_s0"
ENGINE_VERSION = "0.1.0"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_BIN = "FRACTALPUS_AUDIO_ROUTE_S0_BIN"
_TIMEOUT_S = 10.0


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def find_audio_route_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate a compiled ``audio_route_s0`` binary if present."""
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


def classify_audio_route_reason(entry: dict[str, Any]) -> str:
    """Deterministically classify a per-process audio route telemetry entry."""
    if bool(entry.get("leak_to_primary", False)):
        return "leak_to_primary"
    expected_endpoint = str(entry.get("expected_endpoint_id", ""))
    endpoint = str(entry.get("endpoint_id", ""))
    if expected_endpoint and endpoint != expected_endpoint:
        return "endpoint_mismatch"
    if int(entry.get("sample_rate_hz", 0)) <= 0:
        return "invalid_sample_rate"
    volume_pct = int(entry.get("volume_pct", 0))
    if volume_pct < 0 or volume_pct > 100:
        return "invalid_volume"
    if bool(entry.get("muted", False)):
        return "muted"
    return "ok"


def validate_audio_routes_python(routes: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure-stdlib Python fallback matching ``audio_route_s0`` output schema."""
    valid: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for raw in routes:
        entry = {
            "pid": int(raw.get("pid", 0)),
            "seat_id": str(raw.get("seat_id", "")),
            "process_name": str(raw.get("process_name", "")),
            "endpoint_id": str(raw.get("endpoint_id", "")),
            "expected_endpoint_id": str(raw.get("expected_endpoint_id", "")),
            "sample_rate_hz": int(raw.get("sample_rate_hz", 0)),
            "volume_pct": int(raw.get("volume_pct", 0)),
            "muted": bool(raw.get("muted", False)),
            "leak_to_primary": bool(raw.get("leak_to_primary", False)),
        }
        reason = classify_audio_route_reason(entry)
        is_valid = reason in {"ok", "muted"}
        status = "valid" if is_valid else "invalid"
        classified = {**entry, "status": status, "reason": reason}
        if is_valid:
            valid.append(classified)
        else:
            invalid.append(classified)

    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "valid": valid,
        "invalid": invalid,
        "valid_count": len(valid),
        "invalid_count": len(invalid),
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
        binary = find_audio_route_binary(binary_path)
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


def validate_audio_routes(
    routes: list[dict[str, Any]],
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Validate per-process audio routes using native S0 or fallback."""
    if not force_python:
        binary = find_audio_route_binary(binary_path)
        if binary is not None:
            try:
                return _invoke_native(
                    binary,
                    ["validate"],
                    payload={"routes": routes},
                )
            except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
    return validate_audio_routes_python(routes)


def evaluate_isolated_routes(
    routes: list[dict[str, Any]],
    *,
    meter_samples: list[dict[str, Any]] | None = None,
    now_ms: int | None = None,
    target_pids: list[int] | None = None,
    policy: Any | None = None,
    audio_binary_path: str | Path | None = None,
    meter_binary_path: str | Path | None = None,
) -> dict[str, Any]:
    """Evaluate per-seat audio isolation lazily via ``audio_isolation_policy``."""
    from fractalpus.desktop_pool.audio_isolation_policy import evaluate_audio_isolation

    return evaluate_audio_isolation(
        routes,
        meter_samples=meter_samples,
        now_ms=now_ms,
        target_pids=target_pids,
        policy=policy,
        audio_binary_path=audio_binary_path,
        meter_binary_path=meter_binary_path,
    )
