"""Zero-dependency persistent TCP loopback client for the ``daemon`` daemon.

Matches the line-delimited wire protocol in
``crates/fractalpus-ghost-hands/src/bin/ghost_handsd.rs``:

- ``PING``     -> ``PONG``
- ``STATUS``   -> ``OK rev=<u64> surfaces=<usize> disjoint_ops=<u64> object_ops=<u64> requests=<u64>``
- ``SNAPSHOT`` -> ``OK rev=<u64> tile_size=<u32> dirty=<usize> surfaces=<usize>``
- ``ROUTER_STATUS`` -> ``OK policy=deny post_message_ops=<u64> uia_invoke_ops=<u64> bm_click_ops=<u64> wm_char_ops=<u64> last_surface=<u64>``
- ``ROUTE_ACTION <surface_id> <action> [opt_in]`` -> ``OK channel=<post_message_w|uia_invoke_pattern> surface=<u64> action=<action> fallback=<0|1>``
- ``POST_MESSAGE <surface_id> BM_CLICK`` -> ``OK channel=post_message_w surface=<u64> msg=BM_CLICK code=245 fallback=0``
- ``POST_MESSAGE <surface_id> WM_CHAR <char_code>`` -> ``OK channel=post_message_w surface=<u64> msg=WM_CHAR code=258 char_code=<u32> fallback=0``
- ``SHUTDOWN`` -> ``OK BYE``
- unknown      -> ``ERR UNKNOWN_CMD``
"""

from __future__ import annotations

import atexit
import base64
import ipaddress
import json
import mmap
import os
import queue
import re
import socket
import struct
import sys
import threading
import time
from typing import Any, BinaryIO, Dict, Optional, Sequence, TextIO

from fractalpus.ghost_hands.errors import GhostHandsError

DAEMON_RPC_VERSION = 1
JSONL_PROTOCOL_VERSION = "1.0"

# Wave 12A compact binary input_batch (GHIB) framing matching shm_ipc.rs.
INPUT_BATCH_MAGIC = b"GHIB"
INPUT_BATCH_VERSION = 1
TAG_POST_MESSAGE = 1
TAG_MOVE = 2
TAG_CLICK = 3
TAG_KEY = 4
TAG_SCROLL = 5
TAG_UIA_INVOKE = 6

# Shared-memory SPSC ring header size: [write_pos: u32, read_pos: u32, capacity: u32, reserved: u32].
SHM_HEADER_SIZE = 16

_STRUCT_HEADER = struct.Struct("<BH")
_STRUCT_POST_MESSAGE = struct.Struct("<BQIQq")
_STRUCT_MOVE = struct.Struct("<BQii")
_STRUCT_CLICK = struct.Struct("<BQiiB")
_STRUCT_KEY = struct.Struct("<BQHB")
_STRUCT_SCROLL = struct.Struct("<BQiiii")
_STRUCT_UIA_INVOKE = struct.Struct("<BQQ")
_STRUCT_RING_HEADER = struct.Struct("<IIII")
_STRUCT_FRAME_LEN = struct.Struct("<I")

_EFFECT_QUEUE: "queue.SimpleQueue[tuple[str, Any]]" = queue.SimpleQueue()
_EFFECT_THREAD_LOCK = threading.Lock()
_EFFECT_THREAD: Optional[threading.Thread] = None
_EFFECT_BATCH_LIMIT = 64

_USER_HOME_TOKEN = "<USER_HOME>"
_USER_PATH_PATTERNS = (
    re.compile(r"""[A-Za-z]:\\Users\\[^\\/:*?"<>|\s'"]+""", re.IGNORECASE),
    re.compile(r"""[A-Za-z]:/Users/[^\\/:*?"<>|\s'"]+""", re.IGNORECASE),
    re.compile(r"""(?<![A-Za-z0-9_.-])/Users/[^/\s'"]+"""),
    re.compile(r"""(?<![A-Za-z0-9_.-])/home/[^/\s'"]+"""),
    re.compile(r"%USERPROFILE%", re.IGNORECASE),
)


def _redact_user_paths(text: str) -> str:
    """Redact user home directory paths and env tokens from error messages."""
    redacted = text if isinstance(text, str) else str(text)
    candidates: list[str] = []
    for raw in (os.environ.get("USERPROFILE"), os.path.expanduser("~")):
        if not raw or raw == "~":
            continue
        variants = (raw, raw.replace("\\", "/"), raw.replace("/", "\\"))
        for variant in variants:
            if variant and variant not in candidates:
                candidates.append(variant)
    for candidate in sorted(candidates, key=len, reverse=True):
        redacted = re.sub(re.escape(candidate), _USER_HOME_TOKEN, redacted, flags=re.IGNORECASE)
    for pattern in _USER_PATH_PATTERNS:
        redacted = pattern.sub(_USER_HOME_TOKEN, redacted)
    redacted = redacted.replace("~/", f"{_USER_HOME_TOKEN}/").replace("~\\", f"{_USER_HOME_TOKEN}\\")
    return redacted


def _is_loopback_host(host: str) -> bool:
    """Return ``True`` if ``host`` refers strictly to a loopback address."""
    if not isinstance(host, str):
        return False
    cleaned = host.strip()
    if not cleaned:
        return False
    if cleaned.lower() == "localhost":
        return True
    candidate = cleaned[1:-1] if cleaned.startswith("[") and cleaned.endswith("]") else cleaned
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    return addr.is_loopback


def _write_effect_batch(items: list[dict[str, Any]]) -> int:
    """Drain a batch of decision-effect payloads to ``octopus_ledger``."""
    if not items:
        return 0
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return 0
    written = 0
    for item in items:
        try:
            record_organ_activation(
                item["organ_id"],
                phase=item["phase"],
                invoked=True,
                effective=item["effective"],
                provenance=item["provenance"],
                decision_contract=item["contract"],
                decision_effect=item["effect"],
                detail=item["detail"],
                ops_dir=item["ops_dir"],
            )
            written += 1
        except Exception:
            pass
    return written


def _effect_writer_loop() -> None:
    """Background daemon loop that batches queued decision-effect writes."""
    while True:
        kind, payload = _EFFECT_QUEUE.get()
        if kind == "flush":
            done_event, count_box = payload
            done_event.set()
            continue
        batch: list[dict[str, Any]] = [payload]
        flushes: list[tuple[threading.Event, list[int]]] = []
        while len(batch) < _EFFECT_BATCH_LIMIT:
            try:
                next_kind, next_payload = _EFFECT_QUEUE.get_nowait()
            except queue.Empty:
                break
            if next_kind == "flush":
                flushes.append(next_payload)
                break
            batch.append(next_payload)
        written = _write_effect_batch(batch)
        for done_event, count_box in flushes:
            count_box[0] = written
            done_event.set()


def _ensure_effect_writer_started() -> None:
    """Lazily start the background daemon writer thread."""
    global _EFFECT_THREAD
    thread = _EFFECT_THREAD
    if thread is not None and thread.is_alive():
        return
    with _EFFECT_THREAD_LOCK:
        if _EFFECT_THREAD is None or not _EFFECT_THREAD.is_alive():
            _EFFECT_THREAD = threading.Thread(
                target=_effect_writer_loop,
                name="daemon-decision-effect-writer",
                daemon=True,
            )
            _EFFECT_THREAD.start()


def flush_decision_effects(timeout: float = 2.0) -> int:
    """Flush queued decision-effect events and return the number drained."""
    thread = _EFFECT_THREAD
    if thread is None or not thread.is_alive():
        if _EFFECT_QUEUE.empty():
            return 0
        _ensure_effect_writer_started()
    done_event = threading.Event()
    count_box = [0]
    _EFFECT_QUEUE.put(("flush", (done_event, count_box)))
    done_event.wait(timeout=max(0.0, timeout))
    return count_box[0]


atexit.register(flush_decision_effects)


def _emit_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: Any = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    organ_id = "fractalpus.ghost_hands.daemon_client"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    payload = {
        "organ_id": organ_id,
        "phase": f"ghost_hands:{action}",
        "effective": bool(effective),
        "provenance": provenance,
        "contract": contract,
        "effect": effect,
        "detail": {"action": action, **(detail or {})},
        "ops_dir": eff_ops,
    }
    try:
        _ensure_effect_writer_started()
        _EFFECT_QUEUE.put(("event", payload))
        return {"queued": True}
    except Exception:
        return None


def encode_input_batch(records: Sequence[dict[str, Any]]) -> bytes:
    """Encode input records using Wave 12A compact binary ``GHIB`` framing.

    Matches ``crates/fractalpus-ghost-hands/src/bin/ghost_handsd_cells/shm_ipc.rs``
    byte-for-byte (little-endian).
    """
    if len(records) > 0xFFFF:
        raise ValueError("input_batch record count exceeds u16::MAX")
    out = bytearray()
    out.extend(INPUT_BATCH_MAGIC)
    out.extend(_STRUCT_HEADER.pack(INPUT_BATCH_VERSION, len(records)))
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            raise ValueError(f"input_batch record[{idx}] must be a dict, got {type(rec).__name__}")
        rec_type = rec.get("type") or rec.get("kind")
        if rec_type == "post_message":
            out.extend(
                _STRUCT_POST_MESSAGE.pack(
                    TAG_POST_MESSAGE,
                    int(rec["hwnd"]),
                    int(rec["msg"]),
                    int(rec.get("wparam", 0)),
                    int(rec.get("lparam", 0)),
                )
            )
        elif rec_type == "move":
            out.extend(
                _STRUCT_MOVE.pack(
                    TAG_MOVE,
                    int(rec["hwnd"]),
                    int(rec["x"]),
                    int(rec["y"]),
                )
            )
        elif rec_type == "click":
            out.extend(
                _STRUCT_CLICK.pack(
                    TAG_CLICK,
                    int(rec["hwnd"]),
                    int(rec["x"]),
                    int(rec["y"]),
                    int(rec.get("button", 0)),
                )
            )
        elif rec_type == "key":
            out.extend(
                _STRUCT_KEY.pack(
                    TAG_KEY,
                    int(rec["hwnd"]),
                    int(rec["vk"]),
                    int(rec.get("flags", 0)),
                )
            )
        elif rec_type == "scroll":
            out.extend(
                _STRUCT_SCROLL.pack(
                    TAG_SCROLL,
                    int(rec["hwnd"]),
                    int(rec["x"]),
                    int(rec["y"]),
                    int(rec.get("delta_x", 0)),
                    int(rec.get("delta_y", 0)),
                )
            )
        elif rec_type == "uia_invoke":
            out.extend(
                _STRUCT_UIA_INVOKE.pack(
                    TAG_UIA_INVOKE,
                    int(rec["hwnd"]),
                    int(rec["action_hash"]),
                )
            )
        else:
            raise ValueError(f"unsupported input_batch record type: {rec_type!r}")
    return bytes(out)


def decode_input_batch(buf: bytes) -> list[dict[str, Any]]:
    """Decode a compact binary ``GHIB`` input batch frame into record dicts."""
    if len(buf) < 7:
        raise ValueError("input_batch buffer too short")
    if buf[:4] != INPUT_BATCH_MAGIC:
        raise ValueError("input_batch invalid magic")
    version, count = _STRUCT_HEADER.unpack_from(buf, 4)
    if version != INPUT_BATCH_VERSION:
        raise ValueError(f"input_batch unsupported version: {version}")

    cursor = 7
    records: list[dict[str, Any]] = []
    buf_len = len(buf)
    for _ in range(count):
        if cursor >= buf_len:
            raise ValueError("input_batch truncated payload")
        tag = buf[cursor]
        if tag == TAG_POST_MESSAGE:
            end = cursor + _STRUCT_POST_MESSAGE.size
            if end > buf_len:
                raise ValueError("input_batch truncated payload")
            _, hwnd, msg, wparam, lparam = _STRUCT_POST_MESSAGE.unpack_from(buf, cursor)
            records.append(
                {
                    "type": "post_message",
                    "hwnd": hwnd,
                    "msg": msg,
                    "wparam": wparam,
                    "lparam": lparam,
                }
            )
            cursor = end
        elif tag == TAG_MOVE:
            end = cursor + _STRUCT_MOVE.size
            if end > buf_len:
                raise ValueError("input_batch truncated payload")
            _, hwnd, x, y = _STRUCT_MOVE.unpack_from(buf, cursor)
            records.append({"type": "move", "hwnd": hwnd, "x": x, "y": y})
            cursor = end
        elif tag == TAG_CLICK:
            end = cursor + _STRUCT_CLICK.size
            if end > buf_len:
                raise ValueError("input_batch truncated payload")
            _, hwnd, x, y, button = _STRUCT_CLICK.unpack_from(buf, cursor)
            records.append({"type": "click", "hwnd": hwnd, "x": x, "y": y, "button": button})
            cursor = end
        elif tag == TAG_KEY:
            end = cursor + _STRUCT_KEY.size
            if end > buf_len:
                raise ValueError("input_batch truncated payload")
            _, hwnd, vk, flags = _STRUCT_KEY.unpack_from(buf, cursor)
            records.append({"type": "key", "hwnd": hwnd, "vk": vk, "flags": flags})
            cursor = end
        elif tag == TAG_SCROLL:
            end = cursor + _STRUCT_SCROLL.size
            if end > buf_len:
                raise ValueError("input_batch truncated payload")
            _, hwnd, x, y, delta_x, delta_y = _STRUCT_SCROLL.unpack_from(buf, cursor)
            records.append(
                {
                    "type": "scroll",
                    "hwnd": hwnd,
                    "x": x,
                    "y": y,
                    "delta_x": delta_x,
                    "delta_y": delta_y,
                }
            )
            cursor = end
        elif tag == TAG_UIA_INVOKE:
            end = cursor + _STRUCT_UIA_INVOKE.size
            if end > buf_len:
                raise ValueError("input_batch truncated payload")
            _, hwnd, action_hash = _STRUCT_UIA_INVOKE.unpack_from(buf, cursor)
            records.append({"type": "uia_invoke", "hwnd": hwnd, "action_hash": action_hash})
            cursor = end
        else:
            raise ValueError(f"input_batch unknown record tag: {tag}")

    if cursor != buf_len:
        raise ValueError("input_batch trailing bytes")
    return records


class ShmRingReader:
    """Zero-base64 Windows shared-memory SPSC ring buffer reader.

    Matches the 16-byte ``RingHeader`` layout and wrap-around semantics of
    ``crates/fractalpus-ghost-hands/src/bin/ghost_handsd_cells/shm_ipc.rs``.
    """

    def __init__(self, name: str, capacity: int) -> None:
        if sys.platform != "win32":
            raise OSError(f"ShmRingReader is supported only on Windows, got {sys.platform!r}")
        if capacity < 8 or capacity > 0xFFFFFFFF:
            raise ValueError("ring buffer capacity must be in 8..=u32::MAX")
        self.name = name
        self._mm: Optional[mmap.mmap] = mmap.mmap(
            -1,
            SHM_HEADER_SIZE + capacity,
            tagname=name,
        )
        _, _, mapped_cap, _ = _STRUCT_RING_HEADER.unpack_from(self._mm, 0)
        if mapped_cap == 0 or mapped_cap > capacity:
            self.close()
            raise ValueError("shared memory ring capacity mismatch")
        self._capacity = mapped_cap

    @property
    def capacity(self) -> int:
        """Return the ring buffer data capacity in bytes."""
        return self._capacity

    def try_read(self) -> bytes | None:
        """Pop the next framed payload if available, or return ``None``."""
        mm = self._mm
        if mm is None:
            raise ValueError("ShmRingReader is closed")
        cap = self._capacity
        write_pos, read_pos, _, _ = _STRUCT_RING_HEADER.unpack_from(mm, 0)
        used = (write_pos + cap - read_pos) % cap
        if used < 4:
            return None

        cursor = read_pos
        if cursor + 4 <= cap:
            (frame_len,) = _STRUCT_FRAME_LEN.unpack_from(mm, SHM_HEADER_SIZE + cursor)
            cursor = (cursor + 4) % cap
        else:
            first = cap - cursor
            len_bytes = (
                mm[SHM_HEADER_SIZE + cursor : SHM_HEADER_SIZE + cap]
                + mm[SHM_HEADER_SIZE : SHM_HEADER_SIZE + (4 - first)]
            )
            (frame_len,) = _STRUCT_FRAME_LEN.unpack(len_bytes)
            cursor = 4 - first

        if 4 + frame_len > used:
            raise ValueError("corrupted ring buffer frame length")

        first = min(cap - cursor, frame_len)
        start = SHM_HEADER_SIZE + cursor
        if first == frame_len:
            data = bytes(mm[start : start + first])
            cursor += first
            if cursor == cap:
                cursor = 0
        else:
            rem = frame_len - first
            data = bytes(mm[start : start + first]) + bytes(
                mm[SHM_HEADER_SIZE : SHM_HEADER_SIZE + rem]
            )
            cursor = rem

        struct.pack_into("<I", mm, 4, cursor)
        return data

    def close(self) -> None:
        """Close the underlying shared-memory mapping."""
        mm = self._mm
        self._mm = None
        if mm is not None:
            mm.close()

    def __enter__(self) -> "ShmRingReader":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


class DaemonError(GhostHandsError):
    """Raised on ``daemon`` protocol errors, unexpected replies, or EOF."""


def _parse_ok_kv(reply: str, command: str) -> Dict[str, int]:
    if not reply.startswith("OK"):
        raise DaemonError(_redact_user_paths(f"unexpected {command} reply: {reply!r}"))
    parts = reply.split()
    if parts[0] != "OK":
        raise DaemonError(_redact_user_paths(f"unexpected {command} reply: {reply!r}"))
    result: Dict[str, int] = {}
    for token in parts[1:]:
        if "=" not in token:
            raise DaemonError(
                _redact_user_paths(f"malformed {command} token {token!r} in reply: {reply!r}")
            )
        key, raw_val = token.split("=", 1)
        try:
            result[key] = int(raw_val)
        except ValueError as exc:
            raise DaemonError(
                _redact_user_paths(
                    f"non-integer value for {key!r} in {command} reply: {reply!r}"
                )
            ) from exc
    return result


def _parse_ok_kv_str(reply: str, command: str) -> Dict[str, str]:
    if not reply.startswith("OK"):
        raise DaemonError(_redact_user_paths(f"unexpected {command} reply: {reply!r}"))
    parts = reply.split()
    if parts[0] != "OK":
        raise DaemonError(_redact_user_paths(f"unexpected {command} reply: {reply!r}"))
    result: Dict[str, str] = {}
    for token in parts[1:]:
        if "=" not in token:
            raise DaemonError(
                _redact_user_paths(f"malformed {command} token {token!r} in reply: {reply!r}")
            )
        key, val = token.split("=", 1)
        result[key] = val
    return result


class DaemonClient:
    """Persistent TCP or Windows Named Pipe client for ``daemon``."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        timeout: float = 5.0,
        pipe_path: Optional[str] = None,
    ) -> None:
        if pipe_path is None and not _is_loopback_host(host):
            raise DaemonError(
                _redact_user_paths(
                    f"refusing non-loopback TCP host {host!r}; daemon requires loopback or Windows named pipe"
                )
            )
        self.host = host
        self.port = port
        self.timeout = timeout
        self.pipe_path = pipe_path
        self._sock: Optional[socket.socket] = None
        self._reader: Optional[TextIO] = None
        self._pipe: Optional[BinaryIO] = None
        self._pipe_buf: bytearray = bytearray()
        self._next_request_id: int = 1

    @property
    def transport(self) -> str:
        """Return ``"pipe"`` when using a Windows named pipe, else ``"tcp"``."""
        return "pipe" if self.pipe_path is not None else "tcp"

    @property
    def connected(self) -> bool:
        """Return ``True`` when a socket or named pipe is currently open."""
        return self._sock is not None or self._pipe is not None

    def connect(self) -> "DaemonClient":
        """Open the persistent TCP or Windows Named Pipe connection if not already connected."""
        if self.connected:
            return self
        transport = self.transport
        try:
            if self.pipe_path is not None:
                if sys.platform != "win32":
                    raise DaemonError(
                        _redact_user_paths(
                            f"Windows named pipe transport is unsupported on {sys.platform!r}: "
                            f"{self.pipe_path!r}"
                        )
                    )
                deadline = time.monotonic() + max(0.0, self.timeout)
                backoff = 0.005
                last_exc: Optional[OSError] = None
                pipe: Optional[BinaryIO] = None
                while True:
                    try:
                        pipe = open(self.pipe_path, "r+b", buffering=0)
                        break
                    except (FileNotFoundError, PermissionError, OSError) as exc:
                        winerr = getattr(exc, "winerror", None)
                        is_transient = isinstance(exc, (FileNotFoundError, PermissionError)) or winerr in (
                            2,
                            231,
                        )
                        now = time.monotonic()
                        if not is_transient or now >= deadline:
                            last_exc = exc
                            break
                        time.sleep(min(backoff, max(0.0, deadline - now)))
                        backoff = min(backoff * 1.5, 0.05)
                if pipe is None:
                    raise DaemonError(
                        _redact_user_paths(
                            f"failed to open named pipe {self.pipe_path!r}: {last_exc}"
                        )
                    ) from last_exc
                self._pipe = pipe
            else:
                if not _is_loopback_host(self.host):
                    raise DaemonError(
                        _redact_user_paths(
                            f"refusing non-loopback TCP host {self.host!r}; daemon requires loopback or Windows named pipe"
                        )
                    )
                try:
                    sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                except OSError as exc:
                    raise DaemonError(
                        _redact_user_paths(f"failed to connect to {self.host}:{self.port}: {exc}")
                    ) from exc
                try:
                    sock.settimeout(self.timeout)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    reader = sock.makefile("r", encoding="utf-8", newline="\n")
                except OSError as exc:
                    sock.close()
                    raise DaemonError(
                        _redact_user_paths(
                            f"failed to initialize socket to {self.host}:{self.port}: {exc}"
                        )
                    ) from exc
                self._sock = sock
                self._reader = reader
        except DaemonError:
            _emit_decision_effect(
                action="connect",
                consumer_id="ghost_hands.daemon_connection_consumer",
                activation_mechanism="fractalpus/ghost_hands/daemon_client.py:DaemonClient.connect",
                before="disconnected",
                after=f"connect_failed:{transport}",
                receipt_id=f"daemon_conn_err:{transport}",
                effective=False,
                crashed=True,
            )
            raise
        _emit_decision_effect(
            action="connect",
            consumer_id="ghost_hands.daemon_connection_consumer",
            activation_mechanism="fractalpus/ghost_hands/daemon_client.py:DaemonClient.connect",
            before="disconnected",
            after=f"connected:{transport}",
            receipt_id=f"daemon_conn:{transport}",
            effective=True,
            crashed=False,
        )
        return self

    def close(self) -> None:
        """Close the reader, underlying socket, or named pipe if open."""
        reader = self._reader
        sock = self._sock
        pipe = self._pipe
        self._reader = None
        self._sock = None
        self._pipe = None
        self._pipe_buf.clear()
        if reader is not None:
            try:
                reader.close()
            except OSError:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass

    def __enter__(self) -> "DaemonClient":
        return self.connect()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _roundtrip_line(self, payload: bytes, label: str) -> str:
        """Write one line payload and read one line reply over the active transport."""
        if not self.connected:
            self.connect()
        try:
            if self._pipe is not None:
                self._pipe.write(payload)
                self._pipe.flush()
                while True:
                    nl_idx = self._pipe_buf.find(b"\n")
                    if nl_idx != -1:
                        raw_line = bytes(self._pipe_buf[: nl_idx + 1])
                        del self._pipe_buf[: nl_idx + 1]
                        break
                    chunk = self._pipe.read(4096)
                    if not chunk:
                        raw_line = bytes(self._pipe_buf)
                        self._pipe_buf.clear()
                        break
                    self._pipe_buf.extend(chunk)
                line = raw_line.decode("utf-8")
            else:
                assert self._sock is not None and self._reader is not None
                self._sock.sendall(payload)
                line = self._reader.readline()
        except (OSError, UnicodeDecodeError) as exc:
            self.close()
            raise DaemonError(_redact_user_paths(f"transport error during {label!r}: {exc}")) from exc

        if not line:
            self.close()
            raise DaemonError(_redact_user_paths(f"unexpected EOF from daemon for command {label!r}"))
        return line

    def send_command(self, cmd: str) -> str:
        """Send a single line command and return the stripped reply line.

        Lazily connects if needed. Raises :class:`DaemonError` on EOF,
        ``ERR ...`` responses, or socket/IO errors (and closes the broken
        transport so a subsequent call can reconnect cleanly).
        """
        verb = (cmd.strip().split() or ["EMPTY"])[0].upper()
        try:
            payload = f"{cmd.strip()}\n".encode("utf-8")
            line = self._roundtrip_line(payload, cmd)
            reply = line.strip()
            if reply.startswith("ERR"):
                raise DaemonError(_redact_user_paths(reply))
        except DaemonError:
            _emit_decision_effect(
                action="send_command",
                consumer_id="ghost_hands.daemon_command_consumer",
                activation_mechanism="fractalpus/ghost_hands/daemon_client.py:DaemonClient.send_command",
                before=f"cmd:{verb}",
                after=f"cmd_error:{verb}",
                receipt_id=f"daemon_cmd_err:{verb}",
                effective=False,
                crashed=True,
            )
            raise
        _emit_decision_effect(
            action="send_command",
            consumer_id="ghost_hands.daemon_command_consumer",
            activation_mechanism="fractalpus/ghost_hands/daemon_client.py:DaemonClient.send_command",
            before=f"cmd:{verb}",
            after=f"reply_ok:{verb}",
            receipt_id=f"daemon_cmd:{verb}",
            effective=True,
            crashed=False,
        )
        return reply

    def send_json_rpc(
        self,
        method: Optional[str] = None,
        params: Optional[dict[str, Any]] = None,
        *,
        op: Optional[str] = None,
        request_id: Optional[int | str] = None,
    ) -> dict[str, Any]:
        """Send a v1 JSON-lines RPC request and return the parsed reply dict."""
        if method is not None and op is not None and method != op:
            raise ValueError(f"conflicting method {method!r} and op {op!r}")
        resolved_op = op if op is not None else method
        if not isinstance(resolved_op, str) or not resolved_op:
            raise ValueError(f"op must be a non-empty string, got {resolved_op!r}")
        if params is not None and not isinstance(params, dict):
            raise ValueError(f"params must be a dict or None, got {type(params).__name__}")
        if request_id is None:
            req_id: int | str = self._next_request_id
            self._next_request_id += 1
        elif (isinstance(request_id, int) and not isinstance(request_id, bool)) or (
            isinstance(request_id, str) and bool(request_id)
        ):
            req_id = request_id
        else:
            raise ValueError(
                f"request_id must be a non-bool int or non-empty str, got {request_id!r}"
            )

        envelope: dict[str, Any] = {
            "v": DAEMON_RPC_VERSION,
            "id": req_id,
            "op": resolved_op,
            "params": dict(params) if params is not None else {},
        }
        payload = (json.dumps(envelope, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            line = self._roundtrip_line(payload, resolved_op)
            try:
                reply = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DaemonError(
                    _redact_user_paths(f"malformed JSON reply for {resolved_op!r}: {exc}")
                ) from exc

            if not isinstance(reply, dict):
                raise DaemonError(
                    _redact_user_paths(
                        f"expected JSON object reply for {resolved_op!r}, got {type(reply).__name__}"
                    )
                )
            if "v" in reply:
                if (
                    isinstance(reply["v"], bool)
                    or not isinstance(reply["v"], int)
                    or reply["v"] != DAEMON_RPC_VERSION
                ):
                    raise DaemonError(
                        _redact_user_paths(
                            f"unsupported RPC version in reply for {resolved_op!r}: "
                            f"expected {DAEMON_RPC_VERSION}, got {reply['v']!r}"
                        )
                    )
            if "id" in reply and reply["id"] != req_id:
                raise DaemonError(
                    _redact_user_paths(
                        f"mismatched reply id for {resolved_op!r}: expected {req_id!r}, got {reply['id']!r}"
                    )
                )
            if reply.get("ok") is False:
                err_text = _redact_user_paths(
                    str(
                        reply.get("error")
                        if reply.get("error") is not None
                        else "RPC request failed"
                    )
                )
                raise DaemonError(_redact_user_paths(f"RPC error for {resolved_op!r}: {err_text}"))
            if "error" in reply and reply["error"] is not None:
                raise DaemonError(
                    _redact_user_paths(f"RPC error for {resolved_op!r}: {reply['error']!r}")
                )
        except DaemonError:
            _emit_decision_effect(
                action="send_json_rpc",
                consumer_id="ghost_hands.daemon_rpc_consumer",
                activation_mechanism="fractalpus/ghost_hands/daemon_client.py:DaemonClient.send_json_rpc",
                before=f"rpc:{resolved_op}",
                after=f"rpc_error:{resolved_op}",
                receipt_id=f"daemon_rpc_err:{resolved_op}:{req_id}",
                effective=False,
                crashed=True,
            )
            raise
        _emit_decision_effect(
            action="send_json_rpc",
            consumer_id="ghost_hands.daemon_rpc_consumer",
            activation_mechanism="fractalpus/ghost_hands/daemon_client.py:DaemonClient.send_json_rpc",
            before=f"rpc:{resolved_op}",
            after=f"rpc_ok:{resolved_op}",
            receipt_id=f"daemon_rpc:{resolved_op}:{req_id}",
            effective=True,
            crashed=False,
        )
        return reply

    def call_v1(
        self,
        op: str,
        params: Optional[dict[str, Any]] = None,
        *,
        request_id: Optional[int | str] = None,
    ) -> dict[str, Any]:
        """Send a v1 JSON-RPC request and return its unwrapped ``result`` dict."""
        reply = self.send_json_rpc(op=op, params=params, request_id=request_id)
        if reply.get("ok") is not True:
            raise DaemonError(
                _redact_user_paths(f"RPC reply for {op!r} missing ok=true: {reply!r}")
            )
        result = reply.get("result")
        if not isinstance(result, dict):
            raise DaemonError(
                _redact_user_paths(
                    f"RPC reply for {op!r} expected dict result, got {type(result).__name__}"
                )
            )
        return result

    def capture_frame(
        self,
        surface_id: Optional[int] = None,
        *,
        fmt: str = "png",
        include_pixels: bool = True,
        **extra: Any,
    ) -> dict[str, Any]:
        """Capture a frame via versioned JSON-lines RPC."""
        if surface_id is not None:
            if isinstance(surface_id, bool) or not isinstance(surface_id, int) or surface_id < 0:
                raise ValueError(f"surface_id must be a non-negative int, got {surface_id!r}")
        params: dict[str, Any] = {
            "format": fmt,
            "include_pixels": include_pixels,
            **extra,
        }
        if surface_id is not None:
            params["surface_id"] = surface_id
        return self.send_json_rpc("capture_frame", params)

    def dirty_tiles(
        self,
        surface_id: Optional[int] = None,
        *,
        tile_size: int = 64,
        **extra: Any,
    ) -> dict[str, Any]:
        """Query dirty tiles via versioned JSON-lines RPC."""
        if surface_id is not None:
            if isinstance(surface_id, bool) or not isinstance(surface_id, int) or surface_id < 0:
                raise ValueError(f"surface_id must be a non-negative int, got {surface_id!r}")
        if isinstance(tile_size, bool) or not isinstance(tile_size, int) or tile_size <= 0:
            raise ValueError(f"tile_size must be a positive int, got {tile_size!r}")
        params: dict[str, Any] = {
            "tile_size": tile_size,
            **extra,
        }
        if surface_id is not None:
            params["surface_id"] = surface_id
        return self.send_json_rpc("dirty_tiles", params)

    def ping(self) -> bool:
        """Send ``PING`` and verify ``PONG``."""
        reply = self.send_command("PING")
        if reply != "PONG":
            raise DaemonError(_redact_user_paths(f"unexpected PING reply: {reply!r}"))
        return True

    def status(self) -> Dict[str, int]:
        """Send ``STATUS`` and parse ``OK k=v ...`` fields into ints."""
        reply = self.send_command("STATUS")
        return _parse_ok_kv(reply, "STATUS")

    def snapshot(self) -> Dict[str, int]:
        """Send ``SNAPSHOT`` and parse ``OK k=v ...`` fields into ints."""
        reply = self.send_command("SNAPSHOT")
        return _parse_ok_kv(reply, "SNAPSHOT")

    def router_status(self) -> Dict[str, str]:
        """Send ``ROUTER_STATUS`` and parse ``OK k=v ...`` fields into strings."""
        reply = self.send_command("ROUTER_STATUS")
        return _parse_ok_kv_str(reply, "ROUTER_STATUS")

    def route_action(
        self,
        surface_id: int,
        action: str,
        allow_foreground_steal: bool = False,
    ) -> Dict[str, str]:
        """Route an action via ``ActionChannelRouter`` over ``daemon``."""
        if isinstance(surface_id, bool) or not isinstance(surface_id, int) or surface_id < 0:
            raise ValueError(f"surface_id must be a non-negative int, got {surface_id!r}")
        if not isinstance(action, str) or not action or any(ch.isspace() for ch in action):
            raise ValueError(
                f"action must be a non-empty string without whitespace, got {action!r}"
            )
        opt_in = "true" if allow_foreground_steal else "false"
        reply = self.send_command(f"ROUTE_ACTION {surface_id} {action} {opt_in}")
        return _parse_ok_kv_str(reply, "ROUTE_ACTION")

    def post_bm_click(self, surface_id: int) -> Dict[str, str]:
        """Post a non-activating ``BM_CLICK`` message via ``daemon``."""
        if isinstance(surface_id, bool) or not isinstance(surface_id, int) or surface_id < 0:
            raise ValueError(f"surface_id must be a non-negative int, got {surface_id!r}")
        reply = self.send_command(f"POST_MESSAGE {surface_id} BM_CLICK")
        return _parse_ok_kv_str(reply, "POST_MESSAGE")

    def post_wm_char(self, surface_id: int, char: str | int) -> Dict[str, str]:
        """Post a non-activating ``WM_CHAR`` message via ``daemon``."""
        if isinstance(surface_id, bool) or not isinstance(surface_id, int) or surface_id < 0:
            raise ValueError(f"surface_id must be a non-negative int, got {surface_id!r}")
        if isinstance(char, int) and not isinstance(char, bool):
            if char < 0:
                raise ValueError(f"char codepoint must be non-negative, got {char!r}")
            char_code = char
        elif isinstance(char, str):
            if len(char) != 1:
                raise ValueError(f"char string must have length 1, got {char!r}")
            char_code = ord(char)
        else:
            raise ValueError(
                f"char must be a single-character str or non-negative int, got {char!r}"
            )
        reply = self.send_command(f"POST_MESSAGE {surface_id} WM_CHAR {char_code}")
        return _parse_ok_kv_str(reply, "POST_MESSAGE")

    def tier_contract_info(self) -> dict[str, Any]:
        """Return frozen ``daemon-ipc`` v1 Ghost Hands Tier-A/B contract metadata."""
        return self.call_v1("tier_contract_info", {})

    def tier_a_actuate(
        self,
        *,
        action: str,
        target: str = "",
        surface: str = "desktop",
        desktop_tier: str = "isolated_hdesk",
        desktop_name: str | None = None,
        hwnd: int | None = None,
        input_spec: dict[str, Any] | None = None,
        output_path: str | None = None,
        dry_run: bool = False,
        arm_foreground_copilot: bool = False,
    ) -> dict[str, Any]:
        """Execute a Tier-A actuation request over fail-closed ``daemon-ipc`` v1."""
        if not isinstance(action, str) or not action:
            raise ValueError(f"action must be a non-empty str, got {action!r}")
        if not isinstance(target, str):
            raise ValueError(f"target must be a str, got {type(target).__name__}")
        if not isinstance(surface, str) or not surface:
            raise ValueError(f"surface must be a non-empty str, got {surface!r}")
        if not isinstance(desktop_tier, str) or not desktop_tier:
            raise ValueError(f"desktop_tier must be a non-empty str, got {desktop_tier!r}")
        if desktop_name is not None and not isinstance(desktop_name, str):
            raise ValueError(f"desktop_name must be a str or None, got {type(desktop_name).__name__}")
        if hwnd is not None and (isinstance(hwnd, bool) or not isinstance(hwnd, int) or hwnd < 0):
            raise ValueError(f"hwnd must be a non-negative int or None, got {hwnd!r}")
        if input_spec is not None and not isinstance(input_spec, dict):
            raise ValueError(f"input_spec must be a dict or None, got {type(input_spec).__name__}")
        if output_path is not None and not isinstance(output_path, str):
            raise ValueError(f"output_path must be a str or None, got {type(output_path).__name__}")
        if not isinstance(dry_run, bool):
            raise ValueError(f"dry_run must be a bool, got {type(dry_run).__name__}")
        if not isinstance(arm_foreground_copilot, bool):
            raise ValueError(
                f"arm_foreground_copilot must be a bool, got {type(arm_foreground_copilot).__name__}"
            )

        params: dict[str, Any] = {
            "action": action,
            "target": target,
            "surface": surface,
            "desktop_tier": desktop_tier,
            "dry_run": dry_run,
            "arm_foreground_copilot": arm_foreground_copilot,
        }
        if desktop_name is not None:
            params["desktop_name"] = desktop_name
        if hwnd is not None:
            params["hwnd"] = hwnd
        if input_spec is not None:
            params["input"] = input_spec
        if output_path is not None:
            params["output_path"] = output_path
        return self.call_v1("tier_a_actuate", params)

    def tier_b_confirm(
        self,
        *,
        action: str,
        target: str,
        surface: str = "browser",
        reason: str = "",
        human_approved: bool = False,
        ttl_ms: int = 30_000,
        output_path: str | None = None,
        challenge_type: str | None = None,
    ) -> dict[str, Any]:
        """Request a single-use Tier-B authorization token over ``daemon-ipc`` v1."""
        if not isinstance(action, str) or not action:
            raise ValueError(f"action must be a non-empty str, got {action!r}")
        if not isinstance(target, str) or not target:
            raise ValueError(f"target must be a non-empty str, got {target!r}")
        if not isinstance(surface, str) or not surface:
            raise ValueError(f"surface must be a non-empty str, got {surface!r}")
        if not isinstance(reason, str):
            raise ValueError(f"reason must be a str, got {type(reason).__name__}")
        if not isinstance(human_approved, bool):
            raise ValueError(f"human_approved must be a bool, got {type(human_approved).__name__}")
        if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or ttl_ms <= 0:
            raise ValueError(f"ttl_ms must be a positive int, got {ttl_ms!r}")
        if output_path is not None and not isinstance(output_path, str):
            raise ValueError(f"output_path must be a str or None, got {type(output_path).__name__}")
        if challenge_type is not None and not isinstance(challenge_type, str):
            raise ValueError(
                f"challenge_type must be a str or None, got {type(challenge_type).__name__}"
            )

        params: dict[str, Any] = {
            "action": action,
            "target": target,
            "surface": surface,
            "reason": reason,
            "human_approved": human_approved,
            "ttl_ms": ttl_ms,
        }
        if output_path is not None:
            params["output_path"] = output_path
        if challenge_type is not None:
            params["challenge_type"] = challenge_type
        return self.call_v1("tier_b_confirm", params)

    def tier_b_actuate(
        self,
        *,
        token: str,
        action: str,
        target: str,
        surface: str = "browser",
        desktop_tier: str = "isolated_hdesk",
        desktop_name: str | None = None,
        hwnd: int | None = None,
        input_spec: dict[str, Any] | None = None,
        output_path: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Consume a single-use Tier-B token to execute an authorized actuation."""
        if not isinstance(token, str) or not token:
            raise ValueError(f"token must be a non-empty str, got {token!r}")
        if not isinstance(action, str) or not action:
            raise ValueError(f"action must be a non-empty str, got {action!r}")
        if not isinstance(target, str) or not target:
            raise ValueError(f"target must be a non-empty str, got {target!r}")
        if not isinstance(surface, str) or not surface:
            raise ValueError(f"surface must be a non-empty str, got {surface!r}")
        if not isinstance(desktop_tier, str) or not desktop_tier:
            raise ValueError(f"desktop_tier must be a non-empty str, got {desktop_tier!r}")
        if desktop_name is not None and not isinstance(desktop_name, str):
            raise ValueError(f"desktop_name must be a str or None, got {type(desktop_name).__name__}")
        if hwnd is not None and (isinstance(hwnd, bool) or not isinstance(hwnd, int) or hwnd < 0):
            raise ValueError(f"hwnd must be a non-negative int or None, got {hwnd!r}")
        if input_spec is not None and not isinstance(input_spec, dict):
            raise ValueError(f"input_spec must be a dict or None, got {type(input_spec).__name__}")
        if output_path is not None and not isinstance(output_path, str):
            raise ValueError(f"output_path must be a str or None, got {type(output_path).__name__}")
        if not isinstance(dry_run, bool):
            raise ValueError(f"dry_run must be a bool, got {type(dry_run).__name__}")

        params: dict[str, Any] = {
            "token": token,
            "action": action,
            "target": target,
            "surface": surface,
            "desktop_tier": desktop_tier,
            "dry_run": dry_run,
        }
        if desktop_name is not None:
            params["desktop_name"] = desktop_name
        if hwnd is not None:
            params["hwnd"] = hwnd
        if input_spec is not None:
            params["input"] = input_spec
        if output_path is not None:
            params["output_path"] = output_path
        return self.call_v1("tier_b_actuate", params)

    def tier_b_revoke(self, token: str) -> dict[str, Any]:
        """Revoke an active single-use Tier-B authorization token."""
        if not isinstance(token, str) or not token:
            raise ValueError(f"token must be a non-empty str, got {token!r}")
        return self.call_v1("tier_b_revoke", {"token": token})

    def perception_batch_diff(
        self,
        *,
        surface_id: int,
        width: int,
        height: int,
        pixels_rgba: bytes,
        tile_size: int = 64,
        max_hamming: int = 4,
    ) -> dict[str, Any]:
        """Run native batched FNV-1a + 64-bit dHash dirty-tile diff in ``daemon``."""
        if isinstance(surface_id, bool) or not isinstance(surface_id, int) or surface_id < 0:
            raise ValueError(f"surface_id must be a non-negative int, got {surface_id!r}")
        if isinstance(width, bool) or not isinstance(width, int) or width <= 0:
            raise ValueError(f"width must be a positive int, got {width!r}")
        if isinstance(height, bool) or not isinstance(height, int) or height <= 0:
            raise ValueError(f"height must be a positive int, got {height!r}")
        if isinstance(tile_size, bool) or not isinstance(tile_size, int) or tile_size <= 0:
            raise ValueError(f"tile_size must be a positive int, got {tile_size!r}")
        if isinstance(max_hamming, bool) or not isinstance(max_hamming, int) or max_hamming < 0:
            raise ValueError(f"max_hamming must be a non-negative int, got {max_hamming!r}")
        if not isinstance(pixels_rgba, (bytes, bytearray)):
            raise ValueError(
                f"pixels_rgba must be bytes or bytearray, got {type(pixels_rgba).__name__}"
            )
        expected_len = width * height * 4
        if len(pixels_rgba) != expected_len:
            raise ValueError(
                f"pixels_rgba length mismatch: expected {expected_len} bytes for "
                f"{width}x{height} RGBA, got {len(pixels_rgba)}"
            )

        params: dict[str, Any] = {
            "surface_id": surface_id,
            "width": width,
            "height": height,
            "tile_size": tile_size,
            "max_hamming": max_hamming,
            "pixels_rgba_b64": base64.b64encode(pixels_rgba).decode("ascii"),
        }
        return self.call_v1("perception_batch_diff", params)

    def axtree_delta(
        self,
        *,
        surface_id: int,
        nodes: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute a native structural AXTree delta snapshot in ``daemon``."""
        if isinstance(surface_id, bool) or not isinstance(surface_id, int) or surface_id < 0:
            raise ValueError(f"surface_id must be a non-negative int, got {surface_id!r}")
        if not isinstance(nodes, list):
            raise ValueError(f"nodes must be a list of dicts, got {type(nodes).__name__}")
        for idx, node in enumerate(nodes):
            if not isinstance(node, dict):
                raise ValueError(
                    f"nodes[{idx}] must be a dict, got {type(node).__name__}"
                )
        return self.call_v1("axtree_delta", {"surface_id": surface_id, "nodes": nodes})

    def input_batch(
        self,
        actions: Sequence[dict[str, Any]],
        *,
        channel: str = "post_message",
        binary: bool = True,
    ) -> dict[str, Any]:
        """Dispatch a batched input request using compact binary ``GHIB`` when possible."""
        if binary:
            try:
                encoded = encode_input_batch(actions)
            except (ValueError, TypeError, KeyError, struct.error):
                encoded = None
            if encoded is not None:
                return self.call_v1(
                    "input_batch",
                    {
                        "channel": channel,
                        "binary_b64": base64.b64encode(encoded).decode("ascii"),
                    },
                )
        return self.call_v1("input_batch", {"channel": channel, "actions": list(actions)})

    def read_shm_frame(self, shm_name: str, capacity: int) -> bytes | None:
        """Read the next frame directly from a shared-memory ring buffer (zero-base64)."""
        with ShmRingReader(shm_name, capacity) as reader:
            return reader.try_read()

    def shutdown(self) -> str:
        """Send ``SHUTDOWN``, verify ``OK BYE``, and close the socket."""
        try:
            reply = self.send_command("SHUTDOWN")
            if reply != "OK BYE":
                raise DaemonError(_redact_user_paths(f"unexpected SHUTDOWN reply: {reply!r}"))
            return reply
        finally:
            self.close()
