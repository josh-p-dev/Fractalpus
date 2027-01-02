# cli-only-intentional: reason=CLI native fast-path cell for fractalpus autopilot status/tick avoiding heavy daemon_supervisor cold import; hub runtime seam tracked in SING-27 expiry=2027-06-30
"""Pure-stdlib fast-path dispatch cell for ``fractalpus autopilot`` native cutover.

Top-level imports are strictly Python standard library so callers can invoke
``fractalpus-native autopilot`` without paying the ~9.8s cold import tax of
``fractalpus.autopilot.daemon_supervisor`` or ``fractalpus.autopilot.multi_repo_hub``.

Every return path emits honest telemetry:
- ``used_native: bool``
- ``latency_ms: float``
- ``fallback_reason: str | None`` (``None`` on native hit)
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ENV_AUTOPILOT_NATIVE = "FRACTALPUS_AUTOPILOT_NATIVE"
ENV_AUTOPILOT_BIN = "FRACTALPUS_AUTOPILOT_BIN"
ENV_NATIVE_BIN = "FRACTALPUS_NATIVE_BIN"
ENV_NATIVE_BIN_DIR = "FRACTALPUS_NATIVE_BIN_DIR"

NATIVE_BACKEND = "native_blood_s0"
FALLBACK_BACKEND = "python_fallback"
DEFAULT_TIMEOUT_S = 5.0

_FALSEY_ENV_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_UNSUPPORTED_MARKERS: tuple[str, ...] = (
    "unknown_subcommand",
    "unrecognized",
    "unknown command",
)


def _is_existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"disallowed JSON constant: {value}")


def _silent_subprocess_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if creationflags:
            return {"creationflags": creationflags}
    return {}


def _elapsed_ms(start: float) -> float:
    val = (time.perf_counter() - start) * 1000.0
    if not math.isfinite(val) or val < 0.0:
        return 0.0
    return round(val, 3)


def _parse_semver_key(name: str) -> tuple[int, ...] | None:
    cleaned = str(name or "").strip().lstrip("vV")
    if not cleaned:
        return None
    parts: list[int] = []
    for seg in cleaned.split("."):
        if not seg.isdigit():
            return None
        parts.append(int(seg))
    return tuple(parts) if parts else None


def _iter_user_config_native_bins(exe_names: tuple[str, ...]) -> list[Path]:
    env_bin_dir = os.environ.get(ENV_NATIVE_BIN_DIR, "").strip()
    try:
        bin_root = (
            Path(env_bin_dir).expanduser()
            if env_bin_dir
            else Path.home() / ".config" / "fractalpus" / "bin"
        )
    except RuntimeError:
        return []
    if not bin_root.is_dir():
        return []

    versioned: list[tuple[tuple[int, ...], Path]] = []
    try:
        for entry in bin_root.iterdir():
            if not entry.is_dir():
                continue
            key = _parse_semver_key(entry.name)
            if key is not None:
                versioned.append((key, entry))
    except OSError:
        return []

    versioned.sort(key=lambda item: item[0], reverse=True)
    candidates: list[Path] = []
    for _key, ver_dir in versioned:
        for name in exe_names:
            cand = ver_dir / name
            if _is_existing_file(cand):
                candidates.append(cand)
    for name in exe_names:
        cand = bin_root / name
        if _is_existing_file(cand):
            candidates.append(cand)
    return candidates


def is_native_autopilot_enabled(*, prefer_native: bool = True) -> bool:
    """Return False when caller or ``FRACTALPUS_AUTOPILOT_NATIVE`` disables native dispatch."""
    if not prefer_native:
        return False
    raw = os.environ.get(ENV_AUTOPILOT_NATIVE, "").strip().lower()
    return raw not in _FALSEY_ENV_VALUES


def resolve_autopilot_native_bin(
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve ``fractalpus-native`` without spawning subprocesses.

    Resolution order:
    1. Explicit ``native_bin`` override (fail-closed: returns ``None`` if missing).
    2. ``FRACTALPUS_AUTOPILOT_BIN`` / ``FRACTALPUS_NATIVE_BIN`` environment overrides.
    3. ``<repo_root>/fractalpus-native/target/release/fractalpus-native(.exe)``.
    4. User-config native bin dir (``FRACTALPUS_NATIVE_BIN_DIR`` or
       ``~/.config/fractalpus/bin``), newest semver first.
    5. ``shutil.which("fractalpus-native")``.
    """
    if native_bin is not None:
        candidate = Path(native_bin).expanduser()
        return candidate if _is_existing_file(candidate) else None

    for env_key in (ENV_AUTOPILOT_BIN, ENV_NATIVE_BIN):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            candidate = Path(raw).expanduser()
            if _is_existing_file(candidate):
                return candidate

    root = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    exe_names = (
        ("fractalpus-native.exe", "fractalpus-nativew.exe")
        if os.name == "nt"
        else ("fractalpus-native",)
    )
    release_dir = root / "fractalpus-native" / "target" / "release"
    for name in exe_names:
        candidate = release_dir / name
        if _is_existing_file(candidate):
            return candidate

    for candidate in _iter_user_config_native_bins(exe_names):
        return candidate

    found = shutil.which("fractalpus-native")
    if found:
        candidate = Path(found)
        if _is_existing_file(candidate):
            return candidate
    return None


def _is_unsupported_output(stdout: str, stderr: str) -> bool:
    combined = f"{stdout}\n{stderr}".lower()
    return any(marker in combined for marker in _UNSUPPORTED_MARKERS)


def _invoke_native_json(
    cmd: Sequence[str],
    *,
    timeout_s: float,
) -> tuple[dict[str, Any] | None, str | None, float]:
    t0 = time.perf_counter()
    effective_timeout = max(0.05, float(timeout_s))
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=effective_timeout,
            check=False,
            **_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, "timeout", _elapsed_ms(t0)
    except OSError as exc:
        return None, f"os_error:{type(exc).__name__}", _elapsed_ms(t0)

    latency_ms = _elapsed_ms(t0)
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    if proc.returncode != 0:
        if _is_unsupported_output(stdout, stderr):
            return None, "unsupported_subcommand", latency_ms
        return None, f"nonzero_exit:{proc.returncode}", latency_ms

    try:
        parsed = json.loads(stdout, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return None, "malformed_json", latency_ms

    if not isinstance(parsed, dict):
        return None, "schema_mismatch", latency_ms
    return parsed, None, latency_ms


def _fallback_receipt(
    reason: str,
    *,
    latency_ms: float,
    binary_path: Path | None = None,
) -> dict[str, Any]:
    return {
        "used_native": False,
        "backend": FALLBACK_BACKEND,
        "latency_ms": latency_ms,
        "fallback_reason": reason,
        "binary_path": str(binary_path) if binary_path is not None else None,
    }


def dispatch_autopilot_status_native(
    repo_dir: str | Path,
    *,
    shifts_dir: str | Path | None = None,
    all_repos: bool = False,
    native_bin: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Dispatch ``fractalpus autopilot status`` to ``fractalpus-native`` first."""
    t0 = time.perf_counter()
    if not is_native_autopilot_enabled(prefer_native=prefer_native):
        return _fallback_receipt("native_disabled", latency_ms=_elapsed_ms(t0))

    root = Path(repo_dir).expanduser().resolve()
    resolved = resolve_autopilot_native_bin(native_bin=native_bin, repo_root=root)
    if resolved is None:
        return _fallback_receipt("binary_not_found", latency_ms=_elapsed_ms(t0))

    cmd = [str(resolved), "autopilot", "status", "--repo", str(root), "--json"]
    if shifts_dir is not None:
        cmd.extend(["--shifts-dir", str(Path(shifts_dir).expanduser())])
    if all_repos:
        cmd.append("--all-repos")

    payload, err, latency_ms = _invoke_native_json(cmd, timeout_s=timeout_s)
    if err is not None or payload is None:
        return _fallback_receipt(
            err or "schema_mismatch",
            latency_ms=latency_ms,
            binary_path=resolved,
        )

    if payload.get("ok") is False:
        raw_err = str(payload.get("error") or "").strip().lower()
        if any(marker in raw_err for marker in _UNSUPPORTED_MARKERS):
            reason = "unsupported_subcommand"
        else:
            reason = "schema_mismatch"
        return _fallback_receipt(reason, latency_ms=latency_ms, binary_path=resolved)

    result = dict(payload)
    result["used_native"] = True
    result["backend"] = NATIVE_BACKEND
    result["latency_ms"] = latency_ms
    result["fallback_reason"] = None
    result["binary_path"] = str(resolved)
    return result


def dispatch_autopilot_tick_native(
    repo_dir: str | Path,
    *,
    dry_run: bool = False,
    shifts_dir: str | Path | None = None,
    inbox_dir: str | Path | None = None,
    base_ref: str = "HEAD",
    native_bin: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Dispatch ``fractalpus autopilot tick`` via native ``autopilot autopilot-tick``."""
    t0 = time.perf_counter()
    if not is_native_autopilot_enabled(prefer_native=prefer_native):
        return _fallback_receipt("native_disabled", latency_ms=_elapsed_ms(t0))

    root = Path(repo_dir).expanduser().resolve()
    resolved = resolve_autopilot_native_bin(native_bin=native_bin, repo_root=root)
    if resolved is None:
        return _fallback_receipt("binary_not_found", latency_ms=_elapsed_ms(t0))

    resolved_shifts = (
        Path(shifts_dir).expanduser() if shifts_dir is not None else root / ".ops" / "shifts"
    )
    resolved_inbox = (
        Path(inbox_dir).expanduser() if inbox_dir is not None else root / ".ops" / "bus_inbox"
    )
    cmd = [
        str(resolved),
        "autopilot",
        "autopilot-tick",
        "--shifts-dir",
        str(resolved_shifts),
        "--inbox-dir",
        str(resolved_inbox),
        "--repo-path",
        str(root),
        "--base-ref",
        str(base_ref),
    ]
    if dry_run:
        cmd.append("--dry-run")

    payload, err, latency_ms = _invoke_native_json(cmd, timeout_s=timeout_s)
    if err is not None or payload is None:
        return _fallback_receipt(
            err or "schema_mismatch",
            latency_ms=latency_ms,
            binary_path=resolved,
        )

    if payload.get("ok") is not True:
        raw_err = str(payload.get("error") or "").strip().lower()
        if any(marker in raw_err for marker in _UNSUPPORTED_MARKERS):
            reason = "unsupported_subcommand"
        else:
            reason = "schema_mismatch"
        return _fallback_receipt(reason, latency_ms=latency_ms, binary_path=resolved)

    result = dict(payload)
    result.setdefault("dry_run", bool(dry_run))
    result.setdefault("status", "ok")
    result.setdefault("last_errors", [])
    result.setdefault("duration_ms", payload.get("elapsed_ms", latency_ms))
    result["used_native"] = True
    result["backend"] = NATIVE_BACKEND
    result["latency_ms"] = latency_ms
    result["fallback_reason"] = None
    result["binary_path"] = str(resolved)
    return result
