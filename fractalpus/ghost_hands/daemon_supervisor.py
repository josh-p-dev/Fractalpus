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
import ipaddress
import json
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
from typing import Any, Self

from fractalpus.ghost_hands.daemon_client import DaemonClient

_logger = logging.getLogger(__name__)

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

_PRIMARY_ENV_VAR = "FRACTALPUS_GHOST_HANDSD_PATH"
_LEGACY_ENV_VAR = "FRACTALPUS_DAEMON_PATH"
_AUTH_TOKEN_ENV_VAR = "FRACTALPUS_GHOST_HANDS_AUTH_TOKEN"

_PRIMARY_BINARY_NAMES: tuple[str, ...] = (
    ("ghost-handsd.exe", "ghost-handsd")
    if sys.platform == "win32"
    else ("ghost-handsd", "ghost-handsd.exe")
)
_LEGACY_BINARY_NAMES: tuple[str, ...] = (
    ("ghost-hands-daemon.exe", "daemon") if sys.platform == "win32" else ("daemon", "ghost-hands-daemon.exe")
)
_STALE_LEGACY_CLEANUP_NAMES: tuple[str, ...] = (
    "ghost-hands-daemon.exe",
    "daemon",
    "ghost_hands_cli.exe",
    "ghost_hands_cli",
)

_LISTEN_RE = re.compile(
    r"(?:ghost-handsd listening on|daemon listening on|listening on)\s+"
    r"(?:(\\\\.\\pipe\\[^\s]+)|(?:127\.0\.0\.1|\[::1\]|localhost):(\d+))"
)

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class GhostHandsDaemonError(RuntimeError):
    """Raised when the Ghost Hands native daemon cannot be discovered, started, or reached."""


def _candidate_search_dirs(repo_root: Path | None = None) -> list[Path]:
    """Return ordered directories searched for the Ghost Hands daemon binary.

    Prioritizes fresh repository/cargo release builds first, then debug builds,
    and places user-install bin directories last to avoid stale binaries.
    """
    dirs: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    cargo_target = os.environ.get("CARGO_TARGET_DIR")

    # 1. Release builds: repo root first, then CARGO_TARGET_DIR, then LOCALAPPDATA cargo target
    if repo_root is not None:
        root = Path(repo_root)
        dirs.append(root / "target" / "release")
        dirs.append(root / "crates" / "fractalpus-ghost-hands" / "target" / "release")

    if cargo_target:
        dirs.append(Path(cargo_target) / "release")

    if local_app_data:
        dirs.append(Path(local_app_data) / "fractalpus-cargo-target" / "release")

    # 2. Debug builds in the same priority order
    if repo_root is not None:
        root = Path(repo_root)
        dirs.append(root / "target" / "debug")
        dirs.append(root / "crates" / "fractalpus-ghost-hands" / "target" / "debug")

    if cargo_target:
        dirs.append(Path(cargo_target) / "debug")

    if local_app_data:
        dirs.append(Path(local_app_data) / "fractalpus-cargo-target" / "debug")

    # 3. User-installed binary directories last
    home = Path.home()
    dirs.append(home / ".local" / "bin")
    if local_app_data:
        lad = Path(local_app_data)
        dirs.append(lad / "Fractalpus" / "bin")
        dirs.append(lad / "fractalpus" / "bin")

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


def probe_daemon_version(binary_path: Path, timeout: float = 5.0) -> dict[str, Any]:
    """Run ``<binary_path> --version --json`` and return parsed capability info."""
    default: dict[str, Any] = {
        "windows_live": False,
        "pipe_overlapped": False,
        "shm_ring": False,
        "version": None,
        "rpc_version": None,
    }
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": float(timeout),
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        proc = subprocess.run([str(binary_path), "--version", "--json"], **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        _logger.debug("Failed to probe daemon version for %s: %s", binary_path, exc)
        return default

    if proc.returncode != 0 or not proc.stdout.strip():
        _logger.debug(
            "Daemon version probe returned rc=%s for %s", proc.returncode, binary_path
        )
        return default

    try:
        parsed = json.loads(proc.stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        _logger.debug("Invalid JSON from daemon version probe for %s: %s", binary_path, exc)
        return default

    if not isinstance(parsed, dict):
        return default

    result = dict(default)
    result["windows_live"] = bool(parsed.get("windows_live", False))
    result["pipe_overlapped"] = bool(parsed.get("pipe_overlapped", False))
    result["shm_ring"] = bool(parsed.get("shm_ring", False))
    result["version"] = parsed.get("version")
    result["rpc_version"] = parsed.get("rpc_version")
    return result


def cleanup_stale_legacy_binaries(
    dirs: list[Path] | None = None,
    *,
    repo_root: Path | None = None,
) -> list[str]:
    """Delete stale legacy ``daemon``/``ghost_hands_cli`` binaries when a primary ``ghost-handsd`` exists."""
    search_dirs = dirs if dirs is not None else _candidate_search_dirs(repo_root=repo_root)
    primary = _search_dirs_for_names(search_dirs, _PRIMARY_BINARY_NAMES)
    if primary is None:
        return []

    removed: list[str] = []
    seen: set[Path] = set()
    for directory in search_dirs:
        for name in _STALE_LEGACY_CLEANUP_NAMES:
            candidate = directory / name
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = candidate
            if resolved in seen:
                continue
            seen.add(resolved)
            if not candidate.is_file():
                continue
            try:
                candidate.unlink()
                removed.append(str(candidate))
            except OSError as exc:
                _logger.warning("Could not remove stale legacy binary %s: %s", candidate, exc)
    return removed


def _is_loopback_bind_addr(bind_addr: str) -> bool:
    """Return ``True`` if ``bind_addr`` specifies a strict loopback ``host:port``."""
    if not isinstance(bind_addr, str):
        return False
    cleaned = bind_addr.strip()
    if not cleaned:
        return False
    if cleaned.startswith("["):
        end = cleaned.find("]")
        if end == -1 or end + 1 >= len(cleaned) or cleaned[end + 1] != ":":
            return False
        host_part = cleaned[1:end]
        port_part = cleaned[end + 2 :]
    else:
        if ":" not in cleaned:
            return False
        host_part, port_part = cleaned.rsplit(":", 1)
    if not port_part.isdigit():
        return False
    port = int(port_part)
    if port < 0 or port > 65535:
        return False
    if host_part.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host_part).is_loopback
    except ValueError:
        return False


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
    """Supervises a local ``ghost-handsd`` named-pipe or loopback TCP daemon subprocess."""

    def __init__(
        self,
        *,
        binary_path: str | Path | None = None,
        repo_root: str | Path | None = None,
        kill_switch_path: str | Path | None = None,
        bind_addr: str | None = None,
        timeout: float = 10.0,
        auth_token: str | None = None,
        use_pipe: bool = True,
        require_windows_live: bool = False,
        cleanup_legacy: bool = True,
    ) -> None:
        self._binary_path = binary_path
        self._repo_root = Path(repo_root) if repo_root is not None else None
        self._kill_switch_path = Path(kill_switch_path) if kill_switch_path is not None else None
        self._explicit_bind_addr = bind_addr is not None
        self.bind_addr = bind_addr if bind_addr is not None else "127.0.0.1:0"
        self.timeout = float(timeout)
        self.auth_token = auth_token if auth_token is not None else secrets.token_hex(16)
        self._use_pipe = bool(use_pipe)
        self._require_windows_live = bool(require_windows_live)
        self._cleanup_legacy = bool(cleanup_legacy)

        self._proc: subprocess.Popen[str] | None = None
        self._host: str = "127.0.0.1"
        self._port: int | None = None
        self._pipe_path: str | None = None
        self._transport: str | None = None
        self._client: DaemonClient | None = None
        self._job_object: _Win32JobObject | None = None
        self._binary_resolved: Path | None = None
        self._version_info: dict[str, Any] = {}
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
    def pipe_path(self) -> str | None:
        return self._pipe_path

    @property
    def transport(self) -> str | None:
        return self._transport

    @property
    def version_info(self) -> dict[str, Any]:
        return dict(self._version_info)

    @property
    def client(self) -> DaemonClient | None:
        return self._client

    @property
    def job_object(self) -> _Win32JobObject | None:
        return self._job_object

    @property
    def binary_resolved(self) -> Path | None:
        return self._binary_resolved

    def _read_listen_endpoint(self, proc: subprocess.Popen[str]) -> tuple[str, str | None, int | None]:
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
                    f"Ghost Hands daemon exited before reporting listen endpoint (exit code={rc})."
                )
            match = _LISTEN_RE.search(line)
            if match:
                pipe = match.group(1)
                port_str = match.group(2)
                if pipe is not None:
                    return ("pipe", pipe, None)
                return ("tcp", None, int(port_str))

    def _read_listen_port(self, proc: subprocess.Popen[str]) -> int:
        _transport, _pipe, port = self._read_listen_endpoint(proc)
        if port is None:
            raise GhostHandsDaemonError("Ghost Hands daemon reported named pipe instead of TCP port.")
        return port

    def start(
        self,
        *,
        require_windows_live: bool | None = None,
        cleanup_legacy: bool | None = None,
    ) -> DaemonClient:
        """Spawn the daemon, attach Job Object containment, connect, and verify ``PING``."""
        if self.is_running() and self._client is not None:
            return self._client

        enforce_win_live = (
            self._require_windows_live if require_windows_live is None else bool(require_windows_live)
        )
        do_cleanup = self._cleanup_legacy if cleanup_legacy is None else bool(cleanup_legacy)

        binary = discover_ghost_hands_daemon_binary(
            binary_path=self._binary_path,
            repo_root=self._repo_root,
        )
        self._binary_resolved = binary

        if do_cleanup and binary.name.lower().startswith("ghost-handsd"):
            cleanup_stale_legacy_binaries(repo_root=self._repo_root)

        version_info = probe_daemon_version(binary, timeout=min(5.0, self.timeout))
        self._version_info = version_info
        windows_live = bool(version_info.get("windows_live", False))
        pipe_overlapped = bool(version_info.get("pipe_overlapped", False))

        if not windows_live:
            _logger.warning(
                "Ghost Hands daemon binary %s does not advertise windows_live=true (version_info=%r).",
                binary,
                version_info,
            )
            if enforce_win_live:
                raise GhostHandsDaemonError(
                    f"Ghost Hands daemon binary {binary} does not support windows_live."
                )

        use_pipe_transport = (
            sys.platform == "win32"
            and self._use_pipe
            and not self._explicit_bind_addr
            and windows_live
            and pipe_overlapped
        )

        if use_pipe_transport:
            pipe_name = rf"\\.\pipe\ghost-handsd-{os.getpid()}-{secrets.token_hex(3)}"
            cmd = [str(binary), "--pipe", pipe_name]
        else:
            pipe_name = None
            cmd = [str(binary), "--bind", self.bind_addr]

        if self._kill_switch_path is not None:
            cmd.extend(["--kill-switch-path", str(self._kill_switch_path)])

        env = os.environ.copy()
        env[_AUTH_TOKEN_ENV_VAR] = self.auth_token

        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW

        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
            self._proc = proc

            if sys.platform == "win32":
                job = _Win32JobObject()
                if job.is_active:
                    job.attach(int(proc._handle))  # type: ignore[attr-defined]
                    self._job_object = job

            if not self._atexit_registered:
                atexit.register(self.stop)
                self._atexit_registered = True

            transport, reported_pipe, port = self._read_listen_endpoint(proc)
            self._transport = transport
            if transport == "pipe":
                self._pipe_path = reported_pipe or pipe_name
                self._port = None
                client = DaemonClient(pipe_path=self._pipe_path, timeout=self.timeout)
            else:
                self._pipe_path = None
                self._host = "127.0.0.1"
                self._port = port
                client = DaemonClient(host=self._host, port=port, timeout=self.timeout)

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

    def ensure_connected(self) -> DaemonClient:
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
        self._pipe_path = None
        self._transport = None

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


def get_persistent_daemon_supervisor() -> GhostHandsDaemonSupervisor | None:
    """Return the active module-level persistent daemon supervisor, if any."""
    with _PERSISTENT_SUPERVISOR_LOCK:
        return _PERSISTENT_SUPERVISOR


def ensure_persistent_daemon(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    kill_switch_path: str | Path | None = None,
    bind_addr: str | None = None,
    timeout: float = 10.0,
    auth_token: str | None = None,
    use_pipe: bool = True,
    require_windows_live: bool = False,
    cleanup_legacy: bool = True,
) -> dict[str, Any]:
    """Ensure a persistent ``ghost-handsd`` daemon is running and return status metadata.

    Defaults to named-pipe IPC on Windows when supported by the daemon binary,
    falling back to loopback TCP otherwise.
    """
    global _PERSISTENT_SUPERVISOR

    if bind_addr is not None and not _is_loopback_bind_addr(bind_addr):
        return {
            "ok": False,
            "running": False,
            "reused": False,
            "transport": None,
            "pipe_path": None,
            "host": None,
            "port": None,
            "pid": None,
            "binary_path": None,
            "bind_addr": bind_addr,
            "windows_live": False,
            "error": f"Refusing non-loopback bind_addr: {bind_addr!r}",
        }

    with _PERSISTENT_SUPERVISOR_LOCK:
        supervisor = _PERSISTENT_SUPERVISOR
        reused = False
        if supervisor is not None and supervisor.is_running() and supervisor.client is not None:
            try:
                if supervisor.client.send_command("PING") == "PONG":
                    reused = True
            except Exception:
                reused = False

        if not reused:
            if supervisor is not None:
                with contextlib.suppress(Exception):
                    supervisor.stop()
            supervisor = GhostHandsDaemonSupervisor(
                binary_path=binary_path,
                repo_root=repo_root,
                kill_switch_path=kill_switch_path,
                bind_addr=bind_addr,
                timeout=timeout,
                auth_token=auth_token,
                use_pipe=use_pipe,
                require_windows_live=require_windows_live,
                cleanup_legacy=cleanup_legacy,
            )
            try:
                supervisor.start()
            except Exception as exc:
                _PERSISTENT_SUPERVISOR = None
                return {
                    "ok": False,
                    "running": False,
                    "reused": False,
                    "transport": None,
                    "pipe_path": None,
                    "host": None,
                    "port": None,
                    "pid": None,
                    "binary_path": (
                        str(supervisor.binary_resolved)
                        if supervisor.binary_resolved is not None
                        else None
                    ),
                    "bind_addr": supervisor.bind_addr,
                    "windows_live": bool(supervisor.version_info.get("windows_live", False)),
                    "error": str(exc),
                }
            _PERSISTENT_SUPERVISOR = supervisor

        return {
            "ok": True,
            "running": supervisor.is_running(),
            "reused": reused,
            "transport": supervisor.transport,
            "pipe_path": supervisor.pipe_path,
            "host": supervisor.host if supervisor.transport == "tcp" else None,
            "port": supervisor.port,
            "pid": supervisor.pid,
            "binary_path": (
                str(supervisor.binary_resolved)
                if supervisor.binary_resolved is not None
                else None
            ),
            "bind_addr": supervisor.bind_addr if supervisor.transport == "tcp" else None,
            "windows_live": bool(supervisor.version_info.get("windows_live", False)),
            "error": None,
        }
