"""Pure-stdlib bridge for the ``yield_gate_s0`` Blood S0 Canon Law 1 safety gate.

Provides binary discovery, JSON stdin/stdout IPC to the compiled ``yield_gate_s0``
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

DEFAULT_YIELD_THRESHOLD_MS = 2000
_GATED_ACTION_CLASSES = frozenset({"input", "hardware", "write"})
_BIN_NAME = "yield_gate_s0.exe" if os.name == "nt" else "yield_gate_s0"


def find_yield_gate_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate the compiled ``yield_gate_s0`` binary if installed or built locally."""
    if explicit_path is not None:
        candidate = Path(explicit_path)
        return candidate if candidate.is_file() else None

    env_path = os.environ.get("FRACTALPUS_YIELD_GATE_S0_BIN")
    if env_path:
        candidate = Path(env_path)
        if candidate.is_file():
            return candidate

    which_hit = shutil.which("yield_gate_s0")
    if which_hit:
        return Path(which_hit)

    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root / "fractalpus-native" / "yield_gate_s0" / "target" / "release" / _BIN_NAME,
        repo_root / "fractalpus-native" / "yield_gate_s0" / "target" / "debug" / _BIN_NAME,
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
        "human_input_age_ms": _parse_int_field(payload, "human_input_age_ms", -1),
        "yield_threshold_ms": _parse_int_field(payload, "yield_threshold_ms", DEFAULT_YIELD_THRESHOLD_MS),
        "emergency_stop": bool(payload.get("emergency_stop", False)),
        "tier_b_wall": bool(payload.get("tier_b_wall", False)),
        "auth_wall": bool(payload.get("auth_wall", False)),
        "payment_wall": bool(payload.get("payment_wall", False)),
        "mfa_wall": bool(payload.get("mfa_wall", False)),
        "lease_active": bool(payload.get("lease_active", False)),
        "action_class": str(payload.get("action_class", "")).strip().lower(),
    }


def _fail_safe_verdict(reason_code: str, *, backend: str = "stdlib_fallback") -> dict[str, Any]:
    return {
        "ok": False,
        "backend": backend,
        "verdict": "yield",
        "reason_codes": [reason_code],
        "allow": False,
        "human_input_age_ms": -1,
    }


def evaluate_yield_gate_stdlib(raw_input: dict[str, Any] | str | bytes) -> dict[str, Any]:
    """Deterministic pure-stdlib Canon Law 1 human-yield safety gate evaluator."""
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
    verdict = "allow"
    threshold = inp["yield_threshold_ms"] if inp["yield_threshold_ms"] > 0 else DEFAULT_YIELD_THRESHOLD_MS

    if inp["emergency_stop"]:
        verdict = "pause"
        reasons.append("EMERGENCY_STOP")
    if inp["payment_wall"]:
        verdict = "pause"
        reasons.append("PAYMENT_WALL")
    if inp["mfa_wall"]:
        verdict = "pause"
        reasons.append("MFA_WALL")
    if inp["auth_wall"]:
        verdict = "pause"
        reasons.append("AUTH_WALL")
    if inp["tier_b_wall"] or inp["action_class"] == "tier_b":
        verdict = "pause"
        reasons.append("TIER_B_WALL")
    if 0 <= inp["human_input_age_ms"] < threshold:
        if verdict != "pause":
            verdict = "yield"
        reasons.append("RECENT_HUMAN_INPUT")
    if not inp["lease_active"] and inp["action_class"] in _GATED_ACTION_CLASSES:
        if verdict == "allow":
            verdict = "yield"
        reasons.append("LEASE_INACTIVE")
    if not reasons:
        reasons.append("CLEAR")

    return {
        "ok": True,
        "backend": "stdlib_fallback",
        "verdict": verdict,
        "reason_codes": reasons,
        "allow": verdict == "allow",
        "human_input_age_ms": inp["human_input_age_ms"],
    }


def evaluate_yield_gate(
    raw_input: dict[str, Any] | str | bytes,
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Evaluate human-yield gate via native Blood binary if available, else stdlib fallback."""
    bin_path = find_yield_gate_binary(binary_path)
    if bin_path is None:
        return evaluate_yield_gate_stdlib(raw_input)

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
        return evaluate_yield_gate_stdlib(raw_input)

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return evaluate_yield_gate_stdlib(raw_input)
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError:
        return evaluate_yield_gate_stdlib(raw_input)
    if not isinstance(result, dict) or "verdict" not in result:
        return evaluate_yield_gate_stdlib(raw_input)
    return result


def run_human_yield_latency_proof(
    *,
    iterations: int = 20,
    binary_path: str | Path | None = None,
    force_stdlib: bool = False,
) -> dict[str, Any]:
    """Run the human-input-yield latency verification harness against this bridge."""
    from fractalpus.ghost_hands.human_yield_latency_proof import (
        measure_human_yield_latency,
    )

    if force_stdlib:
        report = measure_human_yield_latency(
            evaluate_yield_gate_stdlib,
            iterations=iterations,
            backend="stdlib_fallback",
            verification_mode="unit_verified",
        )
    else:
        bin_path = find_yield_gate_binary(binary_path)
        backend = "native_blood_s0" if bin_path is not None else "stdlib_fallback"
        verification_mode = "live_verified" if bin_path is not None else "unit_verified"
        report = measure_human_yield_latency(
            lambda raw: evaluate_yield_gate(raw, binary_path=binary_path),
            iterations=iterations,
            backend=backend,
            verification_mode=verification_mode,
        )
    return report.to_dict()


def run_yield_gate_failover_verification(
    *,
    binary_path: str | Path | None = None,
    latency_budget_ms: float = 50.0,
    interrupt_samples: int = 5,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Run deterministic failover and human-interrupt latency verification."""
    from fractalpus.ghost_hands.yield_bridge_failover_verifier import (
        verify_yield_gate_failover,
    )

    report = verify_yield_gate_failover(
        binary_path=binary_path,
        latency_budget_ms=latency_budget_ms,
        interrupt_samples=interrupt_samples,
        timeout_s=timeout_s,
    )
    return report.to_dict()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: reads JSON from stdin (or ``--health`` / ``--version``)."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("--version", "-V", "version"):
        sys.stdout.write("yield_gate_s0_bridge 0.1.0\n")
        return 0
    if args and args[0] in ("--health", "health"):
        bin_path = find_yield_gate_binary()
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
    verdict = evaluate_yield_gate(raw)
    sys.stdout.write(json.dumps(verdict) + "\n")
    return 0 if verdict.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
