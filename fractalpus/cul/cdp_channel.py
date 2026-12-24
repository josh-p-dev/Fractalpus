"""Multi-tab cursor-free Chrome DevTools Protocol (CDP) channel manager.

Enables simultaneous command dispatch across multiple ``sessionId`` / ``targetId``
tabs without stealing window or cursor focus. Enforces a fail-closed kill switch
and target/origin allowlist using the typed exceptions from ``fractalpus.cul.errors``.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import importlib.util
import itertools
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlparse

from fractalpus.cul.errors import (
    BlockedOriginError,
    BridgeError,
    KillSwitchError,
    PermissionDeniedError,
)

logger = logging.getLogger(__name__)

MAX_WS_FRAME_BYTES: int = 16 * 1024 * 1024  # 16 MiB
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_DEFAULT_PID_REGISTRY_PATH = Path(".ops/browser_farm_pids.json")
_PID_REGISTRY_LOCK = threading.Lock()
_OWN_REGISTERED_PIDS: set[int] = set()


def _get_pid_registry_path() -> Path:
    override = os.environ.get("FRACTALPUS_BROWSER_PID_REGISTRY", "").strip()
    if override:
        return Path(override)
    return _DEFAULT_PID_REGISTRY_PATH


def _load_pid_registry_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Failed to read browser PID registry %s: %s", path, exc)
        return {}


def _write_pid_registry_unlocked(path: Path, data: dict[str, Any]) -> None:
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".browser_farm_pids_",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            json.dump(data, tmp, indent=2, sort_keys=True)
            tmp.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError as exc:
        logger.warning("Failed to write browser PID registry %s: %s", path, exc)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.debug("Failed to remove temp PID registry file %s: %s", tmp_path, cleanup_exc)


def _register_browser_pid(pid: int, *, executable: str = "") -> None:
    path = _get_pid_registry_path()
    with _PID_REGISTRY_LOCK:
        _OWN_REGISTERED_PIDS.add(pid)
        data = _load_pid_registry_unlocked(path)
        data[str(pid)] = {
            "pid": pid,
            "owner_pid": os.getpid(),
            "executable": executable,
            "started_at": time.time(),
        }
        _write_pid_registry_unlocked(path, data)


def _unregister_browser_pid(pid: int) -> None:
    path = _get_pid_registry_path()
    with _PID_REGISTRY_LOCK:
        _OWN_REGISTERED_PIDS.discard(pid)
        if not path.is_file():
            return
        data = _load_pid_registry_unlocked(path)
        if str(pid) in data:
            data.pop(str(pid), None)
            _write_pid_registry_unlocked(path, data)


def _cleanup_own_browser_pids() -> None:
    with _PID_REGISTRY_LOCK:
        pids = list(_OWN_REGISTERED_PIDS)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            logger.debug("atexit cleanup skipped PID %s: %s", pid, exc)
        _unregister_browser_pid(pid)


atexit.register(_cleanup_own_browser_pids)


def _validate_loopback_http_url(url: str) -> tuple[str, int, str]:
    """Validate that *url* targets a loopback HTTP/HTTPS host.

    Returns ``(host, port, path_with_query)``. Raises :class:`BlockedOriginError`
    for any non-loopback host or unsupported scheme.
    """
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise BlockedOriginError(
            f"Unsupported URL scheme for CDP loopback capture: {parsed.scheme!r}"
        )
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise BlockedOriginError(
            f"CDP loopback capture is restricted to loopback hosts {sorted(_LOOPBACK_HOSTS)}, got {host!r}"
        )
    default_port = 443 if parsed.scheme == "https" else 80
    port = int(parsed.port or default_port)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return host, port, path


class CDPTransport(Protocol):
    """Minimal async transport contract for sending CDP JSON payloads."""

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Transmit a CDP command payload and return the decoded response."""
        ...


@dataclass(frozen=True)
class CDPTabSession:
    """Registered CDP tab binding ``targetId`` to a flattened ``sessionId``."""

    target_id: str
    session_id: str
    origin: str
    title: str = ""
    url: str = ""


@dataclass(frozen=True)
class CDPCommand:
    """Single command targeted at a specific tab ``session_id``."""

    session_id: str
    method: str
    params: dict[str, Any] = field(default_factory=dict)
    timeout: float | None = None


def _normalize_origin(value: str) -> str:
    """Normalize an origin or URL string to ``scheme://netloc`` (lowercase)."""
    raw = (value or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return raw.lower().rstrip("/")


class TargetAllowlist:
    """Fail-closed allowlist for CDP origins and target IDs.

    By default, an empty allowlist denies all origins. Explicit ``allow_all_origins``
    must be passed to opt out of origin filtering.
    """

    def __init__(
        self,
        allowed_origins: Iterable[str] = (),
        allowed_target_ids: Iterable[str] | None = None,
        *,
        allow_all_origins: bool = False,
    ) -> None:
        self.allowed_origins: frozenset[str] = frozenset(
            norm for item in allowed_origins if (norm := _normalize_origin(item))
        )
        self.allowed_target_ids: frozenset[str] | None = (
            frozenset(tid.strip() for tid in allowed_target_ids if tid.strip())
            if allowed_target_ids is not None
            else None
        )
        self.allow_all_origins = allow_all_origins

    def check_target(self, target_id: str, origin: str) -> None:
        """Validate *target_id* and *origin*; raise CUL terminal errors on denial."""
        clean_tid = (target_id or "").strip()
        if not clean_tid:
            raise PermissionDeniedError(
                "CDP target_id must be non-empty",
                details={"target_id": target_id},
            )
        if self.allowed_target_ids is not None and clean_tid not in self.allowed_target_ids:
            raise PermissionDeniedError(
                f"CDP target_id not allowlisted: {clean_tid}",
                details={"target_id": clean_tid},
            )

        norm_origin = _normalize_origin(origin)
        if self.allow_all_origins:
            return
        if not norm_origin or norm_origin not in self.allowed_origins:
            raise BlockedOriginError(
                f"CDP origin blocked by allowlist: {origin!r}",
                details={"target_id": clean_tid, "origin": origin},
            )


class CDPChannelManager:
    """Lightweight concurrent multi-tab CDP channel manager.

    Routes commands strictly by ``sessionId`` (flattened CDP session mode) so
    multiple tabs can be driven in parallel without focus steal.
    """

    def __init__(
        self,
        transport: CDPTransport,
        allowlist: TargetAllowlist | None = None,
        *,
        kill_switch: Callable[[], bool] | None = None,
    ) -> None:
        self._transport = transport
        self._allowlist = allowlist if allowlist is not None else TargetAllowlist()
        self._external_kill_switch = kill_switch
        self._killed = False
        self._kill_reason = ""
        self._id_counter = itertools.count(1)
        self._sessions: dict[str, CDPTabSession] = {}
        self._target_to_session: dict[str, str] = {}
        self._close_tasks: set[asyncio.Task[None]] = set()

    def engage_kill_switch(self, reason: str = "kill switch engaged") -> None:
        """Immediately halt all future CDP registrations and dispatches."""
        self._killed = True
        self._kill_reason = reason

    def reset_kill_switch(self) -> None:
        """Clear the internal kill switch flag."""
        self._killed = False
        self._kill_reason = ""

    def _assert_not_killed(self) -> None:
        """Fail-closed kill switch check.

        If an external kill-switch predicate raises, treat it as engaged and
        raise :class:`KillSwitchError`.
        """
        if self._killed:
            raise KillSwitchError(
                self._kill_reason or "CDP channel kill switch is engaged",
                details={"source": "internal"},
            )
        if self._external_kill_switch is not None:
            try:
                engaged = bool(self._external_kill_switch())
            except Exception as exc:
                raise KillSwitchError(
                    f"CDP kill switch check failed closed: {exc}",
                    details={"source": "external_error"},
                ) from exc
            if engaged:
                raise KillSwitchError(
                    "CDP channel halted by external kill switch",
                    details={"source": "external"},
                )

    def register_tab(
        self,
        target_id: str,
        session_id: str,
        origin: str,
        *,
        title: str = "",
        url: str = "",
    ) -> CDPTabSession:
        """Register an allowlisted tab binding ``target_id`` <-> ``session_id``."""
        self._assert_not_killed()
        self._allowlist.check_target(target_id, origin)

        clean_tid = target_id.strip()
        clean_sid = (session_id or "").strip()
        if not clean_sid:
            raise PermissionDeniedError(
                "CDP session_id must be non-empty",
                details={"target_id": clean_tid},
            )

        session = CDPTabSession(
            target_id=clean_tid,
            session_id=clean_sid,
            origin=_normalize_origin(origin),
            title=title,
            url=url,
        )
        old_sid = self._target_to_session.get(clean_tid)
        if old_sid and old_sid != clean_sid:
            self._sessions.pop(old_sid, None)
        self._sessions[clean_sid] = session
        self._target_to_session[clean_tid] = clean_sid
        return session

    def _pop_session(self, session_id: str) -> CDPTabSession | None:
        session = self._sessions.pop(session_id, None)
        if session is not None and self._target_to_session.get(session.target_id) == session_id:
            self._target_to_session.pop(session.target_id, None)
        return session

    async def _close_target_best_effort(self, session: CDPTabSession, *, timeout: float = 5.0) -> None:
        cmd_id = next(self._id_counter)
        payload: dict[str, Any] = {
            "id": cmd_id,
            "method": "Target.closeTarget",
            "params": {"targetId": session.target_id},
        }
        try:
            response = await asyncio.wait_for(self._transport.send(payload), timeout=timeout)
            if isinstance(response, dict) and "error" in response:
                logger.warning(
                    "Target.closeTarget returned error for target_id=%s session_id=%s: %s",
                    session.target_id,
                    session.session_id,
                    response["error"],
                )
        except Exception as exc:
            logger.warning(
                "Target.closeTarget failed for target_id=%s session_id=%s: %s",
                session.target_id,
                session.session_id,
                exc,
            )

    def _on_close_task_done(self, task: asyncio.Task[None], session: CDPTabSession) -> None:
        self._close_tasks.discard(task)
        if task.cancelled():
            logger.debug(
                "Target.closeTarget task cancelled for target_id=%s session_id=%s",
                session.target_id,
                session.session_id,
            )
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "Target.closeTarget background task failed for target_id=%s session_id=%s: %s",
                session.target_id,
                session.session_id,
                exc,
            )

    def unregister_tab(self, session_id: str) -> CDPTabSession | None:
        """Remove a registered tab session and best-effort close its target."""
        session = self._pop_session(session_id)
        if session is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                logger.debug(
                    "No running event loop to send Target.closeTarget for target_id=%s session_id=%s",
                    session.target_id,
                    session.session_id,
                )
            else:
                task = loop.create_task(self._close_target_best_effort(session, timeout=5.0))
                self._close_tasks.add(task)
                task.add_done_callback(lambda t, s=session: self._on_close_task_done(t, s))
        return session

    async def close_tab(self, session_id: str, *, timeout: float = 5.0) -> CDPTabSession | None:
        """Unregister a tab session and await ``Target.closeTarget`` with *timeout*."""
        session = self._pop_session(session_id)
        if session is not None:
            await self._close_target_best_effort(session, timeout=timeout)
        return session

    def list_tabs(self) -> tuple[CDPTabSession, ...]:
        """Return an immutable snapshot of all registered tab sessions."""
        return tuple(self._sessions.values())

    def _get_session(self, session_id: str) -> CDPTabSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise PermissionDeniedError(
                f"Unknown CDP session_id: {session_id!r}",
                details={"session_id": session_id},
            )
        return session

    def resolve_session_id(self, target_id: str) -> str:
        """Return the ``session_id`` bound to *target_id*."""
        sid = self._target_to_session.get(target_id)
        if sid is None or sid not in self._sessions:
            raise PermissionDeniedError(
                f"Unknown CDP target_id: {target_id!r}",
                details={"target_id": target_id},
            )
        return sid

    async def send_command(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send a single CDP command scoped strictly to *session_id*."""
        self._assert_not_killed()
        session = self._get_session(session_id)
        self._allowlist.check_target(session.target_id, session.origin)

        cmd_id = next(self._id_counter)
        payload: dict[str, Any] = {
            "id": cmd_id,
            "sessionId": session.session_id,
            "method": method,
            "params": dict(params) if params is not None else {},
        }
        try:
            coro = self._transport.send(payload)
            if timeout is not None:
                response = await asyncio.wait_for(coro, timeout=timeout)
            else:
                response = await coro
        except (KillSwitchError, BlockedOriginError, PermissionDeniedError, BridgeError):
            raise
        except Exception as exc:
            raise BridgeError(
                f"CDP transport failure for session {session.session_id}: {exc}",
                details={
                    "session_id": session.session_id,
                    "target_id": session.target_id,
                    "method": method,
                },
            ) from exc

        if isinstance(response, dict) and "error" in response:
            err = response["error"]
            raise BridgeError(
                f"CDP command {method!r} returned error: {err}",
                details={
                    "session_id": session.session_id,
                    "target_id": session.target_id,
                    "method": method,
                    "cdp_error": err,
                },
            )
        return response

    async def send_to_target(
        self,
        target_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Resolve *target_id* to its ``sessionId`` and dispatch *method*."""
        self._assert_not_killed()
        session_id = self.resolve_session_id(target_id)
        return await self.send_command(session_id, method, params, timeout=timeout)

    async def dispatch_batch(
        self,
        commands: Sequence[CDPCommand],
        *,
        return_exceptions: bool = False,
    ) -> list[dict[str, Any] | BaseException]:
        """Dispatch multiple tab commands concurrently without focus steal."""
        self._assert_not_killed()
        tasks = [
            self.send_command(
                cmd.session_id,
                cmd.method,
                cmd.params,
                timeout=cmd.timeout,
            )
            for cmd in commands
        ]
        results = await asyncio.gather(*tasks, return_exceptions=return_exceptions)
        return list(results)


_CHROMIUM_COMMANDS = (
    "chrome.exe",
    "msedge.exe",
    "chromium",
    "google-chrome",
)

_WINDOWS_CHROMIUM_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

_DEVTOOLS_WS_RE = re.compile(r"DevTools listening on (ws://127\.0\.0\.1:(\d+)\S*)")


def find_chromium_executable() -> str | None:
    """Auto-locate a local Chromium, Chrome, or Edge executable."""
    for name in _CHROMIUM_COMMANDS:
        found = shutil.which(name)
        if found:
            return found
    for candidate in _WINDOWS_CHROMIUM_PATHS:
        if os.path.isfile(candidate):
            return candidate
    return None


def has_websockets() -> bool:
    """Return True if the optional ``websockets`` package is importable."""
    return importlib.util.find_spec("websockets") is not None


class OwnedBrowser:
    """Context-managed Chromium subprocess with isolated profile and cleanup."""

    def __init__(
        self,
        executable: str | None = None,
        *,
        headless: bool = True,
        startup_timeout: float = 15.0,
        extra_args: Sequence[str] = (),
    ) -> None:
        exe = executable or find_chromium_executable()
        if not exe:
            raise BridgeError("No Chromium/Chrome/Edge executable found on this host")
        self._executable = exe
        self._headless = headless
        self._startup_timeout = startup_timeout
        self._extra_args = tuple(extra_args)

        self.user_data_dir = Path(tempfile.mkdtemp(prefix="fractalpus_cdp_"))
        self._proc: subprocess.Popen[str] | None = None
        self.pid: int | None = None
        self.port: int | None = None
        self.debug_url: str = ""
        self.browser_ws_url: str = ""
        self._stderr_lines: list[str] = []
        self._stderr_lock = threading.Lock()
        self._stderr_thread: threading.Thread | None = None
        self._closed = False

        try:
            self._start()
        except Exception:
            self.close()
            raise

    def _read_stderr(self, stream: Any) -> None:
        try:
            for line in iter(stream.readline, ""):
                with self._stderr_lock:
                    self._stderr_lines.append(line)
        except Exception as exc:
            logger.debug("OwnedBrowser stderr reader stopped: %s", exc)

    def _discover_port(self) -> int | None:
        active_port_file = self.user_data_dir / "DevToolsActivePort"
        if active_port_file.is_file():
            try:
                first_line = active_port_file.read_text(encoding="utf-8").splitlines()[0].strip()
                if first_line.isdigit():
                    return int(first_line)
            except (OSError, IndexError, ValueError) as exc:
                logger.debug("Failed reading DevToolsActivePort: %s", exc)
        with self._stderr_lock:
            for line in self._stderr_lines:
                match = _DEVTOOLS_WS_RE.search(line)
                if match:
                    return int(match.group(2))
        return None

    def _http_get_json(self, path: str, *, method: str = "GET") -> Any:
        url = f"{self.debug_url}{path}"
        req = urllib.request.Request(url, method=method)
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _start(self) -> None:
        args = [
            self._executable,
            f"--user-data-dir={self.user_data_dir}",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-extensions",
            *(
                ("--no-sandbox", "--disable-dev-shm-usage")
                if sys.platform.startswith("linux")
                else ()
            ),
            "--headless=new" if self._headless else "--window-position=-32000,-32000",
            *self._extra_args,
            "about:blank",
        ]
        self._proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.pid = self._proc.pid
        _register_browser_pid(self.pid, executable=self._executable)
        if self._proc.stderr is not None:
            self._stderr_thread = threading.Thread(
                target=self._read_stderr,
                args=(self._proc.stderr,),
                daemon=True,
            )
            self._stderr_thread.start()

        deadline = time.monotonic() + self._startup_timeout
        last_error: str = ""
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                with self._stderr_lock:
                    tail = "".join(self._stderr_lines[-20:])
                raise BridgeError(
                    f"Owned browser exited early with code {self._proc.returncode}: {tail.strip()}"
                )
            port = self._discover_port()
            if port is not None:
                self.port = port
                self.debug_url = f"http://127.0.0.1:{port}"
                try:
                    version = self._http_get_json("/json/version")
                    ws_url = version.get("webSocketDebuggerUrl") if isinstance(version, dict) else None
                    if ws_url:
                        self.browser_ws_url = str(ws_url)
                        return
                except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                    last_error = str(exc)
            time.sleep(0.05)

        raise BridgeError(
            f"Owned browser did not expose CDP endpoint within {self._startup_timeout}s"
            + (f" ({last_error})" if last_error else "")
        )

    def list_targets(self) -> list[dict[str, Any]]:
        """List CDP targets exposed by ``/json/list``."""
        data = self._http_get_json("/json/list")
        return list(data) if isinstance(data, list) else []

    def new_target(self, url: str = "about:blank") -> dict[str, Any]:
        """Open a new target tab via ``/json/new``."""
        encoded = urllib.parse.quote(url, safe="")
        data = self._http_get_json(f"/json/new?{encoded}", method="PUT")
        if not isinstance(data, dict):
            raise BridgeError(f"Unexpected /json/new response: {data!r}")
        return data

    def close(self) -> None:
        """Deterministically terminate the owned browser PID and delete its profile dir."""
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        errors: list[str] = []
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=3.0)
                except Exception as exc:
                    errors.append(f"kill failed: {exc}")
            except Exception as exc:
                errors.append(f"terminate failed: {exc}")
        if proc is not None and proc.poll() is None:
            errors.append(f"owned browser PID {self.pid} still running after close")
        if proc is not None and proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception as exc:
                logger.debug("Failed closing owned browser stderr stream: %s", exc)
        if self.pid is not None:
            _unregister_browser_pid(self.pid)
        shutil.rmtree(self.user_data_dir, ignore_errors=True)
        if errors:
            raise BridgeError("; ".join(errors))

    def __enter__(self) -> OwnedBrowser:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _is_oversized_frame_error(exc: BaseException) -> bool:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return (
        "payloadtoobig" in name
        or "too big" in msg
        or "exceeds limit" in msg
        or "max_size" in msg
        or "frame size" in msg
    )


class WebSocketCDPTransport:
    """Async pipelined WebSocket transport implementing :class:`CDPTransport`."""

    def __init__(
        self,
        ws_url: str,
        *,
        connect_timeout: float = 10.0,
        command_timeout: float = 10.0,
        event_handler: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.ws_url = ws_url
        self._connect_timeout = connect_timeout
        self._command_timeout = command_timeout
        self._event_handler = event_handler
        self._ws: Any = None
        self._write_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader_task: asyncio.Task[None] | None = None

    def _fail_all_pending(self, exc: BaseException) -> None:
        pending = list(self._pending.items())
        self._pending.clear()
        for _, fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    def _ensure_reader_started(self) -> None:
        if self._ws is None:
            return
        if self._reader_task is None or self._reader_task.done():
            ws = self._ws
            self._reader_task = asyncio.get_running_loop().create_task(self._reader_loop(ws))

    async def _reader_loop(self, ws: Any) -> None:
        terminal_error: BridgeError | None = None
        try:
            while True:
                raw = await ws.recv()
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    continue
                if "id" in msg:
                    msg_id = msg.get("id")
                    fut = self._pending.pop(msg_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                elif "method" in msg and self._event_handler is not None:
                    try:
                        self._event_handler(msg)
                    except Exception as exc:
                        logger.warning(
                            "CDP event_handler failed for method=%s: %s",
                            msg.get("method"),
                            exc,
                        )
        except asyncio.CancelledError:
            terminal_error = BridgeError("WebSocket CDP reader task cancelled")
            raise
        except Exception as exc:
            if _is_oversized_frame_error(exc):
                terminal_error = BridgeError(
                    f"WebSocket CDP frame exceeded MAX_WS_FRAME_BYTES ({MAX_WS_FRAME_BYTES}): {exc}",
                    details={"max_ws_frame_bytes": MAX_WS_FRAME_BYTES},
                )
            else:
                terminal_error = BridgeError(f"WebSocket CDP reader failed: {exc}")
        finally:
            if self._ws is ws:
                self._ws = None
            if terminal_error is None:
                terminal_error = BridgeError("WebSocket CDP connection closed")
            self._fail_all_pending(terminal_error)

    async def connect(self) -> None:
        """Establish the underlying WebSocket connection and start the reader loop."""
        if self._ws is not None:
            self._ensure_reader_started()
            return
        try:
            from websockets.asyncio.client import connect as ws_connect  # type: ignore[import-not-found]
        except ImportError:
            try:
                from websockets import connect as ws_connect  # type: ignore[import-not-found]
            except ImportError as exc:
                raise BridgeError(
                    "The 'websockets' package is required for WebSocketCDPTransport"
                ) from exc
        self._ws = await asyncio.wait_for(
            ws_connect(self.ws_url, max_size=MAX_WS_FRAME_BYTES),
            timeout=self._connect_timeout,
        )
        self._ensure_reader_started()

    async def close(self) -> None:
        """Close the WebSocket connection, cancel the reader task, and fail pending futures."""
        ws = self._ws
        self._ws = None
        reader_task = self._reader_task
        self._reader_task = None
        self._fail_all_pending(BridgeError("WebSocket CDP transport closed"))
        if reader_task is not None and not reader_task.done():
            reader_task.cancel()
            try:
                await reader_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("WebSocket CDP reader task exited with error on close: %s", exc)
        if ws is not None:
            try:
                await ws.close()
            except Exception as exc:
                logger.debug("WebSocket close failed: %s", exc)

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a CDP JSON command and await its correlated response without HOL blocking."""
        if self._ws is None or self._reader_task is None or self._reader_task.done():
            await self.connect()
        assert self._ws is not None
        raw_id = payload.get("id")
        if not isinstance(raw_id, int):
            raise BridgeError(f"CDP command payload must have an integer 'id', got {raw_id!r}")
        cmd_id = raw_id
        if cmd_id in self._pending:
            raise BridgeError(f"Duplicate in-flight CDP command id: {cmd_id}")

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[cmd_id] = fut
        try:
            serialized = json.dumps(payload)
            async with self._write_lock:
                ws = self._ws
                if ws is None:
                    raise BridgeError("WebSocket CDP connection closed before send")
                try:
                    await ws.send(serialized)
                except BridgeError:
                    raise
                except Exception as exc:
                    if _is_oversized_frame_error(exc):
                        raise BridgeError(
                            f"WebSocket CDP outbound frame exceeded MAX_WS_FRAME_BYTES ({MAX_WS_FRAME_BYTES}): {exc}",
                            details={"max_ws_frame_bytes": MAX_WS_FRAME_BYTES},
                        ) from exc
                    raise BridgeError(f"WebSocket CDP send failed: {exc}") from exc
            return await asyncio.wait_for(fut, timeout=self._command_timeout)
        finally:
            self._pending.pop(cmd_id, None)
            if not fut.done():
                fut.cancel()

    async def __aenter__(self) -> WebSocketCDPTransport:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()


def probe_rendered_browser() -> tuple[bool, str]:
    """Check whether a rendered browser backend (CDP Chromium or playwright) is available."""
    if find_chromium_executable() and has_websockets():
        return True, "cdp_chromium"
    try:
        if importlib.util.find_spec("playwright.sync_api") is not None:
            return True, "playwright"
    except (ImportError, ModuleNotFoundError, ValueError):
        pass
    return False, "no_rendered_browser"


async def _capture_rendered_page_cdp_async(
    target_url: str,
    *,
    selector: str | None = None,
    width: int = 1280,
    height: int = 720,
    timeout: float = 15.0,
) -> dict[str, Any]:
    with OwnedBrowser(headless=True, startup_timeout=timeout) as browser:
        target = browser.new_target("about:blank")
        target_id = str(target["id"])
        async with WebSocketCDPTransport(browser.browser_ws_url, connect_timeout=timeout) as transport:
            allowlist = TargetAllowlist(allow_all_origins=True)
            manager = CDPChannelManager(transport, allowlist=allowlist)

            attach_resp = await asyncio.wait_for(
                transport.send(
                    {
                        "id": 900001,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": target_id, "flatten": True},
                    }
                ),
                timeout=timeout,
            )
            if "error" in attach_resp:
                raise RuntimeError(f"Target.attachToTarget failed: {attach_resp['error']}")
            session_id = str(attach_resp["result"]["sessionId"])
            manager.register_tab(target_id, session_id, target_url, url=target_url)

            await manager.send_command(session_id, "Page.enable", timeout=timeout)
            await manager.send_command(
                session_id,
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
                timeout=timeout,
            )
            await manager.send_command(
                session_id,
                "Page.navigate",
                {"url": target_url},
                timeout=timeout,
            )

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                state_resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": "document.readyState", "returnByValue": True},
                    timeout=timeout,
                )
                ready = state_resp.get("result", {}).get("result", {}).get("value")
                if ready == "complete":
                    break
                await asyncio.sleep(0.05)

            shot_resp = await manager.send_command(
                session_id,
                "Page.captureScreenshot",
                {"format": "png"},
                timeout=timeout,
            )
            png_b64 = shot_resp.get("result", {}).get("data", "")
            png_bytes = base64.b64decode(png_b64)

            sel_json = json.dumps(selector)
            js_expr = f"""(() => {{
  const sel = {sel_json};
  const els = sel
    ? Array.from(document.querySelectorAll(sel))
    : Array.from(document.querySelectorAll('button, input, select, textarea, a'));
  return els.map((el) => {{
    let visible = true;
    const reasons = [];
    let node = el;
    while (node && node.nodeType === 1) {{
      const cs = window.getComputedStyle(node);
      if (cs.display === 'none') {{
        visible = false;
        reasons.push(node.tagName.toLowerCase() + ':display:none');
      }}
      if (cs.visibility === 'hidden' || cs.visibility === 'collapse') {{
        visible = false;
        reasons.push(node.tagName.toLowerCase() + ':visibility:' + cs.visibility);
      }}
      if (parseFloat(cs.opacity) === 0) {{
        visible = false;
        reasons.push(node.tagName.toLowerCase() + ':opacity:0');
      }}
      if (node === document.documentElement) break;
      node = node.parentElement;
    }}
    const rect = el.getBoundingClientRect();
    if (!(rect.width > 0 && rect.height > 0)) {{
      visible = false;
      reasons.push('zero_rect');
    }}
    const tag = el.tagName.toLowerCase();
    const id = (el.id || '').trim();
    const cls = (typeof el.className === 'string' ? el.className.trim().split(/\\s+/)[0] : '') || '';
    const selectorStr = id ? ('#' + id) : (cls ? (tag + '.' + cls) : tag);
    return {{
      selector: selectorStr,
      tag,
      id,
      visible,
      reasons,
      rect: {{ x: rect.x, y: rect.y, width: rect.width, height: rect.height }},
    }};
  }});
}})()"""
            eval_resp = await manager.send_command(
                session_id,
                "Runtime.evaluate",
                {"expression": js_expr, "returnByValue": True},
                timeout=timeout,
            )
            visibility = eval_resp.get("result", {}).get("result", {}).get("value")
            if not isinstance(visibility, list):
                visibility = []

    return {
        "png_bytes": png_bytes,
        "visibility": visibility,
        "backend": "cdp_chromium",
        "url": target_url,
    }


def capture_rendered_page_cdp(
    html_or_url: str,
    *,
    selector: str | None = None,
    width: int = 1280,
    height: int = 720,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Capture a real rendered PNG and computed visibility states via owned CDP Chromium."""
    raw = html_or_url.strip()
    if raw.startswith(("http://", "https://")):
        _validate_loopback_http_url(raw)
        target_url = raw
    else:
        target_url = f"data:text/html;charset=utf-8,{quote(html_or_url, safe='')}"
    return asyncio.run(
        _capture_rendered_page_cdp_async(
            target_url,
            selector=selector,
            width=width,
            height=height,
            timeout=timeout,
        )
    )


__all__ = [
    "CDPChannelManager",
    "CDPCommand",
    "CDPTabSession",
    "CDPTransport",
    "MAX_WS_FRAME_BYTES",
    "OwnedBrowser",
    "TargetAllowlist",
    "WebSocketCDPTransport",
    "capture_rendered_page_cdp",
    "find_chromium_executable",
    "has_websockets",
    "probe_rendered_browser",
]
