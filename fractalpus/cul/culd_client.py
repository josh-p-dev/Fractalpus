"""Zero-dependency persistent TCP loopback client for the ``culd`` daemon.

Matches the line-delimited wire protocol in
``crates/fractalpus-cul/src/bin/culd.rs``:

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

import json
import socket
import sys
from typing import Any, BinaryIO, Dict, Optional, TextIO

JSONL_PROTOCOL_VERSION = "1.0"


class CuldError(RuntimeError):
    """Raised on ``culd`` protocol errors, unexpected replies, or EOF."""


def _parse_ok_kv(reply: str, command: str) -> Dict[str, int]:
    if not reply.startswith("OK"):
        raise CuldError(f"unexpected {command} reply: {reply!r}")
    parts = reply.split()
    if parts[0] != "OK":
        raise CuldError(f"unexpected {command} reply: {reply!r}")
    result: Dict[str, int] = {}
    for token in parts[1:]:
        if "=" not in token:
            raise CuldError(f"malformed {command} token {token!r} in reply: {reply!r}")
        key, raw_val = token.split("=", 1)
        try:
            result[key] = int(raw_val)
        except ValueError as exc:
            raise CuldError(
                f"non-integer value for {key!r} in {command} reply: {reply!r}"
            ) from exc
    return result


def _parse_ok_kv_str(reply: str, command: str) -> Dict[str, str]:
    if not reply.startswith("OK"):
        raise CuldError(f"unexpected {command} reply: {reply!r}")
    parts = reply.split()
    if parts[0] != "OK":
        raise CuldError(f"unexpected {command} reply: {reply!r}")
    result: Dict[str, str] = {}
    for token in parts[1:]:
        if "=" not in token:
            raise CuldError(f"malformed {command} token {token!r} in reply: {reply!r}")
        key, val = token.split("=", 1)
        result[key] = val
    return result


class CuldClient:
    """Persistent TCP or Windows Named Pipe client for ``culd``."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        timeout: float = 5.0,
        pipe_path: Optional[str] = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.pipe_path = pipe_path
        self._sock: Optional[socket.socket] = None
        self._reader: Optional[TextIO] = None
        self._pipe: Optional[BinaryIO] = None
        self._next_request_id: int = 1

    @property
    def connected(self) -> bool:
        """Return ``True`` when a socket or named pipe is currently open."""
        return self._sock is not None or self._pipe is not None

    def connect(self) -> "CuldClient":
        """Open the persistent TCP or Windows Named Pipe connection if not already connected."""
        if self.connected:
            return self
        if self.pipe_path is not None:
            if sys.platform != "win32":
                raise CuldError(
                    f"Windows named pipe transport is unsupported on {sys.platform!r}: "
                    f"{self.pipe_path!r}"
                )
            try:
                pipe = open(self.pipe_path, "r+b", buffering=0)
            except OSError as exc:
                raise CuldError(f"failed to open named pipe {self.pipe_path!r}: {exc}") from exc
            self._pipe = pipe
            return self

        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            sock.settimeout(self.timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            reader = sock.makefile("r", encoding="utf-8", newline="\n")
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self._reader = reader
        return self

    def close(self) -> None:
        """Close the reader, underlying socket, or named pipe if open."""
        reader = self._reader
        sock = self._sock
        pipe = self._pipe
        self._reader = None
        self._sock = None
        self._pipe = None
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

    def __enter__(self) -> "CuldClient":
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
                raw_line = self._pipe.readline()
                line = raw_line.decode("utf-8")
            else:
                assert self._sock is not None and self._reader is not None
                self._sock.sendall(payload)
                line = self._reader.readline()
        except (OSError, UnicodeDecodeError) as exc:
            self.close()
            raise CuldError(f"transport error during {label!r}: {exc}") from exc

        if not line:
            self.close()
            raise CuldError(f"unexpected EOF from culd for command {label!r}")
        return line

    def send_command(self, cmd: str) -> str:
        """Send a single line command and return the stripped reply line.

        Lazily connects if needed. Raises :class:`CuldError` on EOF,
        ``ERR ...`` responses, or socket/IO errors (and closes the broken
        transport so a subsequent call can reconnect cleanly).
        """
        payload = f"{cmd.strip()}\n".encode("utf-8")
        line = self._roundtrip_line(payload, cmd)
        reply = line.strip()
        if reply.startswith("ERR"):
            raise CuldError(reply)
        return reply

    def send_json_rpc(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        request_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Send a versioned JSON-lines RPC request and return the parsed reply dict."""
        if not isinstance(method, str) or not method:
            raise ValueError(f"method must be a non-empty string, got {method!r}")
        if request_id is None:
            req_id = self._next_request_id
            self._next_request_id += 1
        else:
            req_id = request_id

        envelope: dict[str, Any] = {
            "version": JSONL_PROTOCOL_VERSION,
            "id": req_id,
            "method": method,
            "params": params or {},
        }
        payload = (json.dumps(envelope, separators=(",", ":")) + "\n").encode("utf-8")
        line = self._roundtrip_line(payload, method)
        try:
            reply = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CuldError(f"malformed JSON reply for {method!r}: {exc}") from exc

        if not isinstance(reply, dict):
            raise CuldError(f"expected JSON object reply for {method!r}, got {type(reply).__name__}")
        if "id" in reply and reply["id"] != req_id:
            raise CuldError(
                f"mismatched reply id for {method!r}: expected {req_id!r}, got {reply['id']!r}"
            )
        if "error" in reply and reply["error"] is not None:
            raise CuldError(f"RPC error for {method!r}: {reply['error']!r}")
        return reply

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
            raise CuldError(f"unexpected PING reply: {reply!r}")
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
        """Route an action via ``ActionChannelRouter`` over ``culd``."""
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
        """Post a non-activating ``BM_CLICK`` message via ``culd``."""
        if isinstance(surface_id, bool) or not isinstance(surface_id, int) or surface_id < 0:
            raise ValueError(f"surface_id must be a non-negative int, got {surface_id!r}")
        reply = self.send_command(f"POST_MESSAGE {surface_id} BM_CLICK")
        return _parse_ok_kv_str(reply, "POST_MESSAGE")

    def post_wm_char(self, surface_id: int, char: str | int) -> Dict[str, str]:
        """Post a non-activating ``WM_CHAR`` message via ``culd``."""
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

    def shutdown(self) -> str:
        """Send ``SHUTDOWN``, verify ``OK BYE``, and close the socket."""
        try:
            reply = self.send_command("SHUTDOWN")
            if reply != "OK BYE":
                raise CuldError(f"unexpected SHUTDOWN reply: {reply!r}")
            return reply
        finally:
            self.close()
