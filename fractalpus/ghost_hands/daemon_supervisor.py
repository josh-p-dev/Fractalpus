"""Lifecycle supervisor for the Ghost Hands native daemon (``ghost-handsd``).

Provides fail-closed binary discovery, optional Windows Job Object
containment so the daemon terminates with its parent process, stdout readiness
probing with bounded timeouts, loopback connection management, and clean
teardown.
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Self

from fractalpus.ghost_hands.culd_client import CuldClient

_logger = logging.getLogger(__name__)

_PRIMARY_ENV_VAR = "FRACTALPUS_GHOST_HANDSD_PATH"
_LEGACY_ENV_VAR = "FRACTALPUS_CULD_PATH"
_AUTH_TOKEN_ENV_VAR = "FRACTALPUS_GHOST_HANDS_AUTH_TOKEN"

_PRIMARY_BINARY_NAMES: tuple[str, ...] = (
    ("ghost-handsd.exe", "ghost-handsd")
    if sys.platform == "win32"
    else ("ghost-handsd", "ghost-handsd.exe")
)
_LEGACY_BINARY_NAMES: tuple[str, ...] = (
    ("culd.exe", "culd") if sys.platform == "win32" else ("culd", "culd.exe")
)

_LISTEN_RE = re.compile(
    r"(?:ghost-handsd listening on|culd listening on|listening on)\s+(?:127\.0\.0\.1|\[::1\]|localhost):(\d+)"
)

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class GhostHandsDaemonError(RuntimeError):
    """Raised when the Ghost Hands native daemon cannot be discovered, started, or reached."""


def _candidate_search_dirs(repo_root: Path | None = None) -> list[Path]:
    """Return ordered directories searched for the Ghost Hands daemon binary."""
    dirs: list[Path] = []
    home = Path.home()
    dirs.append(home / ".local" / "bin")

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        lad = Path(local_app_data)
        dirs.append(lad / "Fractalpus" / "bin")
        dirs.append(lad / "fractalpus" / "bin")

    cargo_target = os.environ.get("CARGO_TARGET_DIR")
    if cargo_target:
        ct = Path(cargo_target)
        dirs.append(ct / "release")
        dirs.append(ct / "debug")

    if local_app_data:
        lad_cargo = Path(local_app_data) / "fractalpus-cargo-target"
        dirs.append(lad_cargo / "release")
        dirs.append(lad_cargo / "debug")

    if repo_root is not None:
        root = Path(repo_root)
        dirs.append(root / "target" / "release")
        dirs.append(root / "target" / "debug")
        dirs.append(root / "crates" / "fractalpus-ghost-hands" / "target" / "release")
        dirs.append(root / "crates" / "fractalpus-ghost-hands" / "target" / "debug")

    return dirs


def _search_dirs_for_names(dirs: list[Path], names: tuple[str, ...]) -> Path | None:
    """Return the first existing file matching ``names`` in ``dirs`` or ``PATH``."""
    for directory in dirs:
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return candidate.resolve()
    for name in names:
        found = shutil.which(name)
        if found:
            candidate = Path(found)
            if candidate.is_file():
                return candidate.resolve()
    return None


def discover_ghost_hands_daemon_binary(
    *,
    binary_path: str | Path | None = None,
    repo_root: Path | None = None,
) -> Path:
    """Locate the ``ghost-handsd`` binary with fail-closed validation.

    Checks an explicit ``binary_path`` first, then environment overrides,
    then standard build/install directories and ``PATH``. Falls back silently
    to the legacy binary name only if the primary binary is absent everywhere.
    """
    if binary_path is not None:
        explicit = Path(binary_path)
        if not explicit.is_file():
            raise GhostHandsDaemonError(
                f"Configured Ghost Hands daemon binary does not exist: {explicit}"
            )
        return explicit.resolve()

    for env_var in (_PRIMARY_ENV_VAR, _LEGACY_ENV_VAR):
        raw = os.environ.get(env_var)
        if raw:
            env_path = Path(raw)
            if not env_path.is_file():
                raise GhostHandsDaemonError(
                    f"Ghost Hands daemon binary from {env_var} does not exist: {env_path}"
                )
            return env_path.resolve()

    dirs = _candidate_search_dirs(repo_root=repo_root)
    primary = _search_dirs_for_names(dirs, _PRIMARY_BINARY_NAMES)
    if primary is not None:
        return primary

    legacy = _search_dirs_for_names(dirs, _LEGACY_BINARY_NAMES)
    if legacy is not None:
        return legacy

    raise GhostHandsDaemonError(
        "Ghost Hands daemon binary ('ghost-handsd') not found in standard directories or PATH."
    )


if sys.platform == "win32":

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


class _Win32JobObject:
    """Windows Job Object configured with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if sys.platform != "win32":
            return
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            kernel32.SetInformationJobObject.restype = ctypes.c_int
            kernel32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            kernel32.AssignProcessToJobObject.restype = ctypes.c_int
            kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return

            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(handle)
                return
            self._handle = int(handle)
        except (OSError, AttributeError, ValueError, ctypes.ArgumentError) as exc:
            _logger.debug("Failed to initialize Windows Job Object: %s", exc)
            self._handle = None

    @property
    def is_active(self) -> bool:
        """Return ``True`` when the underlying Windows Job Object handle is open."""
        return self._handle is not None

    def attach(self, process_handle: int) -> bool:
        """Assign ``process_handle`` to this Job Object; returns ``True`` on success."""
        if self._handle is None or sys.platform != "win32":
            return False
        try:
            kernel32 = ctypes.windll.kernel32
            ok = kernel32.AssignProcessToJobObject(
                ctypes.c_void_p(self._handle),
                ctypes.c_void_p(process_handle),
            )
            return bool(ok)
        except (OSError, AttributeError, ctypes.ArgumentError) as exc:
            _logger.debug("Failed to attach process to Windows Job Object: %s", exc)
            return False

    def close(self) -> None:
        """Close the Job Object handle, terminating any attached processes."""
        if self._handle is None:
            return
        handle = self._handle
        self._handle = None
        if sys.platform == "win32":
            with contextlib.suppress(OSError, AttributeError, ctypes.ArgumentError):
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


class GhostHandsDaemonSupervisor:
    """Supervises a local ``ghost-handsd`` loopback daemon subprocess."""

    def __init__(
        self,
        *,
        binary_path: str | Path | None = None,
        repo_root: str | Path | None = None,
        kill_switch_path: str | Path | None = None,
        bind_addr: str = "127.0.0.1:0",
        timeout: float = 10.0,
        auth_token: str | None = None,
    ) -> None:
        self._binary_path = binary_path
        self._repo_root = Path(repo_root) if repo_root is not None else None
        self._kill_switch_path = Path(kill_switch_path) if kill_switch_path is not None else None
        self.bind_addr = bind_addr
        self.timeout = float(timeout)
        self.auth_token = auth_token if auth_token is not None else secrets.token_hex(16)

        self._proc: subprocess.Popen[str] | None = None
        self._host: str = "127.0.0.1"
        self._port: int | None = None
        self._client: CuldClient | None = None
        self._job_object: _Win32JobObject | None = None
        self._binary_resolved: Path | None = None
        self._atexit_registered = False

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def client(self) -> CuldClient | None:
        return self._client

    @property
    def job_object(self) -> _Win32JobObject | None:
        return self._job_object

    @property
    def binary_resolved(self) -> Path | None:
        return self._binary_resolved

    def _read_listen_port(self, proc: subprocess.Popen[str]) -> int:
        if proc.stdout is None:
            raise GhostHandsDaemonError("Daemon stdout pipe is unavailable.")

        line_queue: queue.Queue[str | None] = queue.Queue()

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    line_queue.put(line)
            finally:
                line_queue.put(None)

        thread = threading.Thread(target=_reader, daemon=True)
        thread.start()

        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GhostHandsDaemonError(
                    f"Timed out waiting for Ghost Hands daemon readiness after {self.timeout:.1f}s."
                )
            try:
                line = line_queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise GhostHandsDaemonError(
                    f"Timed out waiting for Ghost Hands daemon readiness after {self.timeout:.1f}s."
                ) from exc

            if line is None:
                rc = proc.poll()
                raise GhostHandsDaemonError(
                    f"Ghost Hands daemon exited before reporting listen port (exit code={rc})."
                )
            match = _LISTEN_RE.search(line)
            if match:
                return int(match.group(1))

    def start(self) -> CuldClient:
        """Spawn the daemon, attach Job Object containment, connect, and verify ``PING``."""
        if self.is_running() and self._client is not None:
            return self._client

        binary = discover_ghost_hands_daemon_binary(
            binary_path=self._binary_path,
            repo_root=self._repo_root,
        )
        self._binary_resolved = binary

        cmd = [str(binary), "--bind", self.bind_addr]
        if self._kill_switch_path is not None:
            cmd.extend(["--kill-switch-path", str(self._kill_switch_path)])

        env = os.environ.copy()
        env[_AUTH_TOKEN_ENV_VAR] = self.auth_token

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            self._proc = proc

            if sys.platform == "win32":
                job = _Win32JobObject()
                if job.is_active:
                    job.attach(int(proc._handle))  # type: ignore[attr-defined]
                    self._job_object = job

            if not self._atexit_registered:
                atexit.register(self.stop)
                self._atexit_registered = True

            port = self._read_listen_port(proc)
            self._host = "127.0.0.1"
            self._port = port

            client = CuldClient(host=self._host, port=port, timeout=self.timeout)
            self._client = client
            pong = client.send_command("PING")
            if pong != "PONG":
                raise GhostHandsDaemonError(
                    f"Ghost Hands daemon health check failed: expected 'PONG', got {pong!r}."
                )
            return client
        except GhostHandsDaemonError:
            self.stop()
            raise
        except Exception as exc:
            self.stop()
            raise GhostHandsDaemonError(f"Failed to start Ghost Hands daemon: {exc}") from exc

    def is_running(self) -> bool:
        """Return ``True`` if the supervised daemon process is alive."""
        return self._proc is not None and self._proc.poll() is None

    def ensure_connected(self) -> CuldClient:
        """Return a healthy client, starting or restarting the daemon if needed."""
        if self.is_running() and self._client is not None:
            with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                if self._client.send_command("PING") == "PONG":
                    return self._client
        self.stop()
        return self.start()

    def stop(self) -> None:
        """Gracefully shut down the daemon, terminate if needed, and release resources."""
        client = self._client
        self._client = None
        if client is not None:
            with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                client.send_command("SHUTDOWN")
            with contextlib.suppress(OSError, RuntimeError):
                client.close()

        proc = self._proc
        self._proc = None
        if proc is not None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                try:
                    proc.wait(timeout=min(2.0, self.timeout))
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)

        job = self._job_object
        self._job_object = None
        if job is not None:
            job.close()

        self._port = None

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc: object,
        tb: object,
    ) -> None:
        self.stop()


_PERSISTENT_SUPERVISOR_LOCK = threading.Lock()
_PERSISTENT_SUPERVISOR: GhostHandsDaemonSupervisor | None = None
_LOOPBACK_BIND_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\]|::1)(?::(\d+))?$", re.IGNORECASE)


def _is_loopback_bind_addr(bind_addr: str) -> bool:
    """Return ``True`` if ``bind_addr`` targets a loopback host with a valid port (0..65535)."""
    if not isinstance(bind_addr, str):
        return False
    match = _LOOPBACK_BIND_HOST_RE.match(bind_addr.strip())
    if not match:
        return False
    port_str = match.group(1)
    if port_str is None:
        return True
    port = int(port_str)
    return 0 <= port <= 65535


def get_persistent_daemon_supervisor(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    kill_switch_path: str | Path | None = None,
    bind_addr: str = "127.0.0.1:0",
    timeout: float = 10.0,
) -> GhostHandsDaemonSupervisor:
    """Return or create the module-level persistent ``ghost-handsd`` supervisor."""
    if not _is_loopback_bind_addr(bind_addr):
        raise GhostHandsDaemonError(
            f"Persistent daemon bind_addr must be loopback-only, got {bind_addr!r}."
        )
    global _PERSISTENT_SUPERVISOR
    with _PERSISTENT_SUPERVISOR_LOCK:
        if _PERSISTENT_SUPERVISOR is None:
            _PERSISTENT_SUPERVISOR = GhostHandsDaemonSupervisor(
                binary_path=binary_path,
                repo_root=repo_root,
                kill_switch_path=kill_switch_path,
                bind_addr=bind_addr,
                timeout=timeout,
            )
        return _PERSISTENT_SUPERVISOR


def ensure_persistent_daemon(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    bind_addr: str = "127.0.0.1:0",
    timeout: float = 10.0,
) -> dict[str, object]:
    """Auto-boot or reuse a persistent loopback-only ``ghost-handsd`` daemon.

    Returns a structured status dictionary without invented concurrency caps.
    Never crashes the caller on missing binary or startup failure.
    """
    if not _is_loopback_bind_addr(bind_addr):
        return {
            "ok": False,
            "running": False,
            "reused": False,
            "host": None,
            "port": None,
            "pid": None,
            "binary_path": None,
            "bind_addr": bind_addr,
            "error": f"bind_addr must be loopback-only (127.0.0.1, ::1, localhost), got {bind_addr!r}.",
        }

    try:
        supervisor = get_persistent_daemon_supervisor(
            binary_path=binary_path,
            repo_root=repo_root,
            bind_addr=bind_addr,
            timeout=timeout,
        )
        was_running = supervisor.is_running() and supervisor.client is not None
        supervisor.ensure_connected()
        return {
            "ok": True,
            "running": supervisor.is_running(),
            "reused": bool(was_running),
            "host": supervisor.host,
            "port": supervisor.port,
            "pid": supervisor.pid,
            "binary_path": str(supervisor.binary_resolved) if supervisor.binary_resolved is not None else None,
            "bind_addr": supervisor.bind_addr,
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "running": False,
            "reused": False,
            "host": None,
            "port": None,
            "pid": None,
            "binary_path": str(binary_path) if binary_path is not None else None,
            "bind_addr": bind_addr,
            "error": str(exc),
        }
