"""Lightweight resident local bus daemon for zero cold-start fast spawns.

Listens on loopback TCP (``127.0.0.1:<port>``, ephemeral port ``0`` supported)
with ``TCP_NODELAY`` and a newline-delimited JSON-line protocol.  Every request
is authenticated fail-closed using a per-session random nonce checked with
:func:`hmac.compare_digest`.
"""

from __future__ import annotations

import ctypes
import hmac
import json
import os
import secrets
import socket
import socketserver
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus.fast_spawn import AsyncEnrichmentQueue, FastSpawnReceipt
from fractalpus.bus.session_pool import SessionPool

DEFAULT_STATE_REL_PATH = Path(".ops/runtime/bus_daemon.json")
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_MAX_REQUEST_LINE_BYTES = 16 * 1024 * 1024

_ACTIVE_DAEMONS: dict[Path, BusDaemon] = {}
_ACTIVE_DAEMONS_LOCK = threading.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    encoded = json.dumps(data, indent=2, sort_keys=True)
    try:
        tmp_path.write_text(encoded, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_state_file(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def resolve_state_path(
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
) -> Path:
    """Resolve the daemon state file path."""
    if state_path is not None:
        return Path(state_path)
    base = Path(repo_root) if repo_root is not None else Path.cwd()
    return base / DEFAULT_STATE_REL_PATH


def _is_positive_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


def _is_pid_alive(pid: int) -> bool:
    """Check whether a process ID is currently alive (Windows- and POSIX-safe)."""
    if not _is_positive_int(pid):
        return False

    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # ERROR_ACCESS_DENIED (5) means the process exists but we lack rights.
            return int(ctypes.get_last_error() or kernel32.GetLastError()) == 5
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def is_daemon_alive(
    *,
    state_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> bool:
    """Return True if a live daemon is recorded in the state file.

    Automatically removes stale state files whose recorded PID is dead or
    whose contents are invalid.
    """
    path = resolve_state_path(repo_root=repo_root, state_path=state_path)
    if not path.exists():
        return False

    state = _read_state_file(path)
    if state is None:
        _unlink_quietly(path)
        return False

    pid = state.get("pid")
    if not _is_positive_int(pid) or not _is_pid_alive(pid):
        _unlink_quietly(path)
        return False

    port = state.get("port")
    nonce = state.get("nonce")
    if not _is_positive_int(port) or not isinstance(nonce, str) or not nonce:
        _unlink_quietly(path)
        return False

    return True


def _json_send_recv(
    host: str,
    port: int,
    payload: dict[str, Any],
    timeout_s: float,
) -> dict[str, Any]:
    encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    with socket.create_connection((host, port), timeout=timeout_s) as sock:
        sock.settimeout(timeout_s)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        sock.sendall(encoded)
        chunks: list[bytes] = []
        total = 0
        while total < _MAX_REQUEST_LINE_BYTES:
            data = sock.recv(65536)
            if not data:
                break
            nl = data.find(b"\n")
            if nl != -1:
                chunks.append(data[:nl])
                break
            chunks.append(data)
            total += len(data)
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        return {"ok": False, "error": "empty_response"}
    try:
        resp = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"invalid_json_response: {exc}"}
    if not isinstance(resp, dict):
        return {"ok": False, "error": "invalid_response_type"}
    return resp


def send_daemon_request(
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    state_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    timeout_s: float = 5.0,
    nonce_override: str | None = None,
) -> dict[str, Any]:
    """Send a single authenticated JSON-line request to the resident daemon."""
    path = resolve_state_path(repo_root=repo_root, state_path=state_path)
    state = _read_state_file(path)
    if state is None:
        return {"ok": False, "error": "daemon_not_running"}

    pid = state.get("pid")
    if not _is_positive_int(pid):
        return {"ok": False, "error": "invalid_daemon_pid"}
    if not _is_pid_alive(pid):
        _unlink_quietly(path)
        return {"ok": False, "error": "daemon_not_running"}

    host = str(state.get("host") or "127.0.0.1")
    port = state.get("port")
    if not _is_positive_int(port):
        return {"ok": False, "error": "invalid_daemon_port"}

    if nonce_override is not None:
        nonce = nonce_override
    else:
        raw_nonce = state.get("nonce")
        if not isinstance(raw_nonce, str) or not raw_nonce:
            return {"ok": False, "error": "missing_daemon_nonce"}
        nonce = raw_nonce
    request_body: dict[str, Any] = {
        "action": action,
        "nonce": nonce,
        "payload": payload if payload is not None else {},
    }
    effective_timeout = max(0.01, float(timeout_s))
    try:
        return _json_send_recv(host, port, request_body, timeout_s=effective_timeout)
    except OSError as exc:
        return {"ok": False, "error": f"connection_failed: {exc}"}


class _DaemonTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[socketserver.BaseRequestHandler],
        bus_daemon: BusDaemon,
    ) -> None:
        self.bus_daemon = bus_daemon
        super().__init__(server_address, handler_cls)


class _DaemonRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            self.request.settimeout(30.0)
            self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

        daemon: BusDaemon = self.server.bus_daemon  # type: ignore[attr-defined]
        try:
            raw_line = self.rfile.readline(_MAX_REQUEST_LINE_BYTES)
        except OSError:
            return
        if not raw_line:
            return

        try:
            request = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._write_response({"ok": False, "error": "invalid_json"})
            return

        if not isinstance(request, dict):
            self._write_response({"ok": False, "error": "invalid_request"})
            return

        response, trigger_shutdown = daemon._handle_request(request)
        self._write_response(response)
        if trigger_shutdown:
            threading.Thread(target=daemon.stop, daemon=True, name="bus-daemon-shutdown").start()

    def _write_response(self, response: dict[str, Any]) -> None:
        data = (json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except OSError:
            pass


class BusDaemon:
    """Resident loopback TCP daemon holding warm worktrees and async enrichment."""

    def __init__(
        self,
        *,
        repo_root: str | Path,
        state_path: str | Path | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        pool_root: str | Path | None = None,
        target_warm_size: int = 4,
        shell_factory: Callable[[], str] | None = None,
        dispatch_fn: Callable[..., dict[str, Any]] | None = None,
        enrichment_hooks: list[Callable[[dict[str, Any]], Any]] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.state_path = resolve_state_path(repo_root=self.repo_root, state_path=state_path)
        self.host = host
        self._requested_port = int(port)
        self.port = int(port)
        self.pool_root = Path(pool_root) if pool_root is not None else None
        self.target_warm_size = int(target_warm_size)
        self.shell_factory = shell_factory
        self.dispatch_fn = dispatch_fn
        self.enrichment_hooks: list[Callable[[dict[str, Any]], Any]] = list(enrichment_hooks or [])

        self.nonce = secrets.token_hex(32)
        self.started_utc = _utc_now_iso()
        self._started_mono = time.perf_counter()
        self.caches_loaded = True

        self.pool = SessionPool(
            repo_root=self.repo_root,
            pool_root=self.pool_root,
            target_warm_size=self.target_warm_size,
            shell_factory=self.shell_factory,
        )
        self.enrichment_queue = AsyncEnrichmentQueue()

        self._server: _DaemonTCPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._running = False
        self._stopped = False

    def _state_dict(self) -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "host": self.host,
            "port": self.port,
            "nonce": self.nonce,
            "started_utc": self.started_utc,
            "repo_root": str(self.repo_root),
        }

    def start(self) -> dict[str, Any]:
        """Start the loopback TCP server and atomically write the state file."""
        with self._state_lock:
            if self._running:
                return self._state_dict()
            self._stopped = False
            self._started_mono = time.perf_counter()
            self.started_utc = _utc_now_iso()
            self.nonce = secrets.token_hex(32)

            server = _DaemonTCPServer((self.host, self._requested_port), _DaemonRequestHandler, self)
            self.port = int(server.server_address[1])
            self._server = server

            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
                name=f"fractalpus-bus-daemon-{self.port}",
            )
            self._server_thread = thread
            thread.start()
            self._running = True

            state = self._state_dict()
            _atomic_write_json(self.state_path, state)
            with _ACTIVE_DAEMONS_LOCK:
                _ACTIVE_DAEMONS[self.state_path.resolve()] = self
            return state

    def stop(self) -> None:
        """Stop the server, drain async enrichment, shut down the pool, and remove state."""
        with self._state_lock:
            if self._stopped:
                return
            self._stopped = True
            self._running = False
            server = self._server
            thread = self._server_thread
            self._server = None
            self._server_thread = None

        if server is not None:
            try:
                server.shutdown()
            except OSError:
                pass
            try:
                server.server_close()
            except OSError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

        try:
            self.enrichment_queue.stop(drain=True, timeout_s=2.0)
        except Exception:
            pass

        try:
            self.pool.shutdown()
        except Exception:
            pass

        _unlink_quietly(self.state_path)
        with _ACTIVE_DAEMONS_LOCK:
            key = self.state_path.resolve()
            if _ACTIVE_DAEMONS.get(key) is self:
                _ACTIVE_DAEMONS.pop(key, None)

    def _verify_nonce(self, provided: Any) -> bool:
        if not isinstance(provided, str) or not provided:
            return False
        return hmac.compare_digest(provided, self.nonce)

    def _handle_request(self, request: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if not self._verify_nonce(request.get("nonce")):
            return {"ok": False, "error": "unauthorized"}, False

        action = request.get("action")
        raw_payload = request.get("payload")
        if raw_payload is None:
            payload: dict[str, Any] = {}
        elif isinstance(raw_payload, dict):
            payload = raw_payload
        else:
            return {"ok": False, "error": "invalid_payload"}, False

        if action == "ping":
            uptime_ms = (time.perf_counter() - self._started_mono) * 1000.0
            return (
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "uptime_ms": uptime_ms,
                    "cold_start_ms": 0.0,
                },
                False,
            )

        if action == "status":
            return (
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "port": self.port,
                    "caches_loaded": self.caches_loaded,
                    "pool": self.pool.status(),
                    "async_queue": self.enrichment_queue.stats(),
                },
                False,
            )

        if action == "warm_pool":
            count = payload.get("count")
            if count is not None and not _is_positive_int(count):
                return {"ok": False, "error": "invalid_count"}, False
            wait = bool(payload.get("wait", True))
            pool_result = self.pool.warm(count=count, wait=wait)
            return {"ok": True, "pool": pool_result}, False

        if action == "pool_status":
            return {"ok": True, "pool": self.pool.status()}, False

        if action == "fast_spawn":
            try:
                return self._handle_fast_spawn(payload), False
            except Exception as exc:
                return {"ok": False, "error": f"fast_spawn_failed: {exc}"}, False

        if action == "release_slot":
            released = self.pool.release_slot(
                worktree_path=str(payload.get("worktree_path") or ""),
                conversation_id=str(payload.get("conversation_id") or ""),
            )
            return {"ok": True, "released": bool(released)}, False

        if action == "shutdown":
            return {"ok": True, "shutting_down": True}, True

        return {"ok": False, "error": f"unknown_action: {action}"}, False

    def _handle_fast_spawn(self, payload: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        slot_name = str(payload.get("slot") or "")
        title = str(payload.get("title") or "")
        prompt = str(payload.get("prompt") or "")
        branch_name_raw = payload.get("branch_name")
        branch_name = str(branch_name_raw) if branch_name_raw else None

        warm_slot = self.pool.claim_warm_slot(slot_name=slot_name, branch_name=branch_name)

        dispatch_t0 = time.perf_counter()
        if self.dispatch_fn is not None:
            dispatch_result = self.dispatch_fn(slot_name, title, prompt)
        else:
            dispatch_result = {
                "ok": True,
                "dispatched": True,
                "slot": slot_name,
                "title": title,
                "conversation_id": warm_slot.conversation_id,
                "worktree_path": warm_slot.worktree_path,
                "rpc_ms": 0.0,
            }
        dispatch_ms = (time.perf_counter() - dispatch_t0) * 1000.0
        if isinstance(dispatch_result, dict) and dispatch_result.get("ok") is False:
            err = dispatch_result.get("error") or "dispatch_failed"
            return {"ok": False, "error": str(err)}
        rpc_ms = float(dispatch_result.get("rpc_ms", 0.0)) if isinstance(dispatch_result, dict) else 0.0

        enrichment_payload: dict[str, Any] = {
            "slot": slot_name,
            "title": title,
            "prompt": prompt,
            "conversation_id": warm_slot.conversation_id,
            "worktree_path": warm_slot.worktree_path,
            "branch_name": branch_name or warm_slot.branch_name,
        }
        queued = self.enrichment_queue.enqueue(
            enrichment_payload,
            callbacks=self.enrichment_hooks if self.enrichment_hooks else None,
        )

        total_wall_ms = (time.perf_counter() - t0) * 1000.0
        receipt = FastSpawnReceipt(
            cold_start_ms=0.0,
            daemon_hit=True,
            worktree_pool_hit=bool(warm_slot.worktree_pool_hit),
            session_shell_hit=bool(warm_slot.session_shell_hit),
            pool_claim_ms=float(warm_slot.pool_claim_ms),
            dispatch_ms=dispatch_ms,
            rpc_ms=rpc_ms,
            total_wall_ms=total_wall_ms,
            async_enrichment_queued=bool(queued),
            conversation_id=warm_slot.conversation_id,
            worktree_path=warm_slot.worktree_path,
            slot=slot_name,
        )
        return {"ok": True, "receipt": receipt.to_dict()}


def ensure_daemon_running(
    *,
    state_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    pool_root: str | Path | None = None,
    target_warm_size: int = 4,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Ensure a resident BusDaemon is running and return its state dictionary."""
    resolved_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    resolved_state = resolve_state_path(repo_root=resolved_root, state_path=state_path)

    if is_daemon_alive(state_path=resolved_state, repo_root=resolved_root):
        ping = send_daemon_request("ping", state_path=resolved_state, timeout_s=timeout_s)
        if ping.get("ok"):
            state = _read_state_file(resolved_state)
            if state is not None:
                return state

    daemon = BusDaemon(
        repo_root=resolved_root,
        state_path=resolved_state,
        port=0,
        pool_root=pool_root,
        target_warm_size=target_warm_size,
    )
    return daemon.start()


def stop_daemon(
    *,
    state_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    timeout_s: float = 5.0,
) -> bool:
    """Stop a running resident BusDaemon identified by state_path / repo_root."""
    resolved_state = resolve_state_path(repo_root=repo_root, state_path=state_path)
    if not resolved_state.exists():
        return False

    if not is_daemon_alive(state_path=resolved_state, repo_root=repo_root):
        return False

    resp = send_daemon_request("shutdown", state_path=resolved_state, timeout_s=timeout_s)
    deadline = time.monotonic() + max(timeout_s, 0.5)
    while time.monotonic() < deadline and resolved_state.exists():
        time.sleep(0.02)

    with _ACTIVE_DAEMONS_LOCK:
        in_proc = _ACTIVE_DAEMONS.pop(resolved_state.resolve(), None)
    if in_proc is not None:
        in_proc.stop()

    return bool(resp.get("ok")) or not resolved_state.exists()
