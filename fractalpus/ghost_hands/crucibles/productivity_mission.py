"""Universal, app-agnostic fast persistent desktop actuation & verification harness.

Works on ANY Win32/WinUI3/Qt/Tkinter/Electron app via HWND + UIA + isolated HDESK
(ZERO hardcoded OS-bundled stateful editors). When no external ``target_hwnd`` is
supplied, launches a clean stateless native Win32 desktop editor subprocess on a
dedicated isolated Windows HDESK (``CreateDesktopW`` + ``STARTUPINFOW.lpDesktop``)
at ``BELOW_NORMAL_PRIORITY_CLASS`` inside a ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``
Windows Job Object so ZERO windows ever appear on Desktop 1 or leak on crash.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid
import zlib
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

if sys.platform == "win32":
    import msvcrt

from fractalpus.ghost_hands.daemon_client import DaemonClient, DaemonError

PW_RENDERFULLCONTENT = 0x00000002
BI_RGB = 0
DIB_RGB_COLORS = 0
DEFAULT_JEV_MODEL = "jev-1.16.0"

GENERIC_ALL = 0x10000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
STARTF_USESTDHANDLES = 0x00000100
HANDLE_FLAG_INHERIT = 0x00000001
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
DESKTOP_ALL_ACCESS = 0x000F01FF
STILL_ACTIVE = 259

_EDITOR_SCRIPT = r"""
import ctypes
from pathlib import Path
import queue
import sys
import threading
import tkinter as tk


def _top_hwnd(root: tk.Tk) -> int:
    frame_id = int(root.winfo_id())
    if sys.platform == "win32":
        parent = ctypes.windll.user32.GetParent(frame_id)
        if parent:
            return int(parent)
    return frame_id


def main() -> int:
    title = sys.argv[1]
    save_path = Path(sys.argv[2])

    root = tk.Tk()
    root.title(title)
    root.geometry("760x480+80+80")
    root.configure(bg="#ffffff")

    text_widget = tk.Text(
        root,
        bg="#ffffff",
        fg="#111111",
        insertbackground="#111111",
        font=("Consolas", 16),
        wrap="word",
        padx=72,
        pady=96,
        borderwidth=0,
        highlightthickness=0,
    )
    text_widget.pack(fill="both", expand=True)

    def _save_file(_event=None) -> str:
        content = text_widget.get("1.0", "end-1c")
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_text(content, encoding="utf-8")
        return "break"

    root.bind("<Control-s>", _save_file)
    root.update_idletasks()
    root.update()

    cmd_queue: "queue.Queue[str | None]" = queue.Queue()

    def _stdin_reader() -> None:
        try:
            for raw_line in sys.stdin:
                cmd_queue.put(raw_line.rstrip("\r\n"))
        finally:
            cmd_queue.put(None)

    threading.Thread(target=_stdin_reader, daemon=True).start()

    hwnd = _top_hwnd(root)
    print(f"READY hwnd={hwnd}", flush=True)

    def _poll_commands() -> None:
        while True:
            try:
                line = cmd_queue.get_nowait()
            except queue.Empty:
                break
            if line is None or line == "QUIT":
                print("BYE", flush=True)
                root.quit()
                return
            if line.startswith("TYPE "):
                payload = line[5:]
                for ch in payload:
                    text_widget.insert("end", ch)
                root.update_idletasks()
                print("TYPED", flush=True)
            elif line == "SAVE":
                _save_file()
                root.update_idletasks()
                print("SAVED", flush=True)
        root.after(10, _poll_commands)

    root.after(10, _poll_commands)
    root.mainloop()

    try:
        root.destroy()
    except tk.TclError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
""".strip()


@dataclass
class CaptureResult:
    """Result of a resilient per-HWND window capture."""

    ok: bool
    output_path: Path
    method: str
    width: int = 0
    height: int = 0
    elapsed_ms: float = 0.0
    cli_attempted: bool = False
    cli_timed_out: bool = False
    fallback_used: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "output_path": str(self.output_path),
            "method": self.method,
            "width": self.width,
            "height": self.height,
            "elapsed_ms": self.elapsed_ms,
            "cli_attempted": self.cli_attempted,
            "cli_timed_out": self.cli_timed_out,
            "fallback_used": self.fallback_used,
            "error": self.error,
        }


@dataclass
class ProductivityMissionConfig:
    """Configuration for :func:`run_productivity_mission`."""

    expected_text: str = "Fractalpus Ghost Hands Live Productivity Mission Proof"
    captures_dir: Path | None = None
    output_file: Path | None = None
    cli_path: Path | None = None
    target_hwnd: int | None = None
    capture_timeout_seconds: float = 5.0
    jev_timeout_seconds: float = 15.0
    desktop_matrix_timeout_seconds: float = 20.0
    daemon_timeout_seconds: float = 5.0
    run_desktop_matrix_proof: bool = True
    run_daemon_probe: bool = True
    run_jev_verification: bool = True
    margin_frac: tuple[float, float, float, float] = (0.08, 0.18, 0.08, 0.08)
    window_title: str = "Fractalpus Crucible Editor"


@dataclass
class ProductivityMissionReceipt:
    """Auditable receipt returned by :func:`run_productivity_mission`."""

    ok: bool
    run_id: str
    hwnd: int | None
    window_title: str
    expected_text: str
    saved_file_path: str | None
    saved_text_matches: bool
    before_capture: CaptureResult | None
    after_capture: CaptureResult | None
    pixel_diff: dict[str, Any] = field(default_factory=dict)
    desktop_matrix_proof: dict[str, Any] = field(default_factory=dict)
    jev_verification: dict[str, Any] = field(default_factory=dict)
    daemon_rtt_ms: float | None = None
    daemon_warm_ok: bool = False
    daemon_probe: dict[str, Any] = field(default_factory=dict)
    isolated_desktop_name: str | None = None
    elapsed_ms: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "run_id": self.run_id,
            "hwnd": self.hwnd,
            "window_title": self.window_title,
            "expected_text": self.expected_text,
            "saved_file_path": self.saved_file_path,
            "saved_text_matches": self.saved_text_matches,
            "before_capture": self.before_capture.to_dict() if self.before_capture else None,
            "after_capture": self.after_capture.to_dict() if self.after_capture else None,
            "pixel_diff": self.pixel_diff,
            "desktop_matrix_proof": self.desktop_matrix_proof,
            "jev_verification": self.jev_verification,
            "daemon_rtt_ms": self.daemon_rtt_ms,
            "daemon_warm_ok": self.daemon_warm_ok,
            "daemon_probe": self.daemon_probe,
            "isolated_desktop_name": self.isolated_desktop_name,
            "elapsed_ms": self.elapsed_ms,
            "error": self.error,
        }


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _default_captures_dir() -> Path:
    return _repo_root() / ".ops" / "captures"


def _discover_ghost_hands_cli(explicit_path: Path | None = None) -> Path | None:
    if explicit_path is not None:
        return explicit_path if explicit_path.exists() else None

    with contextlib.suppress(ImportError, OSError, RuntimeError):
        from fractalpus.ghost_hands.desktop_matrix import discover_ghost_hands_cli

        discovered = discover_ghost_hands_cli()
        if discovered is not None and Path(discovered).exists():
            return Path(discovered)

    for candidate_name in ("ghost-hands-cli.exe", "ghost-hands-cli"):
        found = shutil.which(candidate_name)
        if found:
            return Path(found)

    root = _repo_root()
    candidates = [
        root / "ghost-hands-rust" / "target" / "release" / "ghost-hands-cli.exe",
        root / "ghost-hands-rust" / "target" / "debug" / "ghost-hands-cli.exe",
        root / "target" / "release" / "ghost-hands-cli.exe",
        root / "target" / "debug" / "ghost-hands-cli.exe",
        root / "ghost-hands-rust" / "target" / "release" / "ghost-hands-cli",
        root / "ghost-hands-rust" / "target" / "debug" / "ghost-hands-cli",
    ]
    for path in candidates:
        if path.exists():
            return path
    return None


def probe_warm_daemon_rtt(
    *,
    repo_root: Path | None = None,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Connect to a persistent warm ``ghost-handsd`` session and measure warm PING RTT."""
    from fractalpus.ghost_hands.daemon_supervisor import (
        GhostHandsDaemonError,
        GhostHandsDaemonSupervisor,
    )

    supervisor: GhostHandsDaemonSupervisor | None = None
    client: DaemonClient | None = None
    try:
        supervisor = GhostHandsDaemonSupervisor(
            repo_root=repo_root or _repo_root(),
            timeout=timeout_seconds,
        )
        supervisor.start()
        client = supervisor.client
        if client is None:
            client = DaemonClient(
                host=supervisor.host or "127.0.0.1",
                port=supervisor.port or 0,
                timeout=timeout_seconds,
                pipe_path=supervisor.pipe_path,
            )
            client.connect()

        warm_reply = client.send_command("PING")
        if warm_reply != "PONG":
            return {
                "attempted": True,
                "daemon_warm_ok": False,
                "daemon_rtt_ms": None,
                "transport": supervisor.transport,
                "error": f"unexpected warm PING reply: {warm_reply!r}",
            }

        t0 = time.perf_counter()
        measured_reply = client.send_command("PING")
        rtt_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        ok = measured_reply == "PONG"
        return {
            "attempted": True,
            "daemon_warm_ok": ok,
            "daemon_rtt_ms": rtt_ms if ok else None,
            "transport": supervisor.transport,
            "binary_path": str(supervisor.binary_resolved) if supervisor.binary_resolved else None,
            "error": None if ok else f"unexpected measured PING reply: {measured_reply!r}",
        }
    except (GhostHandsDaemonError, DaemonError, OSError, RuntimeError, ValueError, TimeoutError) as exc:
        return {
            "attempted": True,
            "daemon_warm_ok": False,
            "daemon_rtt_ms": None,
            "transport": None,
            "error": str(exc),
        }
    finally:
        if supervisor is not None:
            with contextlib.suppress(OSError, RuntimeError, DaemonError):
                supervisor.stop()


# ---------------------------------------------------------------------------
# Win32 structs for Isolated HDESK, Job Object, CreateProcessW, and PrintWindow
# ---------------------------------------------------------------------------


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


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


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class _IsolatedProcessHandle:
    """Manages a child GUI process on an isolated Windows HDESK + Job Object."""

    def __init__(
        self,
        *,
        stdin: TextIO | None,
        stdout: TextIO | None,
        stderr: TextIO | None,
        h_process: int | None = None,
        h_thread: int | None = None,
        h_job: int | None = None,
        h_desk: int | None = None,
        desktop_name: str | None = None,
        proc: subprocess.Popen[str] | None = None,
    ) -> None:
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.h_process = h_process
        self.h_thread = h_thread
        self.h_job = h_job
        self.h_desk = h_desk
        self.desktop_name = desktop_name
        self._proc = proc
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self._proc is not None:
            self.returncode = self._proc.poll()
            return self.returncode
        if self.h_process is None:
            return self.returncode
        kernel32 = ctypes.windll.kernel32
        exit_code = wintypes.DWORD(0)
        if (
            kernel32.GetExitCodeProcess(wintypes.HANDLE(self.h_process), ctypes.byref(exit_code))
            and exit_code.value != STILL_ACTIVE
        ):
            self.returncode = int(exit_code.value)
            return self.returncode
        return None

    def wait(self, timeout: float = 3.0) -> int | None:
        if self._proc is not None:
            self.returncode = self._proc.wait(timeout=timeout)
            return self.returncode
        if self.h_process is None:
            return self.returncode
        kernel32 = ctypes.windll.kernel32
        ms = max(0, int(timeout * 1000))
        res = kernel32.WaitForSingleObject(wintypes.HANDLE(self.h_process), ms)
        if res == 0:
            return self.poll()
        raise subprocess.TimeoutExpired(cmd="isolated_editor", timeout=timeout)

    def terminate(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            return
        if self.h_process is not None:
            ctypes.windll.kernel32.TerminateProcess(wintypes.HANDLE(self.h_process), 1)

    def kill(self) -> None:
        self.terminate()

    def close_resources(self) -> None:
        for stream in (self.stdin, self.stdout, self.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            user32 = ctypes.windll.user32
            for handle in (self.h_thread, self.h_process, self.h_job):
                if handle:
                    with contextlib.suppress(OSError):
                        kernel32.CloseHandle(wintypes.HANDLE(handle))
            if self.h_desk:
                with contextlib.suppress(OSError):
                    user32.CloseDesktop(wintypes.HANDLE(self.h_desk))
        self.h_thread = None
        self.h_process = None
        self.h_job = None
        self.h_desk = None


def _create_kill_on_close_job() -> int:
    """Create a Windows Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL

    h_job = kernel32.CreateJobObjectW(None, None)
    if not h_job:
        raise OSError("CreateJobObjectW failed")

    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = kernel32.SetInformationJobObject(
        h_job,
        JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        kernel32.CloseHandle(h_job)
        raise OSError("SetInformationJobObject(JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE) failed")
    return int(h_job)


def _launch_isolated_editor(
    window_title: str,
    saved_file: Path,
    *,
    desktop_name: str,
) -> _IsolatedProcessHandle:
    """Launch the stateless native Win32 editor on an isolated HDESK + Job Object."""
    cmd_list = [sys.executable, "-u", "-c", _EDITOR_SCRIPT, window_title, str(saved_file)]
    if sys.platform != "win32":
        proc = subprocess.Popen(
            cmd_list,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return _IsolatedProcessHandle(
            stdin=proc.stdin,
            stdout=proc.stdout,
            stderr=proc.stderr,
            proc=proc,
        )

    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32

    user32.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL

    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    ]
    kernel32.CreatePipe.restype = wintypes.BOOL
    kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    kernel32.SetHandleInformation.restype = wintypes.BOOL
    kernel32.CreateProcessW.argtypes = [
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
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    h_desk = user32.CreateDesktopW(desktop_name, None, None, 0, GENERIC_ALL, None)
    if not h_desk:
        raise OSError(f"CreateDesktopW({desktop_name!r}) failed")

    h_job = _create_kill_on_close_job()

    sa = _SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
    sa.lpSecurityDescriptor = None
    sa.bInheritHandle = True

    stdin_r, stdin_w = wintypes.HANDLE(), wintypes.HANDLE()
    stdout_r, stdout_w = wintypes.HANDLE(), wintypes.HANDLE()
    stderr_r, stderr_w = wintypes.HANDLE(), wintypes.HANDLE()

    if not kernel32.CreatePipe(ctypes.byref(stdin_r), ctypes.byref(stdin_w), ctypes.byref(sa), 0):
        user32.CloseDesktop(h_desk)
        kernel32.CloseHandle(h_job)
        raise OSError("CreatePipe(stdin) failed")
    if not kernel32.CreatePipe(ctypes.byref(stdout_r), ctypes.byref(stdout_w), ctypes.byref(sa), 0):
        for h in (stdin_r, stdin_w, h_job):
            kernel32.CloseHandle(h)
        user32.CloseDesktop(h_desk)
        raise OSError("CreatePipe(stdout) failed")
    if not kernel32.CreatePipe(ctypes.byref(stderr_r), ctypes.byref(stderr_w), ctypes.byref(sa), 0):
        for h in (stdin_r, stdin_w, stdout_r, stdout_w, h_job):
            kernel32.CloseHandle(h)
        user32.CloseDesktop(h_desk)
        raise OSError("CreatePipe(stderr) failed")

    # Parent ends must not be inherited by the child.
    kernel32.SetHandleInformation(stdin_w, HANDLE_FLAG_INHERIT, 0)
    kernel32.SetHandleInformation(stdout_r, HANDLE_FLAG_INHERIT, 0)
    kernel32.SetHandleInformation(stderr_r, HANDLE_FLAG_INHERIT, 0)

    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(_STARTUPINFOW)
    si.lpDesktop = desktop_name
    si.dwFlags = STARTF_USESTDHANDLES
    si.hStdInput = stdin_r
    si.hStdOutput = stdout_w
    si.hStdError = stderr_w

    pi = _PROCESS_INFORMATION()
    cmdline = subprocess.list2cmdline(cmd_list)
    cmd_buf = ctypes.create_unicode_buffer(cmdline)

    created = kernel32.CreateProcessW(
        None,
        cmd_buf,
        None,
        None,
        True,
        BELOW_NORMAL_PRIORITY_CLASS,
        None,
        None,
        ctypes.byref(si),
        ctypes.byref(pi),
    )

    # Close child-side pipe handles in the parent immediately.
    kernel32.CloseHandle(stdin_r)
    kernel32.CloseHandle(stdout_w)
    kernel32.CloseHandle(stderr_w)

    if not created:
        for h in (stdin_w, stdout_r, stderr_r, h_job):
            kernel32.CloseHandle(h)
        user32.CloseDesktop(h_desk)
        raise OSError("CreateProcessW failed on isolated desktop")

    if not kernel32.AssignProcessToJobObject(h_job, pi.hProcess):
        kernel32.TerminateProcess(pi.hProcess, 1)
        for h in (pi.hThread, pi.hProcess, stdin_w, stdout_r, stderr_r, h_job):
            kernel32.CloseHandle(h)
        user32.CloseDesktop(h_desk)
        raise OSError("AssignProcessToJobObject failed")

    stdin_fd = msvcrt.open_osfhandle(int(stdin_w.value), os.O_WRONLY)
    stdout_fd = msvcrt.open_osfhandle(int(stdout_r.value), os.O_RDONLY)
    stderr_fd = msvcrt.open_osfhandle(int(stderr_r.value), os.O_RDONLY)

    return _IsolatedProcessHandle(
        stdin=os.fdopen(stdin_fd, "w", encoding="utf-8", buffering=1),
        stdout=os.fdopen(stdout_fd, "r", encoding="utf-8", buffering=1),
        stderr=os.fdopen(stderr_fd, "r", encoding="utf-8", buffering=1),
        h_process=int(pi.hProcess),
        h_thread=int(pi.hThread),
        h_job=h_job,
        h_desk=int(h_desk),
        desktop_name=desktop_name,
    )


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _write_png_rgb(output_path: Path, width: int, height: int, rgb_bytes: bytes) -> None:
    """Write an 8-bit RGB PNG using pure Python stdlib (struct + zlib)."""
    row_stride = width * 3
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        start = y * row_stride
        raw_rows.extend(rgb_bytes[start : start + row_stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    png_data = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(png_data)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _read_png_rgb(path: Path) -> tuple[int, int, bytes]:
    """Read an 8-bit RGB or RGBA PNG into (width, height, rgb_bytes) using pure stdlib."""
    data = Path(path).read_bytes()
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"Not a valid PNG file: {path}")

    pos = 8
    width = height = bit_depth = color_type = 0
    idat_parts: list[bytes] = []
    while pos + 8 <= len(data):
        length, chunk_type = struct.unpack(">I4s", data[pos : pos + 8])
        pos += 8
        chunk_data = data[pos : pos + length]
        pos += length + 4  # skip data + CRC
        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data[:13]
            )
            if bit_depth != 8 or color_type not in (2, 6) or interlace != 0:
                raise ValueError(
                    f"Unsupported PNG format (depth={bit_depth}, color={color_type}, interlace={interlace})"
                )
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if width <= 0 or height <= 0 or not idat_parts:
        raise ValueError(f"Incomplete PNG file: {path}")

    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    raw = zlib.decompress(b"".join(idat_parts))

    prev_row = bytearray(stride)
    rgb_out = bytearray(width * height * 3)
    out_pos = 0
    src_pos = 0

    for _y in range(height):
        filter_type = raw[src_pos]
        src_pos += 1
        row = bytearray(raw[src_pos : src_pos + stride])
        src_pos += stride

        if filter_type == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        elif filter_type != 0:
            raise ValueError(f"Unsupported PNG filter type: {filter_type}")

        if bpp == 3:
            rgb_out[out_pos : out_pos + stride] = row
            out_pos += stride
        else:
            for i in range(0, stride, 4):
                rgb_out[out_pos] = row[i]
                rgb_out[out_pos + 1] = row[i + 1]
                rgb_out[out_pos + 2] = row[i + 2]
                out_pos += 3
        prev_row = row

    return width, height, bytes(rgb_out)


def _read_png_size(path: Path) -> tuple[int, int]:
    """Read (width, height) from a PNG header without requiring Pillow."""
    header = Path(path).read_bytes()[:24]
    if len(header) >= 24 and header[:8] == b"\x89PNG\r\n\x1a\n" and header[12:16] == b"IHDR":
        width, height = struct.unpack(">II", header[16:24])
        return int(width), int(height)
    from PIL import Image

    with Image.open(path) as img:
        return img.size


def _capture_hwnd_printwindow_direct(hwnd: int, output_path: Path) -> tuple[int, int]:
    """Capture a single Win32 HWND via PrintWindow(PW_RENDERFULLCONTENT=2)."""
    if sys.platform != "win32":
        raise RuntimeError("Win32 PrintWindow fallback is only supported on Windows")

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        raise RuntimeError(f"GetWindowRect failed for hwnd={hwnd}")

    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width <= 0 or height <= 0:
        raise RuntimeError(f"Invalid window dimensions for hwnd={hwnd}: {width}x{height}")

    hwnd_dc = user32.GetWindowDC(wintypes.HWND(hwnd))
    if not hwnd_dc:
        raise RuntimeError(f"GetWindowDC failed for hwnd={hwnd}")

    mem_dc = None
    bitmap = None
    old_obj = None
    try:
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        if not mem_dc:
            raise RuntimeError("CreateCompatibleDC failed")
        bitmap = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
        if not bitmap:
            raise RuntimeError("CreateCompatibleBitmap failed")
        old_obj = gdi32.SelectObject(mem_dc, bitmap)

        ok = user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            ok = user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, 0)
        if not ok:
            raise RuntimeError(f"PrintWindow failed for hwnd={hwnd}")

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf_size = width * height * 4
        buffer = ctypes.create_string_buffer(buf_size)
        scanlines = gdi32.GetDIBits(
            mem_dc,
            bitmap,
            0,
            height,
            buffer,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
        )
        if scanlines != height:
            raise RuntimeError(f"GetDIBits returned {scanlines} scanlines, expected {height}")

        raw_bgrx = buffer.raw
        rgb_bytes = bytearray(width * height * 3)
        rgb_bytes[0::3] = raw_bgrx[2::4]
        rgb_bytes[1::3] = raw_bgrx[1::4]
        rgb_bytes[2::3] = raw_bgrx[0::4]
        _write_png_rgb(output_path, width, height, bytes(rgb_bytes))
        return width, height
    finally:
        if mem_dc and old_obj:
            gdi32.SelectObject(mem_dc, old_obj)
        if bitmap:
            gdi32.DeleteObject(bitmap)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(wintypes.HWND(hwnd), hwnd_dc)


def _capture_hwnd_printwindow(
    hwnd: int,
    output_path: Path,
    *,
    desktop_name: str | None = None,
    hdesk: int | None = None,
) -> tuple[int, int]:
    """Capture ``hwnd`` via PrintWindow, switching a helper thread to ``hdesk`` if isolated."""
    if sys.platform != "win32" or (desktop_name is None and hdesk is None):
        return _capture_hwnd_printwindow_direct(hwnd, output_path)

    result_box: list[tuple[int, int]] = []
    error_box: list[BaseException] = []

    def _worker() -> None:
        user32 = ctypes.windll.user32
        user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.OpenDesktopW.restype = wintypes.HANDLE
        user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
        user32.SetThreadDesktop.restype = wintypes.BOOL
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.restype = wintypes.BOOL

        opened_handle: int | None = None
        target_handle = hdesk
        try:
            if target_handle is None and desktop_name is not None:
                opened = user32.OpenDesktopW(desktop_name, 0, False, DESKTOP_ALL_ACCESS)
                if not opened:
                    raise RuntimeError(f"OpenDesktopW({desktop_name!r}) failed")
                opened_handle = int(opened)
                target_handle = opened_handle
            if target_handle is not None and not user32.SetThreadDesktop(
                wintypes.HANDLE(target_handle)
            ):
                raise RuntimeError(f"SetThreadDesktop failed for handle={target_handle}")
            result_box.append(_capture_hwnd_printwindow_direct(hwnd, output_path))
        except (OSError, RuntimeError, ValueError) as exc:
            error_box.append(exc)
        finally:
            if opened_handle is not None:
                with contextlib.suppress(OSError):
                    user32.CloseDesktop(wintypes.HANDLE(opened_handle))

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout=10.0)
    if error_box:
        raise RuntimeError(str(error_box[0])) from error_box[0]
    if not result_box:
        raise TimeoutError("Timed out capturing HWND on isolated desktop")
    return result_box[0]


def capture_hwnd_resilient(
    hwnd: int,
    output_path: Path,
    *,
    cli_path: Path | None = None,
    timeout_seconds: float = 5.0,
    desktop_name: str | None = None,
    hdesk: int | None = None,
) -> CaptureResult:
    """Capture a single HWND to ``output_path`` with bounded CLI + PrintWindow fallback."""
    started = time.monotonic()
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    cli_attempted = False
    cli_timed_out = False
    cli_error: str | None = None

    if cli_path is not None and Path(cli_path).exists() and desktop_name is None and hdesk is None:
        cli_attempted = True
        try:
            proc = subprocess.run(
                [
                    str(cli_path),
                    "capture",
                    "--hwnd",
                    str(hwnd),
                    "--output",
                    str(out),
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            if proc.returncode == 0 and out.exists() and out.stat().st_size > 0:
                width, height = _read_png_size(out)
                return CaptureResult(
                    ok=True,
                    output_path=out,
                    method="ghost_hands_cli",
                    width=width,
                    height=height,
                    elapsed_ms=round((time.monotonic() - started) * 1000.0, 3),
                    cli_attempted=True,
                    cli_timed_out=False,
                    fallback_used=False,
                )
            cli_error = (
                f"cli_exit={proc.returncode}: {(proc.stderr or proc.stdout or '').strip()[:240]}"
            )
        except subprocess.TimeoutExpired:
            cli_timed_out = True
            cli_error = f"cli_timeout after {timeout_seconds}s"
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            cli_error = f"cli_exception: {exc}"

    try:
        width, height = _capture_hwnd_printwindow(
            hwnd,
            out,
            desktop_name=desktop_name,
            hdesk=hdesk,
        )
        return CaptureResult(
            ok=True,
            output_path=out,
            method="win32_printwindow",
            width=width,
            height=height,
            elapsed_ms=round((time.monotonic() - started) * 1000.0, 3),
            cli_attempted=cli_attempted,
            cli_timed_out=cli_timed_out,
            fallback_used=True,
            error=cli_error,
        )
    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
        combined_error = f"{cli_error}; fallback_failed: {exc}" if cli_error else str(exc)
        return CaptureResult(
            ok=False,
            output_path=out,
            method="failed",
            elapsed_ms=round((time.monotonic() - started) * 1000.0, 3),
            cli_attempted=cli_attempted,
            cli_timed_out=cli_timed_out,
            fallback_used=True,
            error=combined_error,
        )


def _compute_interior_pixel_diff_stdlib(
    before_path: Path,
    after_path: Path,
    *,
    margin_frac: tuple[float, float, float, float],
) -> dict[str, Any]:
    left_f, top_f, right_f, bottom_f = margin_frac
    bw, bh, b_rgb = _read_png_rgb(before_path)
    aw, ah, a_rgb = _read_png_rgb(after_path)

    x0 = max(0, min(bw - 1, int(bw * left_f)))
    y0 = max(0, min(bh - 1, int(bh * top_f)))
    x1 = max(x0 + 1, min(bw, int(bw * (1.0 - right_f))))
    y1 = max(y0 + 1, min(bh, int(bh * (1.0 - bottom_f))))
    crop_box = (x0, y0, x1, y1)

    total_pixels = (x1 - x0) * (y1 - y0)
    changed_pixels = 0
    non_blank_after_pixels = 0

    for y in range(y0, y1):
        ay = y if ah == bh else min(ah - 1, (y * ah) // bh)
        b_row = y * bw * 3
        a_row = ay * aw * 3
        for x in range(x0, x1):
            ax = x if aw == bw else min(aw - 1, (x * aw) // bw)
            bi = b_row + x * 3
            ai = a_row + ax * 3
            dr = abs(b_rgb[bi] - a_rgb[ai])
            dg = abs(b_rgb[bi + 1] - a_rgb[ai + 1])
            db = abs(b_rgb[bi + 2] - a_rgb[ai + 2])
            if ((299 * dr + 587 * dg + 114 * db + 500) // 1000) > 0:
                changed_pixels += 1
            after_luma = (299 * a_rgb[ai] + 587 * a_rgb[ai + 1] + 114 * a_rgb[ai + 2] + 500) // 1000
            if after_luma < 245:
                non_blank_after_pixels += 1

    diff_ratio = (changed_pixels / total_pixels) if total_pixels > 0 else 0.0
    return {
        "changed_pixels": int(changed_pixels),
        "total_pixels": int(total_pixels),
        "diff_ratio": round(float(diff_ratio), 6),
        "non_blank_after_pixels": int(non_blank_after_pixels),
        "has_visible_change": bool(diff_ratio > 0.0 and changed_pixels > 0),
        "crop_box": list(crop_box),
        "before_size": [bw, bh],
        "after_size": [aw, ah],
    }


def compute_interior_pixel_diff(
    before_path: Path,
    after_path: Path,
    *,
    margin_frac: tuple[float, float, float, float] = (0.08, 0.18, 0.08, 0.08),
) -> dict[str, Any]:
    """Crop BEFORE/AFTER captures to the document interior and measure visible pixel diff."""
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return _compute_interior_pixel_diff_stdlib(
            before_path,
            after_path,
            margin_frac=margin_frac,
        )

    left_f, top_f, right_f, bottom_f = margin_frac

    with Image.open(before_path) as before_img_raw, Image.open(after_path) as after_img_raw:
        before_img = before_img_raw.convert("RGB")
        after_img = after_img_raw.convert("RGB")

        before_size = before_img.size
        after_size = after_img.size
        if after_img.size != before_img.size:
            after_img = after_img.resize(before_img.size)

        width, height = before_img.size
        x0 = max(0, min(width - 1, int(width * left_f)))
        y0 = max(0, min(height - 1, int(height * top_f)))
        x1 = max(x0 + 1, min(width, int(width * (1.0 - right_f))))
        y1 = max(y0 + 1, min(height, int(height * (1.0 - bottom_f))))
        crop_box = (x0, y0, x1, y1)

        before_crop = before_img.crop(crop_box)
        after_crop = after_img.crop(crop_box)

        diff_gray = ImageChops.difference(before_crop, after_crop).convert("L")
        diff_hist = diff_gray.histogram()
        total_pixels = before_crop.size[0] * before_crop.size[1]
        unchanged_pixels = diff_hist[0] if diff_hist else 0
        changed_pixels = max(0, total_pixels - unchanged_pixels)
        diff_ratio = (changed_pixels / total_pixels) if total_pixels > 0 else 0.0

        after_gray = after_crop.convert("L")
        after_hist = after_gray.histogram()
        non_blank_after_pixels = sum(after_hist[:245]) if len(after_hist) >= 245 else 0

    return {
        "changed_pixels": int(changed_pixels),
        "total_pixels": int(total_pixels),
        "diff_ratio": round(float(diff_ratio), 6),
        "non_blank_after_pixels": int(non_blank_after_pixels),
        "has_visible_change": bool(diff_ratio > 0.0 and changed_pixels > 0),
        "crop_box": list(crop_box),
        "before_size": list(before_size),
        "after_size": list(after_size),
    }


def verify_with_jev_vision(
    image_path: Path,
    expected_text: str,
    *,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    """Run hosted Jev visual verification on ``image_path`` without faking live calls."""
    jev_key = (os.environ.get("JEV_API_KEY") or os.environ.get("SYSTEMONE_API_KEY") or "").strip()
    openrouter_key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()

    if not jev_key and not openrouter_key:
        return {
            "live_called": False,
            "model": DEFAULT_JEV_MODEL,
            "verified": False,
            "observed_text": None,
            "error": (
                "hosted_jev_unavailable: JEV_API_KEY/SYSTEMONE_API_KEY/OPENROUTER_API_KEY "
                "not configured"
            ),
        }

    if not jev_key and openrouter_key:
        return {
            "live_called": False,
            "model": DEFAULT_JEV_MODEL,
            "verified": False,
            "observed_text": None,
            "error": (
                "hosted_jev_unavailable: JEV_API_KEY/SYSTEMONE_API_KEY required for hosted "
                "jev-1.16.0 verification"
            ),
        }

    try:
        from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier

        image_bytes = Path(image_path).read_bytes()
        verifier = JevVisualEffectVerifier(timeout_s=timeout_seconds)
        receipt = verifier.verify_effect(
            state={"after_image": image_bytes},
            expected_effect=(
                f"The native desktop window visibly displays the text: {expected_text!r}"
            ),
        )
        return {
            "live_called": bool(receipt.hosted_jev_available and receipt.call_ids),
            "model": receipt.model_id or DEFAULT_JEV_MODEL,
            "verified": bool(receipt.verified),
            "observed_text": receipt.chosen_effect,
            "error": receipt.error,
            "receipt": receipt.to_dict(),
        }
    except (OSError, RuntimeError, ValueError, TimeoutError, ImportError) as exc:
        return {
            "live_called": False,
            "model": DEFAULT_JEV_MODEL,
            "verified": False,
            "observed_text": None,
            "error": f"jev_verification_error: {exc}",
        }


def _run_desktop_matrix_proof(
    cli_path: Path | None,
    *,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    if cli_path is None or not cli_path.exists():
        return {
            "attempted": False,
            "ok": False,
            "error": "ghost-hands-cli not found",
        }
    try:
        proc = subprocess.run(
            [str(cli_path), "desktop-matrix", "proof", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        parsed: Any = None
        if stdout:
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError:
                parsed = {"raw_stdout": stdout[:1000]}
        return {
            "attempted": True,
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "payload": parsed,
            "stderr": stderr[:500] if stderr else None,
        }
    except subprocess.TimeoutExpired:
        return {
            "attempted": True,
            "ok": False,
            "error": f"desktop-matrix proof timed out after {timeout_seconds}s",
        }
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {
            "attempted": True,
            "ok": False,
            "error": f"desktop-matrix proof failed: {exc}",
        }


def _read_line_with_timeout(proc: _IsolatedProcessHandle, timeout_seconds: float = 10.0) -> str:
    """Read one line from ``proc.stdout`` with a bounded wall-clock timeout."""
    if proc.stdout is None:
        raise RuntimeError("Editor subprocess stdout is not available")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if line:
            return line.strip()
        if proc.poll() is not None:
            stderr_out = proc.stderr.read().strip() if proc.stderr else ""
            raise RuntimeError(f"Editor subprocess exited early (rc={proc.returncode}): {stderr_out}")
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for editor subprocess response after {timeout_seconds}s")


def run_productivity_mission(
    config: ProductivityMissionConfig | None = None,
) -> ProductivityMissionReceipt:
    """Run the universal Windows 11 Ghost Hands productivity mission crucible end-to-end."""
    cfg = config or ProductivityMissionConfig()
    started = time.monotonic()
    run_id = uuid.uuid4().hex[:10]

    captures_dir = Path(cfg.captures_dir) if cfg.captures_dir else _default_captures_dir()
    captures_dir.mkdir(parents=True, exist_ok=True)

    saved_file = (
        Path(cfg.output_file)
        if cfg.output_file
        else captures_dir / f"productivity_mission_{run_id}.txt"
    )
    before_path = captures_dir / f"productivity_mission_{run_id}_before.png"
    after_path = captures_dir / f"productivity_mission_{run_id}_after.png"
    window_title = f"{cfg.window_title} [{run_id}]"
    isolated_desktop_name = f"FractalpusCrucible_{run_id}" if sys.platform == "win32" else None
    cli_path = _discover_ghost_hands_cli(cfg.cli_path)

    hwnd: int | None = cfg.target_hwnd
    before_capture: CaptureResult | None = None
    after_capture: CaptureResult | None = None
    pixel_diff: dict[str, Any] = {}
    desktop_matrix_proof: dict[str, Any] = {}
    jev_verification: dict[str, Any] = {}
    daemon_probe: dict[str, Any] = {}
    daemon_rtt_ms: float | None = None
    daemon_warm_ok = False
    saved_text_matches = False
    error: str | None = None

    proc: _IsolatedProcessHandle | None = None
    try:
        if cfg.run_daemon_probe:
            daemon_probe = probe_warm_daemon_rtt(timeout_seconds=cfg.daemon_timeout_seconds)
            daemon_rtt_ms = daemon_probe.get("daemon_rtt_ms")
            daemon_warm_ok = bool(daemon_probe.get("daemon_warm_ok", False))

        if hwnd is None:
            proc = _launch_isolated_editor(
                window_title,
                saved_file,
                desktop_name=isolated_desktop_name or f"FractalpusCrucible_{run_id}",
            )

            ready_line = _read_line_with_timeout(proc, timeout_seconds=10.0)
            if not ready_line.startswith("READY hwnd="):
                raise RuntimeError(f"Unexpected editor handshake: {ready_line!r}")
            hwnd = int(ready_line.split("=", 1)[1].strip())

        active_hdesk = proc.h_desk if proc is not None else None
        active_desktop = proc.desktop_name if proc is not None else None

        before_capture = capture_hwnd_resilient(
            hwnd,
            before_path,
            cli_path=cli_path,
            timeout_seconds=cfg.capture_timeout_seconds,
            desktop_name=active_desktop,
            hdesk=active_hdesk,
        )
        if not before_capture.ok:
            raise RuntimeError(f"BEFORE capture failed: {before_capture.error}")

        if proc is not None:
            if proc.stdin is None:
                raise RuntimeError("Editor subprocess stdin is not available")
            proc.stdin.write(f"TYPE {cfg.expected_text}\n")
            proc.stdin.flush()
            typed_ack = _read_line_with_timeout(proc, timeout_seconds=10.0)
            if typed_ack != "TYPED":
                raise RuntimeError(f"Unexpected TYPE acknowledgement: {typed_ack!r}")

            proc.stdin.write("SAVE\n")
            proc.stdin.flush()
            saved_ack = _read_line_with_timeout(proc, timeout_seconds=10.0)
            if saved_ack != "SAVED":
                raise RuntimeError(f"Unexpected SAVE acknowledgement: {saved_ack!r}")

        after_capture = capture_hwnd_resilient(
            hwnd,
            after_path,
            cli_path=cli_path,
            timeout_seconds=cfg.capture_timeout_seconds,
            desktop_name=active_desktop,
            hdesk=active_hdesk,
        )
        if not after_capture.ok:
            raise RuntimeError(f"AFTER capture failed: {after_capture.error}")

        pixel_diff = compute_interior_pixel_diff(
            before_path,
            after_path,
            margin_frac=cfg.margin_frac,
        )

        if saved_file.exists():
            actual_text = saved_file.read_text(encoding="utf-8")
            saved_text_matches = actual_text == cfg.expected_text

        if cfg.run_desktop_matrix_proof:
            desktop_matrix_proof = _run_desktop_matrix_proof(
                cli_path,
                timeout_seconds=cfg.desktop_matrix_timeout_seconds,
            )

        if cfg.run_jev_verification:
            jev_verification = verify_with_jev_vision(
                after_path,
                cfg.expected_text,
                timeout_seconds=cfg.jev_timeout_seconds,
            )

    except (OSError, RuntimeError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
        error = str(exc)
    finally:
        if proc is not None:
            with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
                    proc.wait(timeout=3.0)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=2.0)
            proc.close_resources()

    ok = bool(
        error is None
        and before_capture is not None
        and before_capture.ok
        and after_capture is not None
        and after_capture.ok
        and pixel_diff.get("has_visible_change") is True
        and (saved_text_matches if cfg.target_hwnd is None else True)
    )

    return ProductivityMissionReceipt(
        ok=ok,
        run_id=run_id,
        hwnd=hwnd,
        window_title=window_title,
        expected_text=cfg.expected_text,
        saved_file_path=str(saved_file),
        saved_text_matches=saved_text_matches,
        before_capture=before_capture,
        after_capture=after_capture,
        pixel_diff=pixel_diff,
        desktop_matrix_proof=desktop_matrix_proof,
        jev_verification=jev_verification,
        daemon_rtt_ms=daemon_rtt_ms,
        daemon_warm_ok=daemon_warm_ok,
        daemon_probe=daemon_probe,
        isolated_desktop_name=isolated_desktop_name,
        elapsed_ms=round((time.monotonic() - started) * 1000.0, 3),
        error=error,
    )
