"""Multi-tab cursor-free Chrome DevTools Protocol (CDP) channel manager.

Enables simultaneous command dispatch across multiple ``sessionId`` / ``targetId``
tabs without stealing window or cursor focus. Enforces a fail-closed kill switch
and target/origin allowlist using the typed exceptions from ``fractalpus.cul.errors``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import itertools
import json
import os
import re
import shutil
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
from urllib.parse import urlparse

from fractalpus.cul.errors import (
    BlockedOriginError,
    BridgeError,
    KillSwitchError,
    PermissionDeniedError,
)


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

    def unregister_tab(self, session_id: str) -> CDPTabSession | None:
        """Remove a registered tab session if present."""
        session = self._sessions.pop(session_id, None)
        if session is not None and self._target_to_session.get(session.target_id) == session_id:
            self._target_to_session.pop(session.target_id, None)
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
        except Exception:
            pass

    def _discover_port(self) -> int | None:
        active_port_file = self.user_data_dir / "DevToolsActivePort"
        if active_port_file.is_file():
            try:
                first_line = active_port_file.read_text(encoding="utf-8").splitlines()[0].strip()
                if first_line.isdigit():
                    return int(first_line)
            except (OSError, IndexError, ValueError):
                pass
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
            except Exception:
                pass
        shutil.rmtree(self.user_data_dir, ignore_errors=True)
        if errors:
            raise BridgeError("; ".join(errors))

    def __enter__(self) -> OwnedBrowser:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class WebSocketCDPTransport:
    """Async WebSocket transport implementing :class:`CDPTransport`."""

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
        self._send_lock = asyncio.Lock()

    async def connect(self) -> None:
        """Establish the underlying WebSocket connection."""
        if self._ws is not None:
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
            ws_connect(self.ws_url, max_size=None),
            timeout=self._connect_timeout,
        )

    async def close(self) -> None:
        """Close the WebSocket connection if open."""
        ws = self._ws
        self._ws = None
        if ws is not None:
            await ws.close()

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a CDP JSON command and wait for the frame matching ``payload['id']``."""
        if self._ws is None:
            await self.connect()
        assert self._ws is not None
        target_id = payload.get("id")
        async with self._send_lock:
            async def _round_trip() -> dict[str, Any]:
                await self._ws.send(json.dumps(payload))
                while True:
                    raw = await self._ws.recv()
                    msg = json.loads(raw)
                    if isinstance(msg, dict) and msg.get("id") == target_id:
                        return msg
                    if (
                        isinstance(msg, dict)
                        and "method" in msg
                        and "id" not in msg
                        and self._event_handler is not None
                    ):
                        self._event_handler(msg)

            return await asyncio.wait_for(_round_trip(), timeout=self._command_timeout)

    async def __aenter__(self) -> WebSocketCDPTransport:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()


__all__ = [
    "CDPChannelManager",
    "CDPCommand",
    "CDPTabSession",
    "CDPTransport",
    "OwnedBrowser",
    "TargetAllowlist",
    "WebSocketCDPTransport",
    "find_chromium_executable",
    "has_websockets",
]
