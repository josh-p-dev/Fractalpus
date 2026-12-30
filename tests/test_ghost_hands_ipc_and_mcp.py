"""Wave 12D Lane 1 tests for Ghost Hands daemon supervisor, IPC framing, DesktopMatrix, and MCP tools."""

from __future__ import annotations

import ast
import base64
import json
import mmap
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest

from fractalpus.ghost_hands import daemon_client, daemon_supervisor, desktop_matrix
from fractalpus.ghost_hands.daemon_client import (
    INPUT_BATCH_MAGIC,
    INPUT_BATCH_VERSION,
    SHM_HEADER_SIZE,
    DaemonClient,
    ShmRingReader,
    _emit_decision_effect,
    decode_input_batch,
    encode_input_batch,
    flush_decision_effects,
)
from fractalpus.ghost_hands.daemon_supervisor import (
    CREATE_NO_WINDOW,
    GhostHandsDaemonSupervisor,
    _candidate_search_dirs,
    _is_loopback_bind_addr,
    cleanup_stale_legacy_binaries,
    ensure_persistent_daemon,
    probe_daemon_version,
)
from fractalpus.ghost_hands.desktop_matrix import (
    DesktopMatrix,
    DesktopTier,
    InputActionKind,
    InputActionSpec,
    _subprocess_creation_kwargs,
)
from fractalpus.ghost_hands.errors import GhostHandsError, PermissionDeniedError
from fractalpus.mcp_server import ghost_hands_tools

_REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _LoopbackJsonRpcServer:
    """Minimal real loopback TCP JSON-lines v1 RPC server for protocol tests."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.received: list[dict[str, Any]] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.host, self.port = self._sock.getsockname()
        self._sock.listen(4)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> _LoopbackJsonRpcServer:
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            reader = conn.makefile("r", encoding="utf-8", newline="\n")
            for raw_line in reader:
                line = raw_line.strip()
                if not line:
                    continue
                if line == "PING":
                    conn.sendall(b"PONG\n")
                    continue
                req = json.loads(line)
                self.received.append(req)
                result = self._handler(req)
                reply = {"v": 1, "id": req["id"], "ok": True, "result": result}
                conn.sendall((json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8"))


def _write_ring_frame(mm: mmap.mmap, cap: int, write_pos: int, payload: bytes) -> int:
    """Write a length-prefixed frame matching Rust ``shm_ipc.rs`` ring wrap semantics."""
    frame = struct.pack("<I", len(payload)) + payload
    cursor = write_pos
    for b in frame:
        mm[SHM_HEADER_SIZE + cursor] = b
        cursor = (cursor + 1) % cap
    struct.pack_into("<I", mm, 0, cursor)
    return cursor


# ---------------------------------------------------------------------------
# 1. daemon_supervisor.py (B1, B16, GATE-10, GATE-11, #4643)
# ---------------------------------------------------------------------------


def test_candidate_search_dirs_prioritizes_repo_release_over_local_bin(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    dirs = _candidate_search_dirs(repo_root=repo)
    repo_release = repo / "target" / "release"
    local_bin = Path.home() / ".local" / "bin"

    assert repo_release in dirs
    assert local_bin in dirs
    assert dirs.index(repo_release) < dirs.index(local_bin)


def test_probe_daemon_version_parses_json_and_fails_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / "ghost-handsd.exe"
    fake_bin.write_bytes(b"stub")
    payload = {
        "version": "1.2.3",
        "rpc_version": 1,
        "windows_live": True,
        "pipe_overlapped": True,
        "shm_ring": True,
    }
    captured: list[tuple[list[str], dict[str, Any]]] = []

    def _run_ok(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((list(cmd), dict(kwargs)))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(daemon_supervisor.subprocess, "run", _run_ok)
    info = probe_daemon_version(fake_bin, timeout=5.0)
    assert info == payload
    assert captured[0][0] == [str(fake_bin), "--version", "--json"]
    if sys.platform == "win32":
        assert captured[0][1]["creationflags"] == CREATE_NO_WINDOW

    monkeypatch.setattr(
        daemon_supervisor.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom"),
    )
    assert probe_daemon_version(fake_bin)["windows_live"] is False

    monkeypatch.setattr(
        daemon_supervisor.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="{bad json", stderr=""),
    )
    assert probe_daemon_version(fake_bin)["windows_live"] is False


def test_cleanup_stale_legacy_binaries_only_when_primary_exists(tmp_path: Path) -> None:
    d_absent = tmp_path / "absent_primary"
    d_absent.mkdir()
    culd_absent = d_absent / "culd.exe"
    cli_absent = d_absent / "ghost_hands_cli.exe"
    culd_absent.write_bytes(b"legacy-culd")
    cli_absent.write_bytes(b"legacy-cli")

    removed_absent = cleanup_stale_legacy_binaries(dirs=[d_absent])
    assert removed_absent == []
    assert culd_absent.is_file()
    assert cli_absent.is_file()

    d_present = tmp_path / "present_primary"
    d_present.mkdir()
    primary = d_present / "ghost-handsd.exe"
    culd_present = d_present / "culd.exe"
    cli_present = d_present / "ghost_hands_cli.exe"
    primary.write_bytes(b"primary")
    culd_present.write_bytes(b"legacy-culd")
    cli_present.write_bytes(b"legacy-cli")

    removed_present = cleanup_stale_legacy_binaries(dirs=[d_present])
    assert len(removed_present) == 2
    assert primary.is_file()
    assert not culd_present.exists()
    assert not cli_present.exists()


@pytest.mark.parametrize(
    "rel_path",
    [
        "fractalpus/ghost_hands/daemon_supervisor.py",
        "fractalpus/ghost_hands/desktop_matrix.py",
    ],
)
def test_subprocess_calls_enforce_create_no_window_via_ast(rel_path: str) -> None:
    src = (_REPO_ROOT / rel_path).read_text(encoding="utf-8")
    assert "0x08000000" in src

    tree = ast.parse(src, filename=rel_path)
    found_calls = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
            and func.attr in {"Popen", "run"}
        ):
            continue
        found_calls += 1
        has_kwarg_unpack = any(kw.arg is None for kw in node.keywords)
        has_creationflags = any(kw.arg == "creationflags" for kw in node.keywords)
        assert has_kwarg_unpack or has_creationflags, (
            f"{rel_path}:{node.lineno} subprocess.{func.attr} missing creationflags/kwargs"
        )
    assert found_calls >= 1


def test_create_no_window_constant_matches_platform() -> None:
    if sys.platform == "win32":
        assert CREATE_NO_WINDOW == 0x08000000
    else:
        assert CREATE_NO_WINDOW == 0


@pytest.mark.parametrize(
    ("use_pipe", "bind_addr", "version_info", "expect_pipe"),
    [
        (True, None, {"windows_live": True, "pipe_overlapped": True}, True),
        (False, None, {"windows_live": True, "pipe_overlapped": True}, False),
        (True, "127.0.0.1:0", {"windows_live": True, "pipe_overlapped": True}, False),
        (True, None, {"windows_live": True, "pipe_overlapped": False}, False),
        (True, None, {"windows_live": False, "pipe_overlapped": True}, False),
    ],
)
def test_daemon_transport_selection_pipe_first_and_tcp_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_pipe: bool,
    bind_addr: str | None,
    version_info: dict[str, Any],
    expect_pipe: bool,
) -> None:
    fake_bin = tmp_path / "ghost-handsd.exe"
    fake_bin.write_bytes(b"stub")
    captured_cmds: list[list[str]] = []

    class _FakeProc:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            captured_cmds.append(list(cmd))
            self.pid = 42424
            self._handle = 1
            if "--pipe" in cmd:
                pipe_name = cmd[cmd.index("--pipe") + 1]
                self.stdout = [f"ghost-handsd listening on {pipe_name}\n"]
            else:
                self.stdout = ["ghost-handsd listening on 127.0.0.1:54321\n"]
            self.stderr = []

        def poll(self) -> int | None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    class _FakeClient:
        def __init__(
            self,
            host: str = "127.0.0.1",
            port: int = 0,
            timeout: float = 5.0,
            pipe_path: str | None = None,
        ) -> None:
            self.host = host
            self.port = port
            self.pipe_path = pipe_path

        def send_command(self, cmd: str) -> str:
            if cmd == "PING":
                return "PONG"
            return "OK BYE"

        def close(self) -> None:
            pass

    monkeypatch.setattr(daemon_supervisor, "probe_daemon_version", lambda *a, **kw: dict(version_info))
    monkeypatch.setattr(daemon_supervisor, "cleanup_stale_legacy_binaries", lambda **kw: [])
    monkeypatch.setattr(daemon_supervisor.subprocess, "Popen", _FakeProc)
    monkeypatch.setattr(daemon_supervisor, "DaemonClient", _FakeClient)
    monkeypatch.setattr(daemon_supervisor, "_Win32JobObject", lambda: SimpleNamespace(is_active=False, close=lambda: None))

    sup = GhostHandsDaemonSupervisor(
        binary_path=fake_bin,
        bind_addr=bind_addr,
        use_pipe=use_pipe,
        cleanup_legacy=False,
    )
    try:
        sup.start()
        assert len(captured_cmds) == 1
        cmd = captured_cmds[0]
        if sys.platform == "win32" and expect_pipe:
            assert "--pipe" in cmd
            pipe_arg = cmd[cmd.index("--pipe") + 1]
            assert pipe_arg.startswith(r"\\.\pipe\ghost-handsd-")
            assert sup.transport == "pipe"
            assert sup.pipe_path == pipe_arg
        else:
            assert "--bind" in cmd
            assert "--pipe" not in cmd
            assert sup.transport == "tcp"
            assert sup.port == 54321
    finally:
        sup.stop()


@pytest.mark.parametrize(
    ("addr", "expected"),
    [
        ("127.0.0.1:0", True),
        ("localhost:9222", True),
        ("[::1]:0", True),
        ("0.0.0.0:9999", False),
        (".".join(("192", "168", "1", "5")) + ":1234", False),
        ("", False),
        ("127.0.0.1:notaport", False),
    ],
)
def test_is_loopback_bind_addr(addr: str, expected: bool) -> None:
    assert _is_loopback_bind_addr(addr) is expected


def test_ensure_persistent_daemon_rejects_non_loopback_bind_addr() -> None:
    result = ensure_persistent_daemon(bind_addr="0.0.0.0:9999")
    assert result["ok"] is False
    assert result["running"] is False
    assert "non-loopback" in (result["error"] or "").lower()


# ---------------------------------------------------------------------------
# 2. daemon_client.py (B2, B4, B12)
# ---------------------------------------------------------------------------


def test_ghib_binary_framing_roundtrip_all_six_tags() -> None:
    records = [
        {"type": "post_message", "hwnd": 0x1001, "msg": 0x00F5, "wparam": 12, "lparam": -34},
        {"type": "move", "hwnd": 0x1002, "x": 100, "y": -200},
        {"type": "click", "hwnd": 0x1003, "x": 50, "y": 75, "button": 1},
        {"type": "key", "hwnd": 0x1004, "vk": 0x41, "flags": 2},
        {"type": "scroll", "hwnd": 0x1005, "x": 10, "y": 20, "delta_x": -120, "delta_y": 240},
        {"type": "uia_invoke", "hwnd": 0x1006, "action_hash": 0xDEADBEEFCAFEBABE},
    ]

    blob = encode_input_batch(records)
    assert blob[:4] == INPUT_BATCH_MAGIC
    assert blob[4] == INPUT_BATCH_VERSION
    assert struct.unpack_from("<H", blob, 5)[0] == 6

    # Header (7) + post_message (29) + move (17) + click (18) + key (12) + scroll (25) + uia_invoke (17)
    expected_len = 7 + 29 + 17 + 18 + 12 + 25 + 17
    assert len(blob) == expected_len

    decoded = decode_input_batch(blob)
    assert decoded == records


def test_ghib_decode_rejects_bad_magic_and_truncated_buffers() -> None:
    valid = encode_input_batch([{"type": "move", "hwnd": 10, "x": 1, "y": 2}])
    with pytest.raises(ValueError, match="magic"):
        decode_input_batch(b"BAD!" + valid[4:])
    with pytest.raises(ValueError, match="too short"):
        decode_input_batch(b"GHIB\x01")
    with pytest.raises(ValueError, match="truncated"):
        decode_input_batch(valid[:-3])
    with pytest.raises(ValueError, match="trailing"):
        decode_input_batch(valid + b"\x00")


def test_input_batch_over_real_loopback_tcp_binary_and_json() -> None:
    actions = [
        {"type": "move", "hwnd": 42, "x": 10, "y": 20},
        {"type": "click", "hwnd": 42, "x": 10, "y": 20, "button": 0},
    ]

    def _handler(req: dict[str, Any]) -> dict[str, Any]:
        return {"accepted": True, "op": req["op"]}

    with _LoopbackJsonRpcServer(_handler) as srv:
        with DaemonClient(host=srv.host, port=srv.port, timeout=2.0) as client:
            res_bin = client.input_batch(actions, channel="post_message", binary=True)
            res_json = client.input_batch(actions, channel="post_message", binary=False)

        assert res_bin["accepted"] is True
        assert res_json["accepted"] is True
        assert len(srv.received) == 2

        bin_req = srv.received[0]
        assert bin_req["op"] == "input_batch"
        assert "binary_b64" in bin_req["params"]
        raw = base64.b64decode(bin_req["params"]["binary_b64"])
        assert decode_input_batch(raw) == actions

        json_req = srv.received[1]
        assert json_req["op"] == "input_batch"
        assert json_req["params"]["actions"] == actions
        assert "binary_b64" not in json_req["params"]


@pytest.mark.skipif(sys.platform != "win32", reason="ShmRingReader uses Windows named mmap tagname")
def test_shm_ring_reader_empty_and_wrap_around() -> None:
    cap = 64
    shm_name = f"Local\\fractalpus_test_ring_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    backing = mmap.mmap(-1, SHM_HEADER_SIZE + cap, tagname=shm_name)
    try:
        # Initialize RingHeader: write_pos=0, read_pos=0, capacity=cap, reserved=0.
        struct.pack_into("<IIII", backing, 0, 0, 0, cap, 0)

        with ShmRingReader(shm_name, cap) as reader:
            assert reader.capacity == cap
            assert reader.try_read() is None

            # First frame advances write_pos near end of ring so next frame wraps.
            first = b"A" * 48
            wp = _write_ring_frame(backing, cap, 0, first)
            assert reader.try_read() == first
            assert reader.try_read() is None

            # Second frame wraps payload across the ring boundary.
            second = b"0123456789wraparound!"
            wp = _write_ring_frame(backing, cap, wp, second)
            assert reader.try_read() == second
            assert reader.try_read() is None

            # Advance read/write to cap-2 so the 4-byte length prefix itself wraps.
            struct.pack_into("<II", backing, 0, cap - 2, cap - 2)
            third = b"len-wrap-ok"
            _write_ring_frame(backing, cap, cap - 2, third)
            assert reader.try_read() == third
            assert reader.try_read() is None
    finally:
        backing.close()


def test_async_decision_effect_does_not_block_and_flushes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[str] = []

    def _slow_write(items: list[dict[str, Any]]) -> int:
        time.sleep(0.15)
        for item in items:
            recorded.append(item["phase"])
        return len(items)

    monkeypatch.setattr(daemon_client, "_write_effect_batch", _slow_write)

    t0 = time.monotonic()
    res = _emit_decision_effect(
        action="test_nonblock",
        consumer_id="test.consumer",
        activation_mechanism="tests",
        before="a",
        after="b",
        receipt_id="r1",
    )
    elapsed = time.monotonic() - t0
    assert res == {"queued": True}
    assert elapsed < 0.08, f"hot path blocked for {elapsed:.3f}s"

    flush_decision_effects(timeout=2.0)
    assert "ghost_hands:test_nonblock" in recorded


# ---------------------------------------------------------------------------
# 3. desktop_matrix.py (B5, GATE-10)
# ---------------------------------------------------------------------------


def test_desktop_matrix_routes_via_daemon_client_without_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeCuld:
        def call_v1(self, op: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            p = dict(params or {})
            calls.append((op, p))
            if op == "desktop_capabilities":
                return {
                    "os": "win32",
                    "windows_live": True,
                    "tier1_isolated_hdesk": True,
                    "tier2_watchable_os_desktop": True,
                    "tier3_foreground_copilot": True,
                    "uia_available": True,
                    "notes": [],
                }
            if op == "active_windows":
                return {
                    "windows": [
                        {
                            "hwnd": 101,
                            "pid": 202,
                            "title": "Demo Window",
                            "class_name": "DemoCls",
                            "visible": True,
                            "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
                        }
                    ]
                }
            if op == "input_dispatch":
                return {
                    "ok": True,
                    "action": p["action"],
                    "mode": p["mode"],
                    "hwnd": p["hwnd"],
                    "dispatched": True,
                    "encoded_messages": 1,
                }
            raise AssertionError(f"Unexpected op: {op}")

        def input_batch(
            self,
            actions: list[dict[str, Any]],
            *,
            channel: str = "post_message",
            binary: bool = True,
        ) -> dict[str, Any]:
            calls.append(("input_batch", {"actions": actions, "channel": channel, "binary": binary}))
            return {"ok": True, "count": len(actions), "channel": channel, "binary": binary}

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called when DaemonClient is attached")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    dm = DesktopMatrix(
        daemon_client=_FakeCuld(),  # type: ignore[arg-type]
        kill_switch_path=tmp_path / "no_kill_switch",
        auto_start_daemon=False,
    )

    caps = dm.capabilities()
    assert caps.windows_live is True

    wins = dm.find_windows(title_contains="demo")
    assert len(wins) == 1
    assert wins[0].hwnd == 101

    spec = InputActionSpec(
        action=InputActionKind.LEFT_CLICK,
        hwnd=101,
        tier=DesktopTier.ISOLATED_HDESK,
        x=12,
        y=34,
    )
    receipt = dm.dispatch_input(spec)
    assert receipt.ok is True
    assert receipt.dispatched is True

    batch_res = dm.dispatch_input_batch([spec], channel="post_message", binary=True)
    assert batch_res["ok"] is True
    assert batch_res["count"] == 1

    assert [op for op, _ in calls] == [
        "desktop_capabilities",
        "active_windows",
        "input_dispatch",
        "input_batch",
    ]


def test_dispatch_input_batch_fail_closed_guards(tmp_path: Path) -> None:
    ks = tmp_path / "no_kill_switch"
    fg_spec = InputActionSpec(
        action=InputActionKind.LEFT_CLICK,
        hwnd=101,
        tier=DesktopTier.FOREGROUND_COPILOT,
        x=5,
        y=6,
    )
    normal_spec = InputActionSpec(
        action=InputActionKind.LEFT_CLICK,
        hwnd=101,
        tier=DesktopTier.ISOLATED_HDESK,
        x=5,
        y=6,
    )

    dm_no_client = DesktopMatrix(kill_switch_path=ks, auto_start_daemon=False)
    with pytest.raises(PermissionDeniedError):
        dm_no_client.dispatch_input_batch([fg_spec], arm_foreground_copilot=False)

    with pytest.raises(GhostHandsError, match="persistent daemon connection"):
        dm_no_client.dispatch_input_batch([normal_spec])


def test_subprocess_creation_kwargs_on_current_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(desktop_matrix.sys, "platform", "win32")
    monkeypatch.setattr(desktop_matrix, "_CREATE_NO_WINDOW", 0x08000000)
    assert _subprocess_creation_kwargs() == {"creationflags": 0x08000000}


# ---------------------------------------------------------------------------
# 4. ghost_hands_tools.py (B14, #4643)
# ---------------------------------------------------------------------------


def test_resolve_default_workspace_root_precedence(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit"
    client_dir = tmp_path / "client_root"
    env_repo = tmp_path / "env_repo"
    env_ws = tmp_path / "env_ws"
    cwd_dir = tmp_path / "cwd_dir"
    for d in (explicit, client_dir, env_repo, env_ws, cwd_dir):
        d.mkdir()

    client_uri = client_dir.as_uri()
    env = {
        "FRACTALPUS_REPO_ROOT": str(env_repo),
        "FRACTALPUS_WORKSPACE_ROOT": str(env_ws),
    }

    assert (
        ghost_hands_tools.resolve_default_workspace_root(
            explicit,
            client_roots=[client_uri],
            env=env,
            cwd=cwd_dir,
        )
        == explicit.resolve()
    )
    assert (
        ghost_hands_tools.resolve_default_workspace_root(
            None,
            client_roots=[client_uri],
            env=env,
            cwd=cwd_dir,
        )
        == client_dir.resolve()
    )
    assert (
        ghost_hands_tools.resolve_default_workspace_root(
            None,
            client_roots=[],
            env=env,
            cwd=cwd_dir,
        )
        == env_repo.resolve()
    )
    assert (
        ghost_hands_tools.resolve_default_workspace_root(
            None,
            client_roots=[],
            env={"FRACTALPUS_WORKSPACE_ROOT": str(env_ws)},
            cwd=cwd_dir,
        )
        == env_ws.resolve()
    )
    assert (
        ghost_hands_tools.resolve_default_workspace_root(
            None,
            client_roots=[],
            env={},
            cwd=cwd_dir,
        )
        == cwd_dir.resolve()
    )


def test_ghost_hands_act_forwards_zero_ints_and_controls_window_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_dispatch: list[dict[str, Any]] = []
    discover_calls: list[dict[str, Any]] = []

    class _FakeBootstrap:
        @staticmethod
        def evaluate_hands_policy(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"allowed": True, "tier": "TIER_A"}

        @staticmethod
        def discover_desktop_windows(*args: Any, **kwargs: Any) -> dict[str, Any]:
            discover_calls.append({"args": args, "kwargs": kwargs})
            return {"ok": True, "windows": [{"hwnd": len(discover_calls)}]}

        @staticmethod
        def dispatch_hands_desktop(**kwargs: Any) -> dict[str, Any]:
            captured_dispatch.append(dict(kwargs))
            return {"ok": True, "backend": "culd", "executed": True, "dispatched": True}

    monkeypatch.setattr(ghost_hands_tools, "_lazy_bootstrap", lambda: _FakeBootstrap)

    act_args = {
        "action": "scroll",
        "target": "editor",
        "x": 0,
        "y": 0,
        "dx": -120,
        "dy": 240,
        "keys": ["ctrl", "s"],
        "text": "hello",
    }

    # Default verify_windows=False: must NOT call discover_desktop_windows.
    res_fast = ghost_hands_tools._handle_act(act_args, tmp_path)
    assert res_fast["ok"] is True
    assert discover_calls == []
    assert len(captured_dispatch) == 1
    sent = captured_dispatch[0]
    for k, v in (("x", 0), ("y", 0), ("dx", -120), ("dy", 240), ("keys", ["ctrl", "s"]), ("text", "hello")):
        assert sent[k] == v
        assert res_fast["receipt"]["forwarded_args"][k] == v

    # verify_windows=True: must call discover_desktop_windows before and after.
    res_verify = ghost_hands_tools._handle_act({**act_args, "verify_windows": True}, tmp_path)
    assert res_verify["ok"] is True
    assert len(discover_calls) == 2
    assert res_verify["receipt"]["before_window_count"] == 1
    assert res_verify["receipt"]["after_window_count"] == 1
    assert res_verify["delta_detected"] is True
