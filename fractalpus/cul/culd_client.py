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

import socket
from typing import Dict, Optional, TextIO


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
    """Persistent TCP client for ``culd`` with ``TCP_NODELAY`` enabled."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        timeout: float = 5.0,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._reader: Optional[TextIO] = None

    @property
    def connected(self) -> bool:
        """Return ``True`` when a socket is currently open."""
        return self._sock is not None

    def connect(self) -> "CuldClient":
        """Open the persistent TCP connection if not already connected."""
        if self._sock is not None:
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
        """Close the reader and underlying socket if open."""
        reader = self._reader
        sock = self._sock
        self._reader = None
        self._sock = None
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

    def __enter__(self) -> "CuldClient":
        return self.connect()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def send_command(self, cmd: str) -> str:
        """Send a single line command and return the stripped reply line.

        Lazily connects if needed. Raises :class:`CuldError` on EOF,
        ``ERR ...`` responses, or socket errors (and closes the broken socket
        so a subsequent call can reconnect cleanly).
        """
        if self._sock is None or self._reader is None:
            self.connect()
        assert self._sock is not None and self._reader is not None

        payload = f"{cmd.strip()}\n".encode("utf-8")
        try:
            self._sock.sendall(payload)
            line = self._reader.readline()
        except OSError as exc:
            self.close()
            raise CuldError(f"socket error during {cmd!r}: {exc}") from exc

        if not line:
            self.close()
            raise CuldError(f"unexpected EOF from culd for command {cmd!r}")

        reply = line.strip()
        if reply.startswith("ERR"):
            raise CuldError(reply)
        return reply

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
