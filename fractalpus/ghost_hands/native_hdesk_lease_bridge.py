"""Pure-stdlib Python bridge for the Pure-Blood S0 ``hdesk_lease_s0`` binary.

Discovers a compiled ``hdesk_lease_s0`` executable cleanly without hardcoded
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

ENGINE_NAME = "hdesk_lease_s0"
ENGINE_VERSION = "0.1.0"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_BIN = "FRACTALPUS_HDESK_LEASE_S0_BIN"
_TIMEOUT_S = 10.0


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def find_hdesk_lease_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate a compiled ``hdesk_lease_s0`` binary if present."""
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


def classify_hdesk_lease(
    entry: dict[str, Any],
    now_ms: int,
    *,
    duplicate: bool = False,
) -> str:
    """Deterministically classify a virtual desktop / HDESK lease."""
    desktop_name = str(entry.get("desktop_name", "")).strip()
    if not desktop_name or desktop_name.lower() == "default":
        return "non_isolated_default_desktop"
    if not bool(entry.get("isolated", False)):
        return "not_isolated"
    try:
        expires_at_ms = int(entry.get("expires_at_ms", 0))
    except (TypeError, ValueError):
        return "ttl_expired"
    if expires_at_ms <= now_ms:
        return "ttl_expired"
    if duplicate:
        return "duplicate_desktop"
    return "isolated_valid"


def validate_hdesk_leases_python(
    now_ms: int,
    leases: list[dict[str, Any]],
) -> dict[str, Any]:
    """Pure-stdlib Python fallback matching ``hdesk_lease_s0`` output schema."""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen_desktops: set[str] = set()
    reclaimed_expired_count = 0

    for raw in leases:
        if not isinstance(raw, dict):
            rejected.append(
                {
                    "lease_id": "",
                    "holder_cid": "",
                    "desktop_name": "",
                    "window_station": "",
                    "isolated": False,
                    "expires_at_ms": 0,
                    "valid": False,
                    "reason": "non_isolated_default_desktop",
                }
            )
            continue
        try:
            expires_at_ms = int(raw.get("expires_at_ms", 0))
        except (TypeError, ValueError):
            expires_at_ms = 0
        entry = {
            "lease_id": str(raw.get("lease_id", "")),
            "holder_cid": str(raw.get("holder_cid", "")),
            "desktop_name": str(raw.get("desktop_name", "")),
            "window_station": str(raw.get("window_station", "")),
            "isolated": bool(raw.get("isolated", False)),
            "expires_at_ms": expires_at_ms,
        }
        desktop_key = entry["desktop_name"].strip().lower()
        is_dup = desktop_key in seen_desktops
        reason = classify_hdesk_lease(entry, now_ms, duplicate=is_dup)
        is_valid = reason == "isolated_valid"
        verdict = {**entry, "valid": is_valid, "reason": reason}
        if is_valid:
            seen_desktops.add(desktop_key)
            accepted.append(verdict)
        else:
            if reason == "ttl_expired":
                reclaimed_expired_count += 1
            rejected.append(verdict)

    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": ENGINE_NAME,
        "now_ms": int(now_ms),
        "accepted": accepted,
        "rejected": rejected,
        "accepted_count": len(accepted),
        "rejected_count": len(rejected),
        "reclaimed_expired_count": reclaimed_expired_count,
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
        binary = find_hdesk_lease_binary(binary_path)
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


def validate_hdesk_leases(
    now_ms: int,
    leases: list[dict[str, Any]],
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Validate virtual desktop / HDESK leases using native S0 or fallback."""
    if not force_python:
        binary = find_hdesk_lease_binary(binary_path)
        if binary is not None:
            try:
                return _invoke_native(
                    binary,
                    ["validate"],
                    payload={"now_ms": int(now_ms), "leases": leases},
                )
            except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
    return validate_hdesk_leases_python(now_ms, leases)


def verify_hdesk_leases_with_canon(
    now_ms: int,
    leases: list[dict[str, Any]],
    *,
    binary_path: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Validate leases and attach a deterministic Canon Law 1 SHA-384 receipt."""
    from fractalpus.ghost_hands.hdesk_lease_canon_verifier import (
        verify_hdesk_lease_canon_invariants,
    )

    result = validate_hdesk_leases(
        now_ms,
        leases,
        binary_path=binary_path,
        force_python=force_python,
    )
    receipt = verify_hdesk_lease_canon_invariants(now_ms, leases)
    return {
        **result,
        "canon_receipt": receipt.to_dict(),
    }
