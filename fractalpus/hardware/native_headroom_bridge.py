"""Pure-stdlib Python bridge for Pure-Blood S0 ``headroom_s0`` pressure gate.

Evaluates real observed RAM/CPU/latency/429/Retry-After pressure signals and
emits deterministic ``allow`` / ``throttle`` / ``defer`` receipts with zero
invented concurrency caps. Uses the compiled ``headroom_s0`` native binary when
available and falls back to a parity-equivalent pure-stdlib implementation.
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

_CREATE_NO_WINDOW: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
_PACKAGE_NAME = "headroom_s0"


def _zero_pressure() -> dict[str, float]:
    return {
        "ram_pressure": 0.0,
        "cpu_pressure": 0.0,
        "latency_pressure": 0.0,
        "rate_limit_pressure": 0.0,
        "max_pressure": 0.0,
    }


def _error_receipt(error: str, *, engine: str = "python_stdlib_fallback") -> dict[str, Any]:
    return {
        "ok": False,
        "engine": engine,
        "decision": "defer",
        "reason": "invalid_signal",
        "recommended_delay_ms": 0,
        "pressure": _zero_pressure(),
        "error": error,
    }


def _clamp_unit(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def _find_native_binary() -> str | None:
    env_bin = os.environ.get("HEADROOM_S0_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    on_path = shutil.which(_PACKAGE_NAME)
    if on_path:
        return on_path

    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root / "fractalpus-native" / _PACKAGE_NAME / "target" / "release" / _PACKAGE_NAME,
        repo_root / "fractalpus-native" / _PACKAGE_NAME / "target" / "release" / f"{_PACKAGE_NAME}.exe",
        repo_root / "fractalpus-native" / _PACKAGE_NAME / "bin" / _PACKAGE_NAME,
        repo_root / "fractalpus-native" / _PACKAGE_NAME / "bin" / f"{_PACKAGE_NAME}.exe",
    )
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def _parse_float_field(data: dict[str, Any], key: str) -> tuple[float | None, str | None]:
    if key not in data:
        return None, f"missing_{key}"
    raw = data[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, f"invalid_{key}"
    val = float(raw)
    if not math.isfinite(val):
        return None, "non_finite_numeric_field"
    return val, None


def evaluate_headroom_python(signals: dict[str, Any]) -> dict[str, Any]:
    """Pure-stdlib parity implementation of ``headroom_s0.evaluate_headroom``."""
    if not isinstance(signals, dict):
        return _error_receipt("malformed_json")

    ram_used_pct, err = _parse_float_field(signals, "ram_used_pct")
    if err or ram_used_pct is None:
        return _error_receipt(err or "invalid_ram_used_pct")

    cpu_used_pct, err = _parse_float_field(signals, "cpu_used_pct")
    if err or cpu_used_pct is None:
        return _error_receipt(err or "invalid_cpu_used_pct")

    latency_ms, err = _parse_float_field(signals, "latency_ms")
    if err or latency_ms is None:
        return _error_receipt(err or "invalid_latency_ms")

    retry_after_s, err = _parse_float_field(signals, "retry_after_s")
    if err or retry_after_s is None:
        return _error_receipt(err or "invalid_retry_after_s")

    rate_limit_raw = signals.get("rate_limit_429", False)
    if not isinstance(rate_limit_raw, bool):
        return _error_receipt("invalid_rate_limit_429")
    rate_limit_429 = rate_limit_raw

    if ram_used_pct < 0.0 or ram_used_pct > 100.0:
        return _error_receipt("invalid_ram_used_pct")
    if cpu_used_pct < 0.0 or cpu_used_pct > 100.0:
        return _error_receipt("invalid_cpu_used_pct")
    if latency_ms < 0.0:
        return _error_receipt("invalid_latency_ms")
    if retry_after_s < 0.0:
        return _error_receipt("invalid_retry_after_s")

    ram_p = _clamp_unit(ram_used_pct / 100.0)
    cpu_p = _clamp_unit(cpu_used_pct / 100.0)
    lat_p = _clamp_unit(latency_ms / 5000.0)
    rl_p = 1.0 if (rate_limit_429 or retry_after_s > 0.0) else 0.0
    max_p = max(ram_p, cpu_p, lat_p, rl_p)

    pressure = {
        "ram_pressure": ram_p,
        "cpu_pressure": cpu_p,
        "latency_pressure": lat_p,
        "rate_limit_pressure": rl_p,
        "max_pressure": max_p,
    }

    if rate_limit_429 or retry_after_s > 0.0:
        delay_ms = int(max(retry_after_s * 1000.0, 1000.0))
        return {
            "ok": True,
            "engine": "python_stdlib_fallback",
            "decision": "defer",
            "reason": "rate_limit_429_backoff",
            "recommended_delay_ms": delay_ms,
            "pressure": pressure,
            "error": "",
        }

    if ram_used_pct >= 92.0:
        return {
            "ok": True,
            "engine": "python_stdlib_fallback",
            "decision": "defer",
            "reason": "ram_critical_pressure",
            "recommended_delay_ms": 2000,
            "pressure": pressure,
            "error": "",
        }

    if cpu_used_pct >= 95.0:
        return {
            "ok": True,
            "engine": "python_stdlib_fallback",
            "decision": "defer",
            "reason": "cpu_saturated",
            "recommended_delay_ms": 1500,
            "pressure": pressure,
            "error": "",
        }

    if ram_used_pct >= 80.0:
        return {
            "ok": True,
            "engine": "python_stdlib_fallback",
            "decision": "throttle",
            "reason": "ram_elevated_pressure",
            "recommended_delay_ms": 500,
            "pressure": pressure,
            "error": "",
        }

    if cpu_used_pct >= 80.0:
        return {
            "ok": True,
            "engine": "python_stdlib_fallback",
            "decision": "throttle",
            "reason": "cpu_elevated_pressure",
            "recommended_delay_ms": 400,
            "pressure": pressure,
            "error": "",
        }

    if latency_ms >= 2000.0:
        return {
            "ok": True,
            "engine": "python_stdlib_fallback",
            "decision": "throttle",
            "reason": "latency_elevated",
            "recommended_delay_ms": 300,
            "pressure": pressure,
            "error": "",
        }

    return {
        "ok": True,
        "engine": "python_stdlib_fallback",
        "decision": "allow",
        "reason": "healthy_headroom",
        "recommended_delay_ms": 0,
        "pressure": pressure,
        "error": "",
    }


def health_check(*, prefer_native: bool = True) -> dict[str, Any]:
    """Return a structured health receipt for the headroom_s0 organ."""
    binary = _find_native_binary() if prefer_native else None
    if binary:
        try:
            proc = subprocess.run(
                [binary, "--health"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout.strip())
                if isinstance(parsed, dict) and parsed.get("ok") is True:
                    return parsed
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    return {
        "ok": True,
        "package": _PACKAGE_NAME,
        "engine": "python_stdlib_fallback",
        "unsafe_used": False,
        "crypto_std_used": False,
    }


def evaluate_headroom_json(raw_json: str, *, prefer_native: bool = True) -> dict[str, Any]:
    """Evaluate a raw JSON payload via native ``headroom_s0`` or stdlib fallback."""
    binary = _find_native_binary() if prefer_native else None
    if binary:
        try:
            proc = subprocess.run(
                [binary, "eval", raw_json],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
            if proc.stdout.strip():
                parsed = json.loads(proc.stdout.strip())
                if isinstance(parsed, dict):
                    return parsed
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    try:
        decoded = json.loads(raw_json)
    except json.JSONDecodeError:
        return _error_receipt("malformed_json")

    if not isinstance(decoded, dict):
        return _error_receipt("malformed_json")
    return evaluate_headroom_python(decoded)


def evaluate_headroom(signals: dict[str, Any], *, prefer_native: bool = True) -> dict[str, Any]:
    """Evaluate a signal dictionary via native ``headroom_s0`` or stdlib fallback."""
    try:
        payload = json.dumps(signals, allow_nan=True)
    except (TypeError, ValueError):
        return _error_receipt("malformed_json")
    return evaluate_headroom_json(payload, prefer_native=prefer_native)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``headroom_s0`` native bridge."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0].strip() in {"--health", "health", "--version"}:
        sys.stdout.write(json.dumps(health_check()) + "\n")
        return 0

    cmd = args[0].strip()
    if cmd in {"eval", "check"}:
        raw = args[1] if len(args) > 1 else sys.stdin.read()
        receipt = evaluate_headroom_json(raw)
        sys.stdout.write(json.dumps(receipt) + "\n")
        return 0 if receipt.get("ok") is True else 2

    sys.stdout.write(json.dumps(_error_receipt("unknown_command")) + "\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
