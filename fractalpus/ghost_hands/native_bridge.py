"""Length-prefixed native messaging bridge with strict origin pinning and backpressure."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import io
import json
import os
from pathlib import Path
import struct
import threading
from typing import Any, BinaryIO
from urllib.parse import urlsplit

from fractalpus.ghost_hands.desktop_matrix import (
    DesktopActionReceipt,
    DesktopCapabilities,
    DesktopMatrix,
    DesktopTier,
    InputActionKind,
    InputActionSpec,
    detect_desktop_capabilities,
    normalize_desktop_tier,
)
from fractalpus.ghost_hands.errors import (
    BlockedOriginError,
    BridgeBackpressureError,
    BridgeError,
    BridgeFrameSizeError,
)

MAX_MSG_BYTES = 1024 * 1024  # Reason: Chromium Native Messaging 1 MiB host->extension wire-protocol limit; Expiry: review if Chrome protocol limit changes
DEFAULT_MAX_PENDING: int | None = None
FRAME_HEADER_STRUCT = struct.Struct("<I")

_DESKTOP_MATRIX_ALLOWED_OPS: frozenset[str] = frozenset(
    {
        "capabilities",
        "desktop_capabilities",
        "create_isolated_desktop",
        "desktop_create",
        "spawn_in_desktop",
        "desktop_spawn",
        "list_desktop_windows",
        "desktop_windows",
        "capture_desktop_window",
        "desktop_capture",
        "probe_desktop_uia",
        "desktop_uia_probe",
        "probe_desktop_uia_with_metadata",
        "close_desktop",
        "desktop_close",
        "run_isolated_proof",
        "inspect_watchable_desktop",
        "watchable_inspect",
        "move_to_watchable_desktop",
        "watchable_move",
        "dispatch_input",
        "input_dispatch",
        "find_windows",
        "active_windows",
    }
)


def _emit_ghost_hands_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.native_bridge"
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
        "provenance": "live_execution",
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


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
        _emit_ghost_hands_decision_effect(
            action="encode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.encode_frame",
            before="frame_payload",
            after="rejected:invalid_max_msg_bytes",
            receipt_id="encode_frame:rejected:invalid_max_msg_bytes",
            effective=False,
        )
        raise ValueError("max_msg_bytes must be > 0")
    if not isinstance(payload, dict):
        _emit_ghost_hands_decision_effect(
            action="encode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.encode_frame",
            before="frame_payload",
            after="rejected:non_dict_payload",
            receipt_id="encode_frame:rejected:non_dict_payload",
            effective=False,
        )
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
        _emit_ghost_hands_decision_effect(
            action="encode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.encode_frame",
            before="frame_payload",
            after="rejected:serialization_error",
            receipt_id="encode_frame:rejected:serialization_error",
            effective=False,
        )
        raise BridgeError(f"Failed to serialize frame payload: {exc}") from exc

    if len(body) > max_msg_bytes:
        _emit_ghost_hands_decision_effect(
            action="encode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.encode_frame",
            before="frame_payload",
            after="rejected:frame_size_exceeded",
            receipt_id="encode_frame:rejected:frame_size_exceeded",
            effective=False,
        )
        raise BridgeFrameSizeError(
            f"Encoded frame size {len(body)} exceeds max_msg_bytes {max_msg_bytes}",
            details={"size_bytes": len(body), "max_msg_bytes": max_msg_bytes},
        )

    frame = FRAME_HEADER_STRUCT.pack(len(body)) + body
    _emit_ghost_hands_decision_effect(
        action="encode_frame",
        consumer_id="ghost_hands.native_bridge_consumer",
        activation_mechanism="native_bridge.encode_frame",
        before="dict_payload",
        after=f"encoded_frame:{len(frame)}B",
        receipt_id=f"encode_frame:{len(body)}",
        effective=True,
        detail={"payload_bytes": len(body), "frame_bytes": len(frame)},
    )
    return frame


def decode_frame(stream: BinaryIO, *, max_msg_bytes: int = MAX_MSG_BYTES) -> dict[str, Any]:
    """Decode a 4-byte little-endian length-prefixed UTF-8 JSON frame from stream."""
    if max_msg_bytes <= 0:
        _emit_ghost_hands_decision_effect(
            action="decode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.decode_frame",
            before="wire_stream",
            after="rejected:invalid_max_msg_bytes",
            receipt_id="decode_frame:rejected:invalid_max_msg_bytes",
            effective=False,
        )
        raise ValueError("max_msg_bytes must be > 0")

    header = _read_exact(stream, FRAME_HEADER_STRUCT.size)
    if len(header) < FRAME_HEADER_STRUCT.size:
        _emit_ghost_hands_decision_effect(
            action="decode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.decode_frame",
            before="wire_stream",
            after="rejected:incomplete_header",
            receipt_id="decode_frame:rejected:incomplete_header",
            effective=False,
        )
        raise BridgeError("Incomplete or empty frame header")

    length = FRAME_HEADER_STRUCT.unpack(header)[0]
    if length > max_msg_bytes:
        _emit_ghost_hands_decision_effect(
            action="decode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.decode_frame",
            before="wire_stream",
            after="rejected:frame_size_exceeded",
            receipt_id="decode_frame:rejected:frame_size_exceeded",
            effective=False,
        )
        raise BridgeFrameSizeError(
            f"Frame size {length} exceeds max_msg_bytes {max_msg_bytes}",
            details={"size_bytes": length, "max_msg_bytes": max_msg_bytes},
        )
    if length == 0:
        _emit_ghost_hands_decision_effect(
            action="decode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.decode_frame",
            before="wire_stream",
            after="rejected:empty_payload",
            receipt_id="decode_frame:rejected:empty_payload",
            effective=False,
        )
        raise BridgeError("Empty frame payload")

    body = _read_exact(stream, length)
    if len(body) < length:
        _emit_ghost_hands_decision_effect(
            action="decode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.decode_frame",
            before="wire_stream",
            after="rejected:truncated_body",
            receipt_id="decode_frame:rejected:truncated_body",
            effective=False,
        )
        raise BridgeError("Truncated frame body")

    try:
        decoded = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _emit_ghost_hands_decision_effect(
            action="decode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.decode_frame",
            before="wire_stream",
            after="rejected:invalid_json",
            receipt_id="decode_frame:rejected:invalid_json",
            effective=False,
        )
        raise BridgeError(f"Invalid frame JSON: {exc}") from exc

    if not isinstance(decoded, dict):
        _emit_ghost_hands_decision_effect(
            action="decode_frame",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.decode_frame",
            before="wire_stream",
            after="rejected:non_dict_payload",
            receipt_id="decode_frame:rejected:non_dict_payload",
            effective=False,
        )
        raise BridgeError(
            "Decoded frame payload must be a dict",
            details={"payload_type": type(decoded).__name__},
        )
    _emit_ghost_hands_decision_effect(
        action="decode_frame",
        consumer_id="ghost_hands.native_bridge_consumer",
        activation_mechanism="native_bridge.decode_frame",
        before=f"wire_frame:{length}B",
        after=f"decoded_dict:{len(decoded)}_keys",
        receipt_id=f"decode_frame:{length}",
        effective=True,
        detail={"payload_bytes": length, "key_count": len(decoded)},
    )
    return decoded


class NativeBridge:
    """Thread-safe native messaging bridge with origin allowlist and fail-fast backpressure."""

    def __init__(
        self,
        *,
        allowed_origins: Iterable[str],
        max_msg_bytes: int = MAX_MSG_BYTES,
        max_pending: int | None = DEFAULT_MAX_PENDING,
        transport_handler: Callable[[bytes], bytes] | None = None,
        stdin_stream: BinaryIO | None = None,
        stdout_stream: BinaryIO | None = None,
    ) -> None:
        if max_msg_bytes <= 0:
            raise ValueError("max_msg_bytes must be > 0")
        if max_pending is not None and (
            isinstance(max_pending, bool) or not isinstance(max_pending, int) or max_pending < 1
        ):
            raise ValueError("max_pending must be >= 1 or None")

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
            if self.max_pending is not None and self._pending >= self.max_pending:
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
        method_label = method if isinstance(method, str) and method.strip() else "invalid"
        try:
            outbound_frame = self._build_request_frame(method, params, origin=origin)
            self._acquire_slot()
            try:
                response = self._dispatch_frame(outbound_frame)
            finally:
                self._release_slot()
        except Exception as exc:
            _emit_ghost_hands_decision_effect(
                action="bridge_call",
                consumer_id="ghost_hands.native_bridge_consumer",
                activation_mechanism="native_bridge.call",
                before=f"request:{method_label}",
                after=f"failed:{type(exc).__name__}",
                receipt_id="bridge_call:failed",
                effective=False,
                crash_count=1,
                detail={"method": str(method_label)},
            )
            raise
        _emit_ghost_hands_decision_effect(
            action="bridge_call",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.call",
            before=f"request:{method_label}",
            after="response_decoded",
            receipt_id=f"bridge_call:{method_label}",
            effective=True,
            detail={"method": str(method_label)},
        )
        return response

    async def acall(self, method: str, params: dict[str, Any], *, origin: str) -> dict[str, Any]:
        """Asynchronously send a request frame and return the decoded response dict."""
        method_label = method if isinstance(method, str) and method.strip() else "invalid"
        try:
            outbound_frame = self._build_request_frame(method, params, origin=origin)
            self._acquire_slot()
            try:
                response = await asyncio.to_thread(self._dispatch_frame, outbound_frame)
            finally:
                self._release_slot()
        except Exception as exc:
            _emit_ghost_hands_decision_effect(
                action="bridge_acall",
                consumer_id="ghost_hands.native_bridge_consumer",
                activation_mechanism="native_bridge.acall",
                before=f"request:{method_label}",
                after=f"failed:{type(exc).__name__}",
                receipt_id="bridge_acall:failed",
                effective=False,
                crash_count=1,
                detail={"method": str(method_label)},
            )
            raise
        _emit_ghost_hands_decision_effect(
            action="bridge_acall",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.acall",
            before=f"request:{method_label}",
            after="response_decoded",
            receipt_id=f"bridge_acall:{method_label}",
            effective=True,
            detail={"method": str(method_label)},
        )
        return response

    def open_desktop_matrix(self, **kwargs: Any) -> DesktopMatrix:
        """Create and return a DesktopMatrix facade instance."""
        return DesktopMatrix(**kwargs)

    @staticmethod
    def _dispatch_desktop_matrix_op(
        matrix: DesktopMatrix,
        op: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if op in ("capabilities", "desktop_capabilities"):
            return matrix.capabilities().to_dict()
        if op in ("create_isolated_desktop", "desktop_create"):
            return matrix.create_isolated_desktop(**params).to_dict()
        if op in ("spawn_in_desktop", "desktop_spawn"):
            return matrix.spawn_in_desktop(**params)
        if op in ("list_desktop_windows", "desktop_windows"):
            return {"windows": [w.to_dict() for w in matrix.list_desktop_windows(**params)]}
        if op in ("find_windows", "active_windows"):
            return {"windows": [w.to_dict() for w in matrix.find_windows(**params)]}
        if op in ("capture_desktop_window", "desktop_capture"):
            return matrix.capture_desktop_window(**params).to_dict()
        if op in ("probe_desktop_uia", "desktop_uia_probe"):
            return {"elements": [e.to_dict() for e in matrix.probe_desktop_uia(**params)]}
        if op == "probe_desktop_uia_with_metadata":
            result = matrix.probe_desktop_uia_with_metadata(**params)
            if isinstance(result, dict) and isinstance(result.get("elements"), list):
                result = dict(result)
                result["elements"] = [
                    e.to_dict() if hasattr(e, "to_dict") else e for e in result["elements"]
                ]
            return result
        if op in ("close_desktop", "desktop_close"):
            return matrix.close_desktop(**params)
        if op == "run_isolated_proof":
            return matrix.run_isolated_proof(**params)
        if op in ("inspect_watchable_desktop", "watchable_inspect"):
            return matrix.inspect_watchable_desktop(**params).to_dict()
        if op in ("move_to_watchable_desktop", "watchable_move"):
            return matrix.move_to_watchable_desktop(**params)
        if op in ("dispatch_input", "input_dispatch"):
            arm_raw = params.get("arm_foreground_copilot", False)
            if not isinstance(arm_raw, bool):
                raise BridgeError(
                    "arm_foreground_copilot must be a bool",
                    details={"arm_foreground_copilot_type": type(arm_raw).__name__},
                )
            if "spec" in params:
                raw_spec = params["spec"]
                if isinstance(raw_spec, InputActionSpec):
                    spec = raw_spec
                elif isinstance(raw_spec, dict):
                    spec_dict = dict(raw_spec)
                    if "tier" in spec_dict:
                        spec_dict["tier"] = normalize_desktop_tier(spec_dict["tier"])
                    spec = InputActionSpec.from_dict(spec_dict)
                else:
                    raise BridgeError(
                        "dispatch_input 'spec' must be an InputActionSpec or dict",
                        details={"spec_type": type(raw_spec).__name__},
                    )
            else:
                spec_payload = {
                    key: value for key, value in params.items() if key != "arm_foreground_copilot"
                }
                if "tier" in spec_payload:
                    spec_payload["tier"] = normalize_desktop_tier(spec_payload["tier"])
                spec = InputActionSpec.from_dict(spec_payload)
            return matrix.dispatch_input(spec, arm_foreground_copilot=arm_raw).to_dict()
        raise BridgeError(
            f"Unsupported DesktopMatrix operation: {op!r}",
            details={"op": op},
        )

    def call_desktop_matrix(
        self,
        op: str,
        params: dict[str, Any],
        *,
        origin: str,
        desktop_matrix: DesktopMatrix | None = None,
    ) -> dict[str, Any]:
        """Validate origin/op/params and dispatch an allowlisted DesktopMatrix operation."""
        op_label = op if isinstance(op, str) and op.strip() else type(op).__name__
        try:
            self.validate_origin(origin)
            if (
                not isinstance(op, str)
                or not op
                or op.startswith("_")
                or op not in _DESKTOP_MATRIX_ALLOWED_OPS
            ):
                raise BridgeError(
                    f"Unsupported DesktopMatrix operation: {op!r}",
                    details={"op": op if isinstance(op, str) else type(op).__name__},
                )
            if not isinstance(params, dict):
                raise BridgeError(
                    "Params must be a dict",
                    details={"params_type": type(params).__name__},
                )

            self._acquire_slot()
            owns_matrix = desktop_matrix is None
            matrix = desktop_matrix
            try:
                if owns_matrix:
                    matrix = self.open_desktop_matrix()
                assert matrix is not None
                result = self._dispatch_desktop_matrix_op(matrix, op, params)
            finally:
                try:
                    if owns_matrix and matrix is not None:
                        matrix.close()
                finally:
                    self._release_slot()
        except Exception as exc:
            _emit_ghost_hands_decision_effect(
                action="call_desktop_matrix",
                consumer_id="ghost_hands.native_bridge_consumer",
                activation_mechanism="native_bridge.call_desktop_matrix",
                before=f"request:{op_label}",
                after=f"failed:{type(exc).__name__}",
                receipt_id="call_desktop_matrix:failed",
                effective=False,
                crash_count=1,
                detail={"method": str(op_label)},
            )
            raise
        _emit_ghost_hands_decision_effect(
            action="call_desktop_matrix",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.call_desktop_matrix",
            before=f"request:{op_label}",
            after="response_decoded",
            receipt_id=f"call_desktop_matrix:{op_label}",
            effective=True,
            detail={"method": str(op_label)},
        )
        return result

    def close(self) -> None:
        """Clear transport handler and stream references."""
        with self._io_lock:
            self._transport_handler = None
            self._stdin_stream = None
            self._stdout_stream = None
        _emit_ghost_hands_decision_effect(
            action="bridge_close",
            consumer_id="ghost_hands.native_bridge_consumer",
            activation_mechanism="native_bridge.close",
            before="bridge_open",
            after="bridge_closed",
            receipt_id="bridge_close:ok",
            effective=True,
        )


__all__ = [
    "MAX_MSG_BYTES",
    "DEFAULT_MAX_PENDING",
    "FRAME_HEADER_STRUCT",
    "normalize_origin",
    "encode_frame",
    "decode_frame",
    "NativeBridge",
    "DesktopActionReceipt",
    "DesktopCapabilities",
    "DesktopMatrix",
    "DesktopTier",
    "InputActionKind",
    "InputActionSpec",
    "detect_desktop_capabilities",
    "normalize_desktop_tier",
]
