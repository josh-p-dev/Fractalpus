"""Pure-stdlib Windows readiness probe for Ghost Hands.

Provides platform-safe CPU-load probing (without crashing on missing
``os.getloadavg`` on Windows) and ``gh`` CLI discovery using ``PATH``
plus environment-derived standard Windows install locations.
"""

from __future__ import annotations

import math
import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "HONESTY_LADDER_STATES",
    "CreativeSeatReadiness",
    "ReadinessValidationResult",
    "WindowsReadinessSnapshot",
    "build_readiness_recovery_plan",
    "evaluate_cc0_staging_readiness",
    "evaluate_creative_seat_readiness",
    "find_gh_cli",
    "probe_cpu_load",
    "probe_windows_readiness",
    "validate_readiness_snapshot",
    "verify_readiness_integrity",
]

HONESTY_LADDER_STATES: tuple[str, ...] = (
    "live_verified",
    "degraded",
    "unavailable",
    "unverified",
)


@dataclass(frozen=True)
class CreativeSeatReadiness:
    """Honesty-Ladder readiness evaluation and recovery signals for a creative seat."""

    seat_id: str
    state: str
    live_verified: bool
    reasons: tuple[str, ...]
    recovery_actions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "seat_id": self.seat_id,
            "state": self.state,
            "live_verified": self.live_verified,
            "reasons": list(self.reasons),
            "recovery_actions": list(self.recovery_actions),
        }


@dataclass(frozen=True)
class ReadinessValidationResult:
    """Result of fail-closed validation on a readiness snapshot."""

    ok: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {"ok": self.ok, "reasons": list(self.reasons)}


@dataclass(frozen=True)
class WindowsReadinessSnapshot:
    """Snapshot of Ghost Hands host readiness checks."""

    platform: str
    cpu_count: int
    cpu_load_1m: float
    cpu_load_source: str
    gh_cli_path: str | None
    gh_cli_available: bool
    orchestrator_exportable: bool
    yield_gate_ready: bool = True
    focus_guard_ready: bool = True
    timed_out: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def probe_cpu_load() -> tuple[float, str]:
    """Return ``(load_1m, source)`` safely across POSIX and Windows.

    Uses ``os.getloadavg()[0]`` when available. On Windows (or any platform
    where ``os.getloadavg`` is absent or raises ``OSError``), returns a
    pure-stdlib non-crashing fallback without spawning console windows.
    """
    getloadavg = getattr(os, "getloadavg", None)
    if callable(getloadavg):
        try:
            load_1m = float(getloadavg()[0])
        except OSError:
            pass
        else:
            if math.isfinite(load_1m) and load_1m >= 0.0:
                return (round(load_1m, 4), "os.getloadavg")

    if sys.platform == "win32":
        win_load = _probe_windows_idle_load()
        if win_load is not None and math.isfinite(win_load) and win_load >= 0.0:
            return (round(win_load, 4), "windows.GetSystemTimes")

    return (0.0, "fallback.unavailable")


def _probe_windows_idle_load() -> float | None:
    """Estimate Windows CPU busy ratio (0.0..cpu_count) via ``GetSystemTimes``."""
    try:
        import ctypes
        from ctypes import wintypes

        class _FileTime(ctypes.Structure):
            _fields_ = [
                ("dwLowDateTime", wintypes.DWORD),
                ("dwHighDateTime", wintypes.DWORD),
            ]

        idle = _FileTime()
        kernel = _FileTime()
        user = _FileTime()
        if not ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None

        idle_t = (idle.dwHighDateTime << 32) | idle.dwLowDateTime
        kernel_t = (kernel.dwHighDateTime << 32) | kernel.dwLowDateTime
        user_t = (user.dwHighDateTime << 32) | user.dwLowDateTime
        total_t = kernel_t + user_t
        if total_t <= 0:
            return 0.0
        busy_ratio = max(0.0, min(1.0, (total_t - idle_t) / total_t))
        cpu_count = max(1, os.cpu_count() or 1)
        return busy_ratio * cpu_count
    except Exception:  # noqa: BLE001 - pure-stdlib best-effort fallback
        return None


def _candidate_gh_paths(env: Mapping[str, str]) -> list[Path]:
    """Build standard ``gh`` install candidates from environment variables."""
    candidates: list[Path] = []
    for var_name, rel_parts in (
        ("ProgramFiles", ("GitHub CLI", "gh.exe")),
        ("ProgramFiles(x86)", ("GitHub CLI", "gh.exe")),
        ("LOCALAPPDATA", ("Programs", "GitHub CLI", "gh.exe")),
        ("LOCALAPPDATA", ("Microsoft", "WinGet", "Links", "gh.exe")),
    ):
        base = env.get(var_name, "").strip()
        if base:
            candidates.append(Path(base).joinpath(*rel_parts))
    return candidates


def find_gh_cli(
    *,
    path_override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate the ``gh`` CLI executable on ``PATH`` or standard install dirs."""
    if path_override is not None and "\x00" in path_override:
        return None
    found = shutil.which("gh", path=path_override)
    if found:
        return found

    if path_override is None:
        effective_env = os.environ if env is None else env
        for candidate in _candidate_gh_paths(effective_env):
            if candidate.is_file():
                return str(candidate)
    elif env is not None:
        for candidate in _candidate_gh_paths(env):
            if candidate.is_file():
                return str(candidate)

    return None


def probe_windows_readiness(
    *,
    path_override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> WindowsReadinessSnapshot:
    """Run all pure-stdlib Ghost Hands readiness checks and return a snapshot."""
    load_1m, load_source = probe_cpu_load()
    gh_path = find_gh_cli(path_override=path_override, env=env)
    try:
        from fractalpus.ghost_hands import orchestrator as _orchestrator

        orchestrator_ok = _orchestrator is not None
    except ImportError:
        orchestrator_ok = False

    probe_errors: list[str] = []
    timed_out = False

    try:
        from fractalpus.ghost_hands.native_yield_gate_bridge import evaluate_yield_gate

        verdict = evaluate_yield_gate({"lease_active": True, "action_class": "read"})
        if isinstance(verdict, Mapping):
            yield_gate_ok = bool(verdict.get("ok") and verdict.get("allow"))
            if verdict.get("timed_out") is True:
                timed_out = True
                yield_gate_ok = False
                probe_errors.append("yield_gate_timeout")
            elif not yield_gate_ok:
                err_detail = verdict.get("error") or verdict.get("reason")
                if isinstance(err_detail, str) and err_detail.strip():
                    probe_errors.append(f"yield_gate: {err_detail.strip()}")
                else:
                    probe_errors.append("yield_gate_denied")
        else:
            yield_gate_ok = False
            probe_errors.append("yield_gate_invalid_verdict")
    except TimeoutError:
        yield_gate_ok = False
        timed_out = True
        probe_errors.append("yield_gate_timeout")
    except Exception as exc:  # noqa: BLE001 - best-effort readiness check
        yield_gate_ok = False
        probe_errors.append(f"yield_gate_error: {type(exc).__name__}")

    try:
        from fractalpus.ghost_hands.native_focus_guard_bridge import (
            evaluate_focus_guard,
        )

        fg_verdict = evaluate_focus_guard(
            {
                "seat_id": "probe",
                "lease_owner": "probe",
                "requested_at_ms": 5000,
                "last_human_input_ms": 1000,
                "cooldown_ms": 2000,
                "requires_focus": False,
            }
        )
        if isinstance(fg_verdict, Mapping):
            focus_guard_ok = bool(fg_verdict.get("ok") and fg_verdict.get("allow"))
            if fg_verdict.get("timed_out") is True:
                timed_out = True
                focus_guard_ok = False
                probe_errors.append("focus_guard_timeout")
            elif not focus_guard_ok:
                err_detail = fg_verdict.get("error") or fg_verdict.get("reason")
                if isinstance(err_detail, str) and err_detail.strip():
                    probe_errors.append(f"focus_guard: {err_detail.strip()}")
                else:
                    probe_errors.append("focus_guard_denied")
        else:
            focus_guard_ok = False
            probe_errors.append("focus_guard_invalid_verdict")
    except TimeoutError:
        focus_guard_ok = False
        timed_out = True
        probe_errors.append("focus_guard_timeout")
    except Exception as exc:  # noqa: BLE001 - best-effort readiness check
        focus_guard_ok = False
        probe_errors.append(f"focus_guard_error: {type(exc).__name__}")

    return WindowsReadinessSnapshot(
        platform=sys.platform,
        cpu_count=max(1, os.cpu_count() or 1),
        cpu_load_1m=load_1m,
        cpu_load_source=load_source,
        gh_cli_path=gh_path,
        gh_cli_available=gh_path is not None,
        orchestrator_exportable=orchestrator_ok,
        yield_gate_ready=yield_gate_ok,
        focus_guard_ready=focus_guard_ok,
        timed_out=timed_out,
        error="; ".join(probe_errors) if probe_errors else None,
    )


def validate_readiness_snapshot(
    snapshot: WindowsReadinessSnapshot | Mapping[str, Any],
    *,
    now_ns: int | None = None,
    max_age_ns: int | None = None,
) -> ReadinessValidationResult:
    """Validate a readiness snapshot fail-closed without performing any mutations."""
    if isinstance(snapshot, WindowsReadinessSnapshot):
        data: Mapping[str, Any] = snapshot.to_dict()
    elif isinstance(snapshot, Mapping):
        if not snapshot:
            return ReadinessValidationResult(ok=False, reasons=("empty_snapshot",))
        data = snapshot
    else:
        return ReadinessValidationResult(ok=False, reasons=("invalid_snapshot_type",))

    reasons: list[str] = []

    platform_val = data.get("platform")
    if not isinstance(platform_val, str) or not platform_val.strip():
        reasons.append("invalid_platform")

    cpu_count = data.get("cpu_count")
    if isinstance(cpu_count, bool) or not isinstance(cpu_count, int) or cpu_count < 1:
        reasons.append("invalid_cpu_count")

    cpu_load = data.get("cpu_load_1m")
    if (
        isinstance(cpu_load, bool)
        or not isinstance(cpu_load, (int, float))
        or not math.isfinite(float(cpu_load))
        or float(cpu_load) < 0.0
    ):
        reasons.append("invalid_cpu_load_1m")

    load_source = data.get("cpu_load_source")
    if not isinstance(load_source, str) or not load_source.strip():
        reasons.append("invalid_cpu_load_source")

    gh_available = data.get("gh_cli_available")
    if not isinstance(gh_available, bool):
        reasons.append("invalid_gh_cli_available")
    elif gh_available:
        gh_path = data.get("gh_cli_path")
        if not isinstance(gh_path, str) or not gh_path.strip():
            reasons.append("missing_gh_cli_path")

    if not isinstance(data.get("orchestrator_exportable"), bool):
        reasons.append("invalid_orchestrator_exportable")

    if "yield_gate_ready" in data and not isinstance(data.get("yield_gate_ready"), bool):
        reasons.append("invalid_yield_gate_ready")

    if "focus_guard_ready" in data and not isinstance(data.get("focus_guard_ready"), bool):
        reasons.append("invalid_focus_guard_ready")

    if data.get("timed_out") is True:
        reasons.append("probe_timed_out")
    elif "timed_out" in data and not isinstance(data.get("timed_out"), bool):
        reasons.append("invalid_timed_out")

    error_val = data.get("error")
    if error_val is not None and (not isinstance(error_val, str) or error_val.strip()):
        reasons.append("probe_error")

    if now_ns is not None and (isinstance(now_ns, bool) or not isinstance(now_ns, int) or now_ns < 0):
        reasons.append("invalid_now_ns")

    if max_age_ns is not None and (isinstance(max_age_ns, bool) or not isinstance(max_age_ns, int) or max_age_ns < 0):
        reasons.append("invalid_max_age_ns")

    if "timestamp_ns" in data:
        ts = data.get("timestamp_ns")
        if isinstance(ts, bool) or not isinstance(ts, int) or ts <= 0:
            reasons.append("invalid_timestamp_ns")
        elif now_ns is not None and not isinstance(now_ns, bool) and isinstance(now_ns, int) and now_ns >= 0:
            if ts > now_ns:
                reasons.append("future_timestamp")
            elif (
                max_age_ns is not None
                and not isinstance(max_age_ns, bool)
                and isinstance(max_age_ns, int)
                and max_age_ns >= 0
                and (now_ns - ts) > max_age_ns
            ):
                reasons.append("stale_timestamp")

    return ReadinessValidationResult(ok=not reasons, reasons=tuple(reasons))


def evaluate_creative_seat_readiness(
    seat_id: str,
    snapshot: WindowsReadinessSnapshot | Mapping[str, Any] | None,
    *,
    window_alive: bool | None = None,
    lease_active: bool | None = None,
) -> CreativeSeatReadiness:
    """Evaluate a single creative seat's Honesty-Ladder readiness and recovery actions."""
    if not isinstance(seat_id, str) or not seat_id.strip():
        raise ValueError("seat_id must be a non-empty string")
    clean_seat_id = seat_id.strip()

    if window_alive is not None and not isinstance(window_alive, bool):
        raise ValueError("window_alive must be a bool or None")
    if lease_active is not None and not isinstance(lease_active, bool):
        raise ValueError("lease_active must be a bool or None")

    if snapshot is None:
        return CreativeSeatReadiness(
            seat_id=clean_seat_id,
            state="unverified",
            live_verified=False,
            reasons=("missing_snapshot",),
            recovery_actions=("probe_again",),
        )

    validation = validate_readiness_snapshot(snapshot)
    if not validation.ok:
        return CreativeSeatReadiness(
            seat_id=clean_seat_id,
            state="unavailable",
            live_verified=False,
            reasons=validation.reasons,
            recovery_actions=("probe_again",),
        )

    data: Mapping[str, Any] = (
        snapshot.to_dict() if isinstance(snapshot, WindowsReadinessSnapshot) else snapshot
    )

    reasons: list[str] = []
    actions: list[str] = []
    unavailable = False
    degraded = False
    unverified = False

    if window_alive is False:
        unavailable = True
        reasons.append("window_not_alive")
        actions.append("restart_seat_window")

    if lease_active is False:
        unavailable = True
        reasons.append("lease_inactive")
        actions.append("reacquire_lease")

    if data.get("orchestrator_exportable") is False:
        unavailable = True
        reasons.append("orchestrator_unavailable")
        actions.append("probe_again")

    if data.get("gh_cli_available") is False:
        degraded = True
        reasons.append("gh_cli_unavailable")
        actions.append("check_gh_cli")

    if data.get("yield_gate_ready") is False:
        degraded = True
        reasons.append("yield_gate_not_ready")
        actions.append("enable_yield_gate")

    if data.get("focus_guard_ready") is False:
        degraded = True
        reasons.append("focus_guard_not_ready")
        actions.append("enable_focus_guard")

    if data.get("cpu_load_source") == "fallback.unavailable":
        unverified = True
        reasons.append("cpu_load_source_unavailable")
        actions.append("probe_again")

    if unavailable:
        state = "unavailable"
    elif degraded:
        state = "degraded"
    elif unverified:
        state = "unverified"
    else:
        state = "live_verified"

    deduped_actions = tuple(dict.fromkeys(actions))
    return CreativeSeatReadiness(
        seat_id=clean_seat_id,
        state=state,
        live_verified=(state == "live_verified"),
        reasons=tuple(reasons),
        recovery_actions=deduped_actions,
    )


def build_readiness_recovery_plan(
    seats: Sequence[CreativeSeatReadiness],
) -> dict[str, Any]:
    """Build a deterministic recovery plan across multiple creative seats."""
    if not isinstance(seats, Sequence) or isinstance(seats, (str, bytes, bytearray)):
        raise TypeError("seats must be a sequence of CreativeSeatReadiness instances")

    state_counts: dict[str, int] = dict.fromkeys(HONESTY_LADDER_STATES, 0)
    actions_by_seat: dict[str, list[str]] = {}
    recovery_queue: list[dict[str, Any]] = []

    for seat in seats:
        if not isinstance(seat, CreativeSeatReadiness):
            raise TypeError(
                f"Expected CreativeSeatReadiness, got {type(seat).__name__}"
            )
        state_counts[seat.state] = state_counts.get(seat.state, 0) + 1
        actions_list = list(seat.recovery_actions)
        actions_by_seat[seat.seat_id] = actions_list
        if not seat.live_verified:
            recovery_queue.append(
                {
                    "seat_id": seat.seat_id,
                    "state": seat.state,
                    "reasons": list(seat.reasons),
                    "actions": actions_list,
                }
            )

    return {
        "total_seats": len(seats),
        "all_live_verified": len(seats) > 0 and all(s.live_verified for s in seats),
        "state_counts": state_counts,
        "actions_by_seat": actions_by_seat,
        "recovery_queue": recovery_queue,
    }


def evaluate_cc0_staging_readiness(
    plan: Any,
    *,
    browser_available: bool = True,
    hardware_input_ready: bool = True,
) -> dict[str, Any]:
    """Evaluate readiness for a parallel private Chrome CC0 staging plan."""
    from fractalpus.ghost_hands.parallel_chrome_cc0_installer import (
        evaluate_cc0_lane_readiness,
    )

    return evaluate_cc0_lane_readiness(
        plan,
        browser_available=browser_available,
        hardware_input_ready=hardware_input_ready,
    )


def verify_readiness_integrity(
    snapshot: WindowsReadinessSnapshot | Mapping[str, Any] | None,
    *,
    seats: Sequence[CreativeSeatReadiness] = (),
    recovery_plan: Mapping[str, Any] | None = None,
    window_alive: bool | None = None,
    lease_active: bool | None = None,
    now_ns: int | None = None,
    max_age_ns: int | None = None,
    claimed_state: str | None = None,
    verification_mode: str = "deterministic",
) -> dict[str, Any]:
    """Run readiness-probe hardware-capability integrity verification and return a receipt dict."""
    from fractalpus.ghost_hands.readiness_probe_integrity_verifier import (
        verify_readiness_probe_integrity,
    )

    receipt = verify_readiness_probe_integrity(
        snapshot,
        seats=seats,
        recovery_plan=recovery_plan,
        window_alive=window_alive,
        lease_active=lease_active,
        now_ns=now_ns,
        max_age_ns=max_age_ns,
        claimed_state=claimed_state,
        verification_mode=verification_mode,
    )
    return receipt.to_dict()
