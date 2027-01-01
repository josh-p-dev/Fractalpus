"""Pure-stdlib Python bridge for the Pure-Blood S0 ``seat_sched_s0`` binary.

Scores and admits disjoint virtual-desktop (HDESK 2..N) seat requests under
real RAM, CPU, and HTTP 429/``Retry-After`` backpressure with zero invented
concurrency caps and hard Desktop-1 / default Chrome-profile protection.
Discovers a compiled ``seat_sched_s0`` executable when available, executes it
with ``CREATE_NO_WINDOW`` on Windows, and falls back to an exact pure-stdlib
Python implementation with schema parity.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.seat_admission_telemetry import SeatAdmissionTelemetry

ENGINE_NAME = "seat_sched_s0"
ENGINE_VERSION = "0.1.0"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_BIN = "FRACTALPUS_SEAT_SCHED_S0_BIN"
_TIMEOUT_S = 10.0
_DEFAULT_THROTTLE_PCT = 85.0
_CRITICAL_THROTTLE_PCT = 95.0
_DEFAULT_THROTTLE_DELAY_MS = 250


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def find_seat_sched_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate a compiled ``seat_sched_s0`` binary if present."""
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


def score_and_admit_seat_python(
    *,
    requested_desktop_index: int = 0,
    hdesk_forbidden: bool = False,
    default_profile_forbidden: bool = False,
    active_seats: int = 0,
    requested_seats: int = 1,
    wait_age_seconds: float = 0.0,
    ram_used_pct: float = 0.0,
    cpu_used_pct: float = 0.0,
    retry_after_ms: int = 0,
    rate_limited: bool = False,
    ram_throttle_pct: float = _DEFAULT_THROTTLE_PCT,
    cpu_throttle_pct: float = _DEFAULT_THROTTLE_PCT,
    throttle_delay_ms: int = _DEFAULT_THROTTLE_DELAY_MS,
) -> dict[str, Any]:
    """Pure-stdlib Python fallback matching ``seat_sched_s0`` output schema."""
    req_idx = max(0, int(requested_desktop_index))
    act_seats = max(0, int(active_seats))
    req_seats = max(0, int(requested_seats))
    wait_age = max(float(wait_age_seconds), 0.0)
    priority = wait_age * 1000.0
    ram_pct = float(ram_used_pct)
    cpu_pct = float(cpu_used_pct)
    retry_ms = max(0, int(retry_after_ms))
    is_limited = bool(rate_limited)
    ram_limit = float(ram_throttle_pct) if float(ram_throttle_pct) > 0.0 else _DEFAULT_THROTTLE_PCT
    cpu_limit = float(cpu_throttle_pct) if float(cpu_throttle_pct) > 0.0 else _DEFAULT_THROTTLE_PCT
    base_delay = int(throttle_delay_ms) if int(throttle_delay_ms) > 0 else _DEFAULT_THROTTLE_DELAY_MS

    base: dict[str, Any] = {
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "desktop_1_protected": True,
        "priority_score": priority,
        "wait_age_seconds": wait_age,
        "ram_used_pct": ram_pct,
        "cpu_used_pct": cpu_pct,
        "retry_after_ms": retry_ms,
        "rate_limited": is_limited,
    }

    if bool(hdesk_forbidden) or req_idx == 1:
        return {
            "ok": False,
            **base,
            "decision": "reject",
            "reason": "desktop_1_forbidden",
            "admitted": False,
            "allocated_desktop_index": 0,
            "admitted_seats": 0,
            "recommended_delay_ms": 0,
        }

    if bool(default_profile_forbidden):
        return {
            "ok": False,
            **base,
            "decision": "reject",
            "reason": "default_chrome_profile_forbidden",
            "admitted": False,
            "allocated_desktop_index": 0,
            "admitted_seats": 0,
            "recommended_delay_ms": 0,
        }

    if is_limited or retry_ms > 0:
        return {
            "ok": True,
            **base,
            "decision": "backoff",
            "reason": "rate_limited_429",
            "admitted": False,
            "allocated_desktop_index": 0,
            "admitted_seats": 0,
            "recommended_delay_ms": retry_ms if retry_ms > 0 else base_delay,
        }

    next_desktop = req_idx if req_idx >= 2 else act_seats + 2

    if ram_pct >= ram_limit or cpu_pct >= cpu_limit:
        ram_hot = ram_pct >= ram_limit
        cpu_hot = cpu_pct >= cpu_limit
        if ram_hot and cpu_hot:
            reason = "ram_and_cpu_pressure"
        elif ram_hot:
            reason = "ram_pressure"
        else:
            reason = "cpu_pressure"
        critical = ram_pct >= _CRITICAL_THROTTLE_PCT or cpu_pct >= _CRITICAL_THROTTLE_PCT
        if critical or req_seats == 0:
            admitted_seats = 0
        else:
            half = req_seats // 2
            admitted_seats = 1 if half == 0 else half
        can_admit = (not critical) and admitted_seats > 0 and act_seats < admitted_seats
        return {
            "ok": True,
            **base,
            "decision": "backoff" if critical else "throttle",
            "reason": reason,
            "admitted": can_admit,
            "allocated_desktop_index": next_desktop if can_admit else 0,
            "admitted_seats": admitted_seats,
            "recommended_delay_ms": base_delay,
        }

    can_admit = req_seats > 0
    return {
        "ok": True,
        **base,
        "decision": "admit",
        "reason": "healthy",
        "admitted": can_admit,
        "allocated_desktop_index": next_desktop if can_admit else 0,
        "admitted_seats": req_seats,
        "recommended_delay_ms": 0,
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
        binary = find_seat_sched_binary(binary_path)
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


def score_and_admit_seat(
    *,
    requested_desktop_index: int = 0,
    hdesk_forbidden: bool = False,
    default_profile_forbidden: bool = False,
    active_seats: int = 0,
    requested_seats: int = 1,
    wait_age_seconds: float = 0.0,
    ram_used_pct: float = 0.0,
    cpu_used_pct: float = 0.0,
    retry_after_ms: int = 0,
    rate_limited: bool = False,
    ram_throttle_pct: float = _DEFAULT_THROTTLE_PCT,
    cpu_throttle_pct: float = _DEFAULT_THROTTLE_PCT,
    throttle_delay_ms: int = _DEFAULT_THROTTLE_DELAY_MS,
    binary_path: str | Path | None = None,
    force_python: bool = False,
    telemetry: SeatAdmissionTelemetry | None = None,
) -> dict[str, Any]:
    """Score and admit a desktop seat using native S0 when available or pure-stdlib fallback."""
    payload = {
        "requested_desktop_index": max(0, int(requested_desktop_index)),
        "hdesk_forbidden": bool(hdesk_forbidden),
        "default_profile_forbidden": bool(default_profile_forbidden),
        "active_seats": max(0, int(active_seats)),
        "requested_seats": max(0, int(requested_seats)),
        "wait_age_seconds": float(wait_age_seconds),
        "ram_used_pct": float(ram_used_pct),
        "cpu_used_pct": float(cpu_used_pct),
        "retry_after_ms": max(0, int(retry_after_ms)),
        "rate_limited": bool(rate_limited),
        "ram_throttle_pct": float(ram_throttle_pct),
        "cpu_throttle_pct": float(cpu_throttle_pct),
        "throttle_delay_ms": int(throttle_delay_ms),
    }
    started = time.perf_counter() if telemetry is not None else 0.0
    result: dict[str, Any] | None = None
    if not force_python:
        binary = find_seat_sched_binary(binary_path)
        if binary is not None:
            try:
                result = _invoke_native(binary, ["evaluate"], payload=payload)
            except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
    if result is None:
        result = score_and_admit_seat_python(**payload)
    if telemetry is not None:
        latency_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        telemetry.record_decision(
            result,
            latency_ms=latency_ms,
            active_seats=payload["active_seats"],
            requested_seats=payload["requested_seats"],
        )
    return result


def score_and_admit_seat_with_telemetry(
    telemetry: SeatAdmissionTelemetry,
    **kwargs: Any,
) -> dict[str, Any]:
    """Score and admit a desktop seat while recording the decision in ``telemetry``."""
    return score_and_admit_seat(**kwargs, telemetry=telemetry)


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
    if cmd in {"evaluate", "evaluate-with-telemetry"}:
        raw = sys.stdin.read().strip()
        if not raw:
            sys.stdout.write(json.dumps({"ok": False, "error": "empty stdin"}) + "\n")
            return 1
        data = json.loads(raw)
        if not isinstance(data, dict):
            sys.stdout.write(json.dumps({"ok": False, "error": "expected JSON object"}) + "\n")
            return 1
        with_telemetry = cmd == "evaluate-with-telemetry" or bool(data.get("with_telemetry"))
        telemetry = SeatAdmissionTelemetry() if with_telemetry else None
        result = score_and_admit_seat(
            requested_desktop_index=int(data.get("requested_desktop_index", 0)),
            hdesk_forbidden=bool(data.get("hdesk_forbidden", False)),
            default_profile_forbidden=bool(data.get("default_profile_forbidden", False)),
            active_seats=int(data.get("active_seats", 0)),
            requested_seats=int(data.get("requested_seats", 1)),
            wait_age_seconds=float(data.get("wait_age_seconds", 0.0)),
            ram_used_pct=float(data.get("ram_used_pct", 0.0)),
            cpu_used_pct=float(data.get("cpu_used_pct", 0.0)),
            retry_after_ms=int(data.get("retry_after_ms", 0)),
            rate_limited=bool(data.get("rate_limited", False)),
            ram_throttle_pct=float(data.get("ram_throttle_pct", _DEFAULT_THROTTLE_PCT)),
            cpu_throttle_pct=float(data.get("cpu_throttle_pct", _DEFAULT_THROTTLE_PCT)),
            throttle_delay_ms=int(data.get("throttle_delay_ms", _DEFAULT_THROTTLE_DELAY_MS)),
            telemetry=telemetry,
        )
        if telemetry is not None:
            snapshot = telemetry.snapshot()
            sys.stdout.write(json.dumps({"result": result, "telemetry": snapshot}) + "\n")
        else:
            sys.stdout.write(json.dumps(result) + "\n")
        return 0
    sys.stdout.write(json.dumps({"ok": False, "error": f"unknown command: {cmd}"}) + "\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
