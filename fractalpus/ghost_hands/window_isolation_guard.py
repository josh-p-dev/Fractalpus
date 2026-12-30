"""Hard Anti-Desktop-1-Leak & Zero-Zombie-Window Job-Object Guard.

Provides:
1. ``IsolatedDesktopSession``: Creates a private Win32 HDESK (``CreateDesktopW``)
   and a dedicated Job Object configured with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.
   Child processes are spawned suspended via ``CreateProcessW`` with
   ``STARTUPINFOW.lpDesktop`` set to the private desktop name, assigned to the
   job object *before* resuming, and deterministically terminated on close.
2. ``WindowIsolationGuard``: High-level context manager coordinating isolated
   launches, Desktop-1 leak checks, and hung-window health probes.
3. ``snapshot_desktop1_windows()`` & ``detect_desktop1_leaks()``: Enumerates
   visible Desktop-1 windows and foreground window ownership to detect leaks or
   focus steals.
4. ``probe_window_responsiveness()`` / ``WindowHealthProbeResult``: Non-blocking
   ``IsHungAppWindow`` + ``SendMessageTimeoutW(..., WM_NULL, ..., SMTO_ABORTIFHUNG)``
   check to detect ``(Not Responding)`` windows.
"""

from __future__ import annotations

import ctypes
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import Self

from fractalpus.ghost_hands.errors import GhostHandsError

IS_WINDOWS = sys.platform == "win32"

# Win32 constants
DESKTOP_ALL_ACCESS = 0x000F01FF
CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
STARTF_USESHOWWINDOW = 0x00000001
SW_HIDE = 0
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
WM_NULL = 0x0000
SMTO_ABORTIFHUNG = 0x0002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0x00000000
STILL_ACTIVE = 259
HUMAN_INPUT_YIELD_BUDGET_US: float = 14.2
_PRIVATE_OSC_RPC_BYPASS_RE = re.compile(
    r"\b(?:osc_bypass|pythonosc|private_rpc|jsonrpc_bypass|xmlrpc\.client)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class WindowIsolationError(GhostHandsError):
    """Base error for window/desktop isolation guard failures."""

    code: str = "window_isolation_error"


class IsolatedDesktopProvisionError(WindowIsolationError):
    """Raised when an isolated HDESK or Job Object cannot be provisioned."""

    code: str = "isolated_desktop_provision_error"


class DesktopLeakError(WindowIsolationError):
    """Raised when a tracked process leaks a visible window or steals focus on Desktop 1."""

    code: str = "desktop_leak_error"


class HungWindowError(WindowIsolationError):
    """Raised when a tracked window fails responsiveness checks."""

    code: str = "hung_window_error"


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WindowSnapshot:
    """Snapshot of a single Win32 top-level window."""

    hwnd: int
    pid: int
    title: str
    visible: bool = True
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)

    @property
    def rect(self) -> tuple[int, int, int, int]:
        return self.bounds


@dataclass(frozen=True)
class HumanInputYieldTelemetry:
    """Telemetry recorded by the lock-free human-input yield fast path."""

    yield_triggered: bool
    elapsed_us: float
    budget_us: float = HUMAN_INPUT_YIELD_BUDGET_US
    within_budget: bool = True
    human_input_seq: int = 0
    last_input_tick_ms: int | None = None
    source: str = "none"
    reason: str = "clear"


@dataclass(frozen=True)
class Desktop1Snapshot:
    """Snapshot of visible windows and foreground window on Desktop 1."""

    windows: tuple[WindowSnapshot, ...] = ()
    foreground_hwnd: int = 0
    foreground_pid: int = 0
    timestamp: float = field(default_factory=time.time)

    @property
    def hwnds(self) -> frozenset[int]:
        return frozenset(w.hwnd for w in self.windows)

    @property
    def visible_windows(self) -> tuple[WindowSnapshot, ...]:
        return tuple(w for w in self.windows if w.visible)


@dataclass(frozen=True)
class DesktopLeakReport:
    """Result of comparing two Desktop-1 snapshots for window or focus leaks."""

    leaked_windows: tuple[WindowSnapshot, ...] = ()
    foreground_stolen_by_pid: int | None = None
    foreground_stolen_hwnd: int | None = None
    tracked_pids: frozenset[int] = frozenset()

    @property
    def has_leak(self) -> bool:
        return bool(self.leaked_windows) or self.foreground_stolen_by_pid is not None


@dataclass(frozen=True)
class WindowHealthResult:
    """Result of a non-blocking GUI event-pump responsiveness probe."""

    hwnd: int
    responsive: bool
    is_hung_flag: bool = False
    send_message_ok: bool = True
    error_code: int = 0
    latency_ms: float = 0.0


@dataclass
class IsolatedProcessHandle:
    """Handle to a child process launched inside an isolated desktop & job."""

    pid: int
    tid: int
    desktop_name: str
    process_handle: int = 0
    thread_handle: int = 0
    command: str = ""
    closed: bool = False


# ---------------------------------------------------------------------------
# Win32 ctypes structures & bindings (64-bit safe)
# ---------------------------------------------------------------------------

if IS_WINDOWS:
    from ctypes import wintypes

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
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
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    # kernel32 prototypes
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

    _kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    _kernel32.CreateProcessW.restype = wintypes.BOOL

    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.ResumeThread.restype = wintypes.DWORD

    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL

    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD

    _kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    # user32 prototypes
    _user32.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _user32.CreateDesktopW.restype = wintypes.HANDLE

    _user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    _user32.CloseDesktop.restype = wintypes.BOOL

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL

    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL

    _user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int

    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND

    _user32.IsHungAppWindow.argtypes = [wintypes.HWND]
    _user32.IsHungAppWindow.restype = wintypes.BOOL

    _user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _user32.SendMessageTimeoutW.restype = ctypes.c_size_t


# ---------------------------------------------------------------------------
# Process liveness helper
# ---------------------------------------------------------------------------


def is_pid_alive(pid: int) -> bool:
    """Return True if *pid* is currently running (cross-platform)."""
    if pid <= 0:
        return False
    if IS_WINDOWS:
        handle = _kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid
        )
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD(0)
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)
    try:
        import os

        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Desktop-1 Snapshot & Leak Detector
# ---------------------------------------------------------------------------


def snapshot_desktop1_windows(
    *,
    enumerator: Callable[[], Desktop1Snapshot] | None = None,
) -> Desktop1Snapshot:
    """Capture visible top-level windows and foreground window on Desktop 1."""
    if enumerator is not None:
        return enumerator()

    if not IS_WINDOWS:
        return Desktop1Snapshot(windows=(), foreground_hwnd=0, foreground_pid=0)

    windows: list[WindowSnapshot] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            pid_val = wintypes.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            length = _user32.GetWindowTextLengthW(hwnd)
            title = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                _user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
            windows.append(
                WindowSnapshot(
                    hwnd=int(hwnd),
                    pid=int(pid_val.value),
                    title=title,
                    visible=True,
                )
            )
        except (OSError, ValueError):
            return True
        return True

    enum_cb = _WNDENUMPROC(_cb)
    _user32.EnumWindows(enum_cb, 0)

    fg_hwnd = int(_user32.GetForegroundWindow() or 0)
    fg_pid = 0
    if fg_hwnd:
        fg_pid_val = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid_val))
        fg_pid = int(fg_pid_val.value)

    return Desktop1Snapshot(
        windows=tuple(windows),
        foreground_hwnd=fg_hwnd,
        foreground_pid=fg_pid,
    )


def detect_desktop1_leaks(
    before_snapshot: Desktop1Snapshot,
    after_snapshot: Desktop1Snapshot,
    *,
    tracked_pids: Iterable[int] = (),
    suspect_title_substrings: Iterable[str] = (),
) -> DesktopLeakReport:
    """Compare before/after Desktop-1 snapshots for leaked windows or focus steals."""
    pid_set = frozenset(int(p) for p in tracked_pids if int(p) > 0)
    before_hwnds = before_snapshot.hwnds
    suspects = tuple(s.lower() for s in suspect_title_substrings if s)

    leaked: list[WindowSnapshot] = []
    for win in after_snapshot.visible_windows:
        if win.hwnd in before_hwnds:
            continue
        if (pid_set and win.pid in pid_set) or (
            suspects and any(sub in win.title.lower() for sub in suspects)
        ):
            leaked.append(win)

    stolen_pid: int | None = None
    stolen_hwnd: int | None = None
    if (
        after_snapshot.foreground_hwnd
        and after_snapshot.foreground_hwnd != before_snapshot.foreground_hwnd
        and pid_set
        and after_snapshot.foreground_pid in pid_set
    ):
        stolen_pid = after_snapshot.foreground_pid
        stolen_hwnd = after_snapshot.foreground_hwnd

    return DesktopLeakReport(
        leaked_windows=tuple(leaked),
        foreground_stolen_by_pid=stolen_pid,
        foreground_stolen_hwnd=stolen_hwnd,
        tracked_pids=pid_set,
    )


# ---------------------------------------------------------------------------
# Non-blocking GUI Event-Pump Health Probe
# ---------------------------------------------------------------------------


def probe_window_responsiveness(
    hwnd: int,
    *,
    timeout_ms: int = 500,
    is_hung_fn: Callable[[int], bool] | None = None,
    send_msg_fn: Callable[[int, int], tuple[bool, int]] | None = None,
) -> WindowHealthResult:
    """Probe whether *hwnd* is responsive without blocking indefinitely.

    Uses ``IsHungAppWindow`` and ``SendMessageTimeoutW(hwnd, WM_NULL, 0, 0,
    SMTO_ABORTIFHUNG, timeout_ms, &result)`` on Windows.
    """
    t0 = time.perf_counter()

    if is_hung_fn is not None and send_msg_fn is not None:
        is_hung = bool(is_hung_fn(hwnd))
        ok, err = send_msg_fn(hwnd, timeout_ms)
        return WindowHealthResult(
            hwnd=hwnd,
            responsive=(not is_hung) and bool(ok),
            is_hung_flag=is_hung,
            send_message_ok=bool(ok),
            error_code=int(err),
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    if not IS_WINDOWS:
        return WindowHealthResult(
            hwnd=hwnd,
            responsive=True,
            is_hung_flag=False,
            send_message_ok=True,
            error_code=0,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    is_hung = bool(_user32.IsHungAppWindow(hwnd))
    msg_result = ctypes.c_size_t(0)
    ctypes.set_last_error(0)
    ret = _user32.SendMessageTimeoutW(
        hwnd,
        WM_NULL,
        0,
        0,
        SMTO_ABORTIFHUNG,
        max(1, int(timeout_ms)),
        ctypes.byref(msg_result),
    )
    err = ctypes.get_last_error() if not ret else 0
    ok = bool(ret != 0)
    return WindowHealthResult(
        hwnd=hwnd,
        responsive=(not is_hung) and ok,
        is_hung_flag=is_hung,
        send_message_ok=ok,
        error_code=int(err),
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )


# ---------------------------------------------------------------------------
# Isolated Desktop Session (CreateDesktopW + Job Object KILL_ON_JOB_CLOSE)
# ---------------------------------------------------------------------------


def _build_command_line(args: Sequence[str] | str) -> str:
    if isinstance(args, str):
        return args
    return subprocess.list2cmdline(list(args))


class IsolatedDesktopSession:
    """Owns a private Win32 HDESK and a Job Object with KILL_ON_JOB_CLOSE."""

    def __init__(
        self,
        name: str | None = None,
        *,
        dry_run: bool = False,
    ) -> None:
        self.desktop_name: str = name or f"fractalpus_iso_{uuid.uuid4().hex[:12]}"
        self.dry_run: bool = bool(dry_run) or not IS_WINDOWS
        self._desktop_handle: int = 0
        self._job_handle: int = 0
        self._processes: list[IsolatedProcessHandle] = []
        self._closed: bool = False
        self._provisioned: bool = False

    @property
    def is_open(self) -> bool:
        return self._provisioned and not self._closed

    @property
    def tracked_pids(self) -> tuple[int, ...]:
        return tuple(p.pid for p in self._processes if p.pid > 0)

    def provision(self) -> IsolatedDesktopSession:
        """Create the private desktop and job object. Fail-closed on error."""
        if self._closed:
            raise IsolatedDesktopProvisionError(
                f"Session {self.desktop_name!r} is already closed."
            )
        if self._provisioned:
            return self

        if self.dry_run:
            self._provisioned = True
            return self

        hdesk = _user32.CreateDesktopW(
            self.desktop_name,
            None,
            None,
            0,
            DESKTOP_ALL_ACCESS,
            None,
        )
        if not hdesk:
            err = ctypes.get_last_error()
            raise IsolatedDesktopProvisionError(
                f"CreateDesktopW({self.desktop_name!r}) failed with Win32 error {err}",
                details={"desktop_name": self.desktop_name, "win32_error": err},
            )
        self._desktop_handle = int(hdesk)

        hjob = _kernel32.CreateJobObjectW(None, None)
        if not hjob:
            err = ctypes.get_last_error()
            _user32.CloseDesktop(hdesk)
            self._desktop_handle = 0
            raise IsolatedDesktopProvisionError(
                f"CreateJobObjectW failed with Win32 error {err}",
                details={"desktop_name": self.desktop_name, "win32_error": err},
            )

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            hjob,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            _kernel32.CloseHandle(hjob)
            _user32.CloseDesktop(hdesk)
            self._desktop_handle = 0
            raise IsolatedDesktopProvisionError(
                f"SetInformationJobObject(KILL_ON_JOB_CLOSE) failed with Win32 error {err}",
                details={"desktop_name": self.desktop_name, "win32_error": err},
            )

        self._job_handle = int(hjob)
        self._provisioned = True
        return self

    def spawn_process(
        self,
        args: Sequence[str] | str,
        *,
        cwd: str | None = None,
        creation_flags: int = 0,
        hide_window: bool = False,
    ) -> IsolatedProcessHandle:
        """Launch a process bound to this isolated HDESK and Job Object.

        Uses ``CREATE_SUSPENDED`` -> ``AssignProcessToJobObject`` -> ``ResumeThread``
        so the child cannot spawn escaped windows or orphans before job binding.
        """
        if not self._provisioned:
            self.provision()
        if self._closed:
            raise IsolatedDesktopProvisionError(
                f"Cannot spawn on closed session {self.desktop_name!r}."
            )

        cmdline = _build_command_line(args)
        if self.dry_run:
            fake = IsolatedProcessHandle(
                pid=0,
                tid=0,
                desktop_name=self.desktop_name,
                command=cmdline,
                closed=True,
            )
            self._processes.append(fake)
            return fake

        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.lpDesktop = self.desktop_name
        if hide_window:
            si.dwFlags |= STARTF_USESHOWWINDOW
            si.wShowWindow = SW_HIDE

        pi = _PROCESS_INFORMATION()
        cmd_buf = ctypes.create_unicode_buffer(cmdline)
        flags = int(creation_flags) | CREATE_SUSPENDED

        ok = _kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            False,
            flags,
            None,
            cwd,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            err = ctypes.get_last_error()
            raise IsolatedDesktopProvisionError(
                f"CreateProcessW on {self.desktop_name!r} failed with Win32 error {err}",
                details={"desktop_name": self.desktop_name, "win32_error": err},
            )

        if not _kernel32.AssignProcessToJobObject(self._job_handle, pi.hProcess):
            err = ctypes.get_last_error()
            _kernel32.TerminateProcess(pi.hProcess, 1)
            _kernel32.CloseHandle(pi.hThread)
            _kernel32.CloseHandle(pi.hProcess)
            raise IsolatedDesktopProvisionError(
                f"AssignProcessToJobObject failed with Win32 error {err}",
                details={
                    "desktop_name": self.desktop_name,
                    "pid": int(pi.dwProcessId),
                    "win32_error": err,
                },
            )

        resumed = _kernel32.ResumeThread(pi.hThread)
        if resumed == 0xFFFFFFFF:
            err = ctypes.get_last_error()
            _kernel32.TerminateProcess(pi.hProcess, 1)
            _kernel32.CloseHandle(pi.hThread)
            _kernel32.CloseHandle(pi.hProcess)
            raise IsolatedDesktopProvisionError(
                f"ResumeThread failed with Win32 error {err}",
                details={
                    "desktop_name": self.desktop_name,
                    "pid": int(pi.dwProcessId),
                    "win32_error": err,
                },
            )

        proc_handle = IsolatedProcessHandle(
            pid=int(pi.dwProcessId),
            tid=int(pi.dwThreadId),
            desktop_name=self.desktop_name,
            process_handle=int(pi.hProcess),
            thread_handle=int(pi.hThread),
            command=cmdline,
        )
        self._processes.append(proc_handle)
        return proc_handle

    def close(self, *, wait_ms: int = 2000) -> None:
        """Close Job Object (killing all children), wait briefly, and close HDESK."""
        if self._closed:
            return
        self._closed = True

        if self.dry_run:
            return

        # Closing the job handle triggers JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE.
        if self._job_handle:
            _kernel32.CloseHandle(self._job_handle)
            self._job_handle = 0

        for proc in self._processes:
            if proc.process_handle:
                _kernel32.WaitForSingleObject(proc.process_handle, max(0, int(wait_ms)))
                _kernel32.CloseHandle(proc.process_handle)
                proc.process_handle = 0
            if proc.thread_handle:
                _kernel32.CloseHandle(proc.thread_handle)
                proc.thread_handle = 0
            proc.closed = True

        if self._desktop_handle:
            _user32.CloseDesktop(self._desktop_handle)
            self._desktop_handle = 0

    def __enter__(self) -> Self:
        return self.provision()

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        self.close()


# ---------------------------------------------------------------------------
# WindowIsolationGuard
# ---------------------------------------------------------------------------

from fractalpus.ghost_hands.win_hdesk_studio_bridge import (
    CanonLaw1Verdict,
    CanonLaw1ViolationError,
    FocusStealAuditResult,
    HumanTakeoverActiveError,
    HumanYieldPreemptionGate,
    StudioBridgeReceipt,
    WinHdeskStudioBridge,
    enforce_canon_law_1,
)


class AtomicHumanInputYieldProbe:
    """Lock-free fast-path human-input preemption probe (<= 14.2us)."""

    def __init__(
        self,
        *,
        budget_us: float = HUMAN_INPUT_YIELD_BUDGET_US,
        input_tick_provider: Callable[[], int | None] | None = None,
    ) -> None:
        self.budget_us = float(budget_us)
        self._active: bool = False
        self._seq: int = 0
        self._source: str = "none"
        self._input_tick_provider = input_tick_provider
        self._baseline_tick_ms: int | None = (
            input_tick_provider() if input_tick_provider is not None else None
        )

    def signal_human_input(self, source: str = "hardware_input") -> int:
        self._active = True
        self._source = source
        self._seq += 1
        return self._seq

    def clear_human_input(self) -> None:
        self._active = False
        self._source = "none"
        if self._input_tick_provider is not None:
            self._baseline_tick_ms = self._input_tick_provider()

    @property
    def is_human_input_active(self) -> bool:
        return self._active

    def check_yield_fast_path(self) -> HumanInputYieldTelemetry:
        t0 = time.perf_counter_ns()
        active = self._active
        seq = self._seq
        source = self._source
        tick_ms: int | None = None
        reason = "clear"
        yield_triggered = active
        if active:
            reason = f"human_input_active:{source}"
        if self._input_tick_provider is not None:
            tick_ms = self._input_tick_provider()
            if (
                tick_ms is not None
                and self._baseline_tick_ms is not None
                and tick_ms > self._baseline_tick_ms
            ):
                yield_triggered = True
                if source == "none":
                    source = "input_tick_advanced"
                reason = "input_tick_advanced"
        t1 = time.perf_counter_ns()
        elapsed_us = (t1 - t0) / 1000.0
        return HumanInputYieldTelemetry(
            yield_triggered=yield_triggered,
            elapsed_us=elapsed_us,
            budget_us=self.budget_us,
            within_budget=elapsed_us <= self.budget_us,
            human_input_seq=seq,
            last_input_tick_ms=tick_ms,
            source=source,
            reason=reason,
        )

    def assert_no_human_input_yield(
        self,
        *,
        action: str = "hardware_input",
    ) -> HumanInputYieldTelemetry:
        telemetry = self.check_yield_fast_path()
        if telemetry.yield_triggered:
            raise HumanTakeoverActiveError(
                f"Human input yield triggered during {action} "
                f"(source={telemetry.source}, elapsed_us={telemetry.elapsed_us:.3f}, "
                f"budget_us={telemetry.budget_us:.3f})",
                details={
                    "elapsed_us": telemetry.elapsed_us,
                    "budget_us": telemetry.budget_us,
                    "source": telemetry.source,
                    "action": action,
                    "human_input_seq": telemetry.human_input_seq,
                    "reason": telemetry.reason,
                },
            )
        return telemetry


def enforce_canon_law_1_hardened(
    command_or_action: Sequence[str] | str,
    *,
    action_kind: str = "hardware_input",
    surface: str = "desktop",
) -> CanonLaw1Verdict:
    """Enforce Canon Law 1 and reject private OSC/RPC bypass attempts."""
    verdict = enforce_canon_law_1(
        command_or_action,
        action_kind=action_kind,
        surface=surface,
    )
    rendered = (
        command_or_action
        if isinstance(command_or_action, str)
        else " ".join(str(part) for part in command_or_action)
    )
    match = _PRIVATE_OSC_RPC_BYPASS_RE.search(rendered)
    if match is not None:
        raise CanonLaw1ViolationError(
            f"Canon Law 1 violation: private OSC/RPC bypass token {match.group(0)!r} detected",
            details={
                "violated_rule": "private_osc_rpc_bypass",
                "matched_token": match.group(0),
                "action_kind": action_kind,
                "surface": surface,
            },
        )
    return verdict


class WindowIsolationGuard:
    """High-level guard combining isolated HDESK, Job Object, and leak detection."""

    def __init__(
        self,
        *,
        name: str | None = None,
        dry_run: bool = False,
        fail_on_leak: bool = True,
        snapshot_fn: Callable[[], Desktop1Snapshot] | None = None,
        studio_bridge: WinHdeskStudioBridge | None = None,
        yield_gate: HumanYieldPreemptionGate | None = None,
        human_input_probe: AtomicHumanInputYieldProbe | None = None,
    ) -> None:
        self.session = IsolatedDesktopSession(name=name, dry_run=dry_run)
        self.studio_bridge = studio_bridge or WinHdeskStudioBridge(
            hdesk_name=self.session.desktop_name,
            dry_run=dry_run,
            yield_gate=yield_gate,
        )
        self.yield_gate = self.studio_bridge.yield_gate
        self.human_input_probe = human_input_probe or AtomicHumanInputYieldProbe()
        self.last_yield_telemetry: HumanInputYieldTelemetry | None = None
        self.fail_on_leak = bool(fail_on_leak)
        self._snapshot_fn = snapshot_fn
        self.before_snapshot: Desktop1Snapshot = Desktop1Snapshot()
        self.after_snapshot: Desktop1Snapshot | None = None
        self.last_leak_report: DesktopLeakReport | None = None
        self.last_focus_audit: FocusStealAuditResult | None = None
        self.last_bridge_receipt: StudioBridgeReceipt | None = None

    @property
    def desktop_name(self) -> str:
        return self.session.desktop_name

    @property
    def tracked_pids(self) -> tuple[int, ...]:
        return self.session.tracked_pids

    def __enter__(self) -> Self:
        self.before_snapshot = snapshot_desktop1_windows(enumerator=self._snapshot_fn)
        self.session.provision()
        self.studio_bridge.acquire_lease()
        return self

    def check_human_input_yield(
        self,
        *,
        action: str = "hardware_input",
        raise_on_yield: bool = False,
    ) -> HumanInputYieldTelemetry:
        """Run the lock-free human-input yield probe and record telemetry."""
        if raise_on_yield:
            telemetry = self.human_input_probe.assert_no_human_input_yield(action=action)
        else:
            telemetry = self.human_input_probe.check_yield_fast_path()
        self.last_yield_telemetry = telemetry
        return telemetry

    def launch(
        self,
        args: Sequence[str] | str,
        *,
        cwd: str | None = None,
        creation_flags: int = 0,
        hide_window: bool = False,
    ) -> IsolatedProcessHandle:
        """Spawn a child process strictly inside the isolated HDESK & Job Object."""
        self.check_human_input_yield(action="process_launch", raise_on_yield=True)
        enforce_canon_law_1_hardened(
            args,
            action_kind="process_launch",
            surface="desktop",
        )
        self.studio_bridge.validate_action(
            args,
            action_kind="process_launch",
            surface="desktop",
        )
        return self.session.spawn_process(
            args,
            cwd=cwd,
            creation_flags=creation_flags,
            hide_window=hide_window,
        )

    def check_leaks(
        self,
        *,
        suspect_title_substrings: Iterable[str] = (),
    ) -> DesktopLeakReport:
        """Snapshot Desktop 1 and check for leaked windows or foreground steals."""
        self.after_snapshot = snapshot_desktop1_windows(enumerator=self._snapshot_fn)
        report = detect_desktop1_leaks(
            self.before_snapshot,
            self.after_snapshot,
            tracked_pids=self.tracked_pids,
            suspect_title_substrings=suspect_title_substrings,
        )
        self.last_leak_report = report
        self.last_focus_audit = self.studio_bridge.audit_desktop1_invariance(
            self.before_snapshot,
            self.after_snapshot,
            tracked_pids=self.tracked_pids,
            suspect_title_substrings=suspect_title_substrings,
            leak_report=report,
        )
        return report

    def verify_zero_px_focus_invariance(
        self,
        *,
        suspect_title_substrings: Iterable[str] = (),
        raise_on_violation: bool | None = None,
    ) -> FocusStealAuditResult:
        """Run leak checks and verify zero-px Desktop-1 focus invariance."""
        self.check_leaks(suspect_title_substrings=suspect_title_substrings)
        audit = self.last_focus_audit
        if audit is None:
            raise DesktopLeakError("Focus-steal audit did not produce a result.")
        should_raise = self.fail_on_leak if raise_on_violation is None else bool(raise_on_violation)
        if should_raise and not audit.invariant_held:
            raise DesktopLeakError(
                "Zero-px Desktop-1 focus invariance violated.",
                details={"invariant_held": False, "tracked_pids": sorted(self.tracked_pids)},
            )
        return audit

    def probe_window(
        self,
        hwnd: int,
        *,
        timeout_ms: int = 500,
    ) -> WindowHealthResult:
        """Run a non-blocking responsiveness probe against *hwnd*."""
        return probe_window_responsiveness(hwnd, timeout_ms=timeout_ms)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        report: DesktopLeakReport | None = None
        try:
            report = self.check_leaks()
        finally:
            try:
                self.session.close()
            finally:
                self.last_bridge_receipt = self.studio_bridge.close()
        if exc_type is None and self.fail_on_leak and report is not None and report.has_leak:
            raise DesktopLeakError(
                f"Detected Desktop-1 leak from tracked PIDs {sorted(report.tracked_pids)}: "
                f"{len(report.leaked_windows)} leaked window(s), "
                f"foreground_stolen_by_pid={report.foreground_stolen_by_pid}",
                details={
                    "leaked_hwnds": [w.hwnd for w in report.leaked_windows],
                    "foreground_stolen_by_pid": report.foreground_stolen_by_pid,
                    "tracked_pids": sorted(report.tracked_pids),
                },
            )


__all__ = [
    "CREATE_SUSPENDED",
    "DESKTOP_ALL_ACCESS",
    "HUMAN_INPUT_YIELD_BUDGET_US",
    "IS_WINDOWS",
    "JOB_OBJECT_EXTENDED_LIMIT_INFORMATION",
    "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
    "SMTO_ABORTIFHUNG",
    "WM_NULL",
    "AtomicHumanInputYieldProbe",
    "CanonLaw1Verdict",
    "CanonLaw1ViolationError",
    "Desktop1Snapshot",
    "DesktopLeakError",
    "DesktopLeakReport",
    "FocusStealAuditResult",
    "HumanInputYieldTelemetry",
    "HumanTakeoverActiveError",
    "HumanYieldPreemptionGate",
    "HungWindowError",
    "IsolatedDesktopProvisionError",
    "IsolatedDesktopSession",
    "IsolatedProcessHandle",
    "StudioBridgeReceipt",
    "WinHdeskStudioBridge",
    "WindowHealthResult",
    "WindowIsolationError",
    "WindowIsolationGuard",
    "WindowSnapshot",
    "detect_desktop1_leaks",
    "enforce_canon_law_1_hardened",
    "is_pid_alive",
    "probe_window_responsiveness",
    "snapshot_desktop1_windows",
]
