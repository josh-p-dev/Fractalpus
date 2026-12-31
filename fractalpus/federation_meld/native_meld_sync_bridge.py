"""Pure-stdlib Python bridge for the `meld_sync_s0` Blood S0 crate.

Validates five-outcome MELD sync state counts, revision consistency, and
consent gating. Invokes the compiled native `meld_sync_s0` binary when
available and falls back gracefully to an identical pure-stdlib implementation
otherwise.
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
_CRATE_NAME = "meld_sync_s0"


def _resolve_native_binary() -> str | None:
    env_bin = os.environ.get("MELD_SYNC_S0_BIN")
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


def evaluate_meld_sync_stdlib(payload: dict[str, Any]) -> dict[str, Any]:
    """Pure-stdlib fallback matching `meld_sync_s0` verdict semantics."""
    fast_accept = int(payload.get("fast_accept", 0))
    semantic_merge = int(payload.get("semantic_merge", 0))
    quarantine_conflict = int(payload.get("quarantine_conflict", 0))
    reject_regression = int(payload.get("reject_regression", 0))
    hold_needs_evidence = int(payload.get("hold_needs_evidence", 0))
    expected_revision = int(payload.get("expected_revision", 0))
    current_revision = int(payload.get("current_revision", 0))
    consent_allowed = bool(payload.get("consent_allowed", True))

    reasons: list[str] = []
    if (
        fast_accept < 0
        or semantic_merge < 0
        or quarantine_conflict < 0
        or reject_regression < 0
        or hold_needs_evidence < 0
    ):
        reasons.append("NEGATIVE_COUNT")
    if expected_revision < 0 or current_revision < 0:
        reasons.append("INVALID_REVISION")
    if expected_revision != current_revision:
        reasons.append("REVISION_MISMATCH")

    is_valid = len(reasons) == 0
    total = (
        fast_accept
        + semantic_merge
        + quarantine_conflict
        + reject_regression
        + hold_needs_evidence
    )

    if not is_valid:
        status = "invalid"
    elif not consent_allowed:
        reasons.append("CONSENT_BLOCKED")
        status = "blocked"
    elif quarantine_conflict > 0:
        reasons.append("QUARANTINED")
        status = "quarantined"
    elif reject_regression > 0 or hold_needs_evidence > 0:
        reasons.append("PARTIAL")
        status = "partial"
    else:
        reasons.append("OK")
        status = "ok"

    next_rev = current_revision + 1 if (is_valid and consent_allowed) else current_revision

    return {
        "ok": True,
        "backend": "python_stdlib_fallback",
        "valid": is_valid,
        "status": status,
        "total_outcomes": total,
        "next_revision": next_rev,
        "reason_codes": reasons,
    }


def evaluate_meld_sync(
    payload: dict[str, Any],
    *,
    binary_path: str | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Validate five-outcome MELD sync state using native Blood S0 with stdlib fallback."""
    resolved = binary_path if binary_path is not None else _resolve_native_binary()
    if resolved and Path(resolved).is_file():
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            proc = subprocess.run(
                [resolved, "eval"],
                input=encoded,
                capture_output=True,
                timeout=timeout_s,
                check=False,
                creationflags=_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout:
                decoded = json.loads(proc.stdout.decode("utf-8").strip())
                if isinstance(decoded, dict) and "status" in decoded and "valid" in decoded:
                    return decoded
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    return evaluate_meld_sync_stdlib(payload)
