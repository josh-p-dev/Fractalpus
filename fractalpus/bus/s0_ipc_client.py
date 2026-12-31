"""Fail-closed Python client for the persistent S0 IPC daemon.

Uses a warm persistent connection over Windows Named Pipe (``ctypes.windll.kernel32``
with 64-bit ``c_void_p`` HANDLE types) or POSIX Unix Domain Socket, validates
responses against ``fractalpus.bus.native_dispatch`` validators, and falls back
truthfully to direct in-process Python execution on any error.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

from fractalpus.bus.native_dispatch import (
    _validate_directory_load_schema,
    _validate_directory_resolve_schema,
    _validate_rebind_schema,
    _validate_send_schema,
    _validate_status_schema,
)

DEFAULT_STATE_FILENAME = "s0_ipc_daemon.json"
DEFAULT_TIMEOUT_S = 2.0

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PIPE_READ_CHUNK = 65536


@dataclass(frozen=True)
class S0IpcResult:
    """Structured result and honest transport provenance for an S0 IPC call."""

    op: str
    ok: bool
    data: Any
    transport: Literal["ipc", "fallback"]
    fallback_reason: str | None = None
    elapsed_ms: float = 0.0
    endpoint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "ok": self.ok,
            "data": self.data,
            "transport": self.transport,
            "fallback_reason": self.fallback_reason,
            "elapsed_ms": self.elapsed_ms,
            "endpoint": self.endpoint,
        }


def _configure_client_kernel32() -> Any:
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32
    k32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    k32.WaitNamedPipeW.restype = wintypes.BOOL

    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p

    k32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.ReadFile.restype = wintypes.BOOL

    k32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.WriteFile.restype = wintypes.BOOL

    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


class S0IpcClient:
    """Warm persistent JSON-lines client for Windows Named Pipe or POSIX UDS."""

    def __init__(
        self,
        *,
        state_file: str | Path,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.state_file = Path(state_file)
        raw_timeout = float(timeout_s)
        self.timeout_s = DEFAULT_TIMEOUT_S if not math.isfinite(raw_timeout) else max(0.05, raw_timeout)
        self._lock = threading.Lock()
        self._k32 = _configure_client_kernel32() if os.name == "nt" else None
        self._handle: Any = None
        self._sock: socket.socket | None = None
        self._endpoint: str | None = None
        self._nonce: str | None = None
        self._rx_buf = bytearray()
        self._req_seq = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def endpoint(self) -> str | None:
        return self._endpoint

    def _load_state(self) -> tuple[str, str]:
        if not self.state_file.is_file():
            raise ConnectionError(f"state_file_missing:{self.state_file}")
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ConnectionError(f"state_file_invalid:{exc}") from exc
        if not isinstance(raw, dict):
            raise ConnectionError("state_file_invalid:expected_object")
        raw_endpoint = raw.get("endpoint")
        raw_nonce = raw.get("nonce")
        if not isinstance(raw_endpoint, str) or not isinstance(raw_nonce, str):
            raise ConnectionError("state_file_invalid:missing_endpoint_or_nonce")
        endpoint = raw_endpoint.strip()
        nonce = raw_nonce.strip()
        if not endpoint or not nonce:
            raise ConnectionError("state_file_invalid:missing_endpoint_or_nonce")
        return endpoint, nonce

    def _connect_locked(self) -> None:
        endpoint, nonce = self._load_state()
        if (
            self._endpoint == endpoint
            and self._nonce == nonce
            and (self._handle is not None or self._sock is not None)
        ):
            return
        self._close_locked()
        self._endpoint = endpoint
        self._nonce = nonce
        self._rx_buf.clear()

        if os.name == "nt":
            assert self._k32 is not None
            timeout_ms = int(self.timeout_s * 1000)
            self._k32.WaitNamedPipeW(endpoint, timeout_ms)
            handle = self._k32.CreateFileW(
                endpoint,
                GENERIC_READ | GENERIC_WRITE,
                0,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if handle in (None, 0, INVALID_HANDLE_VALUE):
                raise ConnectionError(f"pipe_unreachable:{endpoint}")
            self._handle = handle
        else:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout_s)
            try:
                sock.connect(endpoint)
            except OSError as exc:
                sock.close()
                raise ConnectionError(f"uds_unreachable:{exc}") from exc
            self._sock = sock

    def _close_locked(self) -> None:
        if self._handle is not None and self._k32 is not None:
            try:
                self._k32.CloseHandle(self._handle)
            except OSError:
                pass
            self._handle = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._rx_buf.clear()

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _send_and_recv_locked(self, payload: bytes) -> bytes:
        deadline = time.monotonic() + self.timeout_s
        if os.name == "nt":
            from ctypes import wintypes

            assert self._k32 is not None and self._handle is not None
            written = wintypes.DWORD(0)
            offset = 0
            total = len(payload)
            while offset < total:
                chunk_view = payload[offset:]
                if not self._k32.WriteFile(
                    self._handle, chunk_view, len(chunk_view), ctypes.byref(written), None
                ):
                    raise BrokenPipeError("pipe_write_failed")
                if written.value == 0:
                    raise BrokenPipeError("pipe_write_eof")
                offset += written.value
            buf = ctypes.create_string_buffer(PIPE_READ_CHUNK)
            read_n = wintypes.DWORD(0)
            while b"\n" not in self._rx_buf:
                if time.monotonic() >= deadline:
                    raise TimeoutError("pipe_read_timeout")
                ok = bool(self._k32.ReadFile(self._handle, buf, PIPE_READ_CHUNK, ctypes.byref(read_n), None))
                if not ok or read_n.value == 0:
                    raise BrokenPipeError("pipe_read_eof")
                self._rx_buf.extend(buf.raw[: read_n.value])
        else:
            assert self._sock is not None
            self._sock.sendall(payload)
            while b"\n" not in self._rx_buf:
                if time.monotonic() >= deadline:
                    raise TimeoutError("uds_read_timeout")
                chunk = self._sock.recv(PIPE_READ_CHUNK)
                if not chunk:
                    raise BrokenPipeError("uds_read_eof")
                self._rx_buf.extend(chunk)

        nl_idx = self._rx_buf.index(b"\n")
        line = bytes(self._rx_buf[:nl_idx])
        del self._rx_buf[: nl_idx + 1]
        return line

    def request(self, op: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one authenticated JSON-lines request over the warm connection."""
        if not isinstance(op, str) or not op.strip():
            raise ValueError("invalid_op")
        if params is not None and not isinstance(params, dict):
            raise TypeError("invalid_params:expected_dict")
        with self._lock:
            self._connect_locked()
            self._req_seq += 1
            expected_id = str(self._req_seq)
            frame = {
                "op": op,
                "nonce": self._nonce,
                "params": params or {},
                "id": expected_id,
            }
            raw_req = (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")
            try:
                raw_resp = self._send_and_recv_locked(raw_req)
            except TimeoutError:
                raise
            except (BrokenPipeError, ConnectionError, OSError):
                self._close_locked()
                self._connect_locked()
                raw_resp = self._send_and_recv_locked(raw_req)

        try:
            resp = json.loads(raw_resp.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"invalid_json:{exc}") from exc
        if not isinstance(resp, dict):
            raise TypeError("invalid_json:expected_object")
        if "id" in resp and resp["id"] is not None and str(resp["id"]) != expected_id:
            raise ValueError(f"response_id_mismatch:expected={expected_id}:got={resp['id']}")
        return resp


def _resolve_state_file(
    *,
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    state_file: str | Path | None = None,
) -> Path:
    if state_file is not None and str(state_file).strip():
        return Path(state_file)
    eff_ops = Path(ops_dir) if (ops_dir is not None and str(ops_dir).strip()) else (Path(repo_root) / ".ops")
    return eff_ops / DEFAULT_STATE_FILENAME


class S0IpcDispatcher:
    """High-level warm dispatcher with schema validation and truthful fallback."""

    def __init__(
        self,
        *,
        repo_root: str | Path = ".",
        ops_dir: str | Path | None = None,
        shifts_dir: str | Path | None = None,
        state_file: str | Path | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.ops_dir = Path(ops_dir) if ops_dir is not None else (self.repo_root / ".ops")
        self.shifts_dir = Path(shifts_dir) if shifts_dir is not None else None
        self.state_file = _resolve_state_file(
            repo_root=self.repo_root,
            ops_dir=self.ops_dir,
            state_file=state_file,
        )
        self.client = S0IpcClient(state_file=self.state_file, timeout_s=timeout_s)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.client.close()

    def _call(
        self,
        *,
        op: str,
        params: dict[str, Any],
        validator: Callable[[Any], str | None] | None,
        fallback_fn: Callable[[], Any],
    ) -> S0IpcResult:
        t0 = time.perf_counter()

        def _fallback(reason: str) -> S0IpcResult:
            data = fallback_fn()
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            ok = bool(data.get("ok", True)) if isinstance(data, dict) else True
            return S0IpcResult(
                op=op,
                ok=ok,
                data=data,
                transport="fallback",
                fallback_reason=reason,
                elapsed_ms=elapsed_ms,
                endpoint=self.client.endpoint,
            )

        try:
            resp = self.client.request(op, params)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            return _fallback(f"ipc_error:{type(exc).__name__}:{exc}")

        if not resp.get("ok"):
            return _fallback(f"daemon_error:{resp.get('error') or 'unknown'}")

        data = resp.get("data")
        if validator is not None:
            mismatch = validator(data)
            if mismatch is not None:
                return _fallback(f"schema_mismatch:{mismatch}")

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        ok = bool(data.get("ok", True)) if isinstance(data, dict) else True
        return S0IpcResult(
            op=op,
            ok=ok,
            data=data,
            transport="ipc",
            fallback_reason=None,
            elapsed_ms=elapsed_ms,
            endpoint=self.client.endpoint,
        )

    def ping(self) -> S0IpcResult:
        return self._call(
            op="ping",
            params={},
            validator=lambda d: None if isinstance(d, dict) and d.get("ok") is True else "invalid_ping",
            fallback_fn=lambda: {"ok": False, "reason": "daemon_unreachable"},
        )

    def status(self, *, include_telemetry: bool = False) -> S0IpcResult:
        def _fb() -> dict[str, Any]:
            from fractalpus.status_reader import read_status

            return read_status(
                repo_root=self.repo_root,
                ops_dir=self.ops_dir,
                shifts_dir=self.shifts_dir,
                include_telemetry=include_telemetry,
            )

        return self._call(
            op="status",
            params={
                "repo_root": str(self.repo_root),
                "ops_dir": str(self.ops_dir),
                "shifts_dir": str(self.shifts_dir) if self.shifts_dir else None,
                "include_telemetry": include_telemetry,
            },
            validator=_validate_status_schema,
            fallback_fn=_fb,
        )

    def directory(
        self,
        *,
        action: str = "load",
        address: str = "",
        sender_cid: str = "",
        logical_key: str = "",
        conversation_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> S0IpcResult:
        act = str(action or "load").strip().lower()
        params: dict[str, Any] = {"action": act, "ops_dir": str(self.ops_dir)}
        validator: Callable[[Any], str | None] | None = None

        if act == "load":
            validator = _validate_directory_load_schema

            def _fb() -> Any:
                from fractalpus.comms.directory import load_directory

                return load_directory(ops_dir=self.ops_dir)
        elif act == "resolve":
            params["address"] = address
            params["sender_cid"] = sender_cid
            if self.shifts_dir:
                params["shifts_dirs"] = [str(self.shifts_dir)]
            validator = _validate_directory_resolve_schema

            def _fb() -> Any:
                from fractalpus.comms.directory import resolve_address

                extra = [self.shifts_dir] if self.shifts_dir else None
                return resolve_address(
                    address,
                    sender_cid=sender_cid,
                    ops_dir=self.ops_dir,
                    shifts_dirs=extra,
                )
        elif act == "register":
            params["logical_key"] = logical_key
            params["conversation_id"] = conversation_id
            if metadata is not None:
                params["metadata"] = metadata

            def _fb() -> Any:
                from fractalpus.comms.directory import register_entry

                return register_entry(
                    logical_key=logical_key,
                    conversation_id=conversation_id,
                    ops_dir=self.ops_dir,
                    metadata=metadata,
                )
        elif act == "unregister":
            params["logical_key"] = logical_key

            def _fb() -> Any:
                from fractalpus.comms.directory import unregister_entry

                return unregister_entry(logical_key=logical_key, ops_dir=self.ops_dir)
        else:
            raise ValueError(f"Unsupported directory action: {action!r}")

        return self._call(op="directory", params=params, validator=validator, fallback_fn=_fb)

    def rebind(self, *, role_key: str, new_cid: str, old_cid: str = "") -> S0IpcResult:
        def _fb() -> dict[str, Any]:
            from fractalpus.comms.directory import rebind_logical_role

            rebind_logical_role(
                role_key=role_key,
                new_cid=new_cid,
                old_cid=old_cid or None,
                ops_dir=self.ops_dir,
            )
            return {
                "ok": True,
                "role_key": role_key,
                "old_cid": old_cid,
                "new_cid": new_cid,
                "updated_cards": 0,
                "updated_directory_children": 0,
                "notified": 0,
                "spooled": 0,
                "errors": [],
            }

        return self._call(
            op="rebind",
            params={
                "role_key": role_key,
                "new_cid": new_cid,
                "old_cid": old_cid,
                "ops_dir": str(self.ops_dir),
                "shifts_dir": str(self.shifts_dir) if self.shifts_dir else None,
            },
            validator=_validate_rebind_schema,
            fallback_fn=_fb,
        )

    def send(
        self,
        *,
        to_cid: str,
        body: dict[str, Any] | str,
        from_cid: str = "s0_ipc_client",
        kind: str = "INFO",
    ) -> S0IpcResult:
        payload = body if isinstance(body, dict) else {"message": str(body)}

        def _fb() -> dict[str, Any]:
            from fractalpus.comms.directory import spool_to_inbox
            from fractalpus.comms.envelope import CommsEnvelopeV1, EnvelopeKind

            raw_kind = str(kind or "PROGRESS").strip().upper()
            try:
                env_kind: EnvelopeKind | str = EnvelopeKind(raw_kind)
            except ValueError:
                env_kind = EnvelopeKind.PROGRESS

            env = CommsEnvelopeV1(
                to=to_cid,
                kind=env_kind,
                message=str(payload.get("message") or ""),
                sender_cid=from_cid,
                payload=payload,
            )
            spool_to_inbox(to_cid, env, ops_dir=self.ops_dir)
            return {
                "ok": True,
                "sent": True,
                "transport": "spool",
                "pushed_count": 0,
                "spooled_count": 1,
                "failed_count": 0,
                "delivered": [],
                "spooled": [to_cid],
                "failed": [],
                "errors": [],
            }

        return self._call(
            op="send",
            params={
                "to_cid": to_cid,
                "from_cid": from_cid,
                "kind": kind,
                "body": payload,
                "ops_dir": str(self.ops_dir),
            },
            validator=_validate_send_schema,
            fallback_fn=_fb,
        )

    def hook_eval(
        self,
        *,
        hook: str = "pre_tool_use",
        target_path: str = "",
        content: str = "",
        owned_globs: list[str] | None = None,
    ) -> S0IpcResult:
        def _fb() -> dict[str, Any]:
            from native.s0_ipc_daemon.server import evaluate_hook

            return evaluate_hook(
                {
                    "hook": hook,
                    "target_path": target_path,
                    "content": content,
                    "owned_globs": owned_globs or [],
                }
            )

        return self._call(
            op="hook_eval",
            params={
                "hook": hook,
                "target_path": target_path,
                "content": content,
                "owned_globs": owned_globs or [],
            },
            validator=lambda d: None if isinstance(d, dict) and d.get("decision") in ("allow", "deny", "warn") else "invalid_hook_eval",
            fallback_fn=_fb,
        )

    def shutdown(self) -> S0IpcResult:
        res = self._call(
            op="shutdown",
            params={},
            validator=None,
            fallback_fn=lambda: {"ok": True, "stopping": False, "reason": "daemon_unreachable"},
        )
        self.close()
        return res


def ipc_ping(**kwargs: Any) -> S0IpcResult:
    with S0IpcDispatcher(**kwargs) as disp:
        return disp.ping()


def ipc_status(
    *,
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    state_file: str | Path | None = None,
    include_telemetry: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> S0IpcResult:
    with S0IpcDispatcher(
        repo_root=repo_root,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        state_file=state_file,
        timeout_s=timeout_s,
    ) as disp:
        return disp.status(include_telemetry=include_telemetry)


def ipc_directory(
    *,
    action: str = "load",
    address: str = "",
    sender_cid: str = "",
    logical_key: str = "",
    conversation_id: str = "",
    metadata: dict[str, Any] | None = None,
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    state_file: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> S0IpcResult:
    with S0IpcDispatcher(
        repo_root=repo_root,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        state_file=state_file,
        timeout_s=timeout_s,
    ) as disp:
        return disp.directory(
            action=action,
            address=address,
            sender_cid=sender_cid,
            logical_key=logical_key,
            conversation_id=conversation_id,
            metadata=metadata,
        )


def ipc_rebind(
    *,
    role_key: str,
    new_cid: str,
    old_cid: str = "",
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    state_file: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> S0IpcResult:
    with S0IpcDispatcher(
        repo_root=repo_root,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        state_file=state_file,
        timeout_s=timeout_s,
    ) as disp:
        return disp.rebind(role_key=role_key, new_cid=new_cid, old_cid=old_cid)


def ipc_send(
    *,
    to_cid: str,
    body: dict[str, Any] | str,
    from_cid: str = "s0_ipc_client",
    kind: str = "INFO",
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    state_file: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> S0IpcResult:
    with S0IpcDispatcher(
        repo_root=repo_root,
        ops_dir=ops_dir,
        state_file=state_file,
        timeout_s=timeout_s,
    ) as disp:
        return disp.send(to_cid=to_cid, body=body, from_cid=from_cid, kind=kind)


def ipc_hook_eval(
    *,
    hook: str = "pre_tool_use",
    target_path: str = "",
    content: str = "",
    owned_globs: list[str] | None = None,
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    state_file: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> S0IpcResult:
    with S0IpcDispatcher(
        repo_root=repo_root,
        ops_dir=ops_dir,
        state_file=state_file,
        timeout_s=timeout_s,
    ) as disp:
        return disp.hook_eval(
            hook=hook,
            target_path=target_path,
            content=content,
            owned_globs=owned_globs,
        )


def ipc_shutdown(**kwargs: Any) -> S0IpcResult:
    with S0IpcDispatcher(**kwargs) as disp:
        return disp.shutdown()
