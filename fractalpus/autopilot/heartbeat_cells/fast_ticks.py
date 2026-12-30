"""Native Blood fast-tick dispatcher with pure-Python S0 parity fallbacks.

Supports three sub-second autopilot prefilter ticks:
- ``heartbeat`` -> :func:`fast_heartbeat_check`
- ``disk-worktree`` -> :func:`fast_disk_worktree_check`
- ``smartscript-crystallizer`` -> :func:`fast_smartscript_crystallizer_prefilter`

Pure Python 3.10+ stdlib-only. Falls back cleanly to pure-Python parity
implementations when the compiled Blood binary is absent or ``prefer_native=False``.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import (
    resolve_windowless_executable,
    windows_silent_subprocess_kwargs,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BINARY_ENV_VAR = "FRACTALPUS_FAST_TICKS_BIN"
_SUBPROCESS_TIMEOUT_S = 5.0

_CANDIDATE_RELPATHS: tuple[str, ...] = (
    "fractalpus-native/autopilot_fast_ticks/autopilot_fast_ticks",
    "fractalpus-native/autopilot_fast_ticks/target/release/autopilot_fast_ticks",
    "fractalpus-native/autopilot_fast_ticks/target/debug/autopilot_fast_ticks",
)


def _expand_binary_candidates(path_str: str | Path) -> list[Path]:
    raw = Path(path_str)
    candidates = [raw]
    if raw.suffix.lower() != ".exe":
        candidates.append(raw.with_name(f"{raw.name}.exe"))
    return candidates


def resolve_fast_ticks_binary(explicit: str | Path | None = None) -> Path | None:
    """Resolve the compiled ``autopilot_fast_ticks`` binary path if present."""
    if explicit is not None:
        for candidate in _expand_binary_candidates(explicit):
            if candidate.is_file():
                return candidate
        return None

    env_override = os.environ.get(_BINARY_ENV_VAR, "").strip()
    if env_override:
        for candidate in _expand_binary_candidates(env_override):
            if candidate.is_file():
                return candidate

    for rel in _CANDIDATE_RELPATHS:
        for candidate in _expand_binary_candidates(_REPO_ROOT / rel):
            if candidate.is_file():
                return candidate

    return None


def _invoke_native(
    subcommand: str,
    payload: dict[str, Any],
    *,
    binary_path: str | Path | None = None,
) -> dict[str, Any] | None:
    resolved = resolve_fast_ticks_binary(binary_path)
    if resolved is None:
        return None

    try:
        proc = subprocess.run(
            [resolve_windowless_executable(resolved), subcommand],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode != 0 or not proc.stdout.strip():
        return None

    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None

    if not isinstance(parsed, dict) or not parsed.get("ok"):
        return None

    parsed["backend"] = "blood_native"
    parsed["used_native"] = True
    return parsed


def _python_heartbeat_check(payload: dict[str, Any]) -> dict[str, Any]:
    elapsed_ms = float(payload.get("elapsed_ms", 0.0))
    budget_ms = float(payload.get("budget_ms", 500.0))
    stale_threshold_ms = float(payload.get("stale_threshold_ms", 60000.0))
    consecutive_failures = int(payload.get("consecutive_failures", 0))
    failure_threshold = max(1, int(payload.get("failure_threshold", 3)))
    active_lanes = int(payload.get("active_lanes", 0))
    stalled_lanes = int(payload.get("stalled_lanes", 0))

    if not math.isfinite(elapsed_ms) or elapsed_ms < 0.0 or elapsed_ms >= stale_threshold_ms:
        classification = "stale_post_restart"
    elif elapsed_ms > budget_ms:
        classification = "slow_live"
    else:
        classification = "ok"

    should_trip_circuit = consecutive_failures >= failure_threshold
    healthy = classification == "ok" and not should_trip_circuit and stalled_lanes == 0

    return {
        "ok": True,
        "backend": "python_fallback",
        "tick": "heartbeat",
        "classification": classification,
        "healthy": healthy,
        "should_trip_circuit": should_trip_circuit,
        "active_lanes": active_lanes,
        "stalled_lanes": stalled_lanes,
        "used_native": False,
    }


def _python_disk_worktree_check(payload: dict[str, Any]) -> dict[str, Any]:
    free_gb = float(payload.get("free_gb", 0.0))
    min_free_gb = float(payload.get("min_free_gb", 10.0))
    worktrees = payload.get("worktrees") or []

    preserve_paths: list[str] = []
    prune_candidates: list[str] = []
    active_preserved_count = 0

    for wt in worktrees:
        path = str(wt.get("path", ""))
        active = bool(wt.get("active", False))
        dirty = bool(wt.get("dirty", False))
        locked = bool(wt.get("locked", False))
        pr_merged = bool(wt.get("pr_merged", False))
        age_hours = float(wt.get("age_hours", 0.0))

        # ACTIVE SCAR [scar-03ad243f92ec]: strictly preserve active, dirty, or locked worktrees.
        if active or dirty or locked:
            preserve_paths.append(path)
            if active:
                active_preserved_count += 1
        elif pr_merged and age_hours >= 24.0:
            prune_candidates.append(path)
        else:
            preserve_paths.append(path)

    return {
        "ok": True,
        "backend": "python_fallback",
        "tick": "disk_worktree_watchdog",
        "disk_ok": free_gb >= min_free_gb,
        "preserve_paths": preserve_paths,
        "prune_candidates": prune_candidates,
        "active_preserved_count": active_preserved_count,
        "used_native": False,
    }


def _python_smartscript_crystallizer_prefilter(payload: dict[str, Any]) -> dict[str, Any]:
    min_repeats = max(1, int(payload.get("min_repeats", 2)))
    candidates = payload.get("candidates") or []

    eligible: list[str] = []
    skipped: list[str] = []

    for cand in candidates:
        name = str(cand.get("name", ""))
        repeat_count = int(cand.get("repeat_count", 0))
        deterministic = bool(cand.get("deterministic", False))
        has_side_effects = bool(cand.get("has_side_effects", False))

        if repeat_count >= min_repeats and deterministic and not has_side_effects:
            eligible.append(name)
        else:
            skipped.append(name)

    return {
        "ok": True,
        "backend": "python_fallback",
        "tick": "smartscript_crystallizer",
        "eligible": eligible,
        "skipped": skipped,
        "eligible_count": len(eligible),
        "used_native": False,
    }


def fast_heartbeat_check(
    elapsed_ms: float,
    budget_ms: float = 500.0,
    stale_threshold_ms: float = 60000.0,
    consecutive_failures: int = 0,
    failure_threshold: int = 3,
    active_lanes: int = 0,
    stalled_lanes: int = 0,
    *,
    prefer_native: bool = True,
    binary_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the fast heartbeat health/latency classification tick."""
    payload: dict[str, Any] = {
        "elapsed_ms": float(elapsed_ms),
        "budget_ms": float(budget_ms),
        "stale_threshold_ms": float(stale_threshold_ms),
        "consecutive_failures": int(consecutive_failures),
        "failure_threshold": int(failure_threshold),
        "active_lanes": int(active_lanes),
        "stalled_lanes": int(stalled_lanes),
    }
    if prefer_native:
        native = _invoke_native("heartbeat", payload, binary_path=binary_path)
        if native is not None:
            return native
    return _python_heartbeat_check(payload)


def fast_disk_worktree_check(
    free_gb: float,
    worktrees: list[dict[str, Any]],
    min_free_gb: float = 10.0,
    *,
    prefer_native: bool = True,
    binary_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the fast disk and worktree safety classification tick."""
    payload: dict[str, Any] = {
        "free_gb": float(free_gb),
        "min_free_gb": float(min_free_gb),
        "worktrees": list(worktrees),
    }
    if prefer_native:
        native = _invoke_native("disk-worktree", payload, binary_path=binary_path)
        if native is not None:
            return native
    return _python_disk_worktree_check(payload)


def fast_smartscript_crystallizer_prefilter(
    candidates: list[dict[str, Any]],
    min_repeats: int = 2,
    *,
    prefer_native: bool = True,
    binary_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the fast SmartScript crystallizer candidate prefilter tick."""
    payload: dict[str, Any] = {
        "min_repeats": int(min_repeats),
        "candidates": list(candidates),
    }
    if prefer_native:
        native = _invoke_native("smartscript-crystallizer", payload, binary_path=binary_path)
        if native is not None:
            return native
    return _python_smartscript_crystallizer_prefilter(payload)
