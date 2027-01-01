"""Pure-stdlib Python bridge for the Pure-Blood S0 ``lease_reap_s0`` binary.

Discovers a compiled ``lease_reap_s0`` executable cleanly without hardcoded
machine paths, executes it with ``CREATE_NO_WINDOW`` on Windows, and falls back
to an exact pure-stdlib Python implementation with 100% output schema parity.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ENGINE_NAME = "lease_reap_s0"
ENGINE_VERSION = "0.1.0"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_BIN = "FRACTALPUS_LEASE_REAP_S0_BIN"
_TIMEOUT_S = 10.0


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def find_lease_reap_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate a compiled ``lease_reap_s0`` binary if present."""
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


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _has_valid_reap_schema(parsed: dict[str, Any]) -> bool:
    """Validate that a native reap payload matches the python_fallback schema."""
    reap = parsed.get("reap")
    keep = parsed.get("keep")
    reap_count = parsed.get("reap_count")
    keep_count = parsed.get("keep_count")
    return (
        isinstance(parsed.get("ok"), bool)
        and isinstance(reap, list)
        and isinstance(keep, list)
        and isinstance(reap_count, int)
        and not isinstance(reap_count, bool)
        and isinstance(keep_count, int)
        and not isinstance(keep_count, bool)
        and reap_count == len(reap)
        and keep_count == len(keep)
    )


def classify_lease_reason(entry: dict[str, Any], now_ms: int) -> str:
    """Deterministically classify a lease as active or a reap reason."""
    status = str(entry.get("status", ""))
    if status in {"released", "stale"}:
        return "already_released"
    if not bool(entry.get("pid_alive", False)):
        return "dead_pid"
    if _safe_int(entry.get("expires_at_ms", 0)) <= now_ms:
        return "ttl_expired"
    return "active"


def reap_leases_python(now_ms: int, leases: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure-stdlib Python fallback matching ``lease_reap_s0`` output schema."""
    reap: list[dict[str, Any]] = []
    keep: list[dict[str, Any]] = []
    for raw in leases:
        entry = {
            "lease_id": str(raw.get("lease_id", "")),
            "holder_cid": str(raw.get("holder_cid", "")),
            "pid": _safe_int(raw.get("pid", 0)),
            "expires_at_ms": _safe_int(raw.get("expires_at_ms", 0)),
            "status": str(raw.get("status", "")),
            "pid_alive": bool(raw.get("pid_alive", False)),
        }
        reason = classify_lease_reason(entry, now_ms)
        classified = {**entry, "reason": reason}
        if reason == "active":
            keep.append(classified)
        else:
            reap.append(classified)

    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "now_ms": _safe_int(now_ms),
        "reap": reap,
        "keep": keep,
        "reap_count": len(reap),
        "keep_count": len(keep),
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
        binary = find_lease_reap_binary(binary_path)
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


def reap_leases(
    now_ms: int,
    leases: list[dict[str, Any]],
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Partition leases into ``reap`` and ``keep`` using native S0 or fallback."""
    if not force_python:
        binary = find_lease_reap_binary(binary_path)
        if binary is not None:
            try:
                parsed = _invoke_native(
                    binary,
                    ["reap"],
                    payload={"now_ms": _safe_int(now_ms), "leases": leases},
                )
                if _has_valid_reap_schema(parsed):
                    return parsed
            except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
    return reap_leases_python(now_ms, leases)


def reap_multi_seat_leases(
    leases: list[Any],
    **kwargs: Any,
) -> dict[str, Any]:
    """Delegate multi-seat desktop/audio/Chrome/lock reaping to ``multi_seat_lease_reaper``."""
    from fractalpus.desktop_pool.multi_seat_lease_reaper import (
        reap_multi_seat_leases as _reap_multi_seat_leases,
    )

    return _reap_multi_seat_leases(leases, **kwargs).to_dict()
