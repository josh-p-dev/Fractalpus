"""Host-Smoothness OS Governor (Issue #4779, Epic #4778).

Provides:
1. Live OS headroom admission control using real CPU and RAM utilization
   (Win32 ``GetSystemTimes`` + ``GlobalMemoryStatusEx`` on Windows;
   ``/proc/stat`` + ``/proc/meminfo`` on Linux; optional ``psutil`` fallback).
   Concurrency is governed strictly by live OS headroom with zero arbitrary
   integer slot caps.
2. Real Windows subprocess priority & Job Object isolation
   (``BELOW_NORMAL_PRIORITY_CLASS``, ``CREATE_NO_WINDOW``,
   ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``) with POSIX ``nice``/``ionice``
   and process-group teardown parity.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from types import TracebackType
from typing import TYPE_CHECKING, Any

from fractalpus.runtime.unattended_hygiene import validate_exact_pid

if TYPE_CHECKING:
    from typing_extensions import Self

# ---------------------------------------------------------------------------
# Win32 Constants (defined unconditionally so callers/tests can inspect them)
# ---------------------------------------------------------------------------

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
CREATE_NO_WINDOW = 0x08000000
PROCESS_MODE_BACKGROUND_BEGIN = 0x00100000
PROCESS_MODE_BACKGROUND_END = 0x00200000

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

PROCESS_TERMINATE = 0x0001
PROCESS_SET_INFORMATION = 0x0200
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

DEFAULT_CPU_THRESHOLD_PCT = 80.0
DEFAULT_RAM_THRESHOLD_PCT = 78.0
DEFAULT_SAMPLE_INTERVAL_SECONDS = 0.05
DEFAULT_BASE_BACKOFF_SECONDS = 0.5
DEFAULT_MAX_BACKOFF_SECONDS = 5.0


# ---------------------------------------------------------------------------
# Win32 ctypes structures & bindings
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    from ctypes import wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _kernel32.GetSystemTimes.argtypes = [
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetSystemTimes.restype = wintypes.BOOL

    _kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
    _kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL

    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE

    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL

    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _kernel32.GetPriorityClass.argtypes = [wintypes.HANDLE]
    _kernel32.GetPriorityClass.restype = wintypes.DWORD

    _kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.SetPriorityClass.restype = wintypes.BOOL

    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE


# ---------------------------------------------------------------------------
# Telemetry & Admission Data Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HeadroomSnapshot:
    """Point-in-time live OS CPU and RAM utilization reading."""

    cpu_pct: float
    ram_pct: float
    source: str
    timestamp: float


@dataclass(frozen=True)
class AdmissionDecision:
    """Structured admission or backpressure decision from live OS headroom."""

    admitted: bool
    cpu_pct: float
    ram_pct: float
    wait_seconds: float
    reason: str
    cpu_threshold_pct: float
    ram_threshold_pct: float
    timestamp: float


# ---------------------------------------------------------------------------
# Live OS Headroom Samplers
# ---------------------------------------------------------------------------


def _filetime_to_int(ft: Any) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _read_win32_system_times() -> tuple[int, int, int]:
    idle = _FILETIME()
    kernel = _FILETIME()
    user = _FILETIME()
    if not _kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return _filetime_to_int(idle), _filetime_to_int(kernel), _filetime_to_int(user)


def _sample_win32_cpu_pct(sample_interval_seconds: float) -> float:
    idle1, kernel1, user1 = _read_win32_system_times()
    time.sleep(max(0.01, sample_interval_seconds))
    idle2, kernel2, user2 = _read_win32_system_times()

    idle_delta = max(0, idle2 - idle1)
    # In Win32 GetSystemTimes, kernel time includes idle time.
    total_delta = max(0, (kernel2 - kernel1) + (user2 - user1))
    if total_delta <= 0:
        return 0.0
    busy_delta = max(0, total_delta - idle_delta)
    return min(100.0, max(0.0, (busy_delta / total_delta) * 100.0))


def _sample_win32_ram_pct() -> float:
    status = _MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not _kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise ctypes.WinError(ctypes.get_last_error())
    if status.ullTotalPhys > 0:
        used = max(0, status.ullTotalPhys - status.ullAvailPhys)
        return min(100.0, max(0.0, (used / status.ullTotalPhys) * 100.0))
    return float(status.dwMemoryLoad)


def _read_proc_stat_cpu() -> tuple[int, int]:
    with open("/proc/stat", encoding="utf-8") as fh:
        first_line = fh.readline().strip()
    parts = first_line.split()
    if len(parts) < 5 or parts[0] != "cpu":
        raise OSError("Unexpected /proc/stat format")
    values = [int(v) for v in parts[1:]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    total = sum(values)
    return idle, total


def _sample_proc_cpu_pct(sample_interval_seconds: float) -> float:
    idle1, total1 = _read_proc_stat_cpu()
    time.sleep(max(0.01, sample_interval_seconds))
    idle2, total2 = _read_proc_stat_cpu()
    total_delta = total2 - total1
    if total_delta <= 0:
        return 0.0
    idle_delta = max(0, idle2 - idle1)
    busy_delta = max(0, total_delta - idle_delta)
    return min(100.0, max(0.0, (busy_delta / total_delta) * 100.0))


def _sample_proc_ram_pct() -> float:
    mem_total = 0
    mem_available = 0
    mem_free = 0
    with open("/proc/meminfo", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("MemTotal:"):
                mem_total = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                mem_available = int(line.split()[1])
            elif line.startswith("MemFree:"):
                mem_free = int(line.split()[1])
    if mem_total <= 0:
        raise OSError("MemTotal not found in /proc/meminfo")
    avail = mem_available if mem_available > 0 else mem_free
    used = max(0, mem_total - avail)
    return min(100.0, max(0.0, (used / mem_total) * 100.0))


def sample_os_headroom(
    sample_interval_seconds: float = DEFAULT_SAMPLE_INTERVAL_SECONDS,
) -> HeadroomSnapshot:
    """Query live OS CPU% and RAM% utilization without third-party dependencies."""
    now = time.time()
    if sys.platform == "win32":
        cpu_pct = _sample_win32_cpu_pct(sample_interval_seconds)
        ram_pct = _sample_win32_ram_pct()
        return HeadroomSnapshot(
            cpu_pct=round(cpu_pct, 2),
            ram_pct=round(ram_pct, 2),
            source="win32",
            timestamp=now,
        )

    if os.path.exists("/proc/stat") and os.path.exists("/proc/meminfo"):
        cpu_pct = _sample_proc_cpu_pct(sample_interval_seconds)
        ram_pct = _sample_proc_ram_pct()
        return HeadroomSnapshot(
            cpu_pct=round(cpu_pct, 2),
            ram_pct=round(ram_pct, 2),
            source="procfs",
            timestamp=now,
        )

    try:
        import psutil  # type: ignore[import-not-found]

        cpu_pct = float(psutil.cpu_percent(interval=max(0.01, sample_interval_seconds)))
        ram_pct = float(psutil.virtual_memory().percent)
        return HeadroomSnapshot(
            cpu_pct=round(cpu_pct, 2),
            ram_pct=round(ram_pct, 2),
            source="psutil",
            timestamp=now,
        )
    except Exception as exc:  # pragma: no cover - non-Windows/non-Linux fallback
        raise RuntimeError(
            "Unable to query live OS headroom: neither Win32, /proc, nor psutil is available."
        ) from exc


# ---------------------------------------------------------------------------
# Priority & Job Object Primitives
# ---------------------------------------------------------------------------


def get_process_priority_class(
    pid_or_handle: int, *, is_handle: bool = False
) -> int | None:
    """Return Win32 priority class for a process (or None on non-Windows)."""
    if sys.platform != "win32":
        return None
    if is_handle:
        priority = int(_kernel32.GetPriorityClass(wintypes.HANDLE(pid_or_handle)))
        if priority == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        return priority

    handle = _kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid_or_handle)
    )
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        priority = int(_kernel32.GetPriorityClass(handle))
        if priority == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        return priority
    finally:
        _kernel32.CloseHandle(handle)


def set_current_process_background_io(enabled: bool = True) -> bool:
    """Toggle Windows background I/O mode on the current process (best-effort)."""
    if sys.platform != "win32":
        return False
    mode = (
        PROCESS_MODE_BACKGROUND_BEGIN if enabled else PROCESS_MODE_BACKGROUND_END
    )
    return bool(_kernel32.SetPriorityClass(_kernel32.GetCurrentProcess(), mode))


class JobObjectGuard:
    """Win32 Job Object configured with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.

    Closing this guard deterministically terminates every process assigned to
    the job object (including grandchild processes), preventing orphans.
    On non-Windows platforms this acts as a safe no-op context manager.
    """

    def __init__(self, name: str | None = None) -> None:
        self._handle: int | None = None
        self._closed = False
        if sys.platform == "win32":
            handle = _kernel32.CreateJobObjectW(None, name)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = _kernel32.SetInformationJobObject(
                handle,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.get_last_error()
                _kernel32.CloseHandle(handle)
                raise ctypes.WinError(err)
            self._handle = int(handle)

    @property
    def handle(self) -> int | None:
        return self._handle

    @property
    def closed(self) -> bool:
        return self._closed

    def assign_process_handle(self, process_handle: int) -> None:
        """Assign an open Win32 process handle to this Job Object."""
        if sys.platform != "win32":
            return
        if self._closed or self._handle is None:
            raise RuntimeError("JobObjectGuard is already closed")
        if not _kernel32.AssignProcessToJobObject(
            wintypes.HANDLE(self._handle), wintypes.HANDLE(process_handle)
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def assign_pid(self, pid: int) -> None:
        """Open a process by validated exact PID and assign it to this Job Object."""
        validated_pid = validate_exact_pid(pid)
        if sys.platform != "win32":
            return
        handle = _kernel32.OpenProcess(
            PROCESS_SET_INFORMATION | PROCESS_TERMINATE, False, validated_pid
        )
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self.assign_process_handle(int(handle))
        finally:
            _kernel32.CloseHandle(handle)

    def close(self) -> None:
        """Close the Job Object handle, terminating all assigned processes."""
        if self._closed:
            return
        self._closed = True
        if sys.platform == "win32" and self._handle is not None:
            handle = self._handle
            self._handle = None
            _kernel32.CloseHandle(wintypes.HANDLE(handle))

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def __del__(self) -> None:
        with suppress(OSError, AttributeError):
            self.close()


class ManagedSubprocess:
    """Host-polite subprocess wrapper with deterministic process-tree cleanup."""

    def __init__(
        self,
        process: subprocess.Popen[Any],
        *,
        job_guard: JobObjectGuard | None = None,
        posix_process_group: bool = False,
    ) -> None:
        self.process = process
        self.job_guard = job_guard
        self._posix_process_group = posix_process_group
        self._closed = False

    @property
    def pid(self) -> int:
        return self.process.pid

    def poll(self) -> int | None:
        return self.process.poll()

    def wait(self, timeout: float | None = None) -> int:
        return self.process.wait(timeout=timeout)

    def close(self, wait_timeout: float = 5.0) -> None:
        """Deterministically terminate the subprocess tree and release handles."""
        if self._closed:
            return
        self._closed = True

        if sys.platform == "win32":
            if self.job_guard is not None:
                self.job_guard.close()
            elif self.process.poll() is None:
                self.process.terminate()
            try:
                self.process.wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=wait_timeout)
            return

        if self.process.poll() is None:
            if self._posix_process_group:
                try:
                    os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
            else:
                self.process.terminate()
            try:
                self.process.wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                if self._posix_process_group:
                    try:
                        os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    self.process.kill()
                self.process.wait(timeout=wait_timeout)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Host-Smoothness OS Governor
# ---------------------------------------------------------------------------


class HostSmoothnessGovernor:
    """Live OS headroom admission controller and host-polite subprocess launcher.

    Admits work strictly based on live OS CPU and RAM headroom (default:
    CPU < 80.0% and RAM < 78.0%) with zero arbitrary integer slot caps.
    """

    def __init__(
        self,
        *,
        cpu_threshold_pct: float = DEFAULT_CPU_THRESHOLD_PCT,
        ram_threshold_pct: float = DEFAULT_RAM_THRESHOLD_PCT,
        sample_interval_seconds: float = DEFAULT_SAMPLE_INTERVAL_SECONDS,
        base_backoff_seconds: float = DEFAULT_BASE_BACKOFF_SECONDS,
        max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS,
        headroom_reader: Callable[[], HeadroomSnapshot] | None = None,
    ) -> None:
        if not (0.0 < cpu_threshold_pct <= 100.0):
            raise ValueError("cpu_threshold_pct must be in (0, 100]")
        if not (0.0 < ram_threshold_pct <= 100.0):
            raise ValueError("ram_threshold_pct must be in (0, 100]")
        if base_backoff_seconds <= 0.0 or max_backoff_seconds < base_backoff_seconds:
            raise ValueError("Invalid backoff configuration")

        self.cpu_threshold_pct = float(cpu_threshold_pct)
        self.ram_threshold_pct = float(ram_threshold_pct)
        self.sample_interval_seconds = float(sample_interval_seconds)
        self.base_backoff_seconds = float(base_backoff_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self._headroom_reader = headroom_reader

    def sample_headroom(self) -> HeadroomSnapshot:
        """Read a live OS CPU/RAM headroom snapshot."""
        if self._headroom_reader is not None:
            return self._headroom_reader()
        return sample_os_headroom(self.sample_interval_seconds)

    def evaluate_snapshot(self, snapshot: HeadroomSnapshot) -> AdmissionDecision:
        """Evaluate a headroom snapshot against admission thresholds."""
        cpu_over = snapshot.cpu_pct >= self.cpu_threshold_pct
        ram_over = snapshot.ram_pct >= self.ram_threshold_pct

        if not cpu_over and not ram_over:
            return AdmissionDecision(
                admitted=True,
                cpu_pct=snapshot.cpu_pct,
                ram_pct=snapshot.ram_pct,
                wait_seconds=0.0,
                reason="ok",
                cpu_threshold_pct=self.cpu_threshold_pct,
                ram_threshold_pct=self.ram_threshold_pct,
                timestamp=snapshot.timestamp,
            )

        if cpu_over and ram_over:
            reason = "cpu_and_ram_pressure"
        elif cpu_over:
            reason = "cpu_pressure"
        else:
            reason = "ram_pressure"

        cpu_excess = max(0.0, snapshot.cpu_pct - self.cpu_threshold_pct)
        ram_excess = max(0.0, snapshot.ram_pct - self.ram_threshold_pct)
        pressure_ratio = max(cpu_excess / 20.0, ram_excess / 22.0)
        wait_seconds = min(
            self.max_backoff_seconds,
            round(self.base_backoff_seconds * (1.0 + pressure_ratio * 2.0), 3),
        )

        return AdmissionDecision(
            admitted=False,
            cpu_pct=snapshot.cpu_pct,
            ram_pct=snapshot.ram_pct,
            wait_seconds=wait_seconds,
            reason=reason,
            cpu_threshold_pct=self.cpu_threshold_pct,
            ram_threshold_pct=self.ram_threshold_pct,
            timestamp=snapshot.timestamp,
        )

    def check_admission(self) -> AdmissionDecision:
        """Sample live OS headroom and return an admission decision."""
        return self.evaluate_snapshot(self.sample_headroom())

    def wait_for_admission(
        self,
        *,
        timeout_seconds: float | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> AdmissionDecision:
        """Wait until live OS headroom admits work or timeout_seconds elapses."""
        deadline = (
            time.monotonic() + timeout_seconds if timeout_seconds is not None else None
        )
        while True:
            decision = self.check_admission()
            if decision.admitted:
                return decision
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return decision
                sleep_fn(min(decision.wait_seconds, remaining))
            else:
                sleep_fn(decision.wait_seconds)

    def spawn(
        self,
        args: Sequence[str],
        *,
        no_window: bool = True,
        background_io: bool = False,
        nice_increment: int = 10,
        use_ionice: bool = True,
        **popen_kwargs: Any,
    ) -> ManagedSubprocess:
        """Spawn a host-polite subprocess with priority and tree-cleanup isolation.

        On Windows:
        - Applies ``BELOW_NORMAL_PRIORITY_CLASS`` and (by default) ``CREATE_NO_WINDOW``.
        - Assigns the child to a ``JobObjectGuard`` with
          ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.
        - Attempts ``PROCESS_MODE_BACKGROUND_BEGIN`` if ``background_io=True``.

        On POSIX:
        - Starts a new session (``start_new_session=True``) for process-group teardown.
        - Applies ``os.nice(nice_increment)`` and best-effort ``ionice -c 3`` if available.
        """
        cmd = list(args)
        if not cmd:
            raise ValueError("args must be a non-empty command sequence")

        if sys.platform == "win32":
            creationflags = int(popen_kwargs.pop("creationflags", 0))
            creationflags |= BELOW_NORMAL_PRIORITY_CLASS
            if no_window:
                creationflags |= CREATE_NO_WINDOW

            job_guard = JobObjectGuard()
            try:
                proc = subprocess.Popen(
                    cmd,
                    creationflags=creationflags,
                    **popen_kwargs,
                )
                proc_handle = getattr(proc, "_handle", None)
                if proc_handle is not None:
                    job_guard.assign_process_handle(int(proc_handle))
                    if background_io:
                        # Best-effort: Windows restricts PROCESS_MODE_BACKGROUND_BEGIN
                        # primarily to the calling process, so ignore unsupported errors.
                        _kernel32.SetPriorityClass(
                            wintypes.HANDLE(int(proc_handle)),
                            PROCESS_MODE_BACKGROUND_BEGIN,
                        )
                else:
                    job_guard.assign_pid(proc.pid)
            except Exception:
                job_guard.close()
                raise

            return ManagedSubprocess(proc, job_guard=job_guard)

        # POSIX parity (thread-safe: no preexec_fn)
        if use_ionice and shutil.which("ionice") is not None:
            cmd = ["ionice", "-c", "3", *cmd]

        popen_kwargs.setdefault("start_new_session", True)
        proc = subprocess.Popen(cmd, **popen_kwargs)
        if hasattr(os, "setpriority") and hasattr(os, "PRIO_PROCESS"):
            with suppress(OSError):
                os.setpriority(os.PRIO_PROCESS, proc.pid, nice_increment)
        return ManagedSubprocess(
            proc,
            job_guard=None,
            posix_process_group=bool(popen_kwargs.get("start_new_session", False)),
        )


__all__ = [
    "BELOW_NORMAL_PRIORITY_CLASS",
    "CREATE_NO_WINDOW",
    "DEFAULT_CPU_THRESHOLD_PCT",
    "DEFAULT_RAM_THRESHOLD_PCT",
    "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
    "PROCESS_MODE_BACKGROUND_BEGIN",
    "PROCESS_MODE_BACKGROUND_END",
    "AdmissionDecision",
    "HeadroomSnapshot",
    "HostSmoothnessGovernor",
    "JobObjectGuard",
    "ManagedSubprocess",
    "get_process_priority_class",
    "sample_os_headroom",
    "set_current_process_background_io",
]
