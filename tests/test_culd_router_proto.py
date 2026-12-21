"""Unit and loopback protocol tests for ``CuldClient`` router / PostMessageW helpers."""

from __future__ import annotations

import socket
import threading
from typing import Tuple

import pytest

from fractalpus.cul.culd_client import CuldClient, CuldError


class _MockCuldRouterServer:
    """Zero-dependency TCP loopback mock matching ``culd.rs`` router commands."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.host, self.port = self._sock.getsockname()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.post_message_ops = 0
        self.uia_invoke_ops = 0
        self.bm_click_ops = 0
        self.wm_char_ops = 0
        self.last_surface = 0
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> Tuple[str, int]:
        self._thread.start()
        return self.host, self.port

    def close(self) -> None:
        self._stop.set()
        try:
            with socket.create_connection((self.host, self.port), timeout=0.2):
                pass
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)

    def _handle(self, raw: str) -> Tuple[str, bool]:
        cmd = raw.strip()
        if cmd == "PING":
            return "PONG", False
        if cmd == "SHUTDOWN":
            self._stop.set()
            return "OK BYE", True
        if cmd == "ROUTER_STATUS":
            with self._lock:
                return (
                    f"OK policy=deny post_message_ops={self.post_message_ops} "
                    f"uia_invoke_ops={self.uia_invoke_ops} "
                    f"bm_click_ops={self.bm_click_ops} "
                    f"wm_char_ops={self.wm_char_ops} "
                    f"last_surface={self.last_surface}",
                    False,
                )
        parts = cmd.split()
        if not parts:
            return "ERR UNKNOWN_CMD", False
        if parts[0] == "ROUTE_ACTION":
            if len(parts) not in (3, 4):
                return "ERR BAD_ARGS", False
            try:
                surface_id = int(parts[1])
                if surface_id < 0:
                    raise ValueError
            except ValueError:
                return "ERR BAD_ARGS", False
            action = parts[2]
            if len(parts) == 4 and parts[3] not in ("true", "false"):
                return "ERR BAD_ARGS", False
            with self._lock:
                self.post_message_ops += 1
                self.last_surface = surface_id
                lower = action.lower()
                if lower.startswith("bm_click"):
                    self.bm_click_ops += 1
                elif lower.startswith("wm_char:"):
                    self.wm_char_ops += 1
            return f"OK channel=post_message_w surface={surface_id} action={action} fallback=0", False
        if parts[0] == "POST_MESSAGE":
            if len(parts) < 3:
                return "ERR BAD_ARGS", False
            try:
                surface_id = int(parts[1])
                if surface_id < 0:
                    raise ValueError
            except ValueError:
                return "ERR BAD_ARGS", False
            msg = parts[2]
            if msg == "BM_CLICK":
                if len(parts) != 3:
                    return "ERR BAD_ARGS", False
                with self._lock:
                    self.post_message_ops += 1
                    self.bm_click_ops += 1
                    self.last_surface = surface_id
                return f"OK channel=post_message_w surface={surface_id} msg=BM_CLICK code=245 fallback=0", False
            if msg == "WM_CHAR":
                if len(parts) != 4:
                    return "ERR BAD_ARGS", False
                arg = parts[3]
                if arg.isdigit():
                    char_code = int(arg)
                elif len(arg) == 1:
                    char_code = ord(arg)
                else:
                    return "ERR BAD_ARGS", False
                with self._lock:
                    self.post_message_ops += 1
                    self.wm_char_ops += 1
                    self.last_surface = surface_id
                return (
                    f"OK channel=post_message_w surface={surface_id} "
                    f"msg=WM_CHAR code=258 char_code={char_code} fallback=0",
                    False,
                )
            return "ERR UNSUPPORTED_MSG", False
        return "ERR UNKNOWN_CMD", False

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._serve_client, args=(conn,), daemon=True).start()

    def _serve_client(self, conn: socket.socket) -> None:
        with conn:
            reader = conn.makefile("r", encoding="utf-8", newline="\n")
            for line in reader:
                reply, should_stop = self._handle(line)
                conn.sendall(f"{reply}\n".encode("utf-8"))
                if should_stop:
                    return


@pytest.fixture()
def mock_culd():
    server = _MockCuldRouterServer()
    host, port = server.start()
    try:
        yield host, port
    finally:
        server.close()


def test_router_and_post_message_round_trip(mock_culd: Tuple[str, int]) -> None:
    host, port = mock_culd
    with CuldClient(host=host, port=port) as client:
        assert client.ping() is True

        bm = client.post_bm_click(42)
        assert bm == {
            "channel": "post_message_w",
            "surface": "42",
            "msg": "BM_CLICK",
            "code": "245",
            "fallback": "0",
        }

        wc_a = client.post_wm_char(42, "A")
        assert wc_a == {
            "channel": "post_message_w",
            "surface": "42",
            "msg": "WM_CHAR",
            "code": "258",
            "char_code": "65",
            "fallback": "0",
        }

        wc_66 = client.post_wm_char(42, 66)
        assert wc_66["char_code"] == "66"
        assert wc_66["code"] == "258"

        routed = client.route_action(99, "custom_op", allow_foreground_steal=False)
        assert routed == {
            "channel": "post_message_w",
            "surface": "99",
            "action": "custom_op",
            "fallback": "0",
        }

        status = client.router_status()
        assert status == {
            "policy": "deny",
            "post_message_ops": "4",
            "uia_invoke_ops": "0",
            "bm_click_ops": "1",
            "wm_char_ops": "2",
            "last_surface": "99",
        }

        assert client.shutdown() == "OK BYE"
        assert not client.connected


def test_client_side_validation() -> None:
    client = CuldClient(host="127.0.0.1", port=1)
    with pytest.raises(ValueError):
        client.post_bm_click(-1)
    with pytest.raises(ValueError):
        client.route_action(-1, "op")
    with pytest.raises(ValueError):
        client.route_action(1, "")
    with pytest.raises(ValueError):
        client.route_action(1, "has space")
    with pytest.raises(ValueError):
        client.post_wm_char(1, "ab")
    with pytest.raises(ValueError):
        client.post_wm_char(1, "")
    with pytest.raises(ValueError):
        client.post_wm_char(1, True)
    with pytest.raises(ValueError):
        client.post_wm_char(1, -5)


def test_server_side_error_responses(mock_culd: Tuple[str, int]) -> None:
    host, port = mock_culd
    with CuldClient(host=host, port=port) as client:
        with pytest.raises(CuldError, match="ERR BAD_ARGS"):
            client.send_command("POST_MESSAGE bad BM_CLICK")
        with pytest.raises(CuldError, match="ERR BAD_ARGS"):
            client.send_command("POST_MESSAGE 42 WM_CHAR")
        with pytest.raises(CuldError, match="ERR UNSUPPORTED_MSG"):
            client.send_command("POST_MESSAGE 42 WM_UNKNOWN")
        with pytest.raises(CuldError, match="ERR BAD_ARGS"):
            client.send_command("ROUTE_ACTION 99")
