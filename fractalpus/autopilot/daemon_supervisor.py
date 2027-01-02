"""Unified Autopilot Daemon Supervisor for Fractalpus.

Coordinates the autonomic subsystems under a single crash-safe PID lock,
dynamic RAM/CPU/429 backpressure governor (zero invented static caps), and
atomic heartbeat status file (``.ops/autopilot_daemon.json``).

Decomposed via Strangler-Fig cells under ``fractalpus/autopilot/supervisor_cells/``
(SING-37A, #9931, Epic #9928). All patchable symbols remain on this facade and
are resolved dynamically by every cell at call time.
"""

from __future__ import annotations

import atexit
import dataclasses
import os  # noqa: F401 - facade collaborator resolved dynamically by supervisor_cells
import signal  # noqa: F401 - facade collaborator resolved dynamically by supervisor_cells
import subprocess
import sys  # noqa: F401 - facade collaborator resolved dynamically by supervisor_cells
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fractalpus.subprocess_utils as _subprocess_utils
from fractalpus.autopilot.ci_triage_v2 import CITriageSniperV2  # noqa: F401
from fractalpus.autopilot.cross_os_proc import (
    DEFAULT_AUTOPILOT_MARKERS,
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_PROCESS_GROUP,
    WIN32_DETACHED_PROCESS,
    CrashRestartPolicy,
    ProcessIdentity,
    SupervisorSelfHealer,
    build_pid_lock_payload,  # noqa: F401
    get_process_identity,
    inspect_pid_lock,  # noqa: F401
    interprocess_file_lock,  # noqa: F401
    is_pid_alive,
    reclaim_stale_lockfile,  # noqa: F401
    spawn_detached_process,
    utc_iso,
    verify_process_ownership,
    win32_job_independent,
)
from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,  # noqa: F401
    resolve_default_shifts_dir,
)
from fractalpus.autopilot.merge_train_v2 import MergeTrainDaemonV2  # noqa: F401
from fractalpus.autopilot.os_backpressure_wave_governor import (
    evaluate_wave_admission,  # noqa: F401
)
from fractalpus.autopilot.subsystems import discover_autopilot_subsystems
from fractalpus.autopilot.subsystems.constitution_evolve import (
    run_constitution_evolve_tick,  # noqa: F401
)
from fractalpus.autopilot.subsystems.doctrine_capture import (
    run_doctrine_capture_tick,  # noqa: F401
)
from fractalpus.autopilot.subsystems.rsi_living import run_rsi_living_tick  # noqa: F401
from fractalpus.autopilot.supervisor_cells import (
    lock_and_pid_cell as _lock_cell,
)
from fractalpus.autopilot.supervisor_cells import (
    recovery_policy_cell as _recovery_cell,
)
from fractalpus.autopilot.supervisor_cells import (
    subsystem_runners_cell as _runners_cell,
)
from fractalpus.autopilot.supervisor_cells import (
    telemetry_status_cell as _telemetry_cell,
)
from fractalpus.autopilot.supervisor_cells import (
    tick_scheduler_cell as _scheduler_cell,
)
from fractalpus.autopilot.supervisor_reconciler import (
    DesiredDaemonSpec,
    SupervisorReconciler,
    safe_exact_pid_kill,
    validate_exact_numeric_pid,
)
from fractalpus.autopilot.supervisor_restart_cell import (
    RestartBackoffPolicy,
    RestartBackoffState,
    cleanup_orphan_pids,
    cleanup_stale_pid_lock,
    compute_restart_backoff_seconds,
    exact_pid_kill,
    is_pid_alive_cross_os,
    probe_daemon_health,
    read_pid_lock_file,
)
from fractalpus.autopilot.supervisor_restart_cell import (
    is_autopilot_process as _is_autopilot_process_impl,
)
from fractalpus.autopilot.supervisor_restart_cell import (
    parse_valid_pid as _parse_valid_pid,  # noqa: F401
)
from fractalpus.autopilot.supervisor_restart_cell import (
    require_finite_float as _require_finite_float,
)
from fractalpus.autopilot.supervisor_restart_cell import (
    terminate_pid as _terminate_pid_impl,
)
from fractalpus.autopilot.supervisor_restart_cell import (
    terminate_process_tree as _terminate_process_tree_impl,
)
from fractalpus.autopilot.tick_organ_wiring import (
    run_autopilot_tick_wiring,  # noqa: F401
)
from fractalpus.autopilot.ticks import run_autopilot_ticks  # noqa: F401
from fractalpus.autopilot.ticks.speculative_tick import (
    run_speculative_tick,  # noqa: F401
)
from fractalpus.hook_isolation_canary import run_hook_isolation_canary  # noqa: F401
from fractalpus.mcp_server.live_state import (
    ack_serving_process_generation,  # noqa: F401
    read_mcp_server_live,  # noqa: F401
    read_upgrade_epoch,  # noqa: F401
    resolve_head_commit_sha,  # noqa: F401
)
from fractalpus.plugin_recovery import (
    backup_path,  # noqa: F401
    is_link,  # noqa: F401
    plugin_lock,  # noqa: F401
    plugin_state_dir,  # noqa: F401
    quarantine_and_restore,  # noqa: F401
)
from fractalpus.strangler_cells import daemon_supervisor_helpers as _ds_helpers
from fractalpus.subprocess_utils import (
    WIN32_CREATE_NEW_CONSOLE,
    WIN32_CREATE_NO_WINDOW,
    windows_pythonw_executable,  # noqa: F401
    windows_silent_subprocess_kwargs,
)
from fractalpus.upgrade_cells.fleet_upgrade_convergence import (
    verify_fleet_convergence,  # noqa: F401
)

try:
    from fractalpus.local_self_upgrade import DEFAULT_UPGRADE_BUDGET_SECONDS
except ImportError:  # pragma: no cover - defensive fallback
    DEFAULT_UPGRADE_BUDGET_SECONDS = 180.0

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional dependency
    psutil = None

try:
    from fractalpus.autopilot.heartbeat_cells.fast_ticks import (
        fast_heartbeat_check,
        fast_smartscript_crystallizer_prefilter,
    )
except ImportError:  # pragma: no cover - optional fast-tick module
    fast_heartbeat_check = None  # type: ignore[assignment]
    fast_smartscript_crystallizer_prefilter = None  # type: ignore[assignment]

SUBSYSTEM_NAMES: tuple[str, ...] = (
    "merge_train",
    "heartbeat",
    "ci_triage",
    "orphan_reaper",
    "stigmergic_reaper",
    "cerebellum",
    "local_self_upgrade",
    "smartscript_canary",
    "reopen_radar",
    "blind_witness",
    "faculty_formation",
    "immortality",
    "disk_worktree_watchdog",
    "restart_reviver",
    "tick_organ_wiring",
)

AUTOPILOT_PRESETS: dict[str, tuple[str, ...] | None] = dict(_ds_helpers.AUTOPILOT_PRESETS)


def resolve_preset_subsystems(
    preset: str | None,
    subsystems: Sequence[str] | None = None,
) -> list[str] | None:
    """Resolve ``--preset <watchdog|safe|full>`` and optional ``--subsystems`` into a list."""
    return _ds_helpers.resolve_preset_subsystems(preset, subsystems, presets=AUTOPILOT_PRESETS)


DEFAULT_SUBSYSTEM_CADENCES: dict[str, float] = {
    "merge_train": 5.0,
    "heartbeat": 15.0,
    "ci_triage": 30.0,
    "orphan_reaper": 60.0,
    "stigmergic_reaper": 60.0,
    "cerebellum": 120.0,
    "local_self_upgrade": 60.0,
    "smartscript_canary": 900.0,
    "reopen_radar": 300.0,
    "blind_witness": 600.0,
    "faculty_formation": 900.0,
    "immortality": 120.0,
    "disk_worktree_watchdog": 300.0,
    "restart_reviver": 180.0,
    "tick_organ_wiring": 120.0,
}

DEFAULT_SUBSYSTEM_TIMEOUT_SECONDS: float = 30.0
DEFAULT_UPGRADE_ROLLBACK_MARGIN_SECONDS: float = 60.0
DEFAULT_SUBSYSTEM_TIMEOUTS: dict[str, float] = {
    "local_self_upgrade": float(DEFAULT_UPGRADE_BUDGET_SECONDS)
    + DEFAULT_UPGRADE_ROLLBACK_MARGIN_SECONDS,
}
DEFAULT_SUBSYSTEM_LEASE_MULTIPLIER: float = 2.0
DEFAULT_LOCAL_UPGRADE_DEBOUNCE_SECONDS: float = 90.0

_HOOK_HEAL_IN_PROGRESS_LOCK = threading.Lock()
_HOOK_HEAL_IN_PROGRESS: set[str] = set()

SUBPROCESS_ISOLATED_SUBSYSTEMS: frozenset[str] = frozenset(
    {"local_self_upgrade", "release_train", "doctrine_capture"}
)
ASYNC_BACKGROUND_SUBSYSTEMS: frozenset[str] = frozenset(
    {
        "heartbeat",
        "ci_triage",
        "smartscript_canary",
        "restart_reviver",
        "local_self_upgrade",
        "orphan_reaper",
        "doctrine_capture",
        "proprioception",
        "rsi_living",
        "disk_worktree_watchdog",
        "tick_organ_wiring",
        "smartscript_crystallizer",
    }
)

_ISOLATED_SUBSYSTEM_WORKER_CODE: str = (
    "import importlib, json, sys; from pathlib import Path; "
    "from fractalpus.autopilot.daemon_supervisor import install_daemon_silent_subprocess_guard; "
    "install_daemon_silent_subprocess_guard()\n"
    "try:\n"
    "    mod = importlib.import_module(sys.argv[1]);\n"
    "    fn = getattr(mod, sys.argv[2]);\n"
    "    res = fn(Path(sys.argv[3]), json.loads(sys.argv[4]));\n"
    "    print(json.dumps(res if isinstance(res, dict) else {'status': 'ok', 'result': res}))\n"
    "except ModuleNotFoundError as exc:\n"
    "    missing = getattr(exc, 'name', None) or ''\n"
    "    if missing.startswith('fractalpus.benchmarks') or 'fractalpus.benchmarks' in str(exc):\n"
    "        print(json.dumps({'ok': True, 'status': 'skipped_optional_dependency', 'missing_module': missing or 'fractalpus.benchmarks', 'error': str(exc)}))\n"
    "    else:\n"
    "        raise\n"
)

_LOCAL_SELF_UPGRADE_WORKER_CODE: str = (
    "import importlib, json, sys; from pathlib import Path; "
    "mod = importlib.import_module('fractalpus.local_self_upgrade'); "
    "fn = getattr(mod, 'run_local_self_upgrade', None) or getattr(mod, 'upgrade_local_main', None) or getattr(mod, 'run_upgrade', None); "
    "repo = Path(sys.argv[1]); "
    "res = fn(repo_root=repo, dry_run=False) if callable(fn) else {'status': 'unavailable', 'reason': 'local_self_upgrade_entrypoint_missing'}; "
    "print(json.dumps(res if isinstance(res, dict) else {'status': 'ok', 'result': res}))"
)

_ORIGINAL_SUBPROCESS_POPEN: Any = None
WIN32_BELOW_NORMAL_PRIORITY_CLASS: int = _ds_helpers.WIN32_BELOW_NORMAL_PRIORITY_CLASS
WIN32_PROCESS_MODE_BACKGROUND_BEGIN: int = _ds_helpers.WIN32_PROCESS_MODE_BACKGROUND_BEGIN
DEFAULT_ASYNC_GRACE_SECONDS: float = 0.05
_CURRENT_IN_FLIGHT_STATE = threading.local()


def _apply_silent_popen_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    return _ds_helpers.apply_silent_popen_kwargs(
        kwargs,
        detached_flag=WIN32_DETACHED_PROCESS,
        new_console_flag=WIN32_CREATE_NEW_CONSOLE,
        no_window_flag=WIN32_CREATE_NO_WINDOW,
    )


def apply_windows_background_priority(
    *, platform: str | None = None, kernel32: Any | None = None
) -> dict[str, Any]:
    return _ds_helpers.apply_windows_background_priority(platform=platform, kernel32=kernel32)


def install_daemon_silent_subprocess_guard(*, platform: str | None = None) -> bool:
    return _lock_cell.install_daemon_silent_subprocess_guard(platform=platform)


def uninstall_daemon_silent_subprocess_guard() -> bool:
    return _lock_cell.uninstall_daemon_silent_subprocess_guard()


def _resolve_windowless_executable(executable: str | Path) -> str:
    shared_helper = getattr(_subprocess_utils, "resolve_windowless_executable", None)
    return _ds_helpers.resolve_windowless_executable(executable, shared_helper=shared_helper)


def _stat_sig(path: Path) -> tuple[int, int] | None:
    return _ds_helpers.stat_sig(path)


def _dir_sig(path: Path) -> tuple[int, int, int]:
    return _ds_helpers.dir_sig(path)


def _compute_repo_activity_fingerprint(
    repo_dir: Path | str, shifts_dir: Path | str | None = None
) -> tuple[Any, ...]:
    return _ds_helpers.compute_repo_activity_fingerprint(repo_dir, shifts_dir=shifts_dir)


def _count_active_shift_cards(shifts_dir: Path | str | None) -> int:
    return _ds_helpers.count_active_shift_cards(shifts_dir)


def current_cancel_event() -> threading.Event | None:
    """Return the cooperative cancel_event for the currently executing in-flight worker, if any."""
    state = getattr(_CURRENT_IN_FLIGHT_STATE, "state", None)
    if isinstance(state, dict):
        evt = state.get("cancel_event")
        if isinstance(evt, threading.Event):
            return evt
    return None


def _terminate_process_tree(proc: Any) -> bool:
    return _terminate_process_tree_impl(proc, subprocess_kwargs_fn=windows_silent_subprocess_kwargs)


def _win32_job_independent(proc: subprocess.Popen[Any]) -> bool | None:
    return win32_job_independent(proc)


def _spawn_background_daemon(
    cmd: Sequence[str], *, cwd: Path | str, stderr_fh: Any, platform: str | None = None
) -> tuple[Any, dict[str, Any]]:
    resolved_cmd = list(cmd)
    if resolved_cmd:
        resolved_cmd[0] = _resolve_windowless_executable(resolved_cmd[0])
    return spawn_detached_process(
        resolved_cmd, cwd=cwd, stderr_fh=stderr_fh, platform=platform, silent_no_window=True
    )


def _now_ts() -> float:
    return time.time()


def _utc_iso(ts: float | None = None) -> str:
    return utc_iso(ts if ts is not None else _now_ts())


def _is_transient_windows_replace_error(exc: OSError) -> bool:
    return _ds_helpers.is_transient_windows_replace_error(exc)


def _atomic_write_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    max_retries: int = 6,
    base_delay_sec: float = 0.02,
    max_delay_sec: float = 0.5,
    replace_fn: Callable[[str | Path, str | Path], Any] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
) -> Path:
    return _ds_helpers.atomic_write_json(
        path,
        payload,
        max_retries=max_retries,
        base_delay_sec=base_delay_sec,
        max_delay_sec=max_delay_sec,
        replace_fn=replace_fn,
        sleep_fn=sleep_fn,
    )


def _read_json(path: Path, default: Any) -> Any:
    return _ds_helpers.read_json(path, default)


def _resolve_default_shifts_dir(repo_dir: Path | str) -> Path:
    return resolve_default_shifts_dir(repo_dir)


def _is_autopilot_process(pid: int) -> bool | None:
    return _is_autopilot_process_impl(
        pid, identity_fn=get_process_identity, expected_markers=DEFAULT_AUTOPILOT_MARKERS
    )


def _terminate_pid(
    pid: int,
    *,
    lock_data: Mapping[str, Any] | None = None,
    expected_repo_dir: Path | str | None = None,
    identity_fn: Callable[[int], ProcessIdentity | None] | None = None,
) -> bool:
    return _terminate_pid_impl(
        pid,
        lock_data=lock_data,
        expected_repo_dir=expected_repo_dir,
        identity_fn=identity_fn or get_process_identity,
        verify_ownership_fn=verify_process_ownership,
        psutil_module=psutil,
    )


@dataclass
class PIDLockInfo:
    """Metadata describing the daemon PID lock state."""

    pid: int
    started_utc: str
    path: str
    alive: bool
    stale_recovered: bool = False
    already_running: bool = False
    recovery_reason: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class SubsystemReceipt:
    """Structured execution receipt for a single coordinated subsystem."""

    name: str
    ok: bool
    status: str
    ran_utc: str
    duration_ms: float
    cadence_sec: float
    summary: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class DaemonTickResult:
    """Structured receipt for a single AutopilotDaemonSupervisor tick."""

    pid: int
    status: str
    started_utc: str
    last_tick_utc: str
    tick_count: int
    dry_run: bool
    duration_ms: float
    backpressure: dict[str, Any]
    subsystems: dict[str, dict[str, Any]]
    last_errors: list[str] = field(default_factory=list)
    active_subsystems: list[str] = field(default_factory=list)
    shifts_dir: str = ""
    tick_cells: dict[str, Any] = field(default_factory=dict)
    phase_timings_ms: dict[str, float] = field(
        default_factory=lambda: {"hud_ms": 0.0, "smartscript_ms": 0.0, "ci_ms": 0.0, "release_ms": 0.0}
    )

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class AutopilotDaemonSupervisor:
    """Unified background daemon supervisor coordinating all autopilot subsystems."""

    def __init__(
        self,
        repo_dir: Path | str | None = None,
        *,
        interval_seconds: float = 5.0,
        pid_path: Path | str | None = None,
        status_path: Path | str | None = None,
        stop_path: Path | str | None = None,
        shifts_dir: Path | str | None = None,
        subsystems: Sequence[str] | None = None,
        governor: DynamicResourceGovernor | None = None,
        cadences: Mapping[str, float] | None = None,
        subsystem_timeout_seconds: float = DEFAULT_SUBSYSTEM_TIMEOUT_SECONDS,
        subsystem_timeouts: Mapping[str, float] | None = None,
        subsystem_lease_ttl_seconds: float | None = None,
        subsystem_lease_ttls: Mapping[str, float] | None = None,
        local_upgrade_debounce_seconds: float = DEFAULT_LOCAL_UPGRADE_DEBOUNCE_SECONDS,
        clock: Callable[[], float] = _now_ts,
        sleep_fn: Callable[[float], None] = time.sleep,
        pid_alive_checker: Callable[[int], bool] = is_pid_alive,
        identity_fn: Callable[[int], ProcessIdentity | None] | None = None,
        force_merge_train: bool = False,
        crash_restart_policy: CrashRestartPolicy | None = None,
        defer_upgrade_if_active: bool = True,
        re_exec_spawn_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).expanduser().resolve() if repo_dir else Path.cwd().resolve()
        self.interval_seconds = _require_finite_float("interval_seconds", interval_seconds, min_value=0.05)
        self.force_merge_train = bool(force_merge_train)
        self.defer_upgrade_if_active: bool = bool(defer_upgrade_if_active)
        self._re_exec_spawn_fn: Callable[..., Any] | None = re_exec_spawn_fn
        self._upgrade_sha_lock = threading.Lock()
        self._last_activated_artifact_sha: str | None = None
        self._last_serving_generation_ack: dict[str, Any] | None = None
        self.pid_path = Path(pid_path) if pid_path else (self.repo_dir / ".ops" / "autopilot_daemon.pid")
        self.status_path = Path(status_path) if status_path else (self.repo_dir / ".ops" / "autopilot_daemon.json")
        self.stop_path = Path(stop_path) if stop_path else (self.repo_dir / ".ops" / "autopilot_daemon.stop")
        self._discovered_subsystems: dict[str, dict[str, Any]] = discover_autopilot_subsystems()
        all_valid_names: tuple[str, ...] = tuple(dict.fromkeys((*SUBSYSTEM_NAMES, *self._discovered_subsystems.keys())))
        self._all_subsystem_names: tuple[str, ...] = all_valid_names
        if subsystems is None:
            self.active_subsystems: tuple[str, ...] = all_valid_names
        else:
            seen: list[str] = []
            unknown: list[str] = []
            for item in subsystems:
                name = str(item).strip()
                if not name:
                    continue
                if name not in all_valid_names:
                    if name not in unknown:
                        unknown.append(name)
                    continue
                if name not in seen:
                    seen.append(name)
            if unknown:
                raise ValueError(
                    f"Unknown autopilot subsystem(s): {', '.join(unknown)}. Valid subsystems: {', '.join(all_valid_names)}."
                )
            if not seen:
                raise ValueError(
                    f"At least one autopilot subsystem is required. Valid subsystems: {', '.join(all_valid_names)}."
                )
            self.active_subsystems = tuple(seen)
        self.shifts_dir = Path(shifts_dir).expanduser() if shifts_dir is not None else _resolve_default_shifts_dir(self.repo_dir)
        self._clock = clock
        self._sleep = sleep_fn
        self._pid_alive = pid_alive_checker
        self._identity_fn = identity_fn
        self.governor = governor if governor is not None else DynamicResourceGovernor(
            repo_root=self.repo_dir, worktree_probe=_lock_cell.make_fast_worktree_probe(self), clock=self._clock
        )
        self.cadences: dict[str, float] = dict(DEFAULT_SUBSYSTEM_CADENCES)
        for _name, _spec in self._discovered_subsystems.items():
            self.cadences.setdefault(_name, _require_finite_float(f"cadences[{_name!r}]", _spec["cadence_sec"], min_value=0.0))
        if cadences:
            for k, v in cadences.items():
                if k in self.cadences:
                    self.cadences[k] = _require_finite_float(f"cadences[{k!r}]", v, min_value=0.0)
        self.subsystem_timeout_seconds: float = _require_finite_float(
            "subsystem_timeout_seconds", subsystem_timeout_seconds, min_value=0.05
        )
        self.subsystem_timeouts: dict[str, float] = {
            **DEFAULT_SUBSYSTEM_TIMEOUTS,
            **{
                _name: _require_finite_float(f"subsystem_timeouts[{_name!r}]", _spec["timeout_sec"], min_value=0.05)
                for _name, _spec in self._discovered_subsystems.items()
                if _name not in DEFAULT_SUBSYSTEM_TIMEOUTS
            },
            **{k: _require_finite_float(f"subsystem_timeouts[{k!r}]", v, min_value=0.05) for k, v in (subsystem_timeouts or {}).items()},
        }
        self.subsystem_lease_ttl_seconds: float | None = (
            _require_finite_float("subsystem_lease_ttl_seconds", subsystem_lease_ttl_seconds, min_value=0.05)
            if subsystem_lease_ttl_seconds is not None
            else None
        )
        self.subsystem_lease_ttls: dict[str, float] = {
            k: _require_finite_float(f"subsystem_lease_ttls[{k!r}]", v, min_value=0.05)
            for k, v in (subsystem_lease_ttls or {}).items()
        }
        self.local_upgrade_debounce_seconds: float = _require_finite_float(
            "local_upgrade_debounce_seconds", local_upgrade_debounce_seconds, min_value=0.0
        )
        self._started_utc: str = _utc_iso(self._clock())
        self._tick_count: int = 0
        self._last_run_ts: dict[str, float] = {}
        self._last_receipts: dict[str, dict[str, Any]] = {}
        self._tick_cells_last_run_ts: dict[str, float] = {}
        self._last_tick_cells: dict[str, Any] = {}
        self._in_flight: dict[str, dict[str, Any]] = {}
        self._async_pending: dict[str, dict[str, Any]] = {}
        self._in_flight_lock = threading.Lock()
        self._evicted_lease_count: dict[str, int] = {}
        self.async_subsystems: frozenset[str] = ASYNC_BACKGROUND_SUBSYSTEMS
        self._async_grace_seconds: float = DEFAULT_ASYNC_GRACE_SECONDS
        self._last_eviction: dict[str, dict[str, Any]] = {}
        self._last_merge_seen_ts: float | None = None
        self._stop_requested: bool = False
        self._hook_watchdog: threading.Thread | None = None
        self._last_hook_watchdog_event: dict[str, Any] | None = None
        self._next_hook_check = 0.0
        self._live_cfg_cache_sig: tuple[int, int] | None = None
        self._live_cfg_cache_data: dict[str, Any] = {}
        self._idle_streak: int = 0
        self._last_idle_fingerprint: tuple[Any, ...] | None = None
        self.idle_backoff_ceiling_sec: float = 300.0
        self._last_idle_backoff_sec: float = self.interval_seconds
        self._self_healer = SupervisorSelfHealer(policy=crash_restart_policy, clock=self._clock, pid_alive_fn=self._pid_alive)
        self._reconciler = SupervisorReconciler(pid_alive_fn=self._pid_alive, identity_fn=self._get_identity_fn(), clock=self._clock)
        atexit.register(self._terminate_all_in_flight_processes)

    def check_and_heal_plugin_hooks(
        self, installed_plugin_dir: Path | str | None = None, *, lock_timeout_s: float = 0.0
    ) -> dict[str, Any]:
        return _recovery_cell.check_and_heal_plugin_hooks(self, installed_plugin_dir, lock_timeout_s=lock_timeout_s)

    def _schedule_hook_watchdog(self, now_ts: float) -> None:
        return _recovery_cell.schedule_hook_watchdog(self, now_ts)

    def _get_identity_fn(self) -> Callable[[int], ProcessIdentity | None]:
        return self._identity_fn or get_process_identity

    def _read_pid_lock(self) -> dict[str, Any] | None:
        return _lock_cell.read_pid_lock(self)

    def acquire_pid_lock(self) -> PIDLockInfo:
        return _lock_cell.acquire_pid_lock(self)

    def release_pid_lock(self) -> None:
        return _lock_cell.release_pid_lock(self)

    def self_heal_daemon(
        self,
        *,
        spawn_fn: Callable[[], Any] | None = None,
        expected_markers: Sequence[str] | None = None,
        policy: CrashRestartPolicy | None = None,
    ) -> dict[str, Any]:
        return _lock_cell.self_heal_daemon(self, spawn_fn=spawn_fn, expected_markers=expected_markers, policy=policy)

    def reconcile_desired_state(
        self,
        *,
        spawn_fn: Callable[[], Any] | None = None,
        expected_markers: Sequence[str] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        return _lock_cell.reconcile_desired_state(self, spawn_fn=spawn_fn, expected_markers=expected_markers, now_ts=now_ts)

    def evaluate_backpressure(self) -> dict[str, Any]:
        return _telemetry_cell.evaluate_backpressure(self)

    def _run_merge_train(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_merge_train(self, dry_run=dry_run)

    def _run_heartbeat(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_heartbeat(self, dry_run=dry_run)

    def _run_ci_triage(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_ci_triage(self, dry_run=dry_run)

    def _run_orphan_reaper(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_orphan_reaper(self, dry_run=dry_run)

    def _run_stigmergic_reaper(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_stigmergic_reaper(self, dry_run=dry_run)

    def _run_cerebellum(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_cerebellum(self, dry_run=dry_run)

    def _latest_merge_event_ts(self) -> float | None:
        return _ds_helpers.latest_merge_event_ts(self.repo_dir, self._last_merge_seen_ts)

    def _ensure_job_guard(self) -> Any:
        return _lock_cell.ensure_job_guard(self)

    def _close_job_guard(self) -> None:
        return _lock_cell.close_job_guard(self)

    def _run_killable_subprocess(self, cmd: Sequence[str], *, cwd: Path | None = None) -> dict[str, Any]:
        return _lock_cell.run_killable_subprocess(self, cmd, cwd=cwd)

    def _resolve_current_package_version(self) -> str:
        return _ds_helpers.resolve_current_package_version(self.repo_dir)

    def ack_serving_generation(
        self,
        *,
        loaded_generation: int | str | None = None,
        loaded_generation_sha256: str = "",
        commit_sha: str = "",
        native_binary_sha256: str = "",
        wheel_sha256: str = "",
        version: str = "",
        serving_pid: int | None = None,
        resolve_git_sha: bool = True,
    ) -> dict[str, Any]:
        return _recovery_cell.ack_serving_generation(
            self,
            loaded_generation=loaded_generation,
            loaded_generation_sha256=loaded_generation_sha256,
            commit_sha=commit_sha,
            native_binary_sha256=native_binary_sha256,
            wheel_sha256=wheel_sha256,
            version=version,
            serving_pid=serving_pid,
            resolve_git_sha=resolve_git_sha,
        )

    def trigger_self_re_exec(
        self,
        *,
        upgrade_result: Mapping[str, Any] | None = None,
        dry_run: bool = False,
        spawn_fn: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        return _recovery_cell.trigger_self_re_exec(
            self, upgrade_result=upgrade_result, dry_run=dry_run, spawn_fn=spawn_fn
        )

    _self_re_exec = trigger_self_re_exec

    def _run_local_self_upgrade(self, *, dry_run: bool, defer_if_active: bool = False) -> dict[str, Any]:
        return _recovery_cell.run_local_self_upgrade(self, dry_run=dry_run, defer_if_active=defer_if_active)

    def _run_smartscript_canary(self, *, dry_run: bool) -> dict[str, Any]:
        return _ds_helpers.run_smartscript_canary(self.repo_dir, dry_run=dry_run)

    def _run_reopen_radar(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_reopen_radar(self, dry_run=dry_run)

    def _run_blind_witness(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_blind_witness(self, dry_run=dry_run)

    def _run_faculty_formation(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_faculty_formation(self, dry_run=dry_run)

    def _run_immortality(self, *, dry_run: bool) -> dict[str, Any]:
        return _ds_helpers.run_immortality_cycle(
            self.repo_dir, pid_alive_fn=self._pid_alive, clock=self._clock, dry_run=dry_run
        )

    def _run_disk_worktree_watchdog(self, *, dry_run: bool) -> dict[str, Any]:
        return _ds_helpers.run_disk_worktree_watchdog_cycle(
            self.repo_dir, shifts_dir=self.shifts_dir, dry_run=dry_run
        )

    def _run_restart_reviver(self, *, dry_run: bool) -> dict[str, Any]:
        return _recovery_cell.run_restart_reviver(self, dry_run=dry_run)

    def _wrap_discovered_subsystem(
        self, name: str, run_fn: Callable[[Path, Mapping[str, Any]], Any]
    ) -> Callable[..., dict[str, Any]]:
        return _runners_cell.wrap_discovered_subsystem(self, name, run_fn)

    def _run_tick_organ_wiring(self, *, dry_run: bool) -> dict[str, Any]:
        return _runners_cell.run_tick_organ_wiring(self, dry_run=dry_run)

    def _subsystem_handlers(self) -> dict[str, Callable[..., dict[str, Any]]]:
        return _runners_cell.build_subsystem_handlers(self)

    def _timeout_for_subsystem(self, name: str) -> float:
        return _scheduler_cell.timeout_for_subsystem(self, name)

    def _lease_ttl_for_subsystem(self, name: str) -> float:
        return _scheduler_cell.lease_ttl_for_subsystem(self, name)

    def _evict_if_expired_locked(
        self, name: str, existing: dict[str, Any], *, now_mono: float, now_ts: float
    ) -> bool:
        return _scheduler_cell.evict_if_expired_locked(self, name, existing, now_mono=now_mono, now_ts=now_ts)

    def _terminate_all_in_flight_processes(self) -> None:
        return _scheduler_cell.terminate_all_in_flight_processes(self)

    def evict_expired_in_flight(self, name: str | None = None) -> list[str]:
        return _scheduler_cell.evict_expired_in_flight(self, name=name)

    def lease_health(self) -> dict[str, Any]:
        return _telemetry_cell.lease_health(self)

    def _check_stalled_in_flight(self, name: str, now_ts: float) -> SubsystemReceipt | None:
        return _scheduler_cell.check_stalled_in_flight(self, name, now_ts)

    def _start_isolated_subsystem(
        self, name: str, handler: Callable[..., dict[str, Any]], *, dry_run: bool, now_ts: float
    ) -> dict[str, Any] | SubsystemReceipt:
        return _scheduler_cell.start_isolated_subsystem(self, name, handler, dry_run=dry_run, now_ts=now_ts)

    def _finalize_isolated_subsystem(
        self, state: dict[str, Any], *, dry_run: bool, timeout_s: float
    ) -> SubsystemReceipt:
        return _scheduler_cell.finalize_isolated_subsystem(self, state, dry_run=dry_run, timeout_s=timeout_s)

    def _dispatch_subsystem(self, name: str, *, dry_run: bool, now_ts: float, force: bool) -> SubsystemReceipt:
        return _scheduler_cell.dispatch_subsystem(self, name, dry_run=dry_run, now_ts=now_ts, force=force)

    def _dispatch_async_subsystem(
        self,
        name: str,
        handler: Callable[..., dict[str, Any]],
        *,
        dry_run: bool,
        now_ts: float,
        now_iso: str,
        force: bool,
    ) -> SubsystemReceipt:
        return _scheduler_cell.dispatch_async_subsystem(
            self, name, handler, dry_run=dry_run, now_ts=now_ts, now_iso=now_iso, force=force
        )

    def _write_status(self, payload: dict[str, Any]) -> None:
        return _telemetry_cell.write_status(self, payload)

    def _load_live_autopilot_config(self) -> dict[str, Any]:
        return _telemetry_cell.load_live_autopilot_config(self)

    def _is_subsystem_disabled_by_config(self, name: str, live_cfg: Mapping[str, Any]) -> tuple[bool, str]:
        return _telemetry_cell.is_subsystem_disabled_by_config(self, name, live_cfg)

    def tick(self, *, dry_run: bool = False, force_all: bool = True) -> dict[str, Any]:
        return _scheduler_cell.run_tick(self, dry_run=dry_run, force_all=force_all)

    def _should_stop(self) -> bool:
        return self._stop_requested or self.stop_path.is_file()

    def run_forever(self, *, dry_run: bool = False, max_ticks: int | None = None) -> list[dict[str, Any]]:
        return _scheduler_cell.run_forever(self, dry_run=dry_run, max_ticks=max_ticks)

    def start(
        self, *, background: bool = False, dry_run: bool = False, max_ticks: int | None = None
    ) -> dict[str, Any]:
        return _lock_cell.start_daemon(self, background=background, dry_run=dry_run, max_ticks=max_ticks)

    def stop(self, timeout: float = 5.0) -> dict[str, Any]:
        return _lock_cell.stop_daemon(self, timeout=timeout)

    def status(self) -> dict[str, Any]:
        return _telemetry_cell.build_status(self)

    def run_chaos_suite(self, *, dry_run: bool = False, scenarios: Sequence[str] | None = None) -> dict[str, Any]:
        return _recovery_cell.run_chaos_suite(self, dry_run=dry_run, scenarios=scenarios)


__all__ = [
    "AUTOPILOT_PRESETS",
    "DEFAULT_SUBSYSTEM_CADENCES",
    "DEFAULT_SUBSYSTEM_LEASE_MULTIPLIER",
    "DEFAULT_SUBSYSTEM_TIMEOUTS",
    "SUBSYSTEM_NAMES",
    "WIN32_CREATE_BREAKAWAY_FROM_JOB",
    "WIN32_CREATE_NEW_PROCESS_GROUP",
    "WIN32_DETACHED_PROCESS",
    "AutopilotDaemonSupervisor",
    "DaemonTickResult",
    "DesiredDaemonSpec",
    "PIDLockInfo",
    "RestartBackoffPolicy",
    "RestartBackoffState",
    "SubsystemReceipt",
    "SupervisorReconciler",
    "cleanup_orphan_pids",
    "cleanup_stale_pid_lock",
    "compute_restart_backoff_seconds",
    "discover_autopilot_subsystems",
    "exact_pid_kill",
    "install_daemon_silent_subprocess_guard",
    "is_pid_alive",
    "is_pid_alive_cross_os",
    "probe_daemon_health",
    "read_pid_lock_file",
    "resolve_preset_subsystems",
    "safe_exact_pid_kill",
    "uninstall_daemon_silent_subprocess_guard",
    "validate_exact_numeric_pid",
]
