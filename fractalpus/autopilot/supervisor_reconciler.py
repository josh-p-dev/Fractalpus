"""Supervisor reconciler for desired-state daemon liveness, stale-lock healing, and exact-PID kills.

Reuses cross-OS PID inspection and stale-lock reclamation from
``fractalpus.autopilot.cross_os_proc`` with bounded exponential backoff.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.autopilot.cross_os_proc import (
    ProcessIdentity,
    inspect_pid_lock,
    is_pid_alive,
    reclaim_stale_lockfile,
)
from fractalpus.autopilot.daemon_lock_healer import (
    DEFAULT_LOCK_TTL_SEC,
    heal_expired_daemon_locks,
)

MAX_VALID_PID: int = 0x7FFFFFFF


def validate_exact_numeric_pid(value: Any) -> int | None:
    """Validate and return an exact numeric PID in ``(0, MAX_VALID_PID]``.

    Accepts ``int`` (excluding ``bool``) and strict ASCII digit strings only.
    Rejects ``bool``, ``float``, ``None``, ``<= 0``, ``> MAX_VALID_PID``, and
    non-numeric strings.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= MAX_VALID_PID else None
    if isinstance(value, str):
        text = value.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        parsed = int(text)
        return parsed if 0 < parsed <= MAX_VALID_PID else None
    return None


def safe_exact_pid_kill(
    pid: Any,
    *,
    kill_fn: Callable[[int], bool] | None = None,
    sig: int | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Terminate a single verified numeric PID without ever using image-name kills."""
    valid_pid = validate_exact_numeric_pid(pid)
    if valid_pid is None:
        return {
            "ok": False,
            "pid": None,
            "reason": "invalid_pid",
            "killed": False,
        }

    if kill_fn is not None:
        try:
            killed = bool(kill_fn(valid_pid))
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "pid": valid_pid,
                "reason": f"kill_fn_error:{type(exc).__name__}",
                "killed": False,
            }
        return {
            "ok": killed,
            "pid": valid_pid,
            "reason": "killed" if killed else "kill_fn_returned_false",
            "killed": killed,
        }

    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        try:
            result = subprocess.run(
                ["taskkill", "/F", "/PID", str(valid_pid)],
                timeout=5.0,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "ok": False,
                "pid": valid_pid,
                "reason": f"taskkill_error:{type(exc).__name__}",
                "killed": False,
            }
        killed = result.returncode == 0
        return {
            "ok": killed,
            "pid": valid_pid,
            "reason": "killed" if killed else f"taskkill_rc_{result.returncode}",
            "killed": killed,
        }

    target_sig = sig if sig is not None else signal.SIGTERM
    try:
        os.kill(valid_pid, target_sig)
    except ProcessLookupError:
        return {
            "ok": False,
            "pid": valid_pid,
            "reason": "process_not_found",
            "killed": False,
        }
    except PermissionError:
        return {
            "ok": False,
            "pid": valid_pid,
            "reason": "permission_denied",
            "killed": False,
        }
    except OSError as exc:
        return {
            "ok": False,
            "pid": valid_pid,
            "reason": f"os_kill_error:{type(exc).__name__}",
            "killed": False,
        }
    return {
        "ok": True,
        "pid": valid_pid,
        "reason": "killed",
        "killed": True,
    }


@dataclass(frozen=True)
class DesiredDaemonSpec:
    """Desired-state specification for a single supervised daemon."""

    name: str
    pid_path: Path
    expected_repo_dir: Path | None = None
    expected_markers: Sequence[str] | None = None
    enabled: bool = True


@dataclass
class ReconcileState:
    """Mutable per-daemon reconciliation telemetry and backoff state."""

    crash_count: int = 0
    last_spawn_ts: float | None = None
    next_allowed_spawn_ts: float = 0.0
    last_pid: int | None = None
    duplicate_spawns: int = 0
    total_spawns: int = 0
    total_healed_locks: int = 0


@dataclass(frozen=True)
class ReconcileAction:
    """Outcome record for a single daemon reconciliation pass."""

    name: str
    action: str
    previous_pid: int | None
    new_pid: int | None
    stale_lock_healed: bool
    duplicate_spawns: int
    backoff_sec: float
    reason: str
    crash_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_pid(result: Any) -> int | None:
    if isinstance(result, Mapping):
        return validate_exact_numeric_pid(result.get("pid"))
    return validate_exact_numeric_pid(result)


class SupervisorReconciler:
    """Reconciles desired daemon specs against live PID locks with bounded backoff."""

    def __init__(
        self,
        *,
        pid_alive_fn: Callable[[int], bool] = is_pid_alive,
        identity_fn: Callable[[int], ProcessIdentity | None] | None = None,
        clock: Callable[[], float] = time.time,
        base_backoff_sec: float = 1.0,
        max_backoff_sec: float = 300.0,
        backoff_multiplier: float = 2.0,
    ) -> None:
        self._pid_alive_fn = pid_alive_fn
        self._identity_fn = identity_fn
        self._clock = clock
        self.base_backoff_sec = float(base_backoff_sec)
        self.max_backoff_sec = float(max_backoff_sec)
        self.backoff_multiplier = float(backoff_multiplier)
        self._states: dict[str, ReconcileState] = {}

    def _state_for(self, name: str) -> ReconcileState:
        state = self._states.get(name)
        if state is None:
            state = ReconcileState()
            self._states[name] = state
        return state

    def _compute_backoff(self, crash_count: int) -> float:
        exponent = min(max(crash_count - 1, 0), 10)
        return min(
            self.max_backoff_sec,
            self.base_backoff_sec * (self.backoff_multiplier**exponent),
        )

    def reconcile_one(
        self,
        spec: DesiredDaemonSpec,
        *,
        spawn_fn: Callable[[], Any],
        now_ts: float | None = None,
    ) -> ReconcileAction:
        """Reconcile a single daemon spec without disturbing healthy live PIDs."""
        state = self._state_for(spec.name)
        if not spec.enabled:
            return ReconcileAction(
                name=spec.name,
                action="disabled",
                previous_pid=None,
                new_pid=None,
                stale_lock_healed=False,
                duplicate_spawns=0,
                backoff_sec=0.0,
                reason="disabled",
                crash_count=state.crash_count,
            )

        now = float(now_ts) if now_ts is not None else float(self._clock())
        inspection = inspect_pid_lock(
            spec.pid_path,
            expected_markers=spec.expected_markers,
            expected_repo_dir=spec.expected_repo_dir,
            pid_alive_fn=self._pid_alive_fn,
            identity_fn=self._identity_fn,
        )

        if inspection.is_active:
            active_pid = validate_exact_numeric_pid(inspection.pid)
            if active_pid is not None:
                return ReconcileAction(
                    name=spec.name,
                    action="healthy",
                    previous_pid=active_pid,
                    new_pid=None,
                    stale_lock_healed=False,
                    duplicate_spawns=0,
                    backoff_sec=0.0,
                    reason="active",
                    crash_count=state.crash_count,
                )

        stale_lock_healed = False
        if inspection.is_stale:
            reclaim_result = reclaim_stale_lockfile(
                spec.pid_path,
                expected_markers=spec.expected_markers,
                expected_repo_dir=spec.expected_repo_dir,
                pid_alive_fn=self._pid_alive_fn,
                identity_fn=self._identity_fn,
            )
            if reclaim_result.get("reclaimed"):
                stale_lock_healed = True
                state.total_healed_locks += 1

        if now < state.next_allowed_spawn_ts:
            remaining = round(state.next_allowed_spawn_ts - now, 3)
            return ReconcileAction(
                name=spec.name,
                action="backoff_waiting",
                previous_pid=inspection.pid,
                new_pid=None,
                stale_lock_healed=stale_lock_healed,
                duplicate_spawns=0,
                backoff_sec=remaining,
                reason="backoff_active",
                crash_count=state.crash_count,
            )

        try:
            spawn_result = spawn_fn()
        except Exception as exc:  # noqa: BLE001
            state.crash_count += 1
            backoff_sec = self._compute_backoff(state.crash_count)
            state.last_spawn_ts = now
            state.next_allowed_spawn_ts = now + backoff_sec
            return ReconcileAction(
                name=spec.name,
                action="spawn_failed",
                previous_pid=inspection.pid,
                new_pid=None,
                stale_lock_healed=stale_lock_healed,
                duplicate_spawns=0,
                backoff_sec=round(backoff_sec, 3),
                reason=f"spawn_error:{type(exc).__name__}",
                crash_count=state.crash_count,
            )

        new_pid = _extract_pid(spawn_result)
        state.crash_count += 1
        state.total_spawns += 1
        backoff_sec = self._compute_backoff(state.crash_count)
        state.last_spawn_ts = now
        state.next_allowed_spawn_ts = now + backoff_sec
        state.last_pid = new_pid
        return ReconcileAction(
            name=spec.name,
            action="resurrected",
            previous_pid=inspection.pid,
            new_pid=new_pid,
            stale_lock_healed=stale_lock_healed,
            duplicate_spawns=0,
            backoff_sec=round(backoff_sec, 3),
            reason="resurrected",
            crash_count=state.crash_count,
        )

    def heal_lock_dir(
        self,
        lock_dir: Path | str,
        *,
        ttl_sec: float = DEFAULT_LOCK_TTL_SEC,
        now_ts: float | None = None,
        receipt_path: Path | str | None = None,
        recursive: bool = False,
    ) -> dict[str, Any]:
        """Sweep and heal dead-PID or TTL-expired daemon/transaction lockfiles."""
        eff_now = float(now_ts) if now_ts is not None else float(self._clock())
        return heal_expired_daemon_locks(
            lock_dir,
            ttl_sec=ttl_sec,
            now_ts=eff_now,
            pid_alive_fn=self._pid_alive_fn,
            identity_fn=self._identity_fn,
            receipt_path=receipt_path,
            recursive=recursive,
        )

    def reconcile_all(
        self,
        specs: Sequence[DesiredDaemonSpec],
        *,
        spawn_fn_factory: Callable[[DesiredDaemonSpec], Callable[[], Any]],
        now_ts: float | None = None,
        lock_dir: Path | str | None = None,
        lock_ttl_sec: float = DEFAULT_LOCK_TTL_SEC,
        lock_receipt_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Reconcile every desired daemon spec and return a structured summary."""
        now = float(now_ts) if now_ts is not None else float(self._clock())
        lock_healing: dict[str, Any] | None = None
        if lock_dir is not None:
            lock_healing = self.heal_lock_dir(
                lock_dir,
                ttl_sec=lock_ttl_sec,
                now_ts=now,
                receipt_path=lock_receipt_path,
            )
        actions = [
            self.reconcile_one(spec, spawn_fn=spawn_fn_factory(spec), now_ts=now)
            for spec in specs
        ]
        summary: dict[str, int] = {}
        for item in actions:
            summary[item.action] = summary.get(item.action, 0) + 1
        result: dict[str, Any] = {
            "ok": True,
            "timestamp": now,
            "total": len(actions),
            "counts": summary,
            "actions": [item.to_dict() for item in actions],
        }
        if lock_healing is not None:
            result["lock_healing"] = lock_healing
        return result


__all__ = [
    "MAX_VALID_PID",
    "DesiredDaemonSpec",
    "ReconcileAction",
    "ReconcileState",
    "SupervisorReconciler",
    "heal_expired_daemon_locks",
    "safe_exact_pid_kill",
    "validate_exact_numeric_pid",
]
