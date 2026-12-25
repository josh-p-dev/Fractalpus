"""Cross-OS tests for ``fractalpus.cul.desktop_matrix`` and ``NativeBridge`` live wiring."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import ctypes
import dataclasses
import io
import json
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from fractalpus.cul.desktop_matrix import (
    DesktopActionReceipt,
    DesktopCapabilities,
    DesktopCapture,
    DesktopLease,
    DesktopMatrix,
    DesktopTier,
    DesktopWindow,
    InputActionKind,
    InputActionSpec,
    UiaElement,
    WatchableDesktopStatus,
    detect_desktop_capabilities,
    find_cul_binary,
)
from fractalpus.cul.errors import (
    BlockedOriginError,
    BridgeBackpressureError,
    BridgeError,
    CulError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.cul.native_bridge import NativeBridge, decode_frame, encode_frame


class _LoopbackCuldRpcServer:
    """Loopback TCP JSON-lines v1 server emulating ``culd`` DesktopMatrix RPC."""

    def __init__(
        self,
        handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._handler = handler
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.1)
        self.host, self.port = self._sock.getsockname()
        self.accept_count = 0
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> "_LoopbackCuldRpcServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sock.close()

    def __enter__(self) -> "_LoopbackCuldRpcServer":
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
            with self._lock:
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
                    req = json.loads(line)
                    with self._lock:
                        self.requests.append(req)
                    if self._handler is not None:
                        reply = self._handler(req)
                    else:
                        reply = _default_rpc_reply(req)
                    conn.sendall((json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8"))


def _default_rpc_reply(req: dict[str, Any]) -> dict[str, Any]:
    op = req["op"]
    req_id = req["id"]
    params = req.get("params", {})

    if op == "desktop_capabilities":
        result: dict[str, Any] = {
            "os": "windows",
            "windows_live": True,
            "tier1_isolated_hdesk": True,
            "tier2_watchable_os_desktop": True,
            "tier3_foreground_copilot": True,
            "uia_available": True,
            "notes": [],
        }
    elif op == "desktop_create":
        result = {
            "desktop_name": f"fractalpus_hd_{params['lease_id']}",
            "tier": "isolated_hdesk",
            "expires_at_ms": 1_700_000_060_000,
            "dry_run": False,
        }
    elif op == "desktop_spawn":
        result = {
            "desktop_name": params["desktop_name"],
            "pid": 4242,
            "hwnd": 9001,
            "window_title": "App Window",
            "window_class": "AppClass",
            "window_count": 1,
            "dry_run": False,
        }
    elif op == "desktop_windows":
        result = {
            "desktop_name": params["desktop_name"],
            "windows": [
                {
                    "hwnd": 9001,
                    "pid": 4242,
                    "title": "App Window",
                    "class_name": "AppClass",
                    "visible": True,
                    "bounds": {"left": 10, "top": 20, "right": 810, "bottom": 620},
                }
            ],
        }
    elif op == "active_windows":
        result = {
            "windows": [
                {
                    "hwnd": 7001,
                    "pid": 1111,
                    "title": "Terminal - PowerShell",
                    "class_name": "CASCADIA_HOSTING_WINDOW_CLASS",
                    "visible": True,
                    "bounds": {"left": 0, "top": 0, "right": 1000, "bottom": 700},
                },
                {
                    "hwnd": 7002,
                    "pid": 2222,
                    "title": "Canvas Viewport",
                    "class_name": "CanvasWindowClass",
                    "visible": True,
                    "bounds": {"left": 50, "top": 50, "right": 1280, "bottom": 720},
                },
            ],
        }
    elif op == "desktop_capture":
        result = {
            "hwnd": params["hwnd"],
            "width": 800,
            "height": 600,
            "pixel_hash": "0xdeadbeef",
            "byte_len": 1_920_000,
            "backend": "hdesk_printwindow_gdi",
            "non_zero_pixels": 412_345,
        }
    elif op == "desktop_uia_probe":
        result = {
            "desktop_name": params["desktop_name"],
            "hwnd": params["hwnd"],
            "elements": [
                {
                    "name": "Submit",
                    "automation_id": "btn_submit",
                    "control_type": "Button",
                    "hwnd": 9002,
                }
            ],
        }
    elif op == "desktop_close":
        result = {
            "desktop_name": params["desktop_name"],
            "closed": True,
            "terminated_pids": [4242],
        }
    elif op == "watchable_inspect":
        result = {
            "supported": True,
            "available_via": "IVirtualDesktopManager",
            "window_desktop_guid": "11111111-2222-3333-4444-555555555555",
            "on_current_desktop": False,
            "watch_shortcut_forward": "Win+Ctrl+Right",
            "watch_shortcut_back": "Win+Ctrl+Left",
            "note": None,
        }
    elif op == "watchable_move":
        result = {
            "hwnd": params["hwnd"],
            "desktop_guid": params["desktop_guid"],
            "moved": True,
        }
    elif op == "input_dispatch":
        result = {
            "ok": True,
            "mode": params.get("mode", "isolated_desktop"),
            "action": params["action"],
            "hwnd": params["hwnd"],
            "dispatched": True,
            "encoded_messages": 2,
            "dry_run": False,
        }
    else:
        return {"v": 1, "id": req_id, "ok": False, "error": f"unknown op: {op}"}

    return {"v": 1, "id": req_id, "ok": True, "result": result}


def _flag_value(cmd: Sequence[str], flag: str) -> str:
    idx = list(cmd).index(flag)
    return cmd[idx + 1]


def _make_cli_runner(
    recorded: list[list[str]],
    *,
    response: dict[str, Any] | None = None,
) -> Callable[[Sequence[str]], dict[str, Any]]:
    def _runner(cmd: Sequence[str]) -> dict[str, Any]:
        cmd_list = list(cmd)
        recorded.append(cmd_list)
        if response is not None:
            return response
        if "capabilities" in cmd_list:
            return {
                "command": "desktop-matrix",
                "action": "capabilities",
                "ok": True,
                "os": "windows",
                "windows_live": True,
                "tier1_isolated_hdesk": True,
                "tier2_watchable_os_desktop": True,
                "tier3_foreground_copilot": True,
                "uia_available": True,
                "notes": [],
            }
        if "proof" in cmd_list:
            return {
                "command": "desktop-matrix",
                "action": "proof",
                "ok": True,
                "tier": "isolated_hdesk",
                "desktop_name": "fractalpus_hd_e2e",
                "executable": "sample_app.exe",
                "pid": 1234,
                "hwnd": 5678,
                "window_title": "Sample",
                "window_class": "SampleClass",
                "window_count": 1,
                "capture": {
                    "hwnd": 5678,
                    "width": 640,
                    "height": 480,
                    "pixel_hash": "0x1234abcd",
                    "byte_len": 1_228_800,
                    "non_zero_pixels": 250_000,
                    "backend": "hdesk_printwindow_gdi",
                },
                "uia_elements_count": 3,
                "input_dispatched": ["text_burst", "wheel_scroll", "right_click"],
                "foreground_before_hwnd": "0x100",
                "foreground_after_hwnd": "0x100",
                "foreground_stolen": False,
                "watchable_desktop": {
                    "supported": True,
                    "available_via": "IVirtualDesktopManager",
                    "window_desktop_guid": None,
                    "on_current_desktop": False,
                    "watch_shortcut_forward": "Win+Ctrl+Right",
                    "watch_shortcut_back": "Win+Ctrl+Left",
                    "note": None,
                },
                "cleanup_ok": True,
                "elapsed_ms": 123.4,
            }
        if "watchable-inspect" in cmd_list:
            return {
                "command": "desktop-matrix",
                "action": "watchable-inspect",
                "ok": True,
                "hwnd": int(_flag_value(cmd_list, "--hwnd")),
                "watchable_desktop": {
                    "supported": True,
                    "available_via": "IVirtualDesktopManager",
                    "window_desktop_guid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "on_current_desktop": True,
                    "watch_shortcut_forward": "Win+Ctrl+Right",
                    "watch_shortcut_back": "Win+Ctrl+Left",
                    "note": None,
                },
            }
        if "watchable-move" in cmd_list:
            return {
                "command": "desktop-matrix",
                "action": "watchable-move",
                "ok": True,
                "hwnd": int(_flag_value(cmd_list, "--hwnd")),
                "desktop_guid": _flag_value(cmd_list, "--desktop-guid"),
                "moved": True,
            }
        if "desktop-matrix" in cmd_list and "windows" in cmd_list:
            desktop = (
                _flag_value(cmd_list, "--desktop-name")
                if "--desktop-name" in cmd_list
                else None
            )
            return {
                "command": "desktop-matrix",
                "action": "windows",
                "ok": True,
                "desktop_name": desktop,
                "windows": [
                    {
                        "hwnd": 8001,
                        "pid": 3001,
                        "title": "Alpha Editor",
                        "class_name": "AlphaClass",
                        "visible": True,
                        "bounds": {"left": 0, "top": 0, "right": 640, "bottom": 480},
                    },
                    {
                        "hwnd": 8002,
                        "pid": 3002,
                        "title": "Beta Canvas",
                        "class_name": "BetaClass",
                        "visible": True,
                        "bounds": {"left": 10, "top": 10, "right": 800, "bottom": 600},
                    },
                ],
            }
        if "input" in cmd_list:
            raw_hwnd = _flag_value(cmd_list, "--hwnd")
            parsed_hwnd: int | str = raw_hwnd if raw_hwnd == "owned-demo" else int(raw_hwnd)
            mode = _flag_value(cmd_list, "--mode") if "--mode" in cmd_list else "window_message"
            return {
                "command": "input",
                "ok": True,
                "mode": mode,
                "action": _flag_value(cmd_list, "--action"),
                "hwnd": parsed_hwnd,
                "dispatched": True,
                "preempted": False,
                "abstained": False,
            }
        raise AssertionError(f"unexpected CLI command: {cmd_list!r}")

    return _runner


# ---------------------------------------------------------------------------
# 1. Cross-OS detect_desktop_capabilities
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("plat", ["linux", "darwin"])
def test_detect_capabilities_non_windows_degrades_without_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    plat: str,
) -> None:
    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called on non-Windows platforms")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    caps = detect_desktop_capabilities(platform_name=plat)
    assert caps.os == plat
    assert caps.windows_live is False
    assert caps.tier1_isolated_hdesk is False
    assert caps.tier2_watchable_os_desktop is False
    assert caps.tier3_foreground_copilot is False
    assert caps.uia_available is False
    assert len(caps.notes) >= 1
    assert plat in " ".join(caps.notes).lower()


def test_detect_capabilities_win32_with_transport_runner(tmp_path: Path) -> None:
    recorded: list[list[str]] = []
    kill_switch = tmp_path / "kill_switch"
    fake_cli = tmp_path / "cul_cli.exe"
    fake_cli.write_bytes(b"bin")

    caps = detect_desktop_capabilities(
        cul_cli_path=fake_cli,
        platform_name="win32",
        kill_switch_path=kill_switch,
        transport_runner=_make_cli_runner(recorded),
    )

    assert len(recorded) == 1
    cmd = recorded[0]
    assert cmd[:4] == [str(fake_cli), "desktop-matrix", "capabilities", "--json"]
    assert "--kill-switch-path" in cmd
    assert _flag_value(cmd, "--kill-switch-path") == str(kill_switch)
    assert caps.os == "windows"
    assert caps.windows_live is True
    assert caps.tier1_isolated_hdesk is True
    assert caps.tier2_watchable_os_desktop is True
    assert caps.tier3_foreground_copilot is True
    assert caps.uia_available is True
    assert caps.cul_cli_path == str(fake_cli)


def test_detect_capabilities_win32_missing_cli_degrades_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called when cul_cli is missing")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    monkeypatch.setattr("fractalpus.cul.desktop_matrix.find_cul_binary", lambda *a, **k: None)

    caps = detect_desktop_capabilities(platform_name="win32")
    assert caps.windows_live is False
    assert caps.tier1_isolated_hdesk is False
    assert caps.tier2_watchable_os_desktop is False
    assert caps.tier3_foreground_copilot is False
    assert caps.uia_available is False
    assert len(caps.notes) >= 1


# ---------------------------------------------------------------------------
# 2. find_cul_binary precedence
# ---------------------------------------------------------------------------


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"binary")
    return path


def test_find_cul_binary_precedence_and_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    local_app_data = tmp_path / "localappdata"
    which_bin = tmp_path / "pathbin" / "cul_cli.exe"

    explicit = _touch(tmp_path / "explicit" / "cul_cli.exe")
    env_cli = _touch(tmp_path / "env" / "cul_cli.exe")
    env_culd = _touch(tmp_path / "env" / "culd.exe")
    rel_cli = _touch(repo_root / "crates" / "fractalpus-cul" / "target" / "release" / "cul_cli.exe")
    dbg_cli = _touch(repo_root / "crates" / "fractalpus-cul" / "target" / "debug" / "cul_cli.exe")
    lad_cli = _touch(local_app_data / "fractalpus" / "bin" / "cul_cli.exe")
    _touch(which_bin)

    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    monkeypatch.delenv("FRACTALPUS_CUL_BIN", raising=False)
    monkeypatch.setenv("FRACTALPUS_CUL_CLI_PATH", str(env_cli))
    monkeypatch.setenv("FRACTALPUS_CULD_PATH", str(env_culd))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(shutil, "which", lambda n: str(which_bin) if "cul_cli" in n else None)

    # 1. explicit_path beats env vars & repo paths
    assert find_cul_binary("cul_cli", explicit_path=explicit, repo_root=repo_root) == explicit

    # 2. env vars beat repo target/release & target/debug
    assert find_cul_binary("cul_cli", repo_root=repo_root) == env_cli
    assert find_cul_binary("culd", repo_root=repo_root) == env_culd

    # 3. target/release beats target/debug
    monkeypatch.delenv("FRACTALPUS_CUL_CLI_PATH", raising=False)
    assert find_cul_binary("cul_cli", repo_root=repo_root) == rel_cli

    # 4. target/debug beats LOCALAPPDATA
    rel_cli.unlink()
    assert find_cul_binary("cul_cli", repo_root=repo_root) == dbg_cli

    # 5. LOCALAPPDATA beats shutil.which
    dbg_cli.unlink()
    assert find_cul_binary("cul_cli", repo_root=repo_root) == lad_cli

    # 6. shutil.which fallback
    lad_cli.unlink()
    assert find_cul_binary("cul_cli", repo_root=repo_root) == which_bin

    # 7. None when nothing exists
    monkeypatch.setattr(shutil, "which", lambda _n: None)
    assert find_cul_binary("cul_cli", repo_root=repo_root) is None


@pytest.mark.parametrize("bad_name", ["", "   ", "dir/cul_cli", "dir\\cul_cli", "../cul_cli"])
def test_find_cul_binary_rejects_invalid_name(bad_name: str) -> None:
    with pytest.raises(ValueError):
        find_cul_binary(bad_name)


# ---------------------------------------------------------------------------
# 3. All 8 frozen dataclasses .to_dict() / .from_dict() round-trips
# ---------------------------------------------------------------------------


def test_all_eight_dataclasses_roundtrip_and_isolation() -> None:
    caps = DesktopCapabilities(
        os="windows",
        windows_live=True,
        tier1_isolated_hdesk=True,
        tier2_watchable_os_desktop=True,
        tier3_foreground_copilot=True,
        uia_available=True,
        notes=("ready",),
        cul_cli_path="cul_cli.exe",
    )
    assert DesktopCapabilities.from_dict(caps.to_dict()) == caps
    with pytest.raises(dataclasses.FrozenInstanceError):
        caps.os = "other"  # type: ignore[misc]
    with pytest.raises(ValueError):
        DesktopCapabilities(
            os="",
            windows_live=False,
            tier1_isolated_hdesk=False,
            tier2_watchable_os_desktop=False,
            tier3_foreground_copilot=False,
            uia_available=False,
        )

    lease = DesktopLease(
        desktop_name="fractalpus_hd_demo",
        tier=DesktopTier.ISOLATED_HDESK,
        lease_id="demo",
        reason="unit test",
        ttl_ms=45_000,
        expires_at_ms=1_700_000_045_000,
        dry_run=False,
    )
    assert DesktopLease.from_dict(lease.to_dict()) == lease

    win = DesktopWindow(
        hwnd=1001,
        pid=2002,
        title="Editor",
        class_name="EditClass",
        visible=True,
        bounds={"left": 1, "top": 2, "right": 300, "bottom": 400},
    )
    win_dict = win.to_dict()
    win_dict["bounds"]["left"] = 999
    assert win.bounds["left"] == 1
    assert DesktopWindow.from_dict(win.to_dict()) == win

    capture = DesktopCapture(
        hwnd=1001,
        width=640,
        height=480,
        pixel_hash="0xabc123",
        byte_len=1_228_800,
        backend="hdesk_printwindow_gdi",
        non_zero_pixels=200_000,
    )
    assert DesktopCapture.from_dict(capture.to_dict()) == capture

    status = WatchableDesktopStatus(
        supported=True,
        available_via="IVirtualDesktopManager",
        window_desktop_guid="11111111-2222-3333-4444-555555555555",
        on_current_desktop=False,
        watch_shortcut_forward="Win+Ctrl+Right",
        watch_shortcut_back="Win+Ctrl+Left",
        note="moveable",
    )
    assert WatchableDesktopStatus.from_dict(status.to_dict()) == status

    elem = UiaElement(
        name="OK",
        automation_id="btn_ok",
        control_type="Button",
        hwnd=1002,
    )
    assert UiaElement.from_dict(elem.to_dict()) == elem

    spec = InputActionSpec(
        action=InputActionKind.KEY_CHORD,
        hwnd=1001,
        tier=DesktopTier.ISOLATED_HDESK,
        mode="isolated_desktop",
        desktop_name="fractalpus_hd_demo",
        vk="S",
        modifiers=("CTRL",),
    )
    assert InputActionSpec.from_dict(spec.to_dict()) == spec

    # "wheel_scroll" alias normalizes to InputActionKind.WHEEL_SCROLL ("scroll")
    wheel_spec = InputActionSpec.from_dict(
        {
            "action": "wheel_scroll",
            "hwnd": 1001,
            "delta_x": 0,
            "delta_y": -120,
        }
    )
    assert wheel_spec.action is InputActionKind.WHEEL_SCROLL
    assert wheel_spec.action.value == "scroll"
    assert InputActionSpec.from_dict(wheel_spec.to_dict()) == wheel_spec

    receipt = DesktopActionReceipt(
        ok=True,
        action="left_click",
        mode="window_message",
        hwnd=1001,
        dispatched=True,
        preempted=False,
        abstained=False,
        encoded_messages=2,
        dry_run=False,
        tier="isolated_hdesk",
    )
    assert DesktopActionReceipt.from_dict(receipt.to_dict()) == receipt


# ---------------------------------------------------------------------------
# 4. DesktopMatrix cul_cli command construction & JSON parsing
# ---------------------------------------------------------------------------


def test_desktop_matrix_cli_commands_and_all_10_inputs(tmp_path: Path) -> None:
    recorded: list[list[str]] = []
    kill_switch = tmp_path / "absent_kill_switch"
    fake_cli = _touch(tmp_path / "cul_cli.exe")

    matrix = DesktopMatrix(
        cul_cli_path=fake_cli,
        kill_switch_path=kill_switch,
        transport_runner=_make_cli_runner(recorded),
        platform_name="win32",
    )

    # capabilities()
    caps = matrix.capabilities()
    assert caps.windows_live is True
    assert recorded[-1][1:4] == ["desktop-matrix", "capabilities", "--json"]

    # run_isolated_proof(...)
    proof = matrix.run_isolated_proof(
        executable="sample_app.exe",
        args=("--flag", "1"),
        lease_id="proof-1",
        ttl_ms=15_000,
        wait_ms=3_000,
        text="HelloGH",
    )
    assert proof["ok"] is True
    assert proof["foreground_stolen"] is False
    proof_cmd = recorded[-1]
    assert proof_cmd[1:3] == ["desktop-matrix", "proof"]
    assert "--json" in proof_cmd
    assert _flag_value(proof_cmd, "--executable") == "sample_app.exe"
    assert _flag_value(proof_cmd, "--lease-id") == "proof-1"
    assert _flag_value(proof_cmd, "--ttl-ms") == "15000"
    assert _flag_value(proof_cmd, "--wait-ms") == "3000"
    assert _flag_value(proof_cmd, "--text") == "HelloGH"
    assert proof_cmd.count("--arg") == 2

    # inspect_watchable_desktop(hwnd)
    inspected = matrix.inspect_watchable_desktop(5678)
    assert inspected.supported is True
    insp_cmd = recorded[-1]
    assert insp_cmd[1:3] == ["desktop-matrix", "watchable-inspect"]
    assert _flag_value(insp_cmd, "--hwnd") == "5678"
    assert "--json" in insp_cmd

    # move_to_watchable_desktop(hwnd, guid)
    moved = matrix.move_to_watchable_desktop(5678, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    assert moved["moved"] is True
    move_cmd = recorded[-1]
    assert move_cmd[1:3] == ["desktop-matrix", "watchable-move"]
    assert _flag_value(move_cmd, "--hwnd") == "5678"
    assert _flag_value(move_cmd, "--desktop-guid") == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert "--json" in move_cmd

    # All 10 input actions via convenience methods
    receipts: list[tuple[DesktopActionReceipt, list[str]]] = []

    def _call_and_capture(fn: Callable[[], DesktopActionReceipt]) -> None:
        r = fn()
        receipts.append((r, recorded[-1]))

    _call_and_capture(lambda: matrix.move(101, 10, 20, mode="window_message"))
    _call_and_capture(lambda: matrix.left_click(101, 15, 25, mode="window_message"))
    _call_and_capture(lambda: matrix.right_click(101, 16, 26, mode="window_message"))
    _call_and_capture(lambda: matrix.middle_click(101, 17, 27, mode="window_message"))
    _call_and_capture(lambda: matrix.double_click(101, 18, 28, mode="window_message"))
    _call_and_capture(
        lambda: matrix.drag(101, 10, 20, 80, 90, steps=12, mode="window_message")
    )
    _call_and_capture(
        lambda: matrix.scroll(101, delta_x=0, delta_y=-120, x=30, y=40, mode="window_message")
    )
    _call_and_capture(lambda: matrix.key_press(101, 65, mode="window_message"))
    _call_and_capture(
        lambda: matrix.key_chord(101, "S", ("CTRL", "SHIFT"), mode="window_message")
    )
    _call_and_capture(lambda: matrix.type_unicode(101, "GhostHands", mode="window_message"))

    expected_actions = [
        "move",
        "left_click",
        "right_click",
        "middle_click",
        "double_click",
        "drag",
        "scroll",
        "key_press",
        "key_chord",
        "type_unicode",
    ]
    assert [r.action for r, _ in receipts] == expected_actions
    for r, cmd in receipts:
        assert r.ok is True
        assert r.dispatched is True
        assert cmd[1] == "input"
        assert _flag_value(cmd, "--hwnd") == "101"
        assert _flag_value(cmd, "--mode") == "window_message"
        assert "--json" in cmd
        assert "--arm-foreground-copilot" not in cmd

    drag_cmd = receipts[5][1]
    assert _flag_value(drag_cmd, "--x") == "10"
    assert _flag_value(drag_cmd, "--y") == "20"
    assert _flag_value(drag_cmd, "--to-x") == "80"
    assert _flag_value(drag_cmd, "--to-y") == "90"
    assert _flag_value(drag_cmd, "--steps") == "12"

    scroll_cmd = receipts[6][1]
    assert _flag_value(scroll_cmd, "--delta-x") == "0"
    assert _flag_value(scroll_cmd, "--delta-y") == "-120"

    key_cmd = receipts[7][1]
    assert _flag_value(key_cmd, "--vk") == "65"

    chord_cmd = receipts[8][1]
    assert _flag_value(chord_cmd, "--vk") == "S"
    assert _flag_value(chord_cmd, "--modifiers") == "CTRL,SHIFT"

    text_cmd = receipts[9][1]
    assert _flag_value(text_cmd, "--text") == "GhostHands"

    # Explicit dispatch_input with Tier-3 armed emits --arm-foreground-copilot
    fg_spec = InputActionSpec(
        action=InputActionKind.LEFT_CLICK,
        hwnd="owned-demo",
        tier=DesktopTier.FOREGROUND_COPILOT,
        mode="foreground_copilot",
        x=5,
        y=6,
    )
    fg_receipt = matrix.dispatch_input(fg_spec, arm_foreground_copilot=True)
    assert fg_receipt.ok is True
    assert "--arm-foreground-copilot" in recorded[-1]
    assert _flag_value(recorded[-1], "--hwnd") == "owned-demo"
    assert _flag_value(recorded[-1], "--mode") == "foreground_copilot"


# ---------------------------------------------------------------------------
# 5. Persistent culd JSON-lines v1 RPC over real loopback TCP socket
# ---------------------------------------------------------------------------


def test_desktop_matrix_culd_rpc_all_10_ops_and_reverse_cleanup(tmp_path: Path) -> None:
    kill_switch = tmp_path / "absent_kill_switch"
    with _LoopbackCuldRpcServer() as srv:
        with DesktopMatrix(
            culd_host=srv.host,
            culd_port=srv.port,
            kill_switch_path=kill_switch,
            platform_name="win32",
        ) as matrix:
            caps = matrix.capabilities()
            assert caps.windows_live is True

            lease1 = matrix.create_isolated_desktop("first", "test-1", ttl_ms=30_000)
            lease2 = matrix.create_isolated_desktop("second", "test-2", ttl_ms=30_000)
            assert lease1.desktop_name == "fractalpus_hd_first"
            assert lease2.desktop_name == "fractalpus_hd_second"

            spawn = matrix.spawn_in_desktop(
                lease1.desktop_name,
                "app.exe",
                ("--mode", "demo"),
                working_dir=str(tmp_path),
                wait_for_window_ms=4_000,
            )
            assert spawn["pid"] == 4242
            assert spawn["hwnd"] == 9001

            windows = matrix.list_desktop_windows(lease1.desktop_name)
            assert len(windows) == 1
            assert windows[0].hwnd == 9001
            assert windows[0].bounds["right"] == 810

            capture = matrix.capture_desktop_window(lease1.desktop_name, 9001)
            assert capture.pixel_hash == "0xdeadbeef"
            assert capture.non_zero_pixels == 412_345

            elements = matrix.probe_desktop_uia(lease1.desktop_name, 9001, max_elements=16)
            assert len(elements) == 1
            assert elements[0].automation_id == "btn_submit"

            watch = matrix.inspect_watchable_desktop(9001)
            assert watch.window_desktop_guid == "11111111-2222-3333-4444-555555555555"

            moved = matrix.move_to_watchable_desktop(9001, "99999999-8888-7777-6666-555555555555")
            assert moved["moved"] is True

            receipt = matrix.type_unicode(9001, "hi", desktop_name=lease1.desktop_name)
            assert receipt.ok is True
            assert receipt.encoded_messages == 2

            # Close lease3 manually so only lease2, lease1 remain for reverse auto-cleanup
            lease3 = matrix.create_isolated_desktop("third", "test-3", ttl_ms=30_000)
            closed_manual = matrix.close_desktop(lease3.desktop_name)
            assert closed_manual["closed"] is True

        # Context manager exited: must have reused a single TCP socket
        assert srv.accept_count == 1

        # Verify exact JSON-lines v1 envelope shape on every request
        ids = [r["id"] for r in srv.requests]
        assert ids == sorted(ids)
        assert len(set(ids)) == len(ids)
        for req in srv.requests:
            assert req["v"] == 1
            assert isinstance(req["id"], int)
            assert isinstance(req["op"], str)
            assert isinstance(req["params"], dict)

        ops = [r["op"] for r in srv.requests]
        for expected_op in (
            "desktop_capabilities",
            "desktop_create",
            "desktop_spawn",
            "desktop_windows",
            "desktop_capture",
            "desktop_uia_probe",
            "desktop_close",
            "watchable_inspect",
            "watchable_move",
            "input_dispatch",
        ):
            assert expected_op in ops

        # Last two desktop_close ops must be reverse order of still-tracked leases: second, first
        close_names = [
            r["params"]["desktop_name"] for r in srv.requests if r["op"] == "desktop_close"
        ]
        assert close_names == [
            "fractalpus_hd_third",
            "fractalpus_hd_second",
            "fractalpus_hd_first",
        ]


@pytest.mark.parametrize(
    ("error_msg", "expected_exc"),
    [
        ("kill_switch_active: halted", KillSwitchError),
        ("permission_denied: foreground_copilot_not_armed", PermissionDeniedError),
        ("internal backend failure", CulError),
    ],
)
def test_desktop_matrix_culd_rpc_error_mapping(
    tmp_path: Path,
    error_msg: str,
    expected_exc: type[BaseException],
) -> None:
    kill_switch = tmp_path / "absent_kill_switch"

    def _err_handler(req: dict[str, Any]) -> dict[str, Any]:
        return {"v": 1, "id": req["id"], "ok": False, "error": error_msg}

    with _LoopbackCuldRpcServer(handler=_err_handler) as srv:
        with DesktopMatrix(
            culd_host=srv.host,
            culd_port=srv.port,
            kill_switch_path=kill_switch,
            platform_name="win32",
        ) as matrix:
            with pytest.raises(expected_exc):
                matrix.capabilities()


# ---------------------------------------------------------------------------
# 6. Fail-closed safety rails
# ---------------------------------------------------------------------------


def test_kill_switch_blocks_all_mutating_ops_without_transport(tmp_path: Path) -> None:
    kill_switch = tmp_path / "cul_kill_switch"
    kill_switch.write_text("STOP", encoding="utf-8")
    calls: list[list[str]] = []

    def _forbid_transport(cmd: Sequence[str]) -> dict[str, Any]:
        calls.append(list(cmd))
        raise AssertionError(f"transport must not be called when kill switch is active: {cmd!r}")

    matrix = DesktopMatrix(
        cul_cli_path=tmp_path / "cul_cli.exe",
        kill_switch_path=kill_switch,
        transport_runner=_forbid_transport,
        platform_name="win32",
    )

    spec = InputActionSpec(action=InputActionKind.LEFT_CLICK, hwnd=123, x=1, y=2)
    mutating_ops: list[Callable[[], Any]] = [
        lambda: matrix.create_isolated_desktop("l1", "test"),
        lambda: matrix.spawn_in_desktop("fractalpus_hd_l1", "app.exe"),
        lambda: matrix.close_desktop("fractalpus_hd_l1"),
        lambda: matrix.run_isolated_proof(),
        lambda: matrix.move_to_watchable_desktop(123, "11111111-2222-3333-4444-555555555555"),
        lambda: matrix.dispatch_input(spec),
        lambda: matrix.move(123, 1, 2),
        lambda: matrix.left_click(123, 1, 2),
        lambda: matrix.right_click(123, 1, 2),
        lambda: matrix.middle_click(123, 1, 2),
        lambda: matrix.double_click(123, 1, 2),
        lambda: matrix.drag(123, 1, 2, 10, 20),
        lambda: matrix.scroll(123, delta_y=-120),
        lambda: matrix.key_press(123, 65),
        lambda: matrix.key_chord(123, "C", ("CTRL",)),
        lambda: matrix.type_unicode(123, "abc"),
    ]
    for op in mutating_ops:
        with pytest.raises(KillSwitchError):
            op()
    assert calls == []


def test_tier3_foreground_copilot_requires_arm_flag(tmp_path: Path) -> None:
    kill_switch = tmp_path / "absent_kill_switch"
    recorded: list[list[str]] = []
    matrix = DesktopMatrix(
        cul_cli_path=_touch(tmp_path / "cul_cli.exe"),
        kill_switch_path=kill_switch,
        transport_runner=_make_cli_runner(recorded),
        platform_name="win32",
    )

    spec = InputActionSpec(
        action=InputActionKind.LEFT_CLICK,
        hwnd=555,
        tier=DesktopTier.FOREGROUND_COPILOT,
        mode="foreground_copilot",
        x=10,
        y=20,
    )
    with pytest.raises(PermissionDeniedError) as exc_info:
        matrix.dispatch_input(spec)
    assert exc_info.value.code == "foreground_copilot_not_armed"
    assert recorded == []

    receipt = matrix.dispatch_input(spec, arm_foreground_copilot=True)
    assert receipt.ok is True
    assert len(recorded) == 1
    assert "--arm-foreground-copilot" in recorded[0]


# ---------------------------------------------------------------------------
# 7. NativeBridge live wiring
# ---------------------------------------------------------------------------


def test_native_bridge_desktop_matrix_wiring_and_security(tmp_path: Path) -> None:
    kill_switch = tmp_path / "absent_kill_switch"
    origin = "https://desktop.example.test"

    def _frame_echo(raw_frame: bytes) -> bytes:
        req = decode_frame(io.BytesIO(raw_frame))
        return encode_frame({"id": req["id"], "ok": True, "echo": req["method"]})

    bridge = NativeBridge(
        allowed_origins=[origin],
        max_pending=1,
        transport_handler=_frame_echo,
    )

    opened = bridge.open_desktop_matrix(
        kill_switch_path=kill_switch,
        platform_name="linux",
    )
    assert isinstance(opened, DesktopMatrix)

    with _LoopbackCuldRpcServer() as srv:
        matrix = bridge.open_desktop_matrix(
            culd_host=srv.host,
            culd_port=srv.port,
            kill_switch_path=kill_switch,
            platform_name="win32",
        )
        try:
            # capabilities
            caps = bridge.call_desktop_matrix("capabilities", {}, origin=origin, desktop_matrix=matrix)
            assert caps["windows_live"] is True

            # list_desktop_windows
            wins = bridge.call_desktop_matrix(
                "list_desktop_windows",
                {"desktop_name": "fractalpus_hd_demo"},
                origin=origin,
                desktop_matrix=matrix,
            )
            assert wins["windows"][0]["hwnd"] == 9001

            # watchable_inspect
            watch = bridge.call_desktop_matrix(
                "watchable_inspect",
                {"hwnd": 9001},
                origin=origin,
                desktop_matrix=matrix,
            )
            assert watch["supported"] is True

            # dispatch_input (spec dict)
            disp1 = bridge.call_desktop_matrix(
                "dispatch_input",
                {
                    "spec": {
                        "action": "left_click",
                        "hwnd": 9001,
                        "x": 12,
                        "y": 34,
                    }
                },
                origin=origin,
                desktop_matrix=matrix,
            )
            assert disp1["ok"] is True
            assert disp1["dispatched"] is True

            # input_dispatch (flat dict)
            disp2 = bridge.call_desktop_matrix(
                "input_dispatch",
                {
                    "action": "wheel_scroll",
                    "hwnd": 9001,
                    "delta_y": -120,
                },
                origin=origin,
                desktop_matrix=matrix,
            )
            assert disp2["ok"] is True
            assert disp2["action"] == "scroll"

            # Disallowed origin rejected
            with pytest.raises(BlockedOriginError):
                bridge.call_desktop_matrix(
                    "capabilities",
                    {},
                    origin="https://untrusted.example.test",
                    desktop_matrix=matrix,
                )

            # Unknown and private ops rejected
            with pytest.raises(BridgeError):
                bridge.call_desktop_matrix("unknown_op", {}, origin=origin, desktop_matrix=matrix)
            with pytest.raises(BridgeError):
                bridge.call_desktop_matrix(
                    "_dispatch_frame",
                    {},
                    origin=origin,
                    desktop_matrix=matrix,
                )

            # Non-dict params rejected
            with pytest.raises(BridgeError):
                bridge.call_desktop_matrix(
                    "capabilities",
                    "bad",  # type: ignore[arg-type]
                    origin=origin,
                    desktop_matrix=matrix,
                )
        finally:
            matrix.close()

    # Backpressure enforcement
    entered = threading.Event()
    release = threading.Event()
    slow_calls: list[list[str]] = []

    def _slow_runner(cmd: Sequence[str]) -> dict[str, Any]:
        entered.set()
        release.wait(timeout=2.0)
        return _make_cli_runner(slow_calls)(cmd)

    slow_matrix = bridge.open_desktop_matrix(
        cul_cli_path=_touch(tmp_path / "cul_cli.exe"),
        kill_switch_path=kill_switch,
        transport_runner=_slow_runner,
        platform_name="win32",
    )
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            bridge.call_desktop_matrix(
                "capabilities",
                {},
                origin=origin,
                desktop_matrix=slow_matrix,
            )
        except BaseException as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    assert entered.wait(timeout=2.0)
    with pytest.raises(BridgeBackpressureError):
        bridge.call_desktop_matrix(
            "capabilities",
            {},
            origin=origin,
            desktop_matrix=slow_matrix,
        )
    release.set()
    t.join(timeout=2.0)
    assert errors == []
    assert bridge.pending == 0

    # Existing length-prefixed frame round-trip remains intact
    echo = bridge.call("ping", {"seq": 1}, origin=origin)
    assert echo == {"id": 1, "ok": True, "echo": "ping"}


# ---------------------------------------------------------------------------
# 8. Strict argument validation (ValueError)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_steps", [0, -1, True, False, 65536])
def test_validation_rejects_bad_drag_steps(bad_steps: Any) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(
            action=InputActionKind.DRAG,
            hwnd=1,
            x=0,
            y=0,
            to_x=10,
            to_y=10,
            steps=bad_steps,
        )


@pytest.mark.parametrize("bad_text", ["", None])
def test_validation_rejects_empty_type_unicode(bad_text: Any) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(action=InputActionKind.TYPE_UNICODE, hwnd=1, text=bad_text)


@pytest.mark.parametrize("bad_hwnd", [0, -1, True, False, "bad-str", ""])
def test_validation_rejects_invalid_hwnd(bad_hwnd: Any) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(action=InputActionKind.MOVE, hwnd=bad_hwnd, x=1, y=2)


@pytest.mark.parametrize("bad_mode", ["invalid_mode", ""])
def test_validation_rejects_invalid_mode(bad_mode: str) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(action=InputActionKind.MOVE, hwnd=1, x=1, y=2, mode=bad_mode)


@pytest.mark.parametrize(
    "kind",
    [
        InputActionKind.MOVE,
        InputActionKind.LEFT_CLICK,
        InputActionKind.RIGHT_CLICK,
        InputActionKind.MIDDLE_CLICK,
        InputActionKind.DOUBLE_CLICK,
    ],
)
def test_validation_requires_xy_for_pointer_actions(kind: InputActionKind) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(action=kind, hwnd=1, x=10)
    with pytest.raises(ValueError):
        InputActionSpec(action=kind, hwnd=1, y=20)


def test_validation_requires_drag_endpoints_and_scroll_deltas() -> None:
    with pytest.raises(ValueError):
        InputActionSpec(action=InputActionKind.DRAG, hwnd=1, x=1, y=2, to_x=3)
    with pytest.raises(ValueError):
        InputActionSpec(action=InputActionKind.DRAG, hwnd=1, x=1, y=2, to_y=4)
    with pytest.raises(ValueError):
        InputActionSpec(action=InputActionKind.WHEEL_SCROLL, hwnd=1)


@pytest.mark.parametrize("bad_vk", [None, 0, -5, True, ""])
def test_validation_rejects_invalid_vk_for_key_actions(bad_vk: Any) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(action=InputActionKind.KEY_PRESS, hwnd=1, vk=bad_vk)
    with pytest.raises(ValueError):
        InputActionSpec(
            action=InputActionKind.KEY_CHORD,
            hwnd=1,
            vk=bad_vk,
            modifiers=("CTRL",),
        )


@pytest.mark.parametrize("bad_mods", [(), ("",), (0,), (True,)])
def test_validation_rejects_invalid_key_chord_modifiers(bad_mods: Any) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(
            action=InputActionKind.KEY_CHORD,
            hwnd=1,
            vk="A",
            modifiers=bad_mods,
        )


def test_validation_rejects_bad_lease_args(tmp_path: Path) -> None:
    matrix = DesktopMatrix(
        kill_switch_path=tmp_path / "absent_kill_switch",
        transport_runner=_make_cli_runner([]),
        platform_name="win32",
    )
    for bad_id in ("", "   "):
        with pytest.raises(ValueError):
            matrix.create_isolated_desktop(bad_id, "valid reason")
    for bad_reason in ("", "   "):
        with pytest.raises(ValueError):
            matrix.create_isolated_desktop("valid-id", bad_reason)
    for bad_ttl in (0, -10, True, False):
        with pytest.raises(ValueError):
            matrix.create_isolated_desktop("valid-id", "valid reason", ttl_ms=bad_ttl)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 9. Sustained hold/release inputs, find_windows, and pixel-first UIA fallback
# ---------------------------------------------------------------------------


def test_hold_release_enums_and_spec_roundtrips() -> None:
    assert InputActionKind.KEY_DOWN.value == "key_down"
    assert InputActionKind.KEY_UP.value == "key_up"
    assert InputActionKind.MOUSE_DOWN.value == "mouse_down"
    assert InputActionKind.MOUSE_UP.value == "mouse_up"

    key_down_spec = InputActionSpec(
        action=InputActionKind.KEY_DOWN,
        hwnd=101,
        tier=DesktopTier.ISOLATED_HDESK,
        mode="isolated_desktop",
        desktop_name="fractalpus_hd_demo",
        vk="W",
    )
    key_down_dict = key_down_spec.to_dict()
    assert key_down_dict["action"] == "key_down"
    assert key_down_dict["button"] is None
    assert InputActionSpec.from_dict(key_down_dict) == key_down_spec

    key_up_spec = InputActionSpec(
        action=InputActionKind.KEY_UP,
        hwnd=101,
        vk=87,
    )
    assert InputActionSpec.from_dict(key_up_spec.to_dict()) == key_up_spec

    for button in ("left", "right", "middle"):
        md_spec = InputActionSpec(
            action=InputActionKind.MOUSE_DOWN,
            hwnd=202,
            x=40,
            y=60,
            button=button,
        )
        md_dict = md_spec.to_dict()
        assert md_dict["button"] == button
        assert InputActionSpec.from_dict(md_dict) == md_spec

        mu_spec = InputActionSpec(
            action=InputActionKind.MOUSE_UP,
            hwnd=202,
            x=40,
            y=60,
            button=button,
        )
        mu_dict = mu_spec.to_dict()
        assert mu_dict["button"] == button
        assert InputActionSpec.from_dict(mu_dict) == mu_spec

    mu_default = InputActionSpec(action=InputActionKind.MOUSE_UP, hwnd=202, x=1, y=2)
    assert mu_default.button is None
    assert InputActionSpec.from_dict(mu_default.to_dict()) == mu_default


@pytest.mark.parametrize("bad_button", ["extra", "", "LEFT", "xbutton1", 123, True])
def test_hold_release_rejects_invalid_button(bad_button: Any) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(
            action=InputActionKind.MOUSE_DOWN,
            hwnd=1,
            x=10,
            y=20,
            button=bad_button,
        )
    with pytest.raises(ValueError):
        InputActionSpec(
            action=InputActionKind.MOUSE_UP,
            hwnd=1,
            x=10,
            y=20,
            button=bad_button,
        )


@pytest.mark.parametrize("kind", [InputActionKind.KEY_DOWN, InputActionKind.KEY_UP])
@pytest.mark.parametrize("bad_vk", [None, 0, -5, True, ""])
def test_hold_release_requires_valid_vk(kind: InputActionKind, bad_vk: Any) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(action=kind, hwnd=1, vk=bad_vk)


@pytest.mark.parametrize("kind", [InputActionKind.MOUSE_DOWN, InputActionKind.MOUSE_UP])
def test_hold_release_requires_xy(kind: InputActionKind) -> None:
    with pytest.raises(ValueError):
        InputActionSpec(action=kind, hwnd=1, x=10, button="left")
    with pytest.raises(ValueError):
        InputActionSpec(action=kind, hwnd=1, y=20, button="left")


def test_hold_release_cli_argv_and_button_modes(tmp_path: Path) -> None:
    recorded: list[list[str]] = []
    matrix = DesktopMatrix(
        cul_cli_path=_touch(tmp_path / "cul_cli.exe"),
        kill_switch_path=tmp_path / "absent_kill_switch",
        transport_runner=_make_cli_runner(recorded),
        platform_name="win32",
    )

    r_kd = matrix.key_down(301, "SHIFT", mode="window_message")
    kd_cmd = recorded[-1]
    assert r_kd.ok is True and r_kd.action == "key_down"
    assert _flag_value(kd_cmd, "--action") == "key_down"
    assert _flag_value(kd_cmd, "--vk") == "SHIFT"
    assert "--button" not in kd_cmd

    r_ku = matrix.key_up(301, 16, mode="window_message")
    ku_cmd = recorded[-1]
    assert r_ku.ok is True and r_ku.action == "key_up"
    assert _flag_value(ku_cmd, "--action") == "key_up"
    assert _flag_value(ku_cmd, "--vk") == "16"
    assert "--button" not in ku_cmd

    # Default button ("left")
    r_md_default = matrix.mouse_down(301, 10, 20, mode="window_message")
    md_default_cmd = recorded[-1]
    assert r_md_default.ok is True and r_md_default.action == "mouse_down"
    assert _flag_value(md_default_cmd, "--action") == "mouse_down"
    assert _flag_value(md_default_cmd, "--x") == "10"
    assert _flag_value(md_default_cmd, "--y") == "20"
    assert _flag_value(md_default_cmd, "--button") == "left"

    # Positional button ("right")
    r_md_pos = matrix.mouse_down(301, 11, 21, "right", mode="window_message")
    md_pos_cmd = recorded[-1]
    assert r_md_pos.ok is True and r_md_pos.action == "mouse_down"
    assert _flag_value(md_pos_cmd, "--button") == "right"

    # Keyword button ("middle")
    r_mu_kw = matrix.mouse_up(301, 12, 22, button="middle", mode="window_message")
    mu_kw_cmd = recorded[-1]
    assert r_mu_kw.ok is True and r_mu_kw.action == "mouse_up"
    assert _flag_value(mu_kw_cmd, "--action") == "mouse_up"
    assert _flag_value(mu_kw_cmd, "--button") == "middle"

    # Positional button ("left") on mouse_up
    r_mu_pos = matrix.mouse_up(301, 13, 23, "left", mode="window_message")
    mu_pos_cmd = recorded[-1]
    assert r_mu_pos.ok is True and r_mu_pos.action == "mouse_up"
    assert _flag_value(mu_pos_cmd, "--button") == "left"


def test_hold_release_culd_rpc_loopback(tmp_path: Path) -> None:
    kill_switch = tmp_path / "absent_kill_switch"
    with _LoopbackCuldRpcServer() as srv:
        with DesktopMatrix(
            culd_host=srv.host,
            culd_port=srv.port,
            kill_switch_path=kill_switch,
            platform_name="win32",
        ) as matrix:
            assert matrix.key_down(9001, "W", desktop_name="fractalpus_hd_demo").ok is True
            assert matrix.key_up(9001, "W", desktop_name="fractalpus_hd_demo").ok is True
            assert matrix.mouse_down(9001, 50, 60, "right", desktop_name="fractalpus_hd_demo").ok is True
            assert (
                matrix.mouse_up(
                    9001,
                    50,
                    60,
                    button="middle",
                    desktop_name="fractalpus_hd_demo",
                ).ok
                is True
            )

        assert srv.accept_count == 1
        assert [r["op"] for r in srv.requests] == ["input_dispatch"] * 4
        p_kd, p_ku, p_md, p_mu = [r["params"] for r in srv.requests]
        assert p_kd["action"] == "key_down" and p_kd["vk"] == "W" and "button" not in p_kd
        assert p_ku["action"] == "key_up" and p_ku["vk"] == "W" and "button" not in p_ku
        assert p_md["action"] == "mouse_down" and p_md["x"] == 50 and p_md["y"] == 60
        assert p_md["button"] == "right"
        assert p_mu["action"] == "mouse_up" and p_mu["x"] == 50 and p_mu["y"] == 60
        assert p_mu["button"] == "middle"


def test_hold_release_tier3_and_kill_switch_guards(tmp_path: Path) -> None:
    # Tier-3 foreground copilot guards
    recorded: list[list[str]] = []
    matrix = DesktopMatrix(
        cul_cli_path=_touch(tmp_path / "cul_cli.exe"),
        kill_switch_path=tmp_path / "absent_kill_switch",
        transport_runner=_make_cli_runner(recorded),
        platform_name="win32",
    )

    unarmed_calls: list[Callable[[], DesktopActionReceipt]] = [
        lambda: matrix.key_down(
            401, "A", tier=DesktopTier.FOREGROUND_COPILOT, mode="foreground_copilot"
        ),
        lambda: matrix.key_up(
            401, "A", tier=DesktopTier.FOREGROUND_COPILOT, mode="foreground_copilot"
        ),
        lambda: matrix.mouse_down(
            401, 5, 6, "left", tier=DesktopTier.FOREGROUND_COPILOT, mode="foreground_copilot"
        ),
        lambda: matrix.mouse_up(
            401, 5, 6, button="right", tier=DesktopTier.FOREGROUND_COPILOT, mode="foreground_copilot"
        ),
    ]
    for fn in unarmed_calls:
        with pytest.raises(PermissionDeniedError) as exc_info:
            fn()
        assert exc_info.value.code == "foreground_copilot_not_armed"
    assert recorded == []

    armed_calls: list[tuple[str, Callable[[], DesktopActionReceipt]]] = [
        (
            "key_down",
            lambda: matrix.key_down(
                401,
                "A",
                tier=DesktopTier.FOREGROUND_COPILOT,
                mode="foreground_copilot",
                arm_foreground_copilot=True,
            ),
        ),
        (
            "key_up",
            lambda: matrix.key_up(
                401,
                "A",
                tier=DesktopTier.FOREGROUND_COPILOT,
                mode="foreground_copilot",
                arm_foreground_copilot=True,
            ),
        ),
        (
            "mouse_down",
            lambda: matrix.mouse_down(
                401,
                5,
                6,
                "left",
                tier=DesktopTier.FOREGROUND_COPILOT,
                mode="foreground_copilot",
                arm_foreground_copilot=True,
            ),
        ),
        (
            "mouse_up",
            lambda: matrix.mouse_up(
                401,
                5,
                6,
                button="right",
                tier=DesktopTier.FOREGROUND_COPILOT,
                mode="foreground_copilot",
                arm_foreground_copilot=True,
            ),
        ),
    ]
    for expected_action, fn in armed_calls:
        receipt = fn()
        assert receipt.ok is True
        assert receipt.action == expected_action
        assert "--arm-foreground-copilot" in recorded[-1]

    # Kill-switch blocks all 4 without calling transport
    kill_switch = tmp_path / "active_kill_switch"
    kill_switch.write_text("STOP", encoding="utf-8")
    blocked_calls: list[list[str]] = []

    def _forbid_transport(cmd: Sequence[str]) -> dict[str, Any]:
        blocked_calls.append(list(cmd))
        raise AssertionError(f"transport must not be called: {cmd!r}")

    ks_matrix = DesktopMatrix(
        cul_cli_path=tmp_path / "cul_cli.exe",
        kill_switch_path=kill_switch,
        transport_runner=_forbid_transport,
        platform_name="win32",
    )
    for fn in (
        lambda: ks_matrix.key_down(123, "A"),
        lambda: ks_matrix.key_up(123, "A"),
        lambda: ks_matrix.mouse_down(123, 1, 2, "left"),
        lambda: ks_matrix.mouse_up(123, 1, 2, button="right"),
    ):
        with pytest.raises(KillSwitchError):
            fn()
    assert blocked_calls == []


def test_find_windows_culd_and_filtering(tmp_path: Path) -> None:
    kill_switch = tmp_path / "absent_kill_switch"
    with _LoopbackCuldRpcServer() as srv:
        with DesktopMatrix(
            culd_host=srv.host,
            culd_port=srv.port,
            kill_switch_path=kill_switch,
            platform_name="win32",
        ) as matrix:
            # Isolated HDESK uses desktop_windows
            hdesk_wins = matrix.find_windows(desktop_name="fractalpus_hd_demo")
            assert [w.hwnd for w in hdesk_wins] == [9001]

            # Active desktop uses active_windows
            active_all = matrix.find_windows()
            assert [w.hwnd for w in active_all] == [7001, 7002]

            # Case-insensitive title_contains (server returns all, client filters deterministically)
            by_title = matrix.find_windows(title_contains="CANVAS")
            assert [w.hwnd for w in by_title] == [7002]

            # Exact pid filter
            by_pid = matrix.find_windows(pid=1111)
            assert [w.hwnd for w in by_pid] == [7001]

            # Combined filter matching none
            none_match = matrix.find_windows(title_contains="canvas", pid=1111)
            assert none_match == []

            # Isolated HDESK client-side filtering when no match
            hdesk_filtered = matrix.find_windows(
                desktop_name="fractalpus_hd_demo",
                title_contains="app window",
                pid=4242,
            )
            assert [w.hwnd for w in hdesk_filtered] == [9001]
            assert (
                matrix.find_windows(desktop_name="fractalpus_hd_demo", pid=9999) == []
            )

        assert srv.requests[0]["op"] == "desktop_windows"
        assert srv.requests[0]["params"]["desktop_name"] == "fractalpus_hd_demo"

        assert srv.requests[1]["op"] == "active_windows"
        assert srv.requests[1]["params"] == {}

        assert srv.requests[2]["op"] == "active_windows"
        assert srv.requests[2]["params"] == {"title_contains": "CANVAS"}

        assert srv.requests[3]["op"] == "active_windows"
        assert srv.requests[3]["params"] == {"pid": 1111}

        assert srv.requests[4]["op"] == "active_windows"
        assert srv.requests[4]["params"] == {"title_contains": "canvas", "pid": 1111}


def test_find_windows_cli_argv_and_filtering(tmp_path: Path) -> None:
    recorded: list[list[str]] = []
    kill_switch = tmp_path / "absent_kill_switch"
    fake_cli = _touch(tmp_path / "cul_cli.exe")
    matrix = DesktopMatrix(
        cul_cli_path=fake_cli,
        kill_switch_path=kill_switch,
        transport_runner=_make_cli_runner(recorded),
        platform_name="win32",
    )

    # Isolated HDESK via CLI
    wins_hd = matrix.find_windows(
        desktop_name="fractalpus_hd_iso",
        title_contains="ALPHA",
        pid=3001,
    )
    assert [w.hwnd for w in wins_hd] == [8001]
    cmd_hd = recorded[-1]
    assert cmd_hd[:3] == [str(fake_cli), "desktop-matrix", "windows"]
    assert _flag_value(cmd_hd, "--desktop-name") == "fractalpus_hd_iso"
    assert _flag_value(cmd_hd, "--title-contains") == "ALPHA"
    assert _flag_value(cmd_hd, "--pid") == "3001"
    assert "--json" in cmd_hd
    assert _flag_value(cmd_hd, "--kill-switch-path") == str(kill_switch)

    # Active desktop via CLI (no --desktop-name)
    wins_active = matrix.find_windows(title_contains="beta")
    assert [w.hwnd for w in wins_active] == [8002]
    cmd_active = recorded[-1]
    assert cmd_active[:3] == [str(fake_cli), "desktop-matrix", "windows"]
    assert "--desktop-name" not in cmd_active
    assert _flag_value(cmd_active, "--title-contains") == "beta"
    assert "--pid" not in cmd_active
    assert "--json" in cmd_active
    assert _flag_value(cmd_active, "--kill-switch-path") == str(kill_switch)

    # Exact pid match with no filters omitted
    wins_all = matrix.find_windows()
    assert [w.hwnd for w in wins_all] == [8001, 8002]
    cmd_all = recorded[-1]
    assert "--desktop-name" not in cmd_all
    assert "--title-contains" not in cmd_all
    assert "--pid" not in cmd_all


def test_find_windows_validation_and_bad_payload(tmp_path: Path) -> None:
    kill_switch = tmp_path / "absent_kill_switch"
    matrix = DesktopMatrix(
        cul_cli_path=_touch(tmp_path / "cul_cli.exe"),
        kill_switch_path=kill_switch,
        transport_runner=_make_cli_runner([]),
        platform_name="win32",
    )

    for bad_pid in (0, -1, True, False):
        with pytest.raises(ValueError):
            matrix.find_windows(pid=bad_pid)  # type: ignore[arg-type]
    for bad_title in ("", "   "):
        with pytest.raises(ValueError):
            matrix.find_windows(title_contains=bad_title)
    for bad_desktop in ("", "   "):
        with pytest.raises(ValueError):
            matrix.find_windows(desktop_name=bad_desktop)

    def _bad_windows_handler(req: dict[str, Any]) -> dict[str, Any]:
        return {"v": 1, "id": req["id"], "ok": True, "result": {"windows": "bad"}}

    with _LoopbackCuldRpcServer(handler=_bad_windows_handler) as srv:
        with DesktopMatrix(
            culd_host=srv.host,
            culd_port=srv.port,
            kill_switch_path=kill_switch,
            platform_name="win32",
        ) as bad_matrix:
            with pytest.raises(CulError):
                bad_matrix.find_windows()

    bad_cli_matrix = DesktopMatrix(
        cul_cli_path=_touch(tmp_path / "cul_cli.exe"),
        kill_switch_path=kill_switch,
        transport_runner=_make_cli_runner([], response={"ok": True, "windows": "bad"}),
        platform_name="win32",
    )
    with pytest.raises(CulError):
        bad_cli_matrix.find_windows(desktop_name="fractalpus_hd_demo")


def test_native_bridge_find_and_active_windows(tmp_path: Path) -> None:
    kill_switch = tmp_path / "absent_kill_switch"
    origin = "https://desktop.example.test"
    bridge = NativeBridge(
        allowed_origins=[origin],
        max_pending=2,
        transport_handler=lambda raw: raw,
    )

    with _LoopbackCuldRpcServer() as srv:
        matrix = bridge.open_desktop_matrix(
            culd_host=srv.host,
            culd_port=srv.port,
            kill_switch_path=kill_switch,
            platform_name="win32",
        )
        try:
            res_find = bridge.call_desktop_matrix(
                "find_windows",
                {"desktop_name": "fractalpus_hd_demo", "title_contains": "app"},
                origin=origin,
                desktop_matrix=matrix,
            )
            assert [w["hwnd"] for w in res_find["windows"]] == [9001]

            res_active = bridge.call_desktop_matrix(
                "active_windows",
                {"title_contains": "canvas", "pid": 2222},
                origin=origin,
                desktop_matrix=matrix,
            )
            assert [w["hwnd"] for w in res_active["windows"]] == [7002]

            with pytest.raises(BlockedOriginError):
                bridge.call_desktop_matrix(
                    "find_windows",
                    {},
                    origin="https://evil.example.test",
                    desktop_matrix=matrix,
                )
            with pytest.raises(BlockedOriginError):
                bridge.call_desktop_matrix(
                    "active_windows",
                    {},
                    origin="https://evil.example.test",
                    desktop_matrix=matrix,
                )
        finally:
            matrix.close()


@pytest.mark.parametrize(
    "result_payload",
    [
        {"elements": []},
        {},
        {"elements": None},
    ],
)
def test_probe_desktop_uia_pixel_first_empty_fallback(
    tmp_path: Path,
    result_payload: dict[str, Any],
) -> None:
    def _uia_handler(req: dict[str, Any]) -> dict[str, Any]:
        return {"v": 1, "id": req["id"], "ok": True, "result": result_payload}

    with _LoopbackCuldRpcServer(handler=_uia_handler) as srv:
        with DesktopMatrix(
            culd_host=srv.host,
            culd_port=srv.port,
            kill_switch_path=tmp_path / "absent_kill_switch",
            platform_name="win32",
        ) as matrix:
            assert matrix.probe_desktop_uia("fractalpus_hd_canvas", 9001) == []


@pytest.mark.parametrize("bad_elements", ["bad", 123, {"name": "not-a-list"}])
def test_probe_desktop_uia_rejects_invalid_non_none_elements(
    tmp_path: Path,
    bad_elements: Any,
) -> None:
    def _bad_uia_handler(req: dict[str, Any]) -> dict[str, Any]:
        return {"v": 1, "id": req["id"], "ok": True, "result": {"elements": bad_elements}}

    with _LoopbackCuldRpcServer(handler=_bad_uia_handler) as srv:
        with DesktopMatrix(
            culd_host=srv.host,
            culd_port=srv.port,
            kill_switch_path=tmp_path / "absent_kill_switch",
            platform_name="win32",
        ) as matrix:
            with pytest.raises(CulError):
                matrix.probe_desktop_uia("fractalpus_hd_canvas", 9001)


# ---------------------------------------------------------------------------
# 10. Live Win32 integration tests (auto-skipped off Windows or without bins)
# ---------------------------------------------------------------------------


def _resolve_live_cul_binary(name: str) -> Path | None:
    env_var = "FRACTALPUS_CUL_CLI_PATH" if name == "cul_cli" else "FRACTALPUS_CULD_PATH"
    env_val = os.environ.get(env_var)
    if env_val:
        env_candidate = Path(env_val)
        if env_candidate.is_file():
            return env_candidate
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        exe_name = name if name.lower().endswith(".exe") else f"{name}.exe"
        cargo_rel = Path(local_app_data) / "fractalpus-cargo-target" / "release" / exe_name
        if cargo_rel.is_file():
            return cargo_rel
    found = find_cul_binary(name)
    if found is not None and found.is_file():
        return found
    return None


_LIVE_CUL_CLI = _resolve_live_cul_binary("cul_cli") if sys.platform == "win32" else None
_LIVE_CULD = _resolve_live_cul_binary("culd") if sys.platform == "win32" else None
_LIVE_CLI_READY = _LIVE_CUL_CLI is not None
_LIVE_CULD_READY = _LIVE_CULD is not None
_LISTEN_RE = re.compile(r"culd listening on 127\.0\.0\.1:(\d+)")


def _win32_get_foreground_hwnd() -> int:
    return int(ctypes.windll.user32.GetForegroundWindow())


def _win32_is_pid_running(pid: int) -> bool:
    process_query_limited_info = 0x1000
    synchronize = 0x00100000
    still_active = 259
    handle = ctypes.windll.kernel32.OpenProcess(
        process_query_limited_info | synchronize,
        False,
        int(pid),
    )
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not ok:
            return False
        return exit_code.value == still_active
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _spawn_live_culd(kill_switch_path: Path) -> tuple[subprocess.Popen[str], int]:
    assert _LIVE_CULD is not None
    proc = subprocess.Popen(
        [
            str(_LIVE_CULD),
            "--bind",
            "127.0.0.1:0",
            "--kill-switch-path",
            str(kill_switch_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    assert proc.stdout is not None
    lines: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            lines.put(raw_line)
        lines.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    deadline = time.monotonic() + 10.0
    collected: list[str] = []
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            item = lines.get(timeout=remaining)
        except queue.Empty:
            break
        if item is None:
            break
        collected.append(item.strip())
        match = _LISTEN_RE.search(item)
        if match:
            return proc, int(match.group(1))
    stderr_out = proc.stderr.read() if proc.stderr is not None else ""
    proc.terminate()
    proc.wait(timeout=5.0)
    raise AssertionError(
        f"culd failed to announce listening port; stdout={collected!r} stderr={stderr_out!r}"
    )


def _send_culd_shutdown(port: int) -> dict[str, Any]:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        req = json.dumps({"v": 1, "id": 999999, "op": "shutdown", "params": {}}) + "\n"
        sock.sendall(req.encode("utf-8"))
        reader = sock.makefile("r", encoding="utf-8", newline="\n")
        with reader:
            reply_line = reader.readline()
    return json.loads(reply_line)


@pytest.mark.skipif(
    not _LIVE_CLI_READY,
    reason="Requires Windows and a compiled cul_cli.exe discovered via env/LOCALAPPDATA/target",
)
def test_live_win32_cul_cli_desktop_matrix_and_sustained_inputs(tmp_path: Path) -> None:
    assert _LIVE_CUL_CLI is not None
    kill_switch = tmp_path / "absent_kill_switch"
    matrix = DesktopMatrix(
        cul_cli_path=_LIVE_CUL_CLI,
        kill_switch_path=kill_switch,
    )

    caps = matrix.capabilities()
    assert caps.os == "windows"
    assert caps.windows_live is True
    assert caps.tier1_isolated_hdesk is True

    windows = matrix.find_windows()
    assert isinstance(windows, list)
    for win in windows:
        assert isinstance(win, DesktopWindow)

    proof = matrix.run_isolated_proof(
        executable="charmap.exe",
        lease_id="pytest-cli-live",
        ttl_ms=30_000,
        wait_ms=5_000,
        text="GhostHands",
    )
    assert proof["ok"] is True
    assert proof["foreground_stolen"] is False
    assert proof["cleanup_ok"] is True
    assert proof["pid"] > 0
    assert proof["hwnd"] != 0
    assert proof["capture"]["non_zero_pixels"] > 0

    for receipt in (
        matrix.key_down("owned-demo", "shift", mode="window_message"),
        matrix.key_up("owned-demo", "shift", mode="window_message"),
        matrix.mouse_down("owned-demo", 20, 20, button="left", mode="window_message"),
        matrix.mouse_up("owned-demo", 20, 20, button="left", mode="window_message"),
    ):
        assert receipt.ok is True
        assert receipt.dispatched is True
        assert receipt.dry_run is False
        assert isinstance(receipt.hwnd, int) and receipt.hwnd > 0


@pytest.mark.skipif(
    not _LIVE_CULD_READY,
    reason="Requires Windows and a compiled culd.exe discovered via env/LOCALAPPDATA/target",
)
def test_live_win32_culd_isolated_desktop_lifecycle(tmp_path: Path) -> None:
    kill_switch = tmp_path / "absent_kill_switch"
    proc, port = _spawn_live_culd(kill_switch)
    fg_before = _win32_get_foreground_hwnd()
    spawned_pid: int | None = None
    try:
        with DesktopMatrix(
            culd_host="127.0.0.1",
            culd_port=port,
            kill_switch_path=kill_switch,
        ) as matrix:
            caps = matrix.capabilities()
            assert caps.windows_live is True
            assert caps.tier1_isolated_hdesk is True

            lease = matrix.create_isolated_desktop(
                "pytest-rpc-live",
                "GH-1 pytest live RPC lifecycle",
                ttl_ms=30_000,
            )
            assert lease.dry_run is False

            spawn = matrix.spawn_in_desktop(
                lease.desktop_name,
                "charmap.exe",
                wait_for_window_ms=5_000,
            )
            spawned_pid = int(spawn["pid"])
            hwnd = int(spawn["hwnd"])
            assert spawned_pid > 0
            assert hwnd > 0

            desktop_windows = matrix.list_desktop_windows(lease.desktop_name)
            assert any(w.hwnd == hwnd for w in desktop_windows)

            active_windows = matrix.find_windows()
            assert isinstance(active_windows, list)

            capture = matrix.capture_desktop_window(lease.desktop_name, hwnd)
            assert capture.non_zero_pixels > 0
            assert capture.pixel_hash.startswith("0x")

            elements = matrix.probe_desktop_uia(lease.desktop_name, hwnd, max_elements=64)
            assert isinstance(elements, list)
            for elem in elements:
                assert isinstance(elem, UiaElement)

            for receipt in (
                matrix.type_unicode(hwnd, "GhostHands", desktop_name=lease.desktop_name),
                matrix.scroll(hwnd, delta_y=120, x=50, y=50, desktop_name=lease.desktop_name),
                matrix.right_click(hwnd, 50, 50, desktop_name=lease.desktop_name),
                matrix.key_down(hwnd, "shift", desktop_name=lease.desktop_name),
                matrix.key_up(hwnd, "shift", desktop_name=lease.desktop_name),
                matrix.mouse_down(hwnd, 50, 50, button="left", desktop_name=lease.desktop_name),
                matrix.mouse_up(hwnd, 50, 50, button="left", desktop_name=lease.desktop_name),
            ):
                assert receipt.ok is True
                assert receipt.dispatched is True
                assert receipt.dry_run is False

            closed = matrix.close_desktop(lease.desktop_name)
            assert closed["closed"] is True
            assert spawned_pid in closed["terminated_pids"]

        shutdown_reply = _send_culd_shutdown(port)
        assert shutdown_reply["ok"] is True
        assert proc.wait(timeout=5.0) == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5.0)

    fg_after = _win32_get_foreground_hwnd()
    assert fg_after == fg_before
    if spawned_pid is not None:
        deadline = time.monotonic() + 3.0
        while _win32_is_pid_running(spawned_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _win32_is_pid_running(spawned_pid)
