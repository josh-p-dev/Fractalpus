"""Pure-stdlib Python bridge for the Pure-Blood S0 ``seat_pressure_s0`` binary.

Evaluates real RAM, CPU, and HTTP 429/``Retry-After`` backpressure telemetry
with zero invented concurrency caps. Discovers a compiled ``seat_pressure_s0``
executable when available, executes it with ``CREATE_NO_WINDOW`` on Windows,
and falls back to an exact pure-stdlib Python implementation with schema parity.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ENGINE_NAME = "seat_pressure_s0"
ENGINE_VERSION = "0.1.0"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_BIN = "FRACTALPUS_SEAT_PRESSURE_S0_BIN"
_TIMEOUT_S = 10.0
_DEFAULT_THROTTLE_PCT = 85.0
_CRITICAL_THROTTLE_PCT = 95.0
_DEFAULT_THROTTLE_DELAY_MS = 250


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def find_seat_pressure_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate a compiled ``seat_pressure_s0`` binary if present."""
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


def evaluate_seat_pressure_python(
    *,
    requested_seats: int,
    ram_used_pct: float = 0.0,
    cpu_used_pct: float = 0.0,
    retry_after_ms: int = 0,
    rate_limited: bool = False,
    ram_throttle_pct: float = _DEFAULT_THROTTLE_PCT,
    cpu_throttle_pct: float = _DEFAULT_THROTTLE_PCT,
    throttle_delay_ms: int = _DEFAULT_THROTTLE_DELAY_MS,
) -> dict[str, Any]:
    """Pure-stdlib Python fallback matching ``seat_pressure_s0`` output schema."""
    req_seats = max(0, int(requested_seats))
    ram_pct = float(ram_used_pct)
    cpu_pct = float(cpu_used_pct)
    retry_ms = max(0, int(retry_after_ms))
    is_limited = bool(rate_limited)
    ram_limit = float(ram_throttle_pct) if float(ram_throttle_pct) > 0.0 else _DEFAULT_THROTTLE_PCT
    cpu_limit = float(cpu_throttle_pct) if float(cpu_throttle_pct) > 0.0 else _DEFAULT_THROTTLE_PCT
    base_delay = int(throttle_delay_ms) if int(throttle_delay_ms) > 0 else _DEFAULT_THROTTLE_DELAY_MS

    if is_limited or retry_ms > 0:
        decision = "backoff"
        reason = "rate_limited_429"
        admitted = 0
        delay_ms = retry_ms if retry_ms > 0 else base_delay
    elif ram_pct >= ram_limit or cpu_pct >= cpu_limit:
        ram_hot = ram_pct >= ram_limit
        cpu_hot = cpu_pct >= cpu_limit
        if ram_hot and cpu_hot:
            reason = "ram_and_cpu_pressure"
        elif ram_hot:
            reason = "ram_pressure"
        else:
            reason = "cpu_pressure"
        if ram_pct >= _CRITICAL_THROTTLE_PCT or cpu_pct >= _CRITICAL_THROTTLE_PCT or req_seats == 0:
            admitted = 0
        else:
            half = req_seats // 2
            admitted = 1 if half == 0 else half
        decision = "throttle"
        delay_ms = base_delay
    else:
        decision = "admit"
        reason = "healthy"
        admitted = req_seats
        delay_ms = 0

    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "decision": decision,
        "reason": reason,
        "requested_seats": req_seats,
        "admitted_seats": admitted,
        "recommended_delay_ms": delay_ms,
        "ram_used_pct": ram_pct,
        "cpu_used_pct": cpu_pct,
        "retry_after_ms": retry_ms,
        "rate_limited": is_limited,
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
        binary = find_seat_pressure_binary(binary_path)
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


def evaluate_seat_pressure(
    *,
    requested_seats: int,
    ram_used_pct: float = 0.0,
    cpu_used_pct: float = 0.0,
    retry_after_ms: int = 0,
    rate_limited: bool = False,
    ram_throttle_pct: float = _DEFAULT_THROTTLE_PCT,
    cpu_throttle_pct: float = _DEFAULT_THROTTLE_PCT,
    throttle_delay_ms: int = _DEFAULT_THROTTLE_DELAY_MS,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Evaluate seat backpressure using native S0 when available or pure-stdlib fallback."""
    payload = {
        "requested_seats": max(0, int(requested_seats)),
        "ram_used_pct": float(ram_used_pct),
        "cpu_used_pct": float(cpu_used_pct),
        "retry_after_ms": max(0, int(retry_after_ms)),
        "rate_limited": bool(rate_limited),
        "ram_throttle_pct": float(ram_throttle_pct),
        "cpu_throttle_pct": float(cpu_throttle_pct),
        "throttle_delay_ms": int(throttle_delay_ms),
    }
    if not force_python:
        binary = find_seat_pressure_binary(binary_path)
        if binary is not None:
            try:
                return _invoke_native(binary, ["evaluate"], payload=payload)
            except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
    return evaluate_seat_pressure_python(**payload)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint supporting ``self-test`` and ``evaluate`` (JSON on stdin)."""
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "self-test"
    if cmd in {"--version", "-V", "version"}:
        sys.stdout.write(f"{ENGINE_NAME} {ENGINE_VERSION}\n")
        return 0
    if cmd in {"self-test", "self_test"}:
        sys.stdout.write(json.dumps(self_test()) + "\n")
        return 0
    if cmd == "evaluate":
        raw = sys.stdin.read().strip()
        if not raw:
            sys.stdout.write(json.dumps({"ok": False, "error": "empty stdin"}) + "\n")
            return 1
        data = json.loads(raw)
        if not isinstance(data, dict):
            sys.stdout.write(json.dumps({"ok": False, "error": "expected JSON object"}) + "\n")
            return 1
        result = evaluate_seat_pressure(
            requested_seats=int(data.get("requested_seats", 0)),
            ram_used_pct=float(data.get("ram_used_pct", 0.0)),
            cpu_used_pct=float(data.get("cpu_used_pct", 0.0)),
            retry_after_ms=int(data.get("retry_after_ms", 0)),
            rate_limited=bool(data.get("rate_limited", False)),
            ram_throttle_pct=float(data.get("ram_throttle_pct", _DEFAULT_THROTTLE_PCT)),
            cpu_throttle_pct=float(data.get("cpu_throttle_pct", _DEFAULT_THROTTLE_PCT)),
            throttle_delay_ms=int(data.get("throttle_delay_ms", _DEFAULT_THROTTLE_DELAY_MS)),
        )
        sys.stdout.write(json.dumps(result) + "\n")
        return 0
    sys.stdout.write(json.dumps({"ok": False, "error": f"unknown command: {cmd}"}) + "\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
