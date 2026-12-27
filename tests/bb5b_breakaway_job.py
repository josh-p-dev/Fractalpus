"""Run on Windows with python tests/bb5b_breakaway_job.py PATH_TO_NATIVE_CLI."""

import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("cpu_times", ctypes.c_int64 * 2),
        ("flags", wintypes.DWORD),
        ("working_set", ctypes.c_size_t * 2),
        ("processes", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD),
        ("scheduling", wintypes.DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits),
        ("io_counters", ctypes.c_uint64 * 6),
        ("memory_limits", ctypes.c_size_t * 4),
    ]


def start_under_job(argv):
    """Assign the launcher before allowing it to spawn the native start process."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.CreateJobObjectW.restype = handle
    k.SetInformationJobObject.argtypes = [handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [handle, handle]
    k.CloseHandle.argtypes = [handle]
    job = k.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000 | 0x0800  # KILL_ON_JOB_CLOSE | BREAKAWAY_OK
        if not k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        helper = (
            "import subprocess, sys\n"
            "if sys.stdin.readline() == 'go\\n':\n"
            "    run = subprocess.run(sys.argv[1:], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)\n"
            "    sys.stdout.buffer.write(run.stdout)\n"
            "    sys.stderr.buffer.write(run.stderr)\n"
            "    sys.exit(run.returncode)"
        )
        with subprocess.Popen(
            [sys.executable, "-c", helper, *argv],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ) as launcher:
            if not k.AssignProcessToJobObject(job, launcher._handle):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                stdout, stderr = launcher.communicate(b"go\n", timeout=15)
            except subprocess.TimeoutExpired:
                launcher.kill()
                raise
            assert launcher.returncode == 0, (stdout, stderr)
            return json.loads(stdout)
    finally:
        if not k.CloseHandle(job):
            raise ctypes.WinError(ctypes.get_last_error())


def rpc(port, op):
    with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
        sock.sendall(json.dumps({"op": op}).encode() + b"\n")
        with sock.makefile("rb") as stream:
            return json.loads(stream.readline(65537))


def verify(binary, root):
    argv = [
        binary, "autopilot", "start", "--binary", binary,
        "--cwd", str(root), "--db", "job ledger.db", "--lock", "singleton.lock",
        "--ready-file", "ready.json", "--port", "0",
    ]
    try:
        first = start_under_job(argv)
    except BaseException:
        ready_path = root / "ready.json"
        if ready_path.exists():
            rpc(json.loads(ready_path.read_bytes())["port"], "shutdown")
            time.sleep(0.5)
        raise
    assert first["ok"] and not first["already_running"], first
    pid, port = first["pid"], first["port"]
    assert pid > 0 and port > 0
    try:
        ready = json.loads((root / "ready.json").read_bytes())
        assert (ready["pid"], ready["port"]) == (pid, port)
        reply = rpc(port, "ping")
        assert reply["ok"] and reply["pong"] and reply["pid"] == pid
        second = json.loads(subprocess.check_output(
            argv, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
        ))
        assert second["ok"] and second["already_running"], second
        assert (second["pid"], second["port"]) == (pid, port)
        # Force a second process to acquire the lock after publication.
        # An atomic metadata rename must not release singleton exclusion.
        contender = subprocess.run(
            [binary, "autopilot", "serve", "--db", "job ledger.db", "--lock", "singleton.lock"],
            cwd=root, timeout=5, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert contender.returncode == 3, contender
        assert json.loads(contender.stdout)["error"] == "singleton_lock_held"
        assert rpc(port, "ping")["pid"] == pid
    finally:
        shutdown = rpc(port, "shutdown")
        assert shutdown["shutting_down"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    time.sleep(0.05)
            except OSError:
                break
        else:
            raise AssertionError("native daemon did not shut down")
    print(f"PASS kill-on-close survival, duplicate start and shutdown pid={pid} port={port}")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bb5b job ") as temp:
        verify(str(Path(sys.argv[1]).resolve(strict=True)), Path(temp))
