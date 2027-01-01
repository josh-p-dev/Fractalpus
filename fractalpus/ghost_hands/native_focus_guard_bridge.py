"""Pure-stdlib bridge for the ``focus_guard_s0`` Blood S0 zero-focus-steal checker.

Provides binary discovery, JSON stdin/stdout IPC to the compiled ``focus_guard_s0``
binary when present, and a deterministic pure-stdlib fallback with identical
contract and parity when the native binary is unavailable.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_COOLDOWN_MS = 2000
_BIN_NAME = "focus_guard_s0.exe" if os.name == "nt" else "focus_guard_s0"


def find_focus_guard_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate the compiled ``focus_guard_s0`` binary if installed or built locally."""
    if explicit_path is not None:
        candidate = Path(explicit_path)
        return candidate if candidate.is_file() else None

    env_path = os.environ.get("FRACTALPUS_FOCUS_GUARD_S0_BIN")
    if env_path:
        candidate = Path(env_path)
        if candidate.is_file():
            return candidate

    which_hit = shutil.which("focus_guard_s0")
    if which_hit:
        return Path(which_hit)

    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root / "fractalpus-native" / "focus_guard_s0" / "target" / "release" / _BIN_NAME,
        repo_root / "fractalpus-native" / "focus_guard_s0" / "target" / "debug" / _BIN_NAME,
        repo_root / "fractalpus-native" / "target" / "release" / _BIN_NAME,
        repo_root / "fractalpus-native" / "target" / "debug" / _BIN_NAME,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _parse_int_field(payload: dict[str, Any], key: str, default: int) -> int:
    val = payload.get(key, default)
    if isinstance(val, bool):
        raise TypeError(f"Boolean is not a valid integer for {key}")
    return int(val)


def _normalize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "foreground_hwnd": _parse_int_field(payload, "foreground_hwnd", 0),
        "human_desktop_id": str(payload.get("human_desktop_id", "")),
        "lease_owner": str(payload.get("lease_owner", "")),
        "lease_desktop_id": str(payload.get("lease_desktop_id", "")),
        "lease_expires_at_ms": _parse_int_field(payload, "lease_expires_at_ms", 0),
        "last_human_input_ms": _parse_int_field(payload, "last_human_input_ms", -1),
        "seat_id": str(payload.get("seat_id", "")),
        "desktop_id": str(payload.get("desktop_id", "")),
        "target_hwnd": _parse_int_field(payload, "target_hwnd", 0),
        "requires_focus": bool(payload.get("requires_focus", False)),
        "requested_at_ms": _parse_int_field(payload, "requested_at_ms", 0),
        "cooldown_ms": _parse_int_field(payload, "cooldown_ms", DEFAULT_COOLDOWN_MS),
    }


def _fail_safe_verdict(reason_code: str, *, backend: str = "stdlib_fallback") -> dict[str, Any]:
    return {
        "ok": False,
        "backend": backend,
        "decision": "block_expired_input",
        "reason_code": reason_code,
        "allow": False,
        "reason_codes": [reason_code],
    }


def evaluate_focus_guard_stdlib(raw_input: dict[str, Any] | str | bytes) -> dict[str, Any]:
    """Deterministic pure-stdlib zero-focus-steal & human-input lease conflict checker."""
    if isinstance(raw_input, (str, bytes)):
        text = raw_input.decode("utf-8", errors="replace") if isinstance(raw_input, bytes) else raw_input
        if not text.strip():
            return _fail_safe_verdict("EMPTY_INPUT")
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            return _fail_safe_verdict("MALFORMED_INPUT")
        if not isinstance(decoded, dict):
            return _fail_safe_verdict("MALFORMED_INPUT")
        payload = decoded
    elif isinstance(raw_input, dict):
        payload = raw_input
    else:
        return _fail_safe_verdict("MALFORMED_INPUT")

    try:
        inp = _normalize_payload(payload)
    except (TypeError, ValueError):
        return _fail_safe_verdict("MALFORMED_INPUT")

    reasons: list[str] = []
    decision = "allow"
    cooldown = inp["cooldown_ms"] if inp["cooldown_ms"] > 0 else DEFAULT_COOLDOWN_MS

    if inp["requested_at_ms"] < 0:
        decision = "block_expired_input"
        reasons.append("INVALID_TIMESTAMP")
    else:
        if inp["last_human_input_ms"] >= 0:
            age_ms = inp["requested_at_ms"] - inp["last_human_input_ms"]
            if 0 <= age_ms < cooldown:
                decision = "yield_human"
                reasons.append("RECENT_HUMAN_INPUT")

        if decision == "allow" and inp["lease_owner"]:
            if inp["lease_expires_at_ms"] > 0 and inp["requested_at_ms"] >= inp["lease_expires_at_ms"]:
                decision = "block_expired_input"
                reasons.append("LEASE_EXPIRED")
            elif inp["lease_owner"] != inp["seat_id"]:
                decision = "block_lease_conflict"
                reasons.append("LEASE_CONFLICT")

        if (
            decision == "allow"
            and inp["lease_desktop_id"]
            and inp["desktop_id"]
            and inp["lease_desktop_id"] != inp["desktop_id"]
        ):
            decision = "block_lease_conflict"
            reasons.append("DESKTOP_ISOLATION_MISMATCH")

        if (
            decision == "allow"
            and inp["foreground_hwnd"] > 0
            and inp["target_hwnd"] == inp["foreground_hwnd"]
            and inp["requires_focus"]
        ):
            decision = "block_focus_steal"
            reasons.append("TARGET_IS_FOREGROUND_HWND")

        if (
            decision == "allow"
            and inp["requires_focus"]
            and inp["human_desktop_id"]
            and inp["desktop_id"] == inp["human_desktop_id"]
        ):
            decision = "block_focus_steal"
            reasons.append("FOCUS_ON_HUMAN_DESKTOP")

    if not reasons:
        reasons.append("CLEAR")

    return {
        "ok": True,
        "backend": "stdlib_fallback",
        "decision": decision,
        "reason_code": reasons[0],
        "allow": decision == "allow",
        "reason_codes": reasons,
    }


def evaluate_focus_guard(
    raw_input: dict[str, Any] | str | bytes,
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Evaluate focus guard via native Blood binary if available, else stdlib fallback."""
    bin_path = find_focus_guard_binary(binary_path)
    if bin_path is None:
        return evaluate_focus_guard_stdlib(raw_input)

    if isinstance(raw_input, dict):
        try:
            stdin_text = json.dumps(_normalize_payload(raw_input))
        except (TypeError, ValueError):
            return _fail_safe_verdict("MALFORMED_INPUT", backend="native_blood_s0")
    elif isinstance(raw_input, bytes):
        stdin_text = raw_input.decode("utf-8", errors="replace")
    elif isinstance(raw_input, str):
        stdin_text = raw_input
    else:
        return _fail_safe_verdict("MALFORMED_INPUT", backend="native_blood_s0")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [str(bin_path), "eval"],
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            check=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return evaluate_focus_guard_stdlib(raw_input)

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return evaluate_focus_guard_stdlib(raw_input)
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError:
        return evaluate_focus_guard_stdlib(raw_input)
    if not isinstance(result, dict) or "decision" not in result:
        return evaluate_focus_guard_stdlib(raw_input)
    return result


def run_zero_focus_steal_proof(**kwargs: Any) -> Any:
    """Run the zero-focus-steal fault-injection proof harness against ``evaluate_focus_guard``."""
    from fractalpus.ghost_hands.zero_focus_steal_proof import (
        run_zero_focus_steal_proof as _run_proof,
    )

    kwargs.setdefault("evaluator", evaluate_focus_guard)
    return _run_proof(**kwargs)


def verify_focus_guard_parity(raw_input: Any, **kwargs: Any) -> Any:
    """Run the read-only focus-guard bridge parity and focus-theft fail-closed verifier."""
    from fractalpus.ghost_hands.focus_bridge_parity_verifier import (
        verify_focus_bridge_parity as _verify_parity,
    )

    return _verify_parity(raw_input, **kwargs)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: reads JSON from stdin (or ``--health`` / ``--version``)."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("--version", "-V", "version"):
        sys.stdout.write("focus_guard_s0_bridge 0.1.0\n")
        return 0
    if args and args[0] in ("--health", "health"):
        bin_path = find_focus_guard_binary()
        sys.stdout.write(
            json.dumps(
                {
                    "ok": True,
                    "backend": "native_blood_s0" if bin_path else "stdlib_fallback",
                    "binary_found": bin_path is not None,
                }
            )
            + "\n"
        )
        return 0

    raw = sys.stdin.read()
    verdict = evaluate_focus_guard(raw)
    sys.stdout.write(json.dumps(verdict) + "\n")
    return 0 if verdict.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
