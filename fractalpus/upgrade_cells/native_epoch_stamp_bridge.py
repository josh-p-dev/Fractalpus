"""Pure-stdlib Python bridge for the native Blood S0 ``epoch_stamp_s0`` validator.

Invokes the standalone ``epoch_stamp_s0`` binary when present and healthy, and
falls back transparently to an equivalent pure-Python implementation when the
binary is absent or unavailable. Zero third-party dependencies, zero invented
concurrency caps, and Windows ``CREATE_NO_WINDOW`` subprocess hygiene.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_NO_WINDOW_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)$")
_ENGINE_NAME = "epoch_stamp_s0"
_ENGINE_VERSION = "0.1.0"


def resolve_binary_path(explicit_path: Path | str | None = None) -> Path | None:
    """Locate the native ``epoch_stamp_s0`` executable if available."""
    if explicit_path is not None:
        candidate = Path(explicit_path)
        return candidate if candidate.is_file() else None

    found = shutil.which(_ENGINE_NAME)
    if found:
        return Path(found)

    repo_root = Path(__file__).resolve().parents[2]
    exe_suffix = ".exe" if os.name == "nt" else ""
    for rel in (
        f"fractalpus-native/{_ENGINE_NAME}/target/release/{_ENGINE_NAME}{exe_suffix}",
        f"fractalpus-native/{_ENGINE_NAME}/target/debug/{_ENGINE_NAME}{exe_suffix}",
    ):
        candidate = repo_root / rel
        if candidate.is_file():
            return candidate
    return None


def parse_semver(raw: str) -> tuple[int, int, int] | None:
    """Parse ``[vV]major.minor.patch`` into a 3-int tuple, or ``None`` if malformed."""
    if not isinstance(raw, str):
        return None
    match = _SEMVER_RE.match(raw.strip())
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def compare_semver(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    """Return ``-1`` if *a < b*, ``0`` if equal, or ``1`` if *a > b*."""
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def _invoke_native(
    payload: dict[str, Any],
    *,
    binary_path: Path | str | None = None,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Invoke the native ``epoch_stamp_s0`` binary with JSON on stdin."""
    exe = resolve_binary_path(binary_path)
    if exe is None:
        return None
    try:
        proc = subprocess.run(
            [str(exe)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            **windows_silent_subprocess_kwargs(_NO_WINDOW_FLAGS),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout.strip())
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def self_test(*, binary_path: Path | str | None = None) -> dict[str, Any]:
    """Run ``self_test`` against native binary or return Python fallback receipt."""
    native = _invoke_native({"op": "self_test"}, binary_path=binary_path)
    if native is not None:
        return native
    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": _ENGINE_NAME,
        "version": _ENGINE_VERSION,
    }


def check_downgrade(
    candidate_version: str,
    active_version: str,
    *,
    binary_path: Path | str | None = None,
) -> dict[str, Any]:
    """Check whether *candidate_version* is a downgrade relative to *active_version*."""
    native = _invoke_native(
        {
            "op": "check_downgrade",
            "candidate_version": candidate_version,
            "active_version": active_version,
        },
        binary_path=binary_path,
    )
    if native is not None:
        return native

    errors: list[str] = []
    is_downgrade = False
    cand = parse_semver(candidate_version)
    act = parse_semver(active_version)
    if cand is None:
        errors.append(f"malformed_version:candidate:{candidate_version}")
    if act is None:
        errors.append(f"malformed_version:active:{active_version}")
    if cand is not None and act is not None and compare_semver(cand, act) < 0:
        is_downgrade = True
        errors.append(f"downgrade_detected:{candidate_version}<{active_version}")
    return {
        "ok": True,
        "valid": len(errors) == 0,
        "errors": errors,
        "backend": "python_fallback",
        "is_downgrade": is_downgrade,
    }


def check_epoch_parity(
    expected_epoch: int,
    expected_version: str,
    targets: Sequence[dict[str, Any]],
    *,
    binary_path: Path | str | None = None,
) -> dict[str, Any]:
    """Validate that all *targets* match *expected_epoch* and *expected_version*."""
    normalized_targets = [
        {
            "target": str(t.get("target") or ""),
            "epoch": int(t.get("epoch", 0)),
            "version": str(t.get("version") or ""),
        }
        for t in targets
    ]
    native = _invoke_native(
        {
            "op": "check_parity",
            "expected_epoch": int(expected_epoch),
            "expected_version": expected_version,
            "targets": normalized_targets,
        },
        binary_path=binary_path,
    )
    if native is not None:
        return native

    errors: list[str] = []
    is_downgrade = False
    exp = parse_semver(expected_version)
    if exp is None:
        errors.append(f"malformed_version:expected:{expected_version}")

    for item in normalized_targets:
        name = item["target"].strip() or "unknown"
        if item["epoch"] != int(expected_epoch):
            errors.append(f"epoch_mismatch:{name}")
        ver = parse_semver(item["version"])
        if ver is None:
            errors.append(f"malformed_version:{name}:{item['version']}")
        elif exp is not None:
            cmp = compare_semver(ver, exp)
            if cmp < 0:
                is_downgrade = True
                errors.append(f"version_downgrade:{name}")
            elif cmp > 0:
                errors.append(f"version_drift:{name}")

    return {
        "ok": True,
        "valid": len(errors) == 0,
        "errors": errors,
        "backend": "python_fallback",
        "is_downgrade": is_downgrade,
    }
