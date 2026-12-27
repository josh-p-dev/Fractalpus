"""R47.6-C: Windows CREATE_BREAKAWAY_FROM_JOB daemon survival & fallback contract tests."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.autopilot import daemon_supervisor
from fractalpus.autopilot.daemon_supervisor import (
    AutopilotDaemonSupervisor,
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_PROCESS_GROUP,
    WIN32_DETACHED_PROCESS,
    is_pid_alive,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
WIN32_CREATE_NO_WINDOW = 0x08000000
EXPECTED_PRIMARY_FLAGS = (
    WIN32_CREATE_BREAKAWAY_FROM_JOB
    | WIN32_CREATE_NEW_PROCESS_GROUP
    | WIN32_CREATE_NO_WINDOW
)
EXPECTED_FALLBACK_FLAGS = WIN32_CREATE_NEW_PROCESS_GROUP | WIN32_CREATE_NO_WINDOW


class _FakeProc:
    def __init__(self, pid: int = 42424) -> None:
        self.pid = pid

    def poll(self) -> None:
        return None


def _force_kill_pid(pid: int) -> None:
    """Best-effort exact-PID termination fallback for test cleanup."""
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return
    if not is_pid_alive(pid):
        return
    if sys.platform == "win32":
        PROCESS_TERMINATE = 0x0001
        SYNCHRONIZE = 0x00100000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, int(pid))
        if handle:
            try:
                kernel32.TerminateProcess(handle, 1)
                kernel32.WaitForSingleObject(handle, 5000)
            finally:
                kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 1. Win32 Primary Flag Contract Test
# ---------------------------------------------------------------------------


def test_win32_primary_breakaway_flags_and_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert WIN32_CREATE_BREAKAWAY_FROM_JOB == 0x01000000
    assert WIN32_DETACHED_PROCESS == 0x00000008
    assert WIN32_CREATE_NEW_PROCESS_GROUP == 0x00000200
    assert EXPECTED_PRIMARY_FLAGS == 0x09000200

    monkeypatch.setattr(sys, "platform", "win32")

    calls: list[dict[str, Any]] = []
    captured_stderrs: list[Any] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        calls.append({"cmd": cmd, "kwargs": dict(kwargs)})
        captured_stderrs.append(kwargs.get("stderr"))
        return _FakeProc(pid=51515)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        interval_seconds=0.5,
        subsystems=("heartbeat",),
        shifts_dir=tmp_path / "shifts",
    )
    receipt = sup.start(background=True, dry_run=True)

    assert len(calls) == 1
    kwargs = calls[0]["kwargs"]
    assert kwargs["creationflags"] == EXPECTED_PRIMARY_FLAGS
    assert (kwargs["creationflags"] & WIN32_DETACHED_PROCESS) == 0
    assert (kwargs["creationflags"] & WIN32_CREATE_NO_WINDOW) != 0
    assert "start_new_session" not in kwargs
    if hasattr(subprocess, "STARTUPINFO"):
        si = kwargs.get("startupinfo")
        assert si is not None
        assert bool(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
        assert si.wShowWindow == subprocess.SW_HIDE

    assert receipt["ok"] is True
    assert receipt["pid"] == 51515
    assert receipt["breakaway_requested"] is True
    # A successful spawn without a process handle proves nothing about outer jobs.
    assert receipt["job_independent"] is None
    assert receipt["breakaway_applied"] is False
    assert receipt["breakaway_fallback_used"] is False
    assert receipt["breakaway_fallback_reason"] is None
    assert receipt["creationflags"] == EXPECTED_PRIMARY_FLAGS

    assert len(captured_stderrs) == 1
    assert captured_stderrs[0] is not None
    assert captured_stderrs[0].closed is True


# ---------------------------------------------------------------------------
# 2. Win32 Graceful Fallback Contract Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("independent", [False, True])
def test_win32_breakaway_requires_verified_job_independence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, independent: bool
) -> None:
    proc = _FakeProc()
    proc._handle = 1234
    queried_handles: list[int] = []

    def fake_is_process_in_job(handle: int, job: Any, in_job_ptr: Any) -> int:
        queried_handles.append(handle)
        in_job_ptr._obj.value = 0 if independent else 1
        return 1

    class _FakeKernel32:
        IsProcessInJob = staticmethod(fake_is_process_in_job)

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kw: proc)
    monkeypatch.setattr(
        ctypes,
        "WinDLL",
        lambda name: _FakeKernel32() if name == "kernel32" else pytest.fail(f"unexpected DLL: {name}"),
        raising=False,
    )
    _, receipt = daemon_supervisor._spawn_background_daemon(
        ["daemon"], cwd=tmp_path, stderr_fh=None, platform="win32"
    )
    assert queried_handles == [1234]
    assert receipt["breakaway_requested"] is True
    assert receipt["job_independent"] is independent
    assert receipt["breakaway_applied"] is independent
    assert receipt["breakaway_fallback_used"] is False


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError(2, "missing executable"),
        OSError(22, "invalid parameter"),
        PermissionError(13, "sharing violation"),
    ],
)
def test_win32_unrelated_os_error_never_retries_without_breakaway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: OSError
) -> None:
    if isinstance(failure, PermissionError):
        # Windows maps sharing violations and access denial to the same errno.
        failure.winerror = 32
    flags = []

    def fail(*args: Any, creationflags: int, **kwargs: Any) -> None:
        flags.append(creationflags)
        raise failure

    monkeypatch.setattr(subprocess, "Popen", fail)
    with pytest.raises(OSError) as caught:
        daemon_supervisor._spawn_background_daemon(
            ["daemon"], cwd=tmp_path, stderr_fh=None, platform="win32"
        )
    assert caught.value is failure
    assert flags == [EXPECTED_PRIMARY_FLAGS]


@pytest.mark.parametrize(
    "exc_factory,expected_substr",
    [
        (lambda: PermissionError(13, "Access is denied"), "Access is denied"),
        (
            lambda: OSError(13, "Job denies breakaway", None, 5),
            "Job denies breakaway",
        ),
    ],
)
def test_win32_breakaway_graceful_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
    expected_substr: str,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    calls: list[dict[str, Any]] = []
    captured_stderrs: list[Any] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        calls.append({"cmd": cmd, "kwargs": dict(kwargs)})
        captured_stderrs.append(kwargs.get("stderr"))
        if len(calls) == 1:
            raise exc_factory()
        return _FakeProc(pid=61616)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        interval_seconds=0.5,
        subsystems=("heartbeat",),
        shifts_dir=tmp_path / "shifts",
    )
    receipt = sup.start(background=True, dry_run=True)

    assert len(calls) == 2
    assert calls[0]["kwargs"]["creationflags"] == EXPECTED_PRIMARY_FLAGS
    assert (calls[0]["kwargs"]["creationflags"] & WIN32_DETACHED_PROCESS) == 0
    assert (calls[0]["kwargs"]["creationflags"] & WIN32_CREATE_NO_WINDOW) != 0
    assert calls[1]["kwargs"]["creationflags"] == EXPECTED_FALLBACK_FLAGS
    assert calls[1]["kwargs"]["creationflags"] == 0x08000200
    assert (calls[1]["kwargs"]["creationflags"] & WIN32_DETACHED_PROCESS) == 0
    assert (calls[1]["kwargs"]["creationflags"] & WIN32_CREATE_NO_WINDOW) != 0

    assert receipt["ok"] is True
    assert receipt["pid"] == 61616
    assert receipt["breakaway_requested"] is True
    assert receipt["job_independent"] is None
    assert receipt["breakaway_applied"] is False
    assert receipt["breakaway_fallback_used"] is True
    assert isinstance(receipt["breakaway_fallback_reason"], str)
    assert expected_substr in receipt["breakaway_fallback_reason"]
    assert receipt["creationflags"] == EXPECTED_FALLBACK_FLAGS

    assert captured_stderrs
    for fh in captured_stderrs:
        assert fh is not None
        assert fh.closed is True


def test_win32_breakaway_fallback_raises_still_closes_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    captured_stderrs: list[Any] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        captured_stderrs.append(kwargs.get("stderr"))
        if len(captured_stderrs) == 1:
            raise PermissionError(13, "Access is denied")
        raise RuntimeError("fallback spawn boom")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        interval_seconds=0.5,
        subsystems=("heartbeat",),
        shifts_dir=tmp_path / "shifts",
    )
    with pytest.raises(RuntimeError, match="fallback spawn boom"):
        sup.start(background=True, dry_run=True)

    assert len(captured_stderrs) == 2
    for fh in captured_stderrs:
        assert fh is not None
        assert fh.closed is True


# ---------------------------------------------------------------------------
# 3. Non-win32 Contract Test (simulated "linux")
# ---------------------------------------------------------------------------


def test_non_win32_linux_spawn_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    calls: list[dict[str, Any]] = []
    captured_stderrs: list[Any] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        calls.append({"cmd": cmd, "kwargs": dict(kwargs)})
        captured_stderrs.append(kwargs.get("stderr"))
        return _FakeProc(pid=71717)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        interval_seconds=0.5,
        subsystems=("heartbeat",),
        shifts_dir=tmp_path / "shifts",
    )
    receipt = sup.start(background=True, dry_run=True)

    assert len(calls) == 1
    kwargs = calls[0]["kwargs"]
    assert kwargs.get("start_new_session") is True
    assert kwargs["creationflags"] == 0

    assert receipt["ok"] is True
    assert receipt["pid"] == 71717
    assert receipt["breakaway_requested"] is False
    assert receipt["breakaway_applied"] is False
    assert receipt["breakaway_fallback_used"] is False
    assert receipt["breakaway_fallback_reason"] is None
    assert receipt["creationflags"] == 0

    assert len(captured_stderrs) == 1
    assert captured_stderrs[0] is not None
    assert captured_stderrs[0].closed is True


# ---------------------------------------------------------------------------
# 4. LIVE Windows Subprocess Spawn-and-Parent-Exit Survival Test
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only live survival test")
def test_live_win32_subshell_exit_daemon_survives(tmp_path: Path) -> None:
    tmp_repo = tmp_path / "repo"
    tmp_shifts = tmp_path / "shifts"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    tmp_shifts.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{WORKTREE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(WORKTREE_ROOT)
    )

    launcher_code = (
        "import json, sys; "
        "from pathlib import Path; "
        "from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor; "
        "sup = AutopilotDaemonSupervisor("
        "repo_dir=Path(sys.argv[1]), interval_seconds=0.5, "
        "subsystems=('heartbeat',), shifts_dir=Path(sys.argv[2])); "
        "res = sup.start(background=True, dry_run=True); "
        "print(json.dumps(res))"
    )

    proc = subprocess.run(
        [sys.executable, "-c", launcher_code, str(tmp_repo), str(tmp_shifts)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"subshell failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"

    receipt = json.loads(proc.stdout.strip().splitlines()[-1])
    daemon_pid = int(receipt["pid"])
    supervisor = AutopilotDaemonSupervisor(
        repo_dir=tmp_repo,
        interval_seconds=0.5,
        subsystems=("heartbeat",),
        shifts_dir=tmp_shifts,
    )

    try:
        time.sleep(0.6)
        assert is_pid_alive(daemon_pid) is True

        deadline = time.monotonic() + 10.0
        last_status: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last_status = supervisor.status()
            if (
                last_status.get("alive") is True
                and last_status.get("status") == "running"
                and int(last_status.get("tick_count") or 0) >= 1
            ):
                break
            time.sleep(0.1)

        log_file = tmp_repo / ".ops" / "autopilot_daemon.log"
        log_tail = log_file.read_text(encoding="utf-8", errors="replace")[-1000:] if log_file.is_file() else "<no log>"
        assert last_status.get("alive") is True, f"unexpected status: {last_status}; log={log_tail!r}"
        assert last_status.get("status") == "running", f"unexpected status: {last_status}; log={log_tail!r}"
        assert int(last_status.get("tick_count") or 0) >= 1, f"unexpected status: {last_status}; log={log_tail!r}"
    finally:
        supervisor.stop(timeout=5.0)
        if is_pid_alive(daemon_pid):
            _force_kill_pid(daemon_pid)
        assert is_pid_alive(daemon_pid) is False


# ---------------------------------------------------------------------------
# 5. LIVE Win32 Job Object (KILL_ON_JOB_CLOSE | BREAKAWAY_OK) Survival Test
# ---------------------------------------------------------------------------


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
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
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


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p),
        ("lpTitle", ctypes.c_wchar_p),
        ("dwX", ctypes.c_uint32),
        ("dwY", ctypes.c_uint32),
        ("dwXSize", ctypes.c_uint32),
        ("dwYSize", ctypes.c_uint32),
        ("dwXCountChars", ctypes.c_uint32),
        ("dwYCountChars", ctypes.c_uint32),
        ("dwFillAttribute", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("wShowWindow", ctypes.c_uint16),
        ("cbReserved2", ctypes.c_uint16),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_uint32),
        ("dwThreadId", ctypes.c_uint32),
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only live Win32 Job Object test")
def test_live_win32_job_object_termination_daemon_survives(tmp_path: Path) -> None:
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(_JOBOBJECT_EXTENDED_LIMIT_INFORMATION) == 144

    tmp_repo = tmp_path / "repo"
    tmp_shifts = tmp_path / "shifts"
    receipt_file = tmp_path / "helper_receipt.json"
    helper_script = tmp_path / "job_helper.py"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    tmp_shifts.mkdir(parents=True, exist_ok=True)

    helper_script.write_text(
        "\n".join(
            [
                "import json, os, sys, time",
                "from pathlib import Path",
                f"worktree_root = {str(WORKTREE_ROOT)!r}",
                "sys.path.insert(0, worktree_root)",
                "existing_pp = os.environ.get('PYTHONPATH', '')",
                "os.environ['PYTHONPATH'] = f'{worktree_root}{os.pathsep}{existing_pp}' if existing_pp else worktree_root",
                "from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor",
                f"repo_dir = Path({str(tmp_repo)!r})",
                f"shifts_dir = Path({str(tmp_shifts)!r})",
                f"receipt_path = Path({str(receipt_file)!r})",
                "sup = AutopilotDaemonSupervisor(repo_dir=repo_dir, interval_seconds=0.5, subsystems=('heartbeat',), shifts_dir=shifts_dir)",
                "receipt = sup.start(background=True, dry_run=True)",
                "tmp_out = receipt_path.with_suffix('.tmp')",
                "tmp_out.write_text(json.dumps(receipt), encoding='utf-8')",
                "os.replace(tmp_out, receipt_path)",
                "time.sleep(60.0)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.CreateProcessW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = ctypes.c_uint32
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, ctypes.c_uint32]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x0800
    JobObjectExtendedLimitInformation = 9
    CREATE_SUSPENDED = 0x00000004

    job_handle = None
    pi = _PROCESS_INFORMATION()
    daemon_pid: int | None = None
    supervisor = AutopilotDaemonSupervisor(
        repo_dir=tmp_repo,
        interval_seconds=0.5,
        subsystems=("heartbeat",),
        shifts_dir=tmp_shifts,
    )

    try:
        job_handle = kernel32.CreateJobObjectW(None, None)
        assert job_handle, f"CreateJobObjectW failed: {ctypes.get_last_error()}"

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        ok = kernel32.SetInformationJobObject(
            job_handle,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        assert ok, f"SetInformationJobObject failed: {ctypes.get_last_error()}"

        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        cmd_line = subprocess.list2cmdline([sys.executable, str(helper_script)])
        cmd_buf = ctypes.create_unicode_buffer(cmd_line)

        created = kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            False,
            CREATE_SUSPENDED,
            None,
            str(tmp_path),
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        assert created, f"CreateProcessW failed: {ctypes.get_last_error()}"

        assigned = kernel32.AssignProcessToJobObject(job_handle, pi.hProcess)
        assert assigned, f"AssignProcessToJobObject failed: {ctypes.get_last_error()}"

        resumed = kernel32.ResumeThread(pi.hThread)
        assert resumed != 0xFFFFFFFF, f"ResumeThread failed: {ctypes.get_last_error()}"

        helper_pid = int(pi.dwProcessId)

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not receipt_file.is_file():
            time.sleep(0.05)
        assert receipt_file.is_file(), "helper did not write receipt file in time"

        receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        daemon_pid = int(receipt["pid"])
        assert receipt["breakaway_fallback_used"] is False, receipt
        # Breaking out of this fixture may still leave the daemon in an outer job.
        process_query_information = 0x0400
        child = kernel32.OpenProcess(process_query_information, False, daemon_pid)
        assert child, f"OpenProcess failed: {ctypes.get_last_error()}"
        try:
            member = wintypes.BOOL()
            assert kernel32.IsProcessInJob(child, job_handle, ctypes.byref(member))
            assert not member.value
            assert kernel32.IsProcessInJob(child, None, ctypes.byref(member))
            assert receipt["job_independent"] is (not member.value)
            assert receipt["breakaway_applied"] is (not member.value)
        finally:
            kernel32.CloseHandle(child)

        # Terminate the Job Object and close its handle to prove helper dies.
        terminated = kernel32.TerminateJobObject(job_handle, 1)
        assert terminated, f"TerminateJobObject failed: {ctypes.get_last_error()}"
        kernel32.CloseHandle(job_handle)
        job_handle = None

        kernel32.WaitForSingleObject(pi.hProcess, 5000)
        assert is_pid_alive(helper_pid) is False

        time.sleep(0.6)

        assert is_pid_alive(daemon_pid) is True
        deadline = time.monotonic() + 10.0
        last_status: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last_status = supervisor.status()
            if last_status.get("alive") is True and last_status.get("tick_count", 0) >= 1:
                break
            time.sleep(0.1)
        assert last_status.get("alive") is True, last_status
        assert last_status.get("tick_count", 0) >= 1, last_status
    finally:
        if daemon_pid is not None:
            supervisor.stop(timeout=5.0)
            if is_pid_alive(daemon_pid):
                _force_kill_pid(daemon_pid)
        if job_handle:
            kernel32.CloseHandle(job_handle)
        if pi.hThread:
            kernel32.CloseHandle(pi.hThread)
        if pi.hProcess:
            kernel32.CloseHandle(pi.hProcess)
        if daemon_pid is not None:
            assert is_pid_alive(daemon_pid) is False
