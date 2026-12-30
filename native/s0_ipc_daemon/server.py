"""Warm persistent S0 JSON-lines IPC daemon (stdlib-only, cross-platform).

Supports Windows Named Pipes via ``ctypes.windll.kernel32`` (with 64-bit
``c_void_p`` HANDLE types) and POSIX Unix Domain Sockets (``AF_UNIX``, ``0600``).
Every request is authenticated with a per-session ``secrets.token_hex(32)``
nonce checked via ``hmac.compare_digest`` (fail closed).
"""

from __future__ import annotations

import argparse
import ctypes
import fnmatch
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_STATE_FILENAME = "s0_ipc_daemon.json"
PROTOCOL_VERSION = "s0_ipc.v1"

# Win32 Named Pipe OS constants
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_UNLIMITED_INSTANCES = 255  # Win32 OS constant
PIPE_BUFFER_SIZE = 65536
ERROR_PIPE_CONNECTED = 535
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_FORBIDDEN_PATH_PATTERNS = (
    re.compile(r"(?:^|[/\\])\.env(?:\.[^/\\]*)?$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])id_rsa(?:\.pub)?$", re.IGNORECASE),
    re.compile(r"\.pem$", re.IGNORECASE),
    re.compile(r"(?:^|[/\\])credentials(?:\.json|\.yml|\.yaml|\.toml)?$", re.IGNORECASE),
)

_SECRET_TOKEN_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_endpoint(repo_root: str | Path, ops_dir: str | Path | None = None) -> str:
    """Compute a deterministic IPC endpoint name scoped to repo/ops root."""
    key_src = str(Path(ops_dir or Path(repo_root) / ".ops").resolve())
    digest = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:16]
    if os.name == "nt":
        return rf"\\.\pipe\fractalpus-s0-ipc-{digest}"
    tmp_dir = Path(tempfile.gettempdir())
    return str(tmp_dir / f"fractalpus-s0-ipc-{digest}.sock")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _configure_kernel32() -> Any:
    """Configure 64-bit safe argtypes/restypes for Win32 Named Pipe APIs."""
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32
    k32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.CreateNamedPipeW.restype = ctypes.c_void_p

    k32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.ConnectNamedPipe.restype = wintypes.BOOL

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

    k32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
    k32.FlushFileBuffers.restype = wintypes.BOOL

    k32.DisconnectNamedPipe.argtypes = [ctypes.c_void_p]
    k32.DisconnectNamedPipe.restype = wintypes.BOOL

    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL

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

    k32.GetLastError.argtypes = []
    k32.GetLastError.restype = wintypes.DWORD
    return k32


def evaluate_hook(params: dict[str, Any]) -> dict[str, Any]:
    """Deterministic S0 hook evaluator (<1ms): paths, secrets, disjoint globs."""
    t0 = time.perf_counter()
    hook = str(params.get("hook") or "pre_tool_use")
    target_path = str(params.get("target_path") or params.get("path") or "")
    content = str(params.get("content") or params.get("text") or "")
    owned_globs_raw = params.get("owned_globs")
    owned_globs: list[str] = (
        [str(g) for g in owned_globs_raw if str(g).strip()]
        if isinstance(owned_globs_raw, list)
        else []
    )

    matched_rules: list[str] = []
    decision = "allow"
    reason = "ok"

    if target_path:
        norm_path = target_path.replace("\\", "/")
        for pat in _FORBIDDEN_PATH_PATTERNS:
            if pat.search(norm_path):
                matched_rules.append(f"forbidden_path:{pat.pattern}")
        if matched_rules:
            decision = "deny"
            reason = f"target_path matches forbidden pattern: {target_path}"

    if content:
        for pat in _SECRET_TOKEN_PATTERNS:
            if pat.search(content):
                matched_rules.append(f"secret_token:{pat.pattern}")
        if any(r.startswith("secret_token:") for r in matched_rules):
            decision = "deny"
            reason = "content contains secret-like token pattern"

    if decision == "allow" and owned_globs and target_path:
        norm_target = target_path.replace("\\", "/")
        if not any(
            fnmatch.fnmatch(norm_target, g.replace("\\", "/"))
            for g in owned_globs
        ):
            matched_rules.append("disjoint_glob_violation")
            decision = "deny"
            reason = f"target_path {target_path!r} outside owned_globs"

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "ok": True,
        "hook": hook,
        "decision": decision,
        "reason": reason,
        "matched_rules": matched_rules,
        "elapsed_ms": elapsed_ms,
    }


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _dir_mtime_sig(directory: Path) -> tuple[tuple[str, int, int], ...]:
    if not directory.is_dir():
        return ()
    entries: list[tuple[str, int, int]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                    entries.append((entry.name, st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
    except OSError:
        return ()
    entries.sort()
    return tuple(entries)


class S0IpcDaemon:
    """Warm persistent JSON-lines IPC daemon server."""

    def __init__(
        self,
        *,
        repo_root: str | Path,
        ops_dir: str | Path | None = None,
        shifts_dir: str | Path | None = None,
        state_file: str | Path | None = None,
        endpoint: str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.ops_dir = Path(ops_dir).resolve() if ops_dir else (self.repo_root / ".ops")
        self.shifts_dir = Path(shifts_dir).resolve() if shifts_dir else None
        self.state_file = (
            Path(state_file).resolve()
            if state_file
            else (self.ops_dir / DEFAULT_STATE_FILENAME)
        )
        self.transport = "named_pipe" if os.name == "nt" else "unix_socket"
        self.endpoint = endpoint or default_endpoint(self.repo_root, self.ops_dir)
        self.nonce = secrets.token_hex(32)
        self.started_at = _utc_now_iso()
        self._start_monotonic = time.monotonic()
        self._requests_served = 0
        self._lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._k32 = _configure_kernel32() if os.name == "nt" else None
        self._uds_sock: socket.socket | None = None

        # Lightweight mtime-checked caches for <1ms warm reads.
        self._status_cache_sig: Any = None
        self._status_cache_data: dict[str, Any] | None = None
        self._dir_cache_sig: tuple[int, int] | None = None
        self._dir_cache_data: dict[str, Any] | None = None

    def _write_state_file(self) -> None:
        payload = {
            "pid": os.getpid(),
            "protocol_version": PROTOCOL_VERSION,
            "transport": self.transport,
            "endpoint": self.endpoint,
            "nonce": self.nonce,
            "repo_root": str(self.repo_root),
            "ops_dir": str(self.ops_dir),
            "shifts_dir": str(self.shifts_dir) if self.shifts_dir else None,
            "started_at": self.started_at,
        }
        _atomic_write_json(self.state_file, payload)

    def _cleanup_files(self) -> None:
        try:
            if self.state_file.is_file():
                self.state_file.unlink()
        except OSError:
            pass
        if os.name != "nt":
            try:
                sock_path = Path(self.endpoint)
                if sock_path.exists():
                    sock_path.unlink()
            except OSError:
                pass

    def _wake_listener(self) -> None:
        if os.name == "nt" and self._k32 is not None:
            handle = self._k32.CreateFileW(
                self.endpoint,
                GENERIC_READ | GENERIC_WRITE,
                0,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if handle not in (None, 0, INVALID_HANDLE_VALUE):
                self._k32.CloseHandle(handle)
        elif self._uds_sock is not None:
            try:
                wake = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                wake.settimeout(0.25)
                wake.connect(self.endpoint)
                wake.close()
            except OSError:
                pass

    def _handle_ping(self) -> dict[str, Any]:
        with self._lock:
            served = self._requests_served
        return {
            "ok": True,
            "pid": os.getpid(),
            "transport": self.transport,
            "endpoint": self.endpoint,
            "protocol_version": PROTOCOL_VERSION,
            "uptime_s": round(time.monotonic() - self._start_monotonic, 3),
            "requests_served": served,
        }

    def _status_cache_key(self, repo_root: Path, ops_dir: Path, shifts_dir: Path | None, include_telemetry: bool) -> Any:
        return (
            str(repo_root),
            str(ops_dir),
            str(shifts_dir) if shifts_dir else "",
            bool(include_telemetry),
            _stat_sig(ops_dir / "MISSION.json"),
            _stat_sig(ops_dir / "CURRENT.md"),
            _stat_sig(ops_dir / "bus_directory.json"),
            _dir_mtime_sig(shifts_dir or (ops_dir / "shifts")),
        )

    def _handle_status(self, params: dict[str, Any]) -> dict[str, Any]:
        repo_root = Path(params.get("repo_root") or self.repo_root)
        ops_dir = Path(params.get("ops_dir") or self.ops_dir)
        shifts_raw = params.get("shifts_dir")
        shifts_dir = Path(shifts_raw) if shifts_raw else self.shifts_dir
        include_telemetry = bool(params.get("include_telemetry", False))

        sig = self._status_cache_key(repo_root, ops_dir, shifts_dir, include_telemetry)
        with self._lock:
            if self._status_cache_data is not None and self._status_cache_sig == sig:
                return self._status_cache_data

        from fractalpus.status_reader import read_status

        data = read_status(
            repo_root=repo_root,
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            include_telemetry=include_telemetry,
        )
        with self._lock:
            self._status_cache_sig = sig
            self._status_cache_data = data
        return data

    def _invalidate_caches(self) -> None:
        with self._lock:
            self._status_cache_data = None
            self._status_cache_sig = None
            self._dir_cache_data = None
            self._dir_cache_sig = None

    def _handle_directory(self, params: dict[str, Any]) -> Any:
        action = str(params.get("action") or "load").strip().lower()
        ops_dir = Path(params.get("ops_dir") or self.ops_dir)
        dir_file = ops_dir / "bus_directory.json"

        from fractalpus.comms import directory as comms_dir

        if action == "load":
            sig = _stat_sig(dir_file)
            if ops_dir == self.ops_dir:
                with self._lock:
                    if self._dir_cache_data is not None and self._dir_cache_sig == sig:
                        return self._dir_cache_data
            data = comms_dir.load_directory(ops_dir=ops_dir)
            if ops_dir == self.ops_dir:
                with self._lock:
                    self._dir_cache_sig = _stat_sig(dir_file)
                    self._dir_cache_data = data
            return data

        if action == "resolve":
            address = str(params.get("address") or "").strip()
            if not address:
                raise ValueError("ERR_INVALID_PARAMS: directory resolve requires 'address'")
            shifts_raw = params.get("shifts_dirs")
            shifts_dirs = (
                [Path(s) for s in shifts_raw if str(s).strip()]
                if isinstance(shifts_raw, list)
                else ([self.shifts_dir] if self.shifts_dir else None)
            )
            return comms_dir.resolve_address(
                address,
                sender_cid=str(params.get("sender_cid") or ""),
                ops_dir=ops_dir,
                shifts_dirs=shifts_dirs,
            )

        if action == "register":
            key = str(params.get("logical_key") or params.get("key") or "").strip()
            cid = str(params.get("conversation_id") or params.get("cid") or "").strip()
            if not key or not cid:
                raise ValueError("ERR_INVALID_PARAMS: directory register requires 'logical_key' and 'conversation_id'")
            res = comms_dir.register_entry(
                logical_key=key,
                conversation_id=cid,
                ops_dir=ops_dir,
                metadata=params.get("metadata") if isinstance(params.get("metadata"), dict) else None,
            )
            self._invalidate_caches()
            return res

        if action == "unregister":
            key = str(params.get("logical_key") or params.get("key") or "").strip()
            if not key:
                raise ValueError("ERR_INVALID_PARAMS: directory unregister requires 'logical_key'")
            res = comms_dir.unregister_entry(logical_key=key, ops_dir=ops_dir)
            self._invalidate_caches()
            return res

        if action == "rebind":
            return self._handle_rebind(params)

        raise ValueError(f"ERR_INVALID_PARAMS: unsupported directory action {action!r}")

    def _handle_rebind(self, params: dict[str, Any]) -> dict[str, Any]:
        role_key = str(params.get("role_key") or "").strip()
        new_cid = str(params.get("new_cid") or "").strip()
        old_cid = str(params.get("old_cid") or "").strip()
        if not role_key or not new_cid:
            raise ValueError("ERR_INVALID_PARAMS: rebind requires 'role_key' and 'new_cid'")

        ops_dir = Path(params.get("ops_dir") or self.ops_dir)
        shifts_raw = params.get("shifts_dir")
        shifts_dir = Path(shifts_raw) if shifts_raw else self.shifts_dir

        from fractalpus.comms.directory import load_directory, rebind_logical_role

        errors: list[str] = []
        resolved_old = old_cid
        if not resolved_old:
            snap = load_directory(ops_dir=ops_dir)
            entry = (snap.get("entries") or {}).get(role_key)
            if isinstance(entry, dict):
                resolved_old = str(entry.get("conversation_id") or "").strip()

        rebind_logical_role(
            role_key=role_key,
            new_cid=new_cid,
            old_cid=resolved_old or None,
            ops_dir=ops_dir,
        )

        updated_cards = 0
        candidate_dirs: list[Path] = []
        if shifts_dir and shifts_dir.is_dir():
            candidate_dirs.append(shifts_dir)
        default_shifts = ops_dir / "shifts"
        if default_shifts.is_dir() and default_shifts not in candidate_dirs:
            candidate_dirs.append(default_shifts)

        for sdir in candidate_dirs:
            for card_path in sdir.glob("*.json"):
                if card_path.name.lower() in {"manifest.json", "index.json"}:
                    continue
                try:
                    raw = json.loads(card_path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue
                if not isinstance(raw, dict):
                    continue
                changed = False
                for field in ("conversation_id", "owner_cid", "cid"):
                    if raw.get(field) and (
                        (resolved_old and raw.get(field) == resolved_old)
                        or raw.get("logical_key") == role_key
                    ):
                        raw[field] = new_cid
                        changed = True
                if changed:
                    try:
                        _atomic_write_json(card_path, raw)
                        updated_cards += 1
                    except OSError as exc:
                        errors.append(f"{card_path.name}:{exc}")

        self._invalidate_caches()
        return {
            "ok": not errors,
            "role_key": role_key,
            "old_cid": resolved_old,
            "new_cid": new_cid,
            "updated_cards": updated_cards,
            "updated_directory_children": 0,
            "notified": 0,
            "spooled": 0,
            "errors": errors,
        }

    def _handle_send(self, params: dict[str, Any]) -> dict[str, Any]:
        target_cid = str(params.get("to_cid") or params.get("target_cid") or params.get("to") or "").strip()
        if not target_cid:
            raise ValueError("ERR_INVALID_PARAMS: send requires 'to_cid' (or 'to')")

        ops_dir = Path(params.get("ops_dir") or self.ops_dir)
        sender = str(params.get("from_cid") or params.get("sender") or "s0_ipc_daemon")
        raw_kind = str(params.get("kind") or "PROGRESS").strip().upper()
        body = params.get("body")
        payload = body if isinstance(body, dict) else {"message": str(body or "")}
        message = str(payload.get("message") or "")

        from fractalpus.comms.directory import spool_to_inbox
        from fractalpus.comms.envelope import CommsEnvelopeV1, EnvelopeKind

        try:
            kind: EnvelopeKind | str = EnvelopeKind(raw_kind)
        except ValueError:
            kind = EnvelopeKind.PROGRESS

        env = CommsEnvelopeV1(
            to=target_cid,
            kind=kind,
            message=message,
            sender_cid=sender,
            payload=payload,
        )
        errors: list[str] = []
        spooled: list[str] = []
        failed: list[str] = []
        try:
            spool_to_inbox(target_cid, env, ops_dir=ops_dir)
            spooled.append(target_cid)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            failed.append(target_cid)
            errors.append(str(exc))

        return {
            "ok": not failed,
            "sent": bool(spooled),
            "transport": "spool",
            "pushed_count": 0,
            "spooled_count": len(spooled),
            "failed_count": len(failed),
            "delivered": [],
            "spooled": spooled,
            "failed": failed,
            "errors": errors,
        }

    def process_request_line(self, line: bytes) -> tuple[bytes, bool]:
        """Process one JSON-lines request. Returns ``(response_bytes, should_shutdown)``."""
        req_id: Any = None
        op = ""
        try:
            req = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return self._encode_response(False, "", None, f"ERR_INVALID_JSON:{exc}", None), False

        if not isinstance(req, dict):
            return self._encode_response(False, "", None, "ERR_INVALID_JSON:expected_object", None), False

        op = str(req.get("op") or "").strip().lower()
        req_id = req.get("id")
        provided_nonce = req.get("nonce")
        if not isinstance(provided_nonce, str) or not hmac.compare_digest(provided_nonce, self.nonce):
            return self._encode_response(False, op, None, "ERR_UNAUTHORIZED:invalid_nonce", req_id), False

        params = req.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            return self._encode_response(False, op, None, "ERR_INVALID_PARAMS:expected_dict", req_id), False

        with self._lock:
            self._requests_served += 1

        try:
            if op in ("ping", "health"):
                return self._encode_response(True, op, self._handle_ping(), None, req_id), False
            if op == "status":
                return self._encode_response(True, op, self._handle_status(params), None, req_id), False
            if op == "directory":
                return self._encode_response(True, op, self._handle_directory(params), None, req_id), False
            if op == "rebind":
                return self._encode_response(True, op, self._handle_rebind(params), None, req_id), False
            if op == "send":
                return self._encode_response(True, op, self._handle_send(params), None, req_id), False
            if op == "hook_eval":
                return self._encode_response(True, op, evaluate_hook(params), None, req_id), False
            if op == "shutdown":
                self._shutdown_event.set()
                data = {"ok": True, "stopping": True, "pid": os.getpid()}
                return self._encode_response(True, op, data, None, req_id), True
            return self._encode_response(False, op, None, f"ERR_UNKNOWN_OP:{op}", req_id), False
        except ValueError as exc:
            return self._encode_response(False, op, None, str(exc), req_id), False
        except (OSError, TypeError, RuntimeError, KeyError, LookupError) as exc:
            return self._encode_response(False, op, None, f"ERR_INTERNAL:{type(exc).__name__}:{exc}", req_id), False

    @staticmethod
    def _encode_response(ok: bool, op: str, data: Any, error: str | None, req_id: Any) -> bytes:
        frame = {
            "ok": bool(ok),
            "op": op,
            "data": data,
            "error": error,
            "id": req_id,
        }
        return (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")

    def request_shutdown(self) -> None:
        self._shutdown_event.set()
        self._wake_listener()

    def _serve_windows(self) -> int:
        from ctypes import wintypes

        assert self._k32 is not None
        k32 = self._k32
        read_buf = ctypes.create_string_buffer(PIPE_BUFFER_SIZE)
        bytes_read = wintypes.DWORD(0)
        bytes_written = wintypes.DWORD(0)

        while not self._shutdown_event.is_set():
            pipe = k32.CreateNamedPipeW(
                self.endpoint,
                PIPE_ACCESS_DUPLEX,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES,
                PIPE_BUFFER_SIZE,
                PIPE_BUFFER_SIZE,
                0,
                None,
            )
            if pipe in (None, 0, INVALID_HANDLE_VALUE):
                if self._shutdown_event.is_set():
                    break
                time.sleep(0.05)
                continue

            try:
                connected = bool(k32.ConnectNamedPipe(pipe, None))
                if not connected and k32.GetLastError() != ERROR_PIPE_CONNECTED:
                    continue
                if self._shutdown_event.is_set():
                    break

                pending = bytearray()
                while not self._shutdown_event.is_set():
                    ok = bool(k32.ReadFile(pipe, read_buf, PIPE_BUFFER_SIZE, ctypes.byref(bytes_read), None))
                    if not ok or bytes_read.value == 0:
                        break
                    pending.extend(read_buf.raw[: bytes_read.value])
                    should_stop = False
                    while b"\n" in pending:
                        nl_idx = pending.index(b"\n")
                        line = bytes(pending[:nl_idx]).strip()
                        del pending[: nl_idx + 1]
                        if not line:
                            continue
                        resp_bytes, should_stop = self.process_request_line(line)
                        k32.WriteFile(pipe, resp_bytes, len(resp_bytes), ctypes.byref(bytes_written), None)
                        k32.FlushFileBuffers(pipe)
                        if should_stop:
                            break
                    if should_stop:
                        break
            finally:
                try:
                    k32.DisconnectNamedPipe(pipe)
                except OSError:
                    pass
                try:
                    k32.CloseHandle(pipe)
                except OSError:
                    pass
        return 0

    def _serve_posix(self) -> int:
        sock_path = Path(self.endpoint)
        try:
            if sock_path.exists():
                sock_path.unlink()
        except OSError:
            pass
        sock_path.parent.mkdir(parents=True, exist_ok=True)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._uds_sock = srv
        try:
            srv.bind(self.endpoint)
            os.chmod(self.endpoint, 0o600)
            srv.listen(64)
            srv.settimeout(0.5)
            while not self._shutdown_event.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self._shutdown_event.is_set():
                        break
                    continue
                with conn:
                    if self._shutdown_event.is_set():
                        break
                    pending = bytearray()
                    while not self._shutdown_event.is_set():
                        try:
                            chunk = conn.recv(PIPE_BUFFER_SIZE)
                        except OSError:
                            break
                        if not chunk:
                            break
                        pending.extend(chunk)
                        should_stop = False
                        while b"\n" in pending:
                            nl_idx = pending.index(b"\n")
                            line = bytes(pending[:nl_idx]).strip()
                            del pending[: nl_idx + 1]
                            if not line:
                                continue
                            resp_bytes, should_stop = self.process_request_line(line)
                            try:
                                conn.sendall(resp_bytes)
                            except OSError:
                                should_stop = True
                                break
                            if should_stop:
                                break
                        if should_stop:
                            break
        finally:
            try:
                srv.close()
            except OSError:
                pass
            self._uds_sock = None
        return 0

    def serve_forever(self) -> int:
        """Write state file and serve IPC requests until shutdown."""
        self._write_state_file()
        try:
            if os.name == "nt":
                return self._serve_windows()
            return self._serve_posix()
        finally:
            self._cleanup_files()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fractalpus S0 persistent IPC daemon")
    parser.add_argument("--repo-root", required=True, help="Repository root path")
    parser.add_argument("--ops-dir", default=None, help="Override .ops directory")
    parser.add_argument("--shifts-dir", default=None, help="Override shifts directory")
    parser.add_argument("--state-file", default=None, help="Override daemon state JSON path")
    parser.add_argument("--endpoint", default=None, help="Override Named Pipe or UDS endpoint")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    daemon = S0IpcDaemon(
        repo_root=args.repo_root,
        ops_dir=args.ops_dir,
        shifts_dir=args.shifts_dir,
        state_file=args.state_file,
        endpoint=args.endpoint,
    )

    def _on_signal(_signum: int, _frame: Any) -> None:
        daemon.request_shutdown()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (OSError, ValueError):
                pass

    return daemon.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
