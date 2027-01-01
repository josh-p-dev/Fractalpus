"""Pure-stdlib Python bridge for the `plan_seal_s0` Blood S0 crate.

Validates plan-council seal hashes, quorum counts, independent verifier presence,
and skeptic verdicts. Invokes the compiled native `plan_seal_s0` binary when
available and falls back gracefully to an identical pure-stdlib implementation.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_CRATE_NAME = "plan_seal_s0"
_VALID_SKEPTIC_VERDICTS = frozenset({"PASS", "APPROVED", "APPROVE", "SEALED"})


def _safe_int(value: Any, default: int) -> int | None:
    if isinstance(value, bool):
        return None
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _resolve_native_binary() -> str | None:
    env_bin = os.environ.get("PLAN_SEAL_S0_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin

    repo_root = Path(__file__).resolve().parents[2]
    exe_name = f"{_CRATE_NAME}.exe" if sys.platform == "win32" else _CRATE_NAME
    candidates = [
        repo_root / "fractalpus-native" / _CRATE_NAME / "build" / "release" / exe_name,
        repo_root / "fractalpus-native" / _CRATE_NAME / "target" / "release" / exe_name,
        repo_root / "fractalpus-native" / "build" / "release" / exe_name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    return shutil.which(_CRATE_NAME)


def evaluate_plan_seal_stdlib(
    payload: dict[str, Any],
    *,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    """Pure-stdlib fallback matching `plan_seal_s0` verdict semantics."""
    work_id = str(payload.get("work_id", ""))
    expected_hash = str(payload.get("expected_hash", "")).strip().lower()
    computed_hash = str(payload.get("computed_hash", "")).strip().lower()
    council_seat_count = _safe_int(payload.get("council_seat_count"), -1)
    required_quorum = _safe_int(payload.get("required_quorum"), 0)
    has_independent_verifier = bool(payload.get("has_independent_verifier", False))
    skeptic_verdict = str(payload.get("skeptic_verdict", "")).strip().upper()
    force_reject = bool(payload.get("force_reject", False))

    reasons: list[str] = []
    if force_reject:
        reasons.append("FORCE_REJECT")
    if not work_id.strip():
        reasons.append("EMPTY_WORK_ID")
    if not expected_hash or not computed_hash:
        reasons.append("MISSING_HASH")
    elif expected_hash != computed_hash:
        reasons.append("HASH_MISMATCH")
    if (
        council_seat_count is None
        or required_quorum is None
        or required_quorum <= 0
        or council_seat_count < 0
    ):
        reasons.append("INVALID_QUORUM")
    elif council_seat_count < required_quorum:
        reasons.append("QUORUM_NOT_MET")
    if not has_independent_verifier:
        reasons.append("MISSING_INDEPENDENT_VERIFIER")
    if skeptic_verdict not in _VALID_SKEPTIC_VERDICTS:
        reasons.append("SKEPTIC_VERDICT_INVALID")

    is_sealed = len(reasons) == 0
    action = "accept" if is_sealed else "reject"
    if is_sealed:
        reasons.append("SEAL_VALID")

    result: dict[str, Any] = {
        "ok": True,
        "backend": "python_stdlib_fallback",
        "work_id": work_id,
        "sealed": is_sealed,
        "action": action,
        "reason_codes": reasons,
        "council_seat_count": council_seat_count if council_seat_count is not None else -1,
        "required_quorum": required_quorum if required_quorum is not None else 0,
    }
    if fallback_reason:
        result["fallback_reason"] = fallback_reason
    return result


def evaluate_plan_seal(
    payload: dict[str, Any],
    *,
    binary_path: str | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Evaluate a plan-council seal using native Blood S0 with stdlib fallback."""
    resolved = binary_path if binary_path is not None else _resolve_native_binary()
    fallback_reason: str | None = None
    if binary_path is not None and (not resolved or not Path(resolved).is_file()):
        fallback_reason = "explicit_binary_missing"
    elif resolved and Path(resolved).is_file():
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        run_kwargs: dict[str, Any] = {
            "input": encoded,
            "capture_output": True,
            "timeout": timeout_s,
        }
        if sys.platform == "win32":
            run_kwargs["creationflags"] = _NO_WINDOW
        try:
            proc = subprocess.run([resolved, "eval"], check=False, **run_kwargs)
            if proc.returncode == 0 and proc.stdout:
                decoded = json.loads(proc.stdout.decode("utf-8").strip())
                if isinstance(decoded, dict) and "sealed" in decoded:
                    return decoded
                fallback_reason = "native_invalid_json"
            else:
                fallback_reason = f"native_nonzero_exit:{proc.returncode}"
        except subprocess.TimeoutExpired:
            fallback_reason = "native_timeout"
        except json.JSONDecodeError:
            fallback_reason = "native_invalid_json"
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            fallback_reason = f"native_error:{type(exc).__name__}"

    return evaluate_plan_seal_stdlib(payload, fallback_reason=fallback_reason)
