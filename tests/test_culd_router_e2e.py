"""End-to-end smoke tests for ``CuldClient`` -> ``culd`` router & PostMessageW.

Covers:
1. Deterministic loopback smoke test of ``run_router_e2e_smoke(host, port)``
   against a zero-dependency in-process mock matching ``culd.rs`` wire format
   (always runs in CI without requiring a live Windows GUI session or binary).
2. Mocked-subprocess launcher test verifying ``_launch_and_smoke_culd`` spawns
   ``[binary, "--bind", "127.0.0.1:<port>"]``, waits for readiness, runs the
   full smoke sequence, and terminates cleanly.
3. Live Windows daemon smoke test (guarded on ``culd`` binary availability)
   that spawns the real ``culd.exe`` binary and verifies real TCP round-trip
   ``ActionChannelRouter`` / ``PostMessageW`` (``BM_CLICK`` / ``WM_CHAR``)
   counters and ``policy=deny`` enforcement.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest

from fractalpus.cul.culd_client import CuldClient

REPO_ROOT = Path(__file__).resolve().parent.parent


def find_culd_binary() -> Optional[Path]:
    """Return the first available ``culd`` binary path, or ``None``."""
    candidates = [
        REPO_ROOT / "target" / "release" / "culd.exe",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "release" / "culd.exe",
        REPO_ROOT / "target" / "release" / "culd",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "release" / "culd",
        REPO_ROOT / "target" / "debug" / "culd.exe",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "debug" / "culd.exe",
        REPO_ROOT / "target" / "debug" / "culd",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "debug" / "culd",
    ]
    for path in candidates:
        if path.is_file():
            return path
    which = shutil.which("culd")
    return Path(which) if which else None


def pick_free_port() -> int:
    """Reserve and return an available local TCP port on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_port(host: str, port: int, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_err: Optional[OSError] = None
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return
        except OSError as exc:
            last_err = exc
            time.sleep(0.02)
    raise TimeoutError(f"culd did not bind {host}:{port} within {timeout_s}s: {last_err}")


def run_router_e2e_smoke(host: str, port: int, timeout: float = 5.0) -> Dict[str, str]:
    """Run the full ``CuldClient`` router / ``PostMessageW`` smoke sequence.

    Returns the final ``ROUTER_STATUS`` dictionary after clean ``SHUTDOWN``.
    """
    with CuldClient(host=host, port=port, timeout=timeout) as client:
        assert client.ping() is True

        initial = client.router_status()
        assert initial["policy"] == "deny"
        base_pm = int(initial["post_message_ops"])
        base_bm = int(initial["bm_click_ops"])
        base_wc = int(initial["wm_char_ops"])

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
        assert wc_66 == {
            "channel": "post_message_w",
            "surface": "42",
            "msg": "WM_CHAR",
            "code": "258",
            "char_code": "66",
            "fallback": "0",
        }

        routed = client.route_action(99, "custom_op", allow_foreground_steal=False)
        assert routed == {
            "channel": "post_message_w",
            "surface": "99",
            "action": "custom_op",
            "fallback": "0",
        }

        final = client.router_status()
        assert final["policy"] == "deny"
        assert int(final["post_message_ops"]) == base_pm + 4
        assert int(final["uia_invoke_ops"]) == int(initial["uia_invoke_ops"])
        assert int(final["bm_click_ops"]) == base_bm + 1
        assert int(final["wm_char_ops"]) == base_wc + 2
        assert final["last_surface"] == "99"

        assert client.shutdown() == "OK BYE"
        assert not client.connected
        return final


def _launch_and_smoke_culd(binary: Path, host: str = "127.0.0.1", port: Optional[int] = None) -> Dict[str, str]:
    """Spawn ``culd`` on ``host:port``, wait for readiness, run smoke, and clean up."""
    bind_port = pick_free_port() if port is None else port
    proc = subprocess.Popen(
        [str(binary), "--dry-run", "--bind", f"{host}:{bind_port}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_port(host, bind_port, timeout_s=5.0)
        return run_router_e2e_smoke(host, bind_port)
    finally:
        if proc.poll() is None:
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)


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
            surface_id = int(parts[1])
            action = parts[2]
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
            surface_id = int(parts[1])
            msg = parts[2]
            if msg == "BM_CLICK":
                with self._lock:
                    self.post_message_ops += 1
                    self.bm_click_ops += 1
                    self.last_surface = surface_id
                return f"OK channel=post_message_w surface={surface_id} msg=BM_CLICK code=245 fallback=0", False
            if msg == "WM_CHAR":
                if len(parts) != 4:
                    return "ERR BAD_ARGS", False
                arg = parts[3]
                char_code = int(arg) if arg.isdigit() else ord(arg)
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


def test_router_e2e_smoke_loopback_mock() -> None:
    """Deterministic CI test exercising the full smoke helper over loopback TCP."""
    server = _MockCuldRouterServer()
    host, port = server.start()
    try:
        final = run_router_e2e_smoke(host, port)
        assert final == {
            "policy": "deny",
            "post_message_ops": "4",
            "uia_invoke_ops": "0",
            "bm_click_ops": "1",
            "wm_char_ops": "2",
            "last_surface": "99",
        }
    finally:
        server.close()


def test_launch_and_smoke_culd_mocked_subprocess() -> None:
    """Verify ``_launch_and_smoke_culd`` spawns ``culd`` with ``--bind`` and cleans up."""
    fake_proc = MagicMock()
    fake_proc.poll.return_value = 0
    expected = {
        "policy": "deny",
        "post_message_ops": "4",
        "uia_invoke_ops": "0",
        "bm_click_ops": "1",
        "wm_char_ops": "2",
        "last_surface": "99",
    }
    fake_bin = Path("fake_culd.exe")
    this_mod = __import__("sys").modules[__name__]
    with (
        patch.object(subprocess, "Popen", return_value=fake_proc) as popen_mock,
        patch.object(this_mod, "_wait_for_port") as wait_mock,
        patch.object(this_mod, "run_router_e2e_smoke", return_value=expected) as smoke_mock,
    ):
        result = _launch_and_smoke_culd(fake_bin, host="127.0.0.1", port=45678)

    assert result == expected
    popen_mock.assert_called_once_with(
        [str(fake_bin), "--dry-run", "--bind", "127.0.0.1:45678"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    wait_mock.assert_called_once_with("127.0.0.1", 45678, timeout_s=5.0)
    smoke_mock.assert_called_once_with("127.0.0.1", 45678)


@pytest.mark.skipif(find_culd_binary() is None, reason="culd binary not built")
def test_router_e2e_smoke_live_culd_binary() -> None:
    """Live E2E smoke test spawning the real ``culd`` binary over TCP loopback."""
    binary = find_culd_binary()
    assert binary is not None
    final = _launch_and_smoke_culd(binary)
    assert final == {
        "policy": "deny",
        "post_message_ops": "4",
        "uia_invoke_ops": "0",
        "bm_click_ops": "1",
        "wm_char_ops": "2",
        "last_surface": "99",
    }


def _launch_culd_dry_run(binary: Path, host: str = "127.0.0.1", port: Optional[int] = None) -> Tuple[subprocess.Popen[bytes], int]:
    """Spawn ``culd`` with ``--dry-run --bind host:port`` and wait for readiness."""
    bind_port = pick_free_port() if port is None else port
    proc = subprocess.Popen(
        [str(binary), "--dry-run", "--bind", f"{host}:{bind_port}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_port(host, bind_port, timeout_s=5.0)
        return proc, bind_port
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        raise


def _stop_culd_proc(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)


@pytest.mark.skipif(find_culd_binary() is None, reason="culd binary not built")
def test_upsert_surface_reflected_in_status_and_snapshot_live() -> None:
    """Regression test: UPSERT_SURFACE updates both STATUS and SNAPSHOT (no split state)."""
    binary = find_culd_binary()
    assert binary is not None
    proc, port = _launch_culd_dry_run(binary)
    try:
        with CuldClient(host="127.0.0.1", port=port, timeout=5.0) as client:
            upsert = client.send_command("UPSERT_SURFACE 7 10 20 64 64 true")
            assert upsert.startswith("OK rev=")

            status = client.status()
            snapshot = client.snapshot()
            assert int(status["rev"]) >= 1
            assert int(status["surfaces"]) >= 1
            assert int(snapshot["rev"]) >= 1
            assert int(snapshot["surfaces"]) >= 1
            assert status["rev"] == snapshot["rev"]

            assert client.shutdown() == "OK BYE"
    finally:
        _stop_culd_proc(proc)


@pytest.mark.skipif(find_culd_binary() is None, reason="culd binary not built")
def test_culd_json_ipc_v1_round_trip_live() -> None:
    """Regression test: JSON-lines ``culd-ipc`` v1 round-trip over TCP loopback."""
    binary = find_culd_binary()
    assert binary is not None
    proc, port = _launch_culd_dry_run(binary)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.settimeout(5.0)
            reader = sock.makefile("r", encoding="utf-8", newline="\n")

            def rpc(req_id: str, op: str, params: Dict[str, object]) -> Dict[str, object]:
                payload = json.dumps({"v": 1, "id": req_id, "op": op, "params": params})
                sock.sendall(f"{payload}\n".encode("utf-8"))
                line = reader.readline()
                assert line, f"EOF waiting for reply to op={op}"
                resp = json.loads(line)
                assert resp["v"] == 1
                assert resp["id"] == req_id
                assert resp["ok"] is True, f"unexpected error for op={op}: {resp}"
                return resp

            rpc("1", "ping", {})
            rpc(
                "2",
                "upsert_surface",
                {"id": 7, "x": 10, "y": 20, "w": 64, "h": 64, "visible": True},
            )
            st = rpc("3", "status", {})
            sn = rpc("4", "snapshot", {})
            st_data = st.get("result") or st
            sn_data = sn.get("result") or sn
            assert int(st_data["rev"]) >= 1  # type: ignore[index]
            assert int(st_data["surfaces"]) >= 1  # type: ignore[index]
            assert int(sn_data["rev"]) >= 1  # type: ignore[index]
            assert int(sn_data["surfaces"]) >= 1  # type: ignore[index]
            rpc("5", "shutdown", {})
    finally:
        _stop_culd_proc(proc)


@pytest.mark.skipif(find_culd_binary() is None, reason="culd binary not built")
def test_live_culd_fails_closed_without_dry_run() -> None:
    """Verify live ``culd`` without ``--dry-run`` fails closed on fake HWND 42."""
    binary = find_culd_binary()
    assert binary is not None
    bind_port = pick_free_port()
    proc = subprocess.Popen(
        [str(binary), "--bind", f"127.0.0.1:{bind_port}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_port("127.0.0.1", bind_port, timeout_s=5.0)
        with CuldClient(host="127.0.0.1", port=bind_port, timeout=5.0) as client:
            assert client.ping() is True
            with pytest.raises(Exception, match="kill_switch_engaged"):
                client.post_bm_click(42)
            assert client.shutdown() == "OK BYE"
    finally:
        _stop_culd_proc(proc)
