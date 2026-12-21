"""Zero-dependency persistent TCP loopback client for the ``culd`` daemon.

Matches the line-delimited wire protocol in
``crates/fractalpus-cul/src/bin/culd.rs``:

- ``PING``     -> ``PONG``
- ``STATUS``   -> ``OK rev=<u64> surfaces=<usize> disjoint_ops=<u64> object_ops=<u64> requests=<u64>``
- ``SNAPSHOT`` -> ``OK rev=<u64> tile_size=<u32> dirty=<usize> surfaces=<usize>``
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

    def shutdown(self) -> str:
        """Send ``SHUTDOWN``, verify ``OK BYE``, and close the socket."""
        try:
            reply = self.send_command("SHUTDOWN")
            if reply != "OK BYE":
                raise CuldError(f"unexpected SHUTDOWN reply: {reply!r}")
            return reply
        finally:
            self.close()
