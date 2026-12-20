"""Length-prefixed native messaging bridge with strict origin pinning and backpressure."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import io
import json
import struct
import threading
from typing import Any, BinaryIO
from urllib.parse import urlsplit

from fractalpus.cul.errors import (
    BlockedOriginError,
    BridgeBackpressureError,
    BridgeError,
    BridgeFrameSizeError,
)

MAX_MSG_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_MAX_PENDING = 32
FRAME_HEADER_STRUCT = struct.Struct("<I")


def normalize_origin(origin: str) -> str:
    """Strictly parse and normalize an HTTP/HTTPS origin string.

    Raises BlockedOriginError on any malformed or unsupported origin.
    """
    if not isinstance(origin, str):
        raise BlockedOriginError(
            "Origin must be a string",
            details={"origin_type": type(origin).__name__},
        )
    if not origin or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in origin):
        raise BlockedOriginError(
            "Origin is empty or contains whitespace/control characters",
            details={"origin": origin},
        )

    try:
        parsed = urlsplit(origin)
    except ValueError as exc:
        raise BlockedOriginError(
            f"Malformed origin URL: {exc}",
            details={"origin": origin},
        ) from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise BlockedOriginError(
            "Origin scheme must be http or https",
            details={"origin": origin, "scheme": scheme},
        )

    if parsed.username is not None or parsed.password is not None:
        raise BlockedOriginError(
            "Origin must not contain embedded userinfo",
            details={"origin": origin},
        )

    hostname = parsed.hostname
    if not hostname:
        raise BlockedOriginError(
            "Origin is missing a hostname",
            details={"origin": origin},
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise BlockedOriginError(
            f"Invalid origin port: {exc}",
            details={"origin": origin},
        ) from exc

    if port is not None and not (1 <= port <= 65535):
        raise BlockedOriginError(
            "Origin port is out of valid range (1-65535)",
            details={"origin": origin, "port": port},
        )

    host = hostname.lower()
    if ":" in host:
        host = f"[{host}]"

    is_default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    if port is None or is_default_port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    """Read exactly n bytes from stream, looping on short reads until EOF."""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def encode_frame(payload: dict[str, Any], *, max_msg_bytes: int = MAX_MSG_BYTES) -> bytes:
    """Encode a dict payload as a 4-byte little-endian length-prefixed UTF-8 JSON frame."""
    if max_msg_bytes <= 0:
        raise ValueError("max_msg_bytes must be > 0")
    if not isinstance(payload, dict):
        raise BridgeError(
            "Frame payload must be a dict",
            details={"payload_type": type(payload).__name__},
        )

    try:
        body = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise BridgeError(f"Failed to serialize frame payload: {exc}") from exc

    if len(body) > max_msg_bytes:
        raise BridgeFrameSizeError(
            f"Encoded frame size {len(body)} exceeds max_msg_bytes {max_msg_bytes}",
            details={"size_bytes": len(body), "max_msg_bytes": max_msg_bytes},
        )

    return FRAME_HEADER_STRUCT.pack(len(body)) + body


def decode_frame(stream: BinaryIO, *, max_msg_bytes: int = MAX_MSG_BYTES) -> dict[str, Any]:
    """Decode a 4-byte little-endian length-prefixed UTF-8 JSON frame from stream."""
    if max_msg_bytes <= 0:
        raise ValueError("max_msg_bytes must be > 0")

    header = _read_exact(stream, FRAME_HEADER_STRUCT.size)
    if len(header) < FRAME_HEADER_STRUCT.size:
        raise BridgeError("Incomplete or empty frame header")

    length = FRAME_HEADER_STRUCT.unpack(header)[0]
    if length > max_msg_bytes:
        raise BridgeFrameSizeError(
            f"Frame size {length} exceeds max_msg_bytes {max_msg_bytes}",
            details={"size_bytes": length, "max_msg_bytes": max_msg_bytes},
        )
    if length == 0:
        raise BridgeError("Empty frame payload")

    body = _read_exact(stream, length)
    if len(body) < length:
        raise BridgeError("Truncated frame body")

    try:
        decoded = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BridgeError(f"Invalid frame JSON: {exc}") from exc

    if not isinstance(decoded, dict):
        raise BridgeError(
            "Decoded frame payload must be a dict",
            details={"payload_type": type(decoded).__name__},
        )
    return decoded


class NativeBridge:
    """Thread-safe native messaging bridge with origin allowlist and fail-fast backpressure."""

    def __init__(
        self,
        *,
        allowed_origins: Iterable[str],
        max_msg_bytes: int = MAX_MSG_BYTES,
        max_pending: int = DEFAULT_MAX_PENDING,
        transport_handler: Callable[[bytes], bytes] | None = None,
        stdin_stream: BinaryIO | None = None,
        stdout_stream: BinaryIO | None = None,
    ) -> None:
        if max_msg_bytes <= 0:
            raise ValueError("max_msg_bytes must be > 0")
        if max_pending < 1:
            raise ValueError("max_pending must be >= 1")

        self._allowed_origins: frozenset[str] = frozenset(
            normalize_origin(origin) for origin in allowed_origins
        )
        self.max_msg_bytes = max_msg_bytes
        self.max_pending = max_pending
        self._transport_handler = transport_handler
        self._stdin_stream = stdin_stream
        self._stdout_stream = stdout_stream

        self._pending: int = 0
        self._pending_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._seq: int = 0

    @property
    def allowed_origins(self) -> frozenset[str]:
        """Return the pinned set of normalized allowed origins."""
        return self._allowed_origins

    @property
    def pending(self) -> int:
        """Return the current number of in-flight bridge calls."""
        with self._pending_lock:
            return self._pending

    def validate_origin(self, origin: str) -> str:
        """Normalize origin and verify it belongs to the pinned allowlist."""
        normalized = normalize_origin(origin)
        if normalized not in self._allowed_origins:
            raise BlockedOriginError(
                f"Origin is not in allowlist: {normalized}",
                details={"origin": normalized},
            )
        return normalized

    def _build_request_frame(self, method: str, params: dict[str, Any], *, origin: str) -> bytes:
        normalized_origin = self.validate_origin(origin)
        if not isinstance(method, str) or not method.strip():
            raise BridgeError("Method must be a non-empty string")
        if not isinstance(params, dict):
            raise BridgeError(
                "Params must be a dict",
                details={"params_type": type(params).__name__},
            )

        with self._pending_lock:
            self._seq += 1
            req_id = self._seq

        payload: dict[str, Any] = {
            "id": req_id,
            "method": method,
            "params": params,
            "origin": normalized_origin,
        }
        return encode_frame(payload, max_msg_bytes=self.max_msg_bytes)

    def _acquire_slot(self) -> None:
        with self._pending_lock:
            if self._pending >= self.max_pending:
                raise BridgeBackpressureError(
                    f"Bridge pending limit reached ({self._pending}/{self.max_pending})",
                    details={"pending": self._pending, "max_pending": self.max_pending},
                )
            self._pending += 1

    def _release_slot(self) -> None:
        with self._pending_lock:
            self._pending = max(0, self._pending - 1)

    def _dispatch_frame(self, outbound_frame: bytes) -> dict[str, Any]:
        handler = self._transport_handler
        if handler is not None:
            raw_response = handler(outbound_frame)
            if not isinstance(raw_response, (bytes, bytearray, memoryview)):
                raise BridgeError(
                    "Transport handler must return bytes-like data",
                    details={"response_type": type(raw_response).__name__},
                )
            return decode_frame(io.BytesIO(bytes(raw_response)), max_msg_bytes=self.max_msg_bytes)

        with self._io_lock:
            stdin_stream = self._stdin_stream
            stdout_stream = self._stdout_stream
            if stdin_stream is None or stdout_stream is None:
                raise BridgeError(
                    "No transport configured (provide transport_handler or stdin_stream/stdout_stream)"
                )
            stdin_stream.write(outbound_frame)
            stdin_stream.flush()
            return decode_frame(stdout_stream, max_msg_bytes=self.max_msg_bytes)

    def call(self, method: str, params: dict[str, Any], *, origin: str) -> dict[str, Any]:
        """Synchronously send a request frame and return the decoded response dict."""
        outbound_frame = self._build_request_frame(method, params, origin=origin)
        self._acquire_slot()
        try:
            return self._dispatch_frame(outbound_frame)
        finally:
            self._release_slot()

    async def acall(self, method: str, params: dict[str, Any], *, origin: str) -> dict[str, Any]:
        """Asynchronously send a request frame and return the decoded response dict."""
        outbound_frame = self._build_request_frame(method, params, origin=origin)
        self._acquire_slot()
        try:
            return await asyncio.to_thread(self._dispatch_frame, outbound_frame)
        finally:
            self._release_slot()

    def close(self) -> None:
        """Clear transport handler and stream references."""
        with self._io_lock:
            self._transport_handler = None
            self._stdin_stream = None
            self._stdout_stream = None
