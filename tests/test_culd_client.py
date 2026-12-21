"""Tests for ``fractalpus.cul.culd_client`` using a loopback mock server."""

from __future__ import annotations

import socket
import threading
from typing import Optional

import pytest

from fractalpus.cul.culd_client import CuldClient, CuldError


class _MockCuldServer:
    """Minimal line-delimited TCP mock matching ``culd.rs``."""

    def __init__(self, *, drop_on_command: Optional[str] = None) -> None:
        self._drop_on_command = drop_on_command
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.1)
        self.host, self.port = self._sock.getsockname()
        self.accept_count = 0
        self.requests = 0
        self.shutdown_received = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> "_MockCuldServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sock.close()

    def __enter__(self) -> "_MockCuldServer":
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.accept_count += 1
            self._handle_client(conn)

    def _handle_client(self, conn: socket.socket) -> None:
        with conn:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            reader = conn.makefile("r", encoding="utf-8", newline="\n")
            with reader:
                while not self._stop.is_set():
                    line = reader.readline()
                    if not line:
                        break
                    cmd = line.strip()
                    self.requests += 1
                    if self._drop_on_command is not None and cmd == self._drop_on_command:
                        return
                    if cmd == "PING":
                        reply = "PONG"
                    elif cmd == "STATUS":
                        reply = (
                            f"OK rev=3 surfaces=2 disjoint_ops=10 "
                            f"object_ops=4 requests={self.requests}"
                        )
                    elif cmd == "SNAPSHOT":
                        reply = "OK rev=3 tile_size=64 dirty=5 surfaces=2"
                    elif cmd == "SHUTDOWN":
                        self.shutdown_received = True
                        conn.sendall(b"OK BYE\n")
                        self._stop.set()
                        return
                    else:
                        reply = "ERR UNKNOWN_CMD"
                    conn.sendall(f"{reply}\n".encode("utf-8"))


def test_keepalive_reuse_and_parsing() -> None:
    with _MockCuldServer() as srv:
        client = CuldClient(srv.host, srv.port, timeout=2.0)
        try:
            assert client.ping() is True
            assert client.ping() is True

            status = client.status()
            assert status == {
                "rev": 3,
                "surfaces": 2,
                "disjoint_ops": 10,
                "object_ops": 4,
                "requests": 3,
            }

            snap = client.snapshot()
            assert snap == {
                "rev": 3,
                "tile_size": 64,
                "dirty": 5,
                "surfaces": 2,
            }

            assert srv.accept_count == 1
        finally:
            client.close()


def test_unknown_command_raises_culd_error() -> None:
    with _MockCuldServer() as srv:
        with CuldClient(srv.host, srv.port, timeout=2.0) as client:
            with pytest.raises(CuldError, match="ERR UNKNOWN_CMD"):
                client.send_command("NOPE")
            # Connection remains usable after ERR UNKNOWN_CMD.
            assert client.ping() is True
        assert srv.accept_count == 1


def test_eof_disconnect_raises_culd_error() -> None:
    with _MockCuldServer(drop_on_command="STATUS") as srv:
        with CuldClient(srv.host, srv.port, timeout=2.0) as client:
            assert client.ping() is True
            with pytest.raises(CuldError, match="EOF"):
                client.status()
            assert client.connected is False


def test_shutdown_sends_command_and_closes() -> None:
    with _MockCuldServer() as srv:
        client = CuldClient(srv.host, srv.port, timeout=2.0)
        assert client.ping() is True
        assert client.shutdown() == "OK BYE"
        assert client.connected is False
        assert srv.shutdown_received is True
        assert srv.accept_count == 1


def test_context_manager_closes_cleanly() -> None:
    with _MockCuldServer() as srv:
        with CuldClient(srv.host, srv.port, timeout=2.0) as client:
            assert client.connected is True
            assert client.ping() is True
        assert client.connected is False
