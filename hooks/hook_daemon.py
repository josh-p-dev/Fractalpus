"""Cross-platform warm loopback IPC daemon for Fractalpus hooks.

Pure Python 3.10+ stdlib only, zero eager top-level ``fractalpus.*`` imports,
zero PYTHONPATH required, LF line endings.

- Protocol:
  - TCP loopback only (``127.0.0.1``, ``::1``, ``localhost``) on an ephemeral
    port (``port=0`` default) with ``TCP_NODELAY`` on both client and server.
  - Dual framing: 4-byte big-endian uint32 length-prefixed UTF-8 JSON framing
    AND JSON-line framing (one compact UTF-8 JSON object per line ending in ``\\n``).
  - Constant-time shared token verification via ``hmac.compare_digest``.
  - Atomic endpoint discovery file at ``<repo_root>/.ops/hook_daemon.json``.
  - Warm in-memory sibling hook modules loaded once at daemon startup/first use.
  - Optional idle-timeout self-exit (``--idle-timeout``).
"""
from __future__ import annotations

import argparse
import hmac
import importlib.util
import json
import os
import secrets
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
PROTOCOL_VERSION = 1

_HOOKS_DIR = Path(__file__).resolve().parent
_MODULE_CACHE: dict[str, Any] = {}
_CACHE_LOCK = threading.Lock()
_WARM_MODULES: tuple[str, ...] = (
    "_hook_envelope",
    "guard_universal_safety",
    "fractal_topology_guard",
    "pre_tool_use_dispatcher",
    "post_tool_use_dispatcher",
    "pre_invocation_dispatcher",
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})
_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_MAX_LINE_BYTES = 16 * 1024 * 1024
_HEADER_STRUCT = struct.Struct("!I")

_EVENT_ALIASES: dict[str, str] = {
    "preinvocation": "PreInvocation",
    "pre-invocation": "PreInvocation",
    "pre_invocation": "PreInvocation",
    "postinvocation": "PostInvocation",
    "post-invocation": "PostInvocation",
    "post_invocation": "PostInvocation",
    "pretooluse": "PreToolUse",
    "pre-tool-use": "PreToolUse",
    "pre_tool_use": "PreToolUse",
    "posttooluse": "PostToolUse",
    "post-tool-use": "PostToolUse",
    "post_tool_use": "PostToolUse",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ensure_loopback_host(host: str) -> str:
    normalized = str(host or "").strip()
    if normalized not in _LOOPBACK_HOSTS:
        raise ValueError(f"hook_daemon requires a loopback host, got {host!r}")
    return normalized


def _ensure_hooks_package() -> None:
    if "hooks" not in sys.modules:
        hooks_pkg = types.ModuleType("hooks")
        hooks_pkg.__path__ = [str(_HOOKS_DIR)]  # type: ignore[attr-defined]
        hooks_pkg.__package__ = "hooks"
        sys.modules["hooks"] = hooks_pkg


def _load_sibling_module(name: str) -> Any:
    """Lazy-load and cache a sibling module from ``hooks/`` without mutating ``sys.path``."""
    with _CACHE_LOCK:
        cached = _MODULE_CACHE.get(name)
        if cached is not None:
            return cached
        _ensure_hooks_package()
        module_path = _HOOKS_DIR / f"{name}.py"
        cache_key = f"hooks.{name}"
        existing = sys.modules.get(cache_key)
        if existing is not None and getattr(existing, "__file__", None):
            try:
                if Path(existing.__file__).resolve() == module_path.resolve():
                    _MODULE_CACHE[name] = existing
                    return existing
            except OSError:
                pass
        if not module_path.is_file():
            raise FileNotFoundError(str(module_path))
        spec = importlib.util.spec_from_file_location(cache_key, str(module_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load sibling hook module {name!r} from {module_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[cache_key] = module
        setattr(sys.modules["hooks"], name, module)
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(cache_key, None)
            raise
        _MODULE_CACHE[name] = module
        return module


def _warm_load_modules() -> list[str]:
    """Load all warm hook modules once into memory and return loaded names."""
    loaded: list[str] = []
    for name in _WARM_MODULES:
        try:
            _load_sibling_module(name)
            loaded.append(name)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[hook_daemon] warning: failed to warm-load {name}: {exc}\n")
            sys.stderr.flush()
    return loaded


def _normalize_event_name(event_type: str) -> str:
    raw = str(event_type or "").strip()
    if not raw:
        return ""
    canonical = _EVENT_ALIASES.get(raw.lower())
    if canonical is not None:
        return canonical
    compact = raw.lower().replace("_", "").replace("-", "")
    return _EVENT_ALIASES.get(compact, "")


def _find_repo_root(start: Path | None = None) -> Path:
    base = (start or Path.cwd()).resolve()
    try:
        envelope = _load_sibling_module("_hook_envelope")
        found = envelope.find_repo_root(base)
        if found is not None:
            return Path(found).resolve()
    except (OSError, ImportError, AttributeError):
        return _HOOKS_DIR.parent
    for candidate in (base, *base.parents):
        if (candidate / ".git").exists() or (candidate / ".ops").is_dir():
            return candidate
    return _HOOKS_DIR.parent


def resolve_state_path(
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
) -> Path:
    """Resolve the endpoint discovery file path (``<repo_root>/.ops/hook_daemon.json``)."""
    if state_path is not None:
        return Path(state_path).resolve()
    if repo_root is not None:
        root = Path(repo_root).resolve()
    else:
        root = _find_repo_root()
    return root / ".ops" / "hook_daemon.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_endpoint(state_path: str | Path) -> dict[str, Any] | None:
    """Load and minimally validate the daemon endpoint discovery JSON file."""
    path = Path(state_path)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    host = raw.get("host")
    port = raw.get("port")
    token = raw.get("token")
    if (
        not isinstance(host, str)
        or host not in _LOOPBACK_HOSTS
        or not isinstance(port, int)
        or isinstance(port, bool)
        or port <= 0
        or port > 65535
        or not isinstance(token, str)
        or not token
    ):
        return None
    return raw


def _remove_stale_endpoint(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _pid_is_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
            output = result.stdout or ""
            return f'"{pid}"' in output
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_memory_cone_text(payload: dict[str, Any]) -> str:
    direct = payload.get("memory_cone")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    cwd_raw = payload.get("cwd")
    if isinstance(cwd_raw, str) and cwd_raw.strip():
        cone_path = Path(cwd_raw.strip()) / ".ops" / "memory_cone.json"
        if cone_path.is_file():
            try:
                data = json.loads(cone_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return ""
            if isinstance(data, dict):
                for key in ("digest", "content", "text"):
                    value = data.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    return ""


def _is_deny_response(response: dict[str, Any]) -> bool:
    if response.get("decision") in ("block", "deny"):
        return True
    hook_specific = response.get("hookSpecificOutput")
    return isinstance(hook_specific, dict) and hook_specific.get("permissionDecision") == "deny"


def _inject_memory_cone(
    payload: dict[str, Any],
    response: dict[str, Any],
    event_name: str,
) -> dict[str, Any]:
    """Attach non-empty memory cone text on allow responses without overwriting existing context."""
    if not isinstance(response, dict) or _is_deny_response(response):
        return response
    cone_text = _read_memory_cone_text(payload)
    if not cone_text:
        return response
    updated = dict(response)
    existing_ctx = updated.get("additionalContext")
    if not isinstance(existing_ctx, str) or not existing_ctx.strip():
        if event_name == "PreInvocation":
            inject_steps = updated.get("injectSteps")
            if isinstance(inject_steps, list):
                if not any(
                    isinstance(step, dict) and cone_text in str(step.get("text", ""))
                    for step in inject_steps
                ):
                    updated["injectSteps"] = [
                        *inject_steps,
                        {"text": cone_text},
                    ]
            else:
                updated["additionalContext"] = cone_text
        else:
            updated["additionalContext"] = cone_text
    return updated


def _fail_closed_response(reason: str) -> dict[str, Any]:
    full_reason = f"[hook_daemon] {reason}"
    return {
        "decision": "deny",
        "reason": full_reason,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": full_reason,
        },
    }


def _dispatch_event_in_process(event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        if event_name == "PreToolUse":
            return _fail_closed_response("invalid payload: expected JSON object")
        return {}

    inner_payload = dict(payload)
    inner_payload["_from_hook_daemon"] = True

    if event_name == "PreToolUse":
        try:
            dispatcher = _load_sibling_module("pre_tool_use_dispatcher")
            response = dispatcher.dispatch_pre_tool_use(inner_payload, allow_native=False)
            if not isinstance(response, dict):
                response = {}
            return _inject_memory_cone(payload, response, event_name)
        except Exception as exc:  # noqa: BLE001
            return _fail_closed_response(f"internal PreToolUse error: {exc}")

    if event_name == "PostToolUse":
        try:
            dispatcher = _load_sibling_module("post_tool_use_dispatcher")
            response = dispatcher.dispatch_post_tool_use(inner_payload, allow_native=False)
            if not isinstance(response, dict):
                response = {}
            return _inject_memory_cone(payload, response, event_name)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[hook_daemon] PostToolUse error: {exc}\n")
            sys.stderr.flush()
            return {}

    if event_name == "PreInvocation":
        try:
            dispatcher = _load_sibling_module("pre_invocation_dispatcher")
            fn = getattr(dispatcher, "dispatch_pre_invocation", None)
            if callable(fn):
                response = fn(inner_payload, allow_native=False)
            else:
                response = {}
            if not isinstance(response, dict):
                response = {}
            return _inject_memory_cone(payload, response, event_name)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[hook_daemon] PreInvocation error: {exc}\n")
            sys.stderr.flush()
            return {}

    if event_name == "PostInvocation":
        return _inject_memory_cone(payload, {}, event_name)

    return {}


def _set_nodelay(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


class _HookDaemonServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        token: str,
        loaded_modules: list[str],
        idle_timeout_s: float | None = None,
    ) -> None:
        self.token = token
        self.loaded_modules = loaded_modules
        self.started_utc = _utc_now_iso()
        self.shutdown_event = threading.Event()
        self.idle_timeout_s = float(idle_timeout_s) if idle_timeout_s and idle_timeout_s > 0 else None
        self.last_activity = time.monotonic()
        super().__init__(server_address, _HookDaemonHandler)

    def server_bind(self) -> None:
        if ":" in str(self.server_address[0]):
            self.address_family = socket.AF_INET6
        super().server_bind()


class _HookDaemonHandler(socketserver.StreamRequestHandler):
    _framed: bool = False

    def _read_request_bytes(self) -> bytes | None:
        """Read either a JSON-line request (starts with ``{``) or a 4-byte BE length-prefixed frame."""
        first = self.rfile.read(1)
        if not first:
            return None
        if first == b"{":
            self._framed = False
            rest = self.rfile.readline(_MAX_LINE_BYTES)
            raw = first + rest
            if len(raw) > _MAX_LINE_BYTES:
                raise ValueError("request_too_large")
            return raw
        self._framed = True
        header_rest = self.rfile.read(_HEADER_STRUCT.size - 1)
        if len(header_rest) != _HEADER_STRUCT.size - 1:
            return None
        (length,) = _HEADER_STRUCT.unpack(first + header_rest)
        if length == 0 or length > _MAX_LINE_BYTES:
            raise ValueError("request_too_large")
        buf = bytearray()
        while len(buf) < length:
            chunk = self.rfile.read(length - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def handle(self) -> None:
        _set_nodelay(self.connection)
        server = self.server
        assert isinstance(server, _HookDaemonServer)
        server.last_activity = time.monotonic()

        try:
            raw_line = self._read_request_bytes()
        except ValueError as exc:
            self._send({"ok": False, "error": str(exc)})
            return
        except OSError:
            return
        if not raw_line:
            return
        if len(raw_line) > _MAX_LINE_BYTES:
            self._send({"ok": False, "error": "request_too_large"})
            return

        try:
            request = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send({"ok": False, "error": "invalid_json", "response": _fail_closed_response("malformed JSON request")})
            return
        if not isinstance(request, dict):
            self._send({"ok": False, "error": "invalid_request"})
            return

        token = request.get("token")
        if not isinstance(token, str) or not hmac.compare_digest(token, server.token):
            self._send({"ok": False, "error": "unauthorized"})
            return

        op = str(request.get("op") or "").strip().lower()
        if op == "ping":
            self._send({
                "ok": True,
                "pid": os.getpid(),
                "protocol_version": PROTOCOL_VERSION,
                "schema_version": SCHEMA_VERSION,
                "started_utc": server.started_utc,
                "loaded_modules": list(server.loaded_modules),
            })
            return

        if op == "shutdown":
            self._send({"ok": True, "stopping": True, "pid": os.getpid()})
            server.shutdown_event.set()
            threading.Thread(target=server.shutdown, daemon=True).start()
            return

        if op == "dispatch":
            event_name = _normalize_event_name(str(request.get("event") or ""))
            if not event_name:
                self._send({"ok": False, "error": "unknown_event"})
                return
            payload = request.get("payload")
            if payload is None:
                payload = {}
            t0 = time.perf_counter()
            response = _dispatch_event_in_process(event_name, payload)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self._send({
                "ok": True,
                "event": event_name,
                "response": response,
                "elapsed_ms": round(elapsed_ms, 3),
            })
            return

        self._send({"ok": False, "error": "unknown_op"})

    def _send(self, obj: dict[str, Any]) -> None:
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        encoded = (_HEADER_STRUCT.pack(len(body)) + body) if self._framed else (body + b"\n")
        try:
            self.wfile.write(encoded)
            self.wfile.flush()
        except OSError:
            pass


def _rpc_call(
    endpoint: dict[str, Any],
    request: dict[str, Any],
    timeout_s: float = 1.0,
    connect_timeout_s: float = 0.05,
) -> tuple[dict[str, Any], float]:
    host = _ensure_loopback_host(str(endpoint["host"]))
    port = int(endpoint["port"])
    token = str(endpoint["token"])
    message = dict(request)
    message["token"] = token
    encoded = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")

    t0 = time.perf_counter()
    sock = socket.create_connection((host, port), timeout=connect_timeout_s)
    try:
        _set_nodelay(sock)
        sock.settimeout(timeout_s)
        sock.sendall(encoded)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if b"\n" in chunk or total > _MAX_LINE_BYTES:
                break
    finally:
        try:
            sock.close()
        except OSError:
            pass
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    raw_reply = b"".join(chunks).split(b"\n", 1)[0]
    if not raw_reply:
        raise RuntimeError("hook_daemon closed connection without replying")
    reply = json.loads(raw_reply.decode("utf-8"))
    if not isinstance(reply, dict):
        raise TypeError("hook_daemon returned non-object JSON reply")
    return reply, elapsed_ms


def serve(
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    idle_timeout_s: float | None = None,
) -> int:
    """Run the warm hook daemon in the foreground until shutdown or idle timeout."""
    bound_host = _ensure_loopback_host(host)
    ep_path = resolve_state_path(repo_root=repo_root, state_path=state_path)
    loaded_modules = _warm_load_modules()
    token = secrets.token_hex(32)

    server = _HookDaemonServer(
        (bound_host, int(port)),
        token=token,
        loaded_modules=loaded_modules,
        idle_timeout_s=idle_timeout_s,
    )
    actual_host, actual_port = server.server_address[0], int(server.server_address[1])
    endpoint = {
        "schema_version": SCHEMA_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "pid": os.getpid(),
        "host": actual_host,
        "port": actual_port,
        "token": token,
        "started_utc": server.started_utc,
    }
    _atomic_write_json(ep_path, endpoint)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        server.shutdown_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (OSError, ValueError):
                pass

    if server.idle_timeout_s is not None:
        def _idle_watchdog() -> None:
            while not server.shutdown_event.is_set():
                if (time.monotonic() - server.last_activity) >= server.idle_timeout_s:
                    server.shutdown_event.set()
                    threading.Thread(target=server.shutdown, daemon=True).start()
                    return
                server.shutdown_event.wait(timeout=min(1.0, max(0.05, server.idle_timeout_s / 4.0)))

        threading.Thread(target=_idle_watchdog, daemon=True).start()

    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.shutdown_event.set()
        server.server_close()
        current = load_endpoint(ep_path)
        if current is not None and current.get("token") == token:
            _remove_stale_endpoint(ep_path)
    return 0


def ping_daemon(
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
    timeout_s: float = 0.25,
) -> dict[str, Any]:
    """Ping the daemon endpoint and return its status payload."""
    ep_path = resolve_state_path(repo_root=repo_root, state_path=state_path)
    endpoint = load_endpoint(ep_path)
    if endpoint is None:
        return {"ok": False, "running": False, "error": "endpoint_missing", "state_path": str(ep_path)}
    try:
        reply, elapsed_ms = _rpc_call(
            endpoint,
            {"op": "ping"},
            timeout_s=timeout_s,
            connect_timeout_s=min(timeout_s, 0.1),
        )
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        return {
            "ok": False,
            "running": False,
            "error": str(exc),
            "pid": endpoint.get("pid"),
            "host": endpoint.get("host"),
            "port": endpoint.get("port"),
            "state_path": str(ep_path),
        }
    return {
        **reply,
        "running": bool(reply.get("ok")),
        "host": endpoint.get("host"),
        "port": endpoint.get("port"),
        "rtt_ms": round(elapsed_ms, 3),
        "state_path": str(ep_path),
    }


def start_daemon(
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    startup_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Spawn a detached hook daemon process and wait until it answers ``ping``."""
    bound_host = _ensure_loopback_host(host)
    ep_path = resolve_state_path(repo_root=repo_root, state_path=state_path)
    cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "serve",
        "--state-path",
        str(ep_path),
        "--host",
        bound_host,
        "--port",
        str(int(port)),
    ]
    if repo_root is not None:
        cmd.extend(["--repo-root", str(Path(repo_root).resolve())])

    stderr_fd, stderr_path = tempfile.mkstemp(
        prefix=".hook_daemon_stderr.",
        suffix=".log",
        dir=str(ep_path.parent) if ep_path.parent.is_dir() else None,
    )
    os.close(stderr_fd)
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "close_fds": True,
        "creationflags": _WIN32_NO_WINDOW,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    with open(stderr_path, "wb") as stderr_handle:
        proc = subprocess.Popen(cmd, stderr=stderr_handle, **popen_kwargs)

    def _read_and_cleanup_stderr() -> str:
        detail = ""
        try:
            detail = Path(stderr_path).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
        try:
            os.unlink(stderr_path)
        except OSError:
            pass
        return detail

    deadline = time.monotonic() + float(startup_timeout_s)
    last_status: dict[str, Any] = {"ok": False, "running": False, "error": "startup_timeout"}
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            detail = _read_and_cleanup_stderr()
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(f"hook_daemon exited prematurely with code {proc.returncode}{suffix}")
        status = ping_daemon(state_path=ep_path, timeout_s=0.25)
        if status.get("ok") and status.get("pid") == proc.pid:
            _read_and_cleanup_stderr()
            return status
        last_status = status
        time.sleep(0.05)
    detail = _read_and_cleanup_stderr()
    suffix = f" (stderr: {detail})" if detail else ""
    raise RuntimeError(f"hook_daemon failed to start within {startup_timeout_s}s: {last_status}{suffix}")


def ensure_daemon_running(
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
    startup_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Return a healthy running daemon status, cleaning up stale endpoints if needed."""
    ep_path = resolve_state_path(repo_root=repo_root, state_path=state_path)
    existing = load_endpoint(ep_path)
    if existing is not None:
        status = ping_daemon(state_path=ep_path, timeout_s=0.25)
        if status.get("ok"):
            return status
        if not _pid_is_alive(existing.get("pid")):
            _remove_stale_endpoint(ep_path)
        else:
            _remove_stale_endpoint(ep_path)
    return start_daemon(
        repo_root=repo_root,
        state_path=ep_path,
        startup_timeout_s=startup_timeout_s,
    )


def stop_daemon(
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Gracefully stop the daemon and remove its endpoint discovery file."""
    ep_path = resolve_state_path(repo_root=repo_root, state_path=state_path)
    endpoint = load_endpoint(ep_path)
    if endpoint is None:
        return {"ok": True, "stopped": False, "reason": "not_running", "state_path": str(ep_path)}
    try:
        reply, _elapsed_ms = _rpc_call(
            endpoint,
            {"op": "shutdown"},
            timeout_s=min(timeout_s, 1.0),
            connect_timeout_s=0.1,
        )
    except (OSError, ValueError, RuntimeError, TypeError):
        _remove_stale_endpoint(ep_path)
        return {"ok": True, "stopped": True, "reason": "stale_endpoint_removed", "state_path": str(ep_path)}

    deadline = time.monotonic() + float(timeout_s)
    pid = endpoint.get("pid")
    while time.monotonic() < deadline:
        if not _pid_is_alive(pid):
            break
        time.sleep(0.05)
    _remove_stale_endpoint(ep_path)
    return {
        "ok": True,
        "stopped": bool(reply.get("ok", True)),
        "pid": pid,
        "state_path": str(ep_path),
    }


def dispatch_via_daemon(
    event_type: str,
    payload: dict[str, Any],
    repo_root: str | Path | None = None,
    state_path: str | Path | None = None,
    auto_start: bool = False,
    timeout_s: float = 1.0,
    connect_timeout_s: float = 0.05,
    fallback_in_process: bool = False,
) -> tuple[dict[str, Any], float]:
    """Dispatch a hook event through the warm daemon and return ``(response, rtt_ms)``.

    When ``fallback_in_process=True``, unreachable/dead daemon errors fall back to
    in-process dispatch so safety blocks are never dropped.
    """
    event_name = _normalize_event_name(event_type)
    if not event_name:
        raise ValueError(f"Unsupported hook event type: {event_type!r}")
    ep_path = resolve_state_path(repo_root=repo_root, state_path=state_path)
    endpoint = load_endpoint(ep_path)
    if endpoint is None:
        if fallback_in_process and not auto_start:
            t0 = time.perf_counter()
            return _dispatch_event_in_process(event_name, payload), (time.perf_counter() - t0) * 1000.0
        if not auto_start:
            raise RuntimeError(f"hook_daemon endpoint not found: {ep_path}")
        ensure_daemon_running(repo_root=repo_root, state_path=ep_path)
        endpoint = load_endpoint(ep_path)
        if endpoint is None:
            if fallback_in_process:
                t0 = time.perf_counter()
                return _dispatch_event_in_process(event_name, payload), (time.perf_counter() - t0) * 1000.0
            raise RuntimeError(f"hook_daemon endpoint unavailable after auto-start: {ep_path}")
    try:
        reply, rtt_ms = _rpc_call(
            endpoint,
            {"op": "dispatch", "event": event_name, "payload": payload},
            timeout_s=timeout_s,
            connect_timeout_s=connect_timeout_s,
        )
    except OSError:
        if not auto_start:
            if fallback_in_process:
                t0 = time.perf_counter()
                return _dispatch_event_in_process(event_name, payload), (time.perf_counter() - t0) * 1000.0
            raise
        try:
            ensure_daemon_running(repo_root=repo_root, state_path=ep_path)
            endpoint = load_endpoint(ep_path)
            if endpoint is None:
                raise RuntimeError(f"hook_daemon endpoint unavailable after restart: {ep_path}")
            reply, rtt_ms = _rpc_call(
                endpoint,
                {"op": "dispatch", "event": event_name, "payload": payload},
                timeout_s=timeout_s,
                connect_timeout_s=connect_timeout_s,
            )
        except (OSError, RuntimeError):
            if fallback_in_process:
                t0 = time.perf_counter()
                return _dispatch_event_in_process(event_name, payload), (time.perf_counter() - t0) * 1000.0
            raise
    if not reply.get("ok"):
        raise RuntimeError(f"hook_daemon dispatch error: {reply.get('error', 'unknown')}")
    response = reply.get("response")
    if not isinstance(response, dict):
        response = {}
    return response, rtt_ms


def _read_stdin_payload() -> dict[str, Any]:
    try:
        raw = sys.stdin.read()
    except OSError:
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hook_daemon", description="Fractalpus warm hook IPC daemon")
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="Run hook daemon in foreground")
    p_serve.add_argument("--repo-root", default=None)
    p_serve.add_argument("--state-path", default=None)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=0)
    p_serve.add_argument("--idle-timeout", type=float, default=None)

    p_start = sub.add_parser("start", help="Start hook daemon in background")
    p_start.add_argument("--repo-root", default=None)
    p_start.add_argument("--state-path", default=None)
    p_start.add_argument("--host", default="127.0.0.1")
    p_start.add_argument("--port", type=int, default=0)
    p_start.add_argument("--timeout", type=float, default=10.0)

    p_stop = sub.add_parser("stop", help="Stop hook daemon")
    p_stop.add_argument("--repo-root", default=None)
    p_stop.add_argument("--state-path", default=None)
    p_stop.add_argument("--timeout", type=float, default=3.0)

    p_status = sub.add_parser("status", help="Check hook daemon health")
    p_status.add_argument("--repo-root", default=None)
    p_status.add_argument("--state-path", default=None)
    p_status.add_argument("--timeout", type=float, default=0.25)

    p_dispatch = sub.add_parser("dispatch", help="Dispatch a hook event via daemon")
    p_dispatch.add_argument("event", help="Hook event name")
    p_dispatch.add_argument("--repo-root", default=None)
    p_dispatch.add_argument("--state-path", default=None)
    p_dispatch.add_argument("--auto-start", action="store_true")
    p_dispatch.add_argument("--timeout", type=float, default=1.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    # Hook contract parity: no CLI args -> read stdin, emit valid JSON {}, exit 0.
    if not args_list:
        _read_stdin_payload()
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return 0

    parser = _build_parser()
    args = parser.parse_args(args_list)

    if args.command == "serve":
        return serve(
            repo_root=args.repo_root,
            state_path=args.state_path,
            host=args.host,
            port=args.port,
            idle_timeout_s=args.idle_timeout,
        )

    if args.command == "start":
        result = start_daemon(
            repo_root=args.repo_root,
            state_path=args.state_path,
            host=args.host,
            port=args.port,
            startup_timeout_s=args.timeout,
        )
        sys.stdout.write(json.dumps(result) + "\n")
        sys.stdout.flush()
        return 0

    if args.command == "stop":
        result = stop_daemon(
            repo_root=args.repo_root,
            state_path=args.state_path,
            timeout_s=args.timeout,
        )
        sys.stdout.write(json.dumps(result) + "\n")
        sys.stdout.flush()
        return 0

    if args.command == "status":
        result = ping_daemon(
            repo_root=args.repo_root,
            state_path=args.state_path,
            timeout_s=args.timeout,
        )
        sys.stdout.write(json.dumps(result) + "\n")
        sys.stdout.flush()
        return 0 if result.get("ok") else 1

    if args.command == "dispatch":
        payload = _read_stdin_payload()
        response, _rtt_ms = dispatch_via_daemon(
            args.event,
            payload,
            repo_root=args.repo_root,
            state_path=args.state_path,
            auto_start=args.auto_start,
            timeout_s=args.timeout,
        )
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
        return 0

    sys.stdout.write("{}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
