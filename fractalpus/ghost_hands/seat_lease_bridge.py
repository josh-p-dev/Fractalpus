"""Thin Python bridge to the Pure-Blood S0 Multi-Seat Lease Broker.

Provides a persistent NDJSON ``--serve`` subprocess client guarded by a
``threading.Lock`` for sub-millisecond round-trips across ``seat_id``,
``hwnd``, and ``profile_dir`` leases, with a deterministic in-memory
Python fallback (``backend="python_fallback"``) when the compiled binary
is absent or ``force_fallback=True``.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "InputLeaseArbiterClient",
    "SeatFabricS0Client",
    "SeatLeaseBrokerClient",
    "acquire_input_lease",
    "acquire_seat_lease",
    "benchmark_broker",
    "broker_status",
    "check_seat_conflict",
    "discover_input_lease_arbiter_binary",
    "discover_seat_fabric_s0_binary",
    "discover_seat_lease_broker_binary",
    "expire_stale_leases",
    "list_active_leases",
    "ping_broker",
    "release_input_lease",
    "release_seat_lease",
    "renew_input_lease",
    "renew_seat_lease",
]

BACKEND_BLOOD_S0 = "blood_s0"
BACKEND_PYTHON_FALLBACK = "python_fallback"
DEFAULT_TTL_MS = 30_000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def discover_seat_fabric_s0_binary(repo_root: Path | None = None) -> Path | None:
    """Dynamically locate the compiled ``seat_fabric_s0`` Pure-Blood S0 binary.

    Checks ``fractalpus-native/seat_fabric_s0/{build/release,build/debug,build,target/release,target/debug}``
    and then ``PATH`` via ``shutil.which``. Never hardcodes machine-local paths.
    """
    root = repo_root if repo_root is not None else _repo_root()
    exe_names = ("seat_fabric_s0.exe", "seat_fabric_s0") if os.name == "nt" else ("seat_fabric_s0",)
    base = root / "fractalpus-native" / "seat_fabric_s0"
    search_dirs = (
        base / "build" / "release",
        base / "build" / "debug",
        base / "build",
        base / "target" / "release",
        base / "target" / "debug",
        base,
    )
    for directory in search_dirs:
        for exe in exe_names:
            candidate = directory / exe
            if candidate.is_file():
                return candidate
    for exe in exe_names:
        found = shutil.which(exe)
        if found:
            path = Path(found)
            if path.is_file():
                return path
    return None


def discover_seat_lease_broker_binary(repo_root: Path | None = None) -> Path | None:
    """Dynamically locate the compiled ``seat_lease_broker`` binary.

    Checks standard release/debug/package build output directories under the
    repository root and then ``PATH`` via ``shutil.which``. Falls back to
    ``discover_seat_fabric_s0_binary(root)`` if the legacy binary is absent.
    Never hardcodes machine-local usernames or absolute paths.
    """
    root = repo_root if repo_root is not None else _repo_root()
    exe_names = ("seat_lease_broker.exe", "seat_lease_broker") if os.name == "nt" else ("seat_lease_broker",)
    base = root / "native" / "seat_lease_broker"
    search_dirs = (
        base / "target" / "release",
        base / "target" / "debug",
        base / "target",
        base,
    )
    for directory in search_dirs:
        for exe in exe_names:
            candidate = directory / exe
            if candidate.is_file():
                return candidate
    for exe in exe_names:
        found = shutil.which(exe)
        if found:
            path = Path(found)
            if path.is_file():
                return path
    return discover_seat_fabric_s0_binary(root)


def discover_input_lease_arbiter_binary(repo_root: Path | None = None) -> Path | None:
    """Dynamically locate the compiled ``input_lease_arbiter`` binary.

    Checks ``fractalpus-native/input_lease_arbiter/target/{release,debug}``,
    ``fractalpus-native/target/{release,debug}``, and ``PATH`` for
    ``input_lease_arbiter`` or ``fractalpus-native``. Falls back to
    ``discover_seat_fabric_s0_binary(root)`` if absent. Never hardcodes
    machine-local usernames or absolute paths.
    """
    root = repo_root if repo_root is not None else _repo_root()
    if os.name == "nt":
        exe_names = (
            "input_lease_arbiter.exe",
            "input_lease_arbiter",
            "fractalpus-native.exe",
            "fractalpus-native",
        )
    else:
        exe_names = ("input_lease_arbiter", "fractalpus-native")
    native_root = root / "fractalpus-native"
    search_dirs = (
        native_root / "input_lease_arbiter" / "target" / "release",
        native_root / "input_lease_arbiter" / "target" / "debug",
        native_root / "target" / "release",
        native_root / "target" / "debug",
    )
    for directory in search_dirs:
        for exe in exe_names:
            candidate = directory / exe
            if candidate.is_file():
                return candidate
    for exe in exe_names:
        found = shutil.which(exe)
        if found:
            path = Path(found)
            if path.is_file():
                return path
    return discover_seat_fabric_s0_binary(root)


@dataclass(slots=True)
class _LeaseEntry:
    lease_token: str
    generation: int
    seat_id: str
    hwnd: str
    profile_dir: str
    agent_id: str
    acquired_at_ms: int
    expires_at_ms: int
    desktop_id: str = ""
    input_channel: str = ""
    clipboard_slot: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_token": self.lease_token,
            "generation": self.generation,
            "seat_id": self.seat_id,
            "hwnd": self.hwnd,
            "profile_dir": self.profile_dir,
            "desktop_id": self.desktop_id,
            "input_channel": self.input_channel,
            "clipboard_slot": self.clipboard_slot,
            "agent_id": self.agent_id,
            "acquired_at_ms": self.acquired_at_ms,
            "expires_at_ms": self.expires_at_ms,
        }


class _InMemoryLeaseBroker:
    """Deterministic in-memory parity implementation of the S0 lease protocol."""

    def __init__(self) -> None:
        self._leases: dict[str, _LeaseEntry] = {}
        self._seat_index: dict[str, str] = {}
        self._hwnd_index: dict[str, str] = {}
        self._profile_index: dict[str, str] = {}
        self._desktop_index: dict[str, str] = {}
        self._input_channel_index: dict[str, str] = {}
        self._clipboard_slot_index: dict[str, str] = {}
        self._generation: int = 0
        self._total_granted: int = 0
        self._total_conflicts: int = 0
        self._total_renewed: int = 0
        self._total_released: int = 0
        self._total_expired: int = 0

    def _remove_lease_indices(self, entry: _LeaseEntry) -> None:
        if entry.seat_id and self._seat_index.get(entry.seat_id) == entry.lease_token:
            del self._seat_index[entry.seat_id]
        if entry.hwnd and self._hwnd_index.get(entry.hwnd) == entry.lease_token:
            del self._hwnd_index[entry.hwnd]
        if entry.profile_dir and self._profile_index.get(entry.profile_dir) == entry.lease_token:
            del self._profile_index[entry.profile_dir]
        if entry.desktop_id and self._desktop_index.get(entry.desktop_id) == entry.lease_token:
            del self._desktop_index[entry.desktop_id]
        if (
            entry.input_channel
            and self._input_channel_index.get(entry.input_channel) == entry.lease_token
        ):
            del self._input_channel_index[entry.input_channel]
        if (
            entry.clipboard_slot
            and self._clipboard_slot_index.get(entry.clipboard_slot) == entry.lease_token
        ):
            del self._clipboard_slot_index[entry.clipboard_slot]

    def _purge_expired(self, now_ms: int) -> None:
        expired_tokens = [
            token for token, entry in self._leases.items() if entry.expires_at_ms <= now_ms
        ]
        for token in expired_tokens:
            entry = self._leases.pop(token)
            self._remove_lease_indices(entry)
            self._total_expired += 1

    def _conflict_response(
        self, kind: str, resource_id: str, holder: _LeaseEntry
    ) -> dict[str, Any]:
        self._total_conflicts += 1
        return {
            "ok": False,
            "status": "LEASE_CONFLICT",
            "conflict_resource_kind": kind,
            "conflict_resource_id": resource_id,
            "holder_agent_id": holder.agent_id,
            "expires_at_ms": holder.expires_at_ms,
            "generation": holder.generation,
        }

    def dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
        op = str(payload.get("op", ""))
        if op == "ping":
            return {"ok": True, "status": "PONG"}

        if op == "acquire_lease":
            agent_id = str(payload.get("agent_id", ""))
            seat_id = str(payload.get("seat_id", ""))
            hwnd = str(payload.get("hwnd", ""))
            profile_dir = str(payload.get("profile_dir", ""))
            desktop_id = str(payload.get("desktop_id", ""))
            input_channel = str(payload.get("input_channel", ""))
            clipboard_slot = str(payload.get("clipboard_slot", ""))
            ttl_ms = max(0, int(payload.get("ttl_ms", DEFAULT_TTL_MS)))
            now_ms = int(payload.get("now_ms", _now_ms()))

            if not any((seat_id, hwnd, profile_dir, desktop_id, input_channel, clipboard_slot)):
                return {
                    "ok": False,
                    "status": "INVALID_REQUEST",
                    "error": (
                        "at least one of seat_id, hwnd, profile_dir, desktop_id, "
                        "input_channel, or clipboard_slot must be non-empty"
                    ),
                }

            self._purge_expired(now_ms)

            # Atomic all-or-nothing conflict check across every requested resource.
            if seat_id and seat_id in self._seat_index:
                holder = self._leases[self._seat_index[seat_id]]
                return self._conflict_response("seat", seat_id, holder)
            if hwnd and hwnd in self._hwnd_index:
                holder = self._leases[self._hwnd_index[hwnd]]
                return self._conflict_response("hwnd", hwnd, holder)
            if profile_dir and profile_dir in self._profile_index:
                holder = self._leases[self._profile_index[profile_dir]]
                return self._conflict_response("profile", profile_dir, holder)
            if desktop_id and desktop_id in self._desktop_index:
                holder = self._leases[self._desktop_index[desktop_id]]
                return self._conflict_response("desktop", desktop_id, holder)
            if input_channel and input_channel in self._input_channel_index:
                holder = self._leases[self._input_channel_index[input_channel]]
                return self._conflict_response("input_channel", input_channel, holder)
            if clipboard_slot and clipboard_slot in self._clipboard_slot_index:
                holder = self._leases[self._clipboard_slot_index[clipboard_slot]]
                return self._conflict_response("clipboard_slot", clipboard_slot, holder)

            self._generation += 1
            self._total_granted += 1
            token = f"lease-{self._generation}-{uuid.uuid4().hex[:12]}"
            entry = _LeaseEntry(
                lease_token=token,
                generation=self._generation,
                seat_id=seat_id,
                hwnd=hwnd,
                profile_dir=profile_dir,
                desktop_id=desktop_id,
                input_channel=input_channel,
                clipboard_slot=clipboard_slot,
                agent_id=agent_id,
                acquired_at_ms=now_ms,
                expires_at_ms=now_ms + ttl_ms,
            )
            self._leases[token] = entry
            if seat_id:
                self._seat_index[seat_id] = token
            if hwnd:
                self._hwnd_index[hwnd] = token
            if profile_dir:
                self._profile_index[profile_dir] = token
            if desktop_id:
                self._desktop_index[desktop_id] = token
            if input_channel:
                self._input_channel_index[input_channel] = token
            if clipboard_slot:
                self._clipboard_slot_index[clipboard_slot] = token
            return {"ok": True, "status": "GRANTED", "lease": entry.to_dict()}

        if op == "renew_lease":
            lease_token = str(payload.get("lease_token", ""))
            agent_id = str(payload.get("agent_id", ""))
            ttl_ms = max(0, int(payload.get("ttl_ms", DEFAULT_TTL_MS)))
            now_ms = int(payload.get("now_ms", _now_ms()))

            entry = self._leases.get(lease_token)
            if entry is None:
                return {"ok": False, "status": "NOT_FOUND"}
            if entry.agent_id != agent_id:
                return {"ok": False, "status": "TOKEN_MISMATCH"}
            if entry.expires_at_ms <= now_ms:
                self._leases.pop(lease_token, None)
                self._remove_lease_indices(entry)
                self._total_expired += 1
                return {"ok": False, "status": "EXPIRED"}

            entry.expires_at_ms = now_ms + ttl_ms
            self._total_renewed += 1
            return {"ok": True, "status": "RENEWED", "lease": entry.to_dict()}

        if op == "release_lease":
            lease_token = str(payload.get("lease_token", ""))
            agent_id = str(payload.get("agent_id", ""))

            entry = self._leases.get(lease_token)
            if entry is None:
                return {"ok": False, "status": "NOT_FOUND"}
            if entry.agent_id != agent_id:
                return {"ok": False, "status": "TOKEN_MISMATCH"}

            del self._leases[lease_token]
            self._remove_lease_indices(entry)
            self._total_released += 1
            return {"ok": True, "status": "RELEASED", "lease_token": lease_token}

        if op == "list_leases":
            now_ms = int(payload.get("now_ms", _now_ms()))
            self._purge_expired(now_ms)
            leases = [entry.to_dict() for entry in self._leases.values()]
            return {
                "ok": True,
                "status": "OK",
                "active_count": len(leases),
                "leases": leases,
            }

        if op == "expire_stale_leases":
            now_ms = int(payload.get("now_ms", _now_ms()))
            before = len(self._leases)
            self._purge_expired(now_ms)
            expired_count = before - len(self._leases)
            return {
                "ok": True,
                "status": "OK",
                "expired_count": expired_count,
                "active_count": len(self._leases),
            }

        if op == "check_conflict":
            seat_id = str(payload.get("seat_id", ""))
            hwnd = str(payload.get("hwnd", ""))
            profile_dir = str(payload.get("profile_dir", ""))
            desktop_id = str(payload.get("desktop_id", ""))
            input_channel = str(payload.get("input_channel", ""))
            clipboard_slot = str(payload.get("clipboard_slot", ""))
            now_ms = int(payload.get("now_ms", _now_ms()))
            self._purge_expired(now_ms)

            for kind, res_id, index in (
                ("seat", seat_id, self._seat_index),
                ("hwnd", hwnd, self._hwnd_index),
                ("profile", profile_dir, self._profile_index),
                ("desktop", desktop_id, self._desktop_index),
                ("input_channel", input_channel, self._input_channel_index),
                ("clipboard_slot", clipboard_slot, self._clipboard_slot_index),
            ):
                if res_id and res_id in index:
                    holder = self._leases[index[res_id]]
                    return {
                        "ok": True,
                        "status": "CONFLICT",
                        "conflict": True,
                        "conflict_resource_kind": kind,
                        "conflict_resource_id": res_id,
                        "holder_agent_id": holder.agent_id,
                        "expires_at_ms": holder.expires_at_ms,
                        "generation": holder.generation,
                    }
            return {"ok": True, "status": "CLEAR", "conflict": False}

        if op == "status":
            now_ms = int(payload.get("now_ms", _now_ms()))
            self._purge_expired(now_ms)
            return {
                "ok": True,
                "status": "OK",
                "active_count": len(self._leases),
                "total_granted": self._total_granted,
                "total_conflicts": self._total_conflicts,
                "total_renewed": self._total_renewed,
                "total_released": self._total_released,
                "total_expired": self._total_expired,
            }

        return {"ok": False, "status": "UNKNOWN_OP", "op": op}


class SeatLeaseBrokerClient:
    """Thread-safe client for the Pure-Blood S0 Multi-Seat Lease Broker.

    Maintains a persistent ``--serve`` subprocess when the native binary is
    present and ``force_fallback`` is False. Falls back deterministically to an
    in-memory Python implementation when the native binary is unavailable.
    """

    def __init__(
        self,
        *,
        binary_path: str | Path | None = None,
        force_fallback: bool = False,
        repo_root: Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._force_fallback = force_fallback
        self._repo_root = repo_root
        self._configured_binary = Path(binary_path) if binary_path is not None else None
        self._resolved_binary: Path | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._fallback = _InMemoryLeaseBroker()
        self._active_backend: str = BACKEND_PYTHON_FALLBACK
        self._last_fallback_reason: str = ""

    @property
    def backend(self) -> str:
        """Return the active backend name (``blood_s0`` or ``python_fallback``)."""
        with self._lock:
            return self._effective_backend_locked()

    @property
    def binary_path(self) -> Path | None:
        with self._lock:
            return self._resolve_binary_locked()

    def _discover_binary(self) -> Path | None:
        return discover_seat_lease_broker_binary(self._repo_root)

    def _resolve_binary_locked(self) -> Path | None:
        if self._force_fallback:
            return None
        if self._configured_binary is not None:
            return self._configured_binary if self._configured_binary.is_file() else None
        if self._resolved_binary is not None and self._resolved_binary.is_file():
            return self._resolved_binary
        self._resolved_binary = self._discover_binary()
        return self._resolved_binary

    def _effective_backend_locked(self) -> str:
        if self._force_fallback:
            return BACKEND_PYTHON_FALLBACK
        if self._proc is not None and self._proc.poll() is None:
            return BACKEND_BLOOD_S0
        if self._resolve_binary_locked() is not None:
            return BACKEND_BLOOD_S0
        return BACKEND_PYTHON_FALLBACK

    def _ensure_process_locked(self) -> subprocess.Popen[str] | None:
        if self._force_fallback:
            self._last_fallback_reason = "force_fallback"
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_process_locked()
        binary = self._resolve_binary_locked()
        if binary is None:
            self._last_fallback_reason = "binary_not_found"
            return None
        try:
            proc = subprocess.Popen(
                [str(binary), "--serve"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
                **windows_silent_subprocess_kwargs(),
            )
        except OSError as exc:
            self._last_fallback_reason = f"spawn_failed:{exc}"
            return None
        self._proc = proc
        self._active_backend = BACKEND_BLOOD_S0
        self._last_fallback_reason = ""
        return proc

    def _close_process_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass

    def close(self) -> None:
        """Terminate the persistent native subprocess if running."""
        with self._lock:
            self._close_process_locked()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _send_locked(self, payload: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        backend = BACKEND_PYTHON_FALLBACK
        response: dict[str, Any] | None = None

        proc = self._ensure_process_locked()
        if proc is not None and proc.stdin is not None and proc.stdout is not None:
            try:
                wire = json.dumps(payload, separators=(",", ":"))
                proc.stdin.write(wire + "\n")
                proc.stdin.flush()
                raw_line = proc.stdout.readline()
                if raw_line:
                    parsed = json.loads(raw_line)
                    if isinstance(parsed, dict):
                        response = parsed
                        backend = BACKEND_BLOOD_S0
                    else:
                        self._last_fallback_reason = "invalid_native_response_type"
                        self._close_process_locked()
                else:
                    self._last_fallback_reason = "native_eof"
                    self._close_process_locked()
            except (OSError, ValueError) as exc:
                self._last_fallback_reason = f"native_io_error:{exc}"
                self._close_process_locked()

        if response is None:
            response = self._fallback.dispatch(payload)
            backend = BACKEND_PYTHON_FALLBACK
            self._active_backend = BACKEND_PYTHON_FALLBACK

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        result = dict(response)
        result.setdefault("ok", False)
        result.setdefault("status", "UNKNOWN")
        result["elapsed_ms"] = elapsed_ms
        result["backend"] = backend
        return result

    def acquire_lease(
        self,
        agent_id: str,
        seat_id: str = "",
        hwnd: str = "",
        profile_dir: str = "",
        ttl_ms: int = DEFAULT_TTL_MS,
        now_ms: int | None = None,
        *,
        desktop_id: str = "",
        input_channel: str = "",
        clipboard_slot: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "acquire_lease",
            "agent_id": agent_id,
            "seat_id": seat_id,
            "hwnd": hwnd,
            "profile_dir": profile_dir,
            "desktop_id": desktop_id,
            "input_channel": input_channel,
            "clipboard_slot": clipboard_slot,
            "ttl_ms": int(ttl_ms),
            "now_ms": int(_now_ms() if now_ms is None else now_ms),
        }
        with self._lock:
            return self._send_locked(payload)

    def release_lease(self, lease_token: str, agent_id: str) -> dict[str, Any]:
        payload = {
            "op": "release_lease",
            "lease_token": lease_token,
            "agent_id": agent_id,
        }
        with self._lock:
            return self._send_locked(payload)

    def renew_lease(
        self,
        lease_token: str,
        agent_id: str,
        ttl_ms: int = DEFAULT_TTL_MS,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        payload = {
            "op": "renew_lease",
            "lease_token": lease_token,
            "agent_id": agent_id,
            "ttl_ms": int(ttl_ms),
            "now_ms": int(_now_ms() if now_ms is None else now_ms),
        }
        with self._lock:
            return self._send_locked(payload)

    def list_leases(self, now_ms: int | None = None) -> dict[str, Any]:
        payload = {
            "op": "list_leases",
            "now_ms": int(_now_ms() if now_ms is None else now_ms),
        }
        with self._lock:
            return self._send_locked(payload)

    def expire_stale_leases(self, now_ms: int | None = None) -> dict[str, Any]:
        payload = {
            "op": "expire_stale_leases",
            "now_ms": int(_now_ms() if now_ms is None else now_ms),
        }
        with self._lock:
            return self._send_locked(payload)

    def check_conflict(
        self,
        seat_id: str = "",
        hwnd: str = "",
        profile_dir: str = "",
        now_ms: int | None = None,
        *,
        desktop_id: str = "",
        input_channel: str = "",
        clipboard_slot: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "check_conflict",
            "seat_id": seat_id,
            "hwnd": hwnd,
            "profile_dir": profile_dir,
            "desktop_id": desktop_id,
            "input_channel": input_channel,
            "clipboard_slot": clipboard_slot,
            "now_ms": int(_now_ms() if now_ms is None else now_ms),
        }
        with self._lock:
            return self._send_locked(payload)

    def status(self, now_ms: int | None = None) -> dict[str, Any]:
        payload = {
            "op": "status",
            "now_ms": int(_now_ms() if now_ms is None else now_ms),
        }
        with self._lock:
            return self._send_locked(payload)

    def ping(self) -> dict[str, Any]:
        with self._lock:
            return self._send_locked({"op": "ping"})


class InputLeaseArbiterClient(SeatLeaseBrokerClient):
    """Thread-safe client for the multi-seat input lease arbiter.

    Discovers ``input_lease_arbiter`` (or ``fractalpus-native``) under
    ``fractalpus-native/`` and ``PATH``, falling back deterministically to the
    in-memory Python parity broker when the native binary is absent.
    """

    def _discover_binary(self) -> Path | None:
        return discover_input_lease_arbiter_binary(self._repo_root)


class SeatFabricS0Client(SeatLeaseBrokerClient):
    """Thread-safe client targeting the Pure-Blood S0 ``seat_fabric_s0`` binary."""

    def _discover_binary(self) -> Path | None:
        return discover_seat_fabric_s0_binary(self._repo_root)


_DEFAULT_CLIENT_LOCK = threading.Lock()
_DEFAULT_CLIENT: SeatLeaseBrokerClient | None = None
_FALLBACK_CLIENT: SeatLeaseBrokerClient | None = None
_DEFAULT_ARBITER_CLIENT: InputLeaseArbiterClient | None = None
_FALLBACK_ARBITER_CLIENT: InputLeaseArbiterClient | None = None


def _get_default_client(*, force_fallback: bool = False) -> SeatLeaseBrokerClient:
    global _DEFAULT_CLIENT, _FALLBACK_CLIENT
    with _DEFAULT_CLIENT_LOCK:
        if force_fallback:
            if _FALLBACK_CLIENT is None:
                _FALLBACK_CLIENT = SeatLeaseBrokerClient(force_fallback=True)
            return _FALLBACK_CLIENT
        if _DEFAULT_CLIENT is None:
            _DEFAULT_CLIENT = SeatLeaseBrokerClient()
        return _DEFAULT_CLIENT


def _get_default_arbiter_client(*, force_fallback: bool = False) -> InputLeaseArbiterClient:
    global _DEFAULT_ARBITER_CLIENT, _FALLBACK_ARBITER_CLIENT
    with _DEFAULT_CLIENT_LOCK:
        if force_fallback:
            if _FALLBACK_ARBITER_CLIENT is None:
                _FALLBACK_ARBITER_CLIENT = InputLeaseArbiterClient(force_fallback=True)
            return _FALLBACK_ARBITER_CLIENT
        if _DEFAULT_ARBITER_CLIENT is None:
            _DEFAULT_ARBITER_CLIENT = InputLeaseArbiterClient()
        return _DEFAULT_ARBITER_CLIENT


def _shutdown_default_clients() -> None:
    global _DEFAULT_CLIENT, _FALLBACK_CLIENT, _DEFAULT_ARBITER_CLIENT, _FALLBACK_ARBITER_CLIENT
    with _DEFAULT_CLIENT_LOCK:
        if _DEFAULT_CLIENT is not None:
            _DEFAULT_CLIENT.close()
            _DEFAULT_CLIENT = None
        if _FALLBACK_CLIENT is not None:
            _FALLBACK_CLIENT.close()
            _FALLBACK_CLIENT = None
        if _DEFAULT_ARBITER_CLIENT is not None:
            _DEFAULT_ARBITER_CLIENT.close()
            _DEFAULT_ARBITER_CLIENT = None
        if _FALLBACK_ARBITER_CLIENT is not None:
            _FALLBACK_ARBITER_CLIENT.close()
            _FALLBACK_ARBITER_CLIENT = None


atexit.register(_shutdown_default_clients)


def acquire_seat_lease(
    agent_id: str,
    seat_id: str = "",
    hwnd: str = "",
    profile_dir: str = "",
    ttl_ms: int = DEFAULT_TTL_MS,
    now_ms: int | None = None,
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = client if client is not None else _get_default_client(force_fallback=force_fallback)
    return target.acquire_lease(
        agent_id=agent_id,
        seat_id=seat_id,
        hwnd=hwnd,
        profile_dir=profile_dir,
        ttl_ms=ttl_ms,
        now_ms=now_ms,
    )


def release_seat_lease(
    lease_token: str,
    agent_id: str,
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = client if client is not None else _get_default_client(force_fallback=force_fallback)
    return target.release_lease(lease_token=lease_token, agent_id=agent_id)


def renew_seat_lease(
    lease_token: str,
    agent_id: str,
    ttl_ms: int = DEFAULT_TTL_MS,
    now_ms: int | None = None,
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = client if client is not None else _get_default_client(force_fallback=force_fallback)
    return target.renew_lease(
        lease_token=lease_token,
        agent_id=agent_id,
        ttl_ms=ttl_ms,
        now_ms=now_ms,
    )


def list_active_leases(
    now_ms: int | None = None,
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = client if client is not None else _get_default_client(force_fallback=force_fallback)
    return target.list_leases(now_ms=now_ms)


def expire_stale_leases(
    now_ms: int | None = None,
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = client if client is not None else _get_default_client(force_fallback=force_fallback)
    return target.expire_stale_leases(now_ms=now_ms)


def check_seat_conflict(
    seat_id: str = "",
    hwnd: str = "",
    profile_dir: str = "",
    now_ms: int | None = None,
    *,
    desktop_id: str = "",
    input_channel: str = "",
    clipboard_slot: str = "",
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = client if client is not None else _get_default_client(force_fallback=force_fallback)
    return target.check_conflict(
        seat_id=seat_id,
        hwnd=hwnd,
        profile_dir=profile_dir,
        desktop_id=desktop_id,
        input_channel=input_channel,
        clipboard_slot=clipboard_slot,
        now_ms=now_ms,
    )


def broker_status(
    now_ms: int | None = None,
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = client if client is not None else _get_default_client(force_fallback=force_fallback)
    return target.status(now_ms=now_ms)


def acquire_input_lease(
    agent_id: str,
    seat_id: str = "",
    hwnd: str = "",
    profile_dir: str = "",
    *,
    desktop_id: str = "",
    input_channel: str = "",
    clipboard_slot: str = "",
    ttl_ms: int = DEFAULT_TTL_MS,
    now_ms: int | None = None,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = (
        client
        if client is not None
        else _get_default_arbiter_client(force_fallback=force_fallback)
    )
    return target.acquire_lease(
        agent_id=agent_id,
        seat_id=seat_id,
        hwnd=hwnd,
        profile_dir=profile_dir,
        desktop_id=desktop_id,
        input_channel=input_channel,
        clipboard_slot=clipboard_slot,
        ttl_ms=ttl_ms,
        now_ms=now_ms,
    )


def release_input_lease(
    lease_token: str,
    agent_id: str,
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = (
        client
        if client is not None
        else _get_default_arbiter_client(force_fallback=force_fallback)
    )
    return target.release_lease(lease_token=lease_token, agent_id=agent_id)


def renew_input_lease(
    lease_token: str,
    agent_id: str,
    ttl_ms: int = DEFAULT_TTL_MS,
    now_ms: int | None = None,
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = (
        client
        if client is not None
        else _get_default_arbiter_client(force_fallback=force_fallback)
    )
    return target.renew_lease(
        lease_token=lease_token,
        agent_id=agent_id,
        ttl_ms=ttl_ms,
        now_ms=now_ms,
    )


def ping_broker(
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    target = client if client is not None else _get_default_client(force_fallback=force_fallback)
    return target.ping()


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


def benchmark_broker(
    iterations: int = 200,
    *,
    client: SeatLeaseBrokerClient | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    """Measure real round-trip latency across acquire/renew/release cycles."""
    count = max(1, int(iterations))
    owns_client = client is None
    target = client if client is not None else SeatLeaseBrokerClient(force_fallback=force_fallback)
    try:
        # Warm up persistent subprocess before measuring steady-state latency.
        warm = target.ping()
        latencies_ms: list[float] = []
        backend = str(warm.get("backend", BACKEND_PYTHON_FALLBACK))
        started_all = time.perf_counter()
        base_now = _now_ms()
        for i in range(count):
            t0 = time.perf_counter()
            acq = target.acquire_lease(
                agent_id="bench-agent",
                seat_id=f"bench-seat-{i}",
                hwnd=f"0x{i + 1:x}",
                profile_dir=f"/tmp/bench-profile-{i}",
                ttl_ms=30_000,
                now_ms=base_now + i,
            )
            if not acq.get("ok"):
                return {
                    "ok": False,
                    "status": "BENCHMARK_FAILED",
                    "backend": acq.get("backend", backend),
                    "iteration": i,
                    "error": acq,
                }
            token = acq["lease"]["lease_token"]
            ren = target.renew_lease(
                lease_token=token,
                agent_id="bench-agent",
                ttl_ms=30_000,
                now_ms=base_now + i + 1,
            )
            rel = target.release_lease(lease_token=token, agent_id="bench-agent")
            if not ren.get("ok") or not rel.get("ok"):
                return {
                    "ok": False,
                    "status": "BENCHMARK_FAILED",
                    "backend": rel.get("backend", backend),
                    "iteration": i,
                    "renew": ren,
                    "release": rel,
                }
            cycle_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(cycle_ms / 3.0)
            backend = str(rel.get("backend", backend))

        total_ms = (time.perf_counter() - started_all) * 1000.0
        ops = count * 3
        return {
            "ok": True,
            "status": "OK",
            "backend": backend,
            "iterations": count,
            "total_ops": ops,
            "total_ms": total_ms,
            "elapsed_ms": total_ms,
            "p50_ms": _percentile(latencies_ms, 50.0),
            "p95_ms": _percentile(latencies_ms, 95.0),
            "p99_ms": _percentile(latencies_ms, 99.0),
            "ops_per_sec": (ops / (total_ms / 1000.0)) if total_ms > 0 else 0.0,
        }
    finally:
        if owns_client:
            target.close()
