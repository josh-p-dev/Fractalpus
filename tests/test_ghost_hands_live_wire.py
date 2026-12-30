"""Unit and live Windows E2E tests for Ghost Hands live Rust wire & daemon supervisor."""

from __future__ import annotations

import ctypes
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.ghost_hands import GhostHands, GhostHandsConfig
from fractalpus.ghost_hands.daemon_supervisor import (
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    GhostHandsDaemonError,
    GhostHandsDaemonSupervisor,
    _Win32JobObject,
    discover_ghost_hands_daemon_binary,
)
from fractalpus.ghost_hands.desktop_matrix import (
    DesktopMatrix,
    DesktopTier,
    InputActionKind,
    InputActionSpec,
    normalize_input_action_kind,
)


def _is_pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID is currently running."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    import os

    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _discover_live_daemon() -> Path | None:
    try:
        return discover_ghost_hands_daemon_binary()
    except GhostHandsDaemonError:
        return None


# ---------------------------------------------------------------------------
# 1. Verb normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_verb", "expected"),
    [
        ("type_text", InputActionKind.TYPE_UNICODE),
        ("type", InputActionKind.TYPE_UNICODE),
        ("input_text", InputActionKind.TYPE_UNICODE),
        ("write", InputActionKind.TYPE_UNICODE),
        ("type_unicode", InputActionKind.TYPE_UNICODE),
        ("hotkey", InputActionKind.KEY_CHORD),
        ("shortcut", InputActionKind.KEY_CHORD),
        ("chord", InputActionKind.KEY_CHORD),
        ("key_chord", InputActionKind.KEY_CHORD),
        ("click", InputActionKind.LEFT_CLICK),
        ("left_click", InputActionKind.LEFT_CLICK),
        ("mouse_click", InputActionKind.LEFT_CLICK),
        ("right_click", InputActionKind.RIGHT_CLICK),
        ("context_click", InputActionKind.RIGHT_CLICK),
        ("middle_click", InputActionKind.MIDDLE_CLICK),
        ("double_click", InputActionKind.DOUBLE_CLICK),
        ("dblclick", InputActionKind.DOUBLE_CLICK),
        ("drag", InputActionKind.DRAG),
        ("mouse_drag", InputActionKind.DRAG),
        ("move", InputActionKind.MOVE),
        ("mouse_move", InputActionKind.MOVE),
        ("hover", InputActionKind.MOVE),
        ("scroll", InputActionKind.WHEEL_SCROLL),
        ("wheel_scroll", InputActionKind.WHEEL_SCROLL),
        ("mouse_wheel", InputActionKind.WHEEL_SCROLL),
        ("key_press", InputActionKind.KEY_PRESS),
        ("press", InputActionKind.KEY_PRESS),
        ("key", InputActionKind.KEY_PRESS),
        ("key_down", InputActionKind.KEY_DOWN),
        ("key_up", InputActionKind.KEY_UP),
        ("mouse_down", InputActionKind.MOUSE_DOWN),
        ("mouse_up", InputActionKind.MOUSE_UP),
    ],
)
def test_normalize_input_action_kind_aliases(
    raw_verb: str, expected: InputActionKind
) -> None:
    assert normalize_input_action_kind(raw_verb) is expected
    assert normalize_input_action_kind(raw_verb.upper()) is expected


def test_normalize_input_action_kind_enum_passthrough() -> None:
    assert (
        normalize_input_action_kind(InputActionKind.TYPE_UNICODE)
        is InputActionKind.TYPE_UNICODE
    )


def test_normalize_input_action_kind_invalid_raises() -> None:
    with pytest.raises(ValueError):
        normalize_input_action_kind("definitely_not_a_real_verb")


# ---------------------------------------------------------------------------
# 2. Signature alignment between GhostHands._run_desktop_action and DesktopMatrix
# ---------------------------------------------------------------------------


def test_ghost_hands_run_desktop_action_signature_alignment(tmp_path: Path) -> None:
    calls: list[tuple[str, Any, dict[str, Any]]] = []

    class _FakeDesktopMatrix:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def find_windows(
            self,
            *,
            desktop_name: str | None = None,
            title_contains: str | None = None,
            pid: int | None = None,
        ) -> list[dict[str, Any]]:
            calls.append(
                (
                    "find_windows",
                    None,
                    {
                        "desktop_name": desktop_name,
                        "title_contains": title_contains,
                        "pid": pid,
                    },
                )
            )
            return [{"hwnd": 42, "title": "Stub"}]

        def capture_desktop_window(
            self,
            desktop_name: str,
            hwnd: int,
            *,
            output_png_path: str | None = None,
        ) -> dict[str, Any]:
            calls.append(
                (
                    "capture_desktop_window",
                    (desktop_name, hwnd),
                    {"output_png_path": output_png_path},
                )
            )
            return {"ok": True, "pixel_hash": "deadbeef", "byte_len": 128}

        def dispatch_input(
            self,
            spec: InputActionSpec,
            *,
            arm_foreground_copilot: bool = False,
        ) -> dict[str, Any]:
            calls.append(
                (
                    "dispatch_input",
                    spec,
                    {"arm_foreground_copilot": arm_foreground_copilot},
                )
            )
            return {"ok": True, "executed": True, "action": spec.action.value}

        def close(self) -> None:
            calls.append(("close", None, {}))

    gh = GhostHands(GhostHandsConfig(repo_root=tmp_path))
    fake_mod = type(
        "FakeDesktopMod",
        (),
        {
            "DesktopMatrix": _FakeDesktopMatrix,
            "DesktopTier": DesktopTier,
            "InputActionSpec": InputActionSpec,
            "normalize_input_action_kind": normalize_input_action_kind,
        },
    )

    try:
        with patch(
            "fractalpus.ghost_hands.ghost_hands._load_sibling_module",
            return_value=fake_mod,
        ):
            src, res = gh._run_desktop_action(
                42,
                {"action": "find_windows"},
                desktop_tier="isolated_hdesk",
                context={"desktop_name": "iso_test", "title_contains": "Stub", "pid": 999},
                backend=None,
            )
            assert src == "desktop_matrix"
            assert res == [{"hwnd": 42, "title": "Stub"}]

            src, res = gh._run_desktop_action(
                42,
                {"action": "capture_desktop_window"},
                desktop_tier="isolated_hdesk",
                context={"desktop_name": "iso_test", "output_png_path": str(tmp_path / "c.png")},
                backend=None,
            )
            assert src == "desktop_matrix"
            assert res["pixel_hash"] == "deadbeef"

            src, res = gh._run_desktop_action(
                42,
                {"action": "type_text", "text": "hello"},
                desktop_tier="isolated_hdesk",
                context={"desktop_name": "iso_test", "text": "hello"},
                backend=None,
            )
            assert src == "desktop_matrix"
            assert res["ok"] is True
    finally:
        gh.close()

    method_names = [c[0] for c in calls]
    assert "find_windows" in method_names
    assert "capture_desktop_window" in method_names
    assert "dispatch_input" in method_names
    assert "close" in method_names

    dispatch_call = next(c for c in calls if c[0] == "dispatch_input")
    assert isinstance(dispatch_call[1], InputActionSpec)
    assert dispatch_call[1].action is InputActionKind.TYPE_UNICODE
    assert dispatch_call[1].text == "hello"


# ---------------------------------------------------------------------------
# 3. Fail-closed invalid binary_path (ZERO fake ok: True)
# ---------------------------------------------------------------------------


def test_discover_daemon_binary_fails_closed_on_missing_explicit_path() -> None:
    missing = "Z:/definitely/missing/ghost-handsd.exe"
    with pytest.raises(GhostHandsDaemonError):
        discover_ghost_hands_daemon_binary(binary_path=missing)


def test_ghost_hands_computer_do_fails_closed_on_missing_binary(
    tmp_path: Path,
) -> None:
    gh = GhostHands(GhostHandsConfig(repo_root=tmp_path))
    try:
        result = gh.computer_do(
            12345,
            [{"action": "type_text", "text": "hi"}],
            context={"daemon_binary_path": "Z:/definitely/missing/ghost-handsd.exe"},
        )
    finally:
        gh.close()

    assert result.get("ok") is False, f"Expected ok=False, got: {result!r}"
    assert result.get("executed") is False, f"Expected executed=False, got: {result!r}"


# ---------------------------------------------------------------------------
# 4. Win32 Job Object attachment & clean supervisor stop()
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only Job Object test")
def test_win32_job_object_constant_and_lifecycle() -> None:
    assert _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == 0x2000
    job = _Win32JobObject()
    assert job.is_active is True
    job.close()
    assert job.is_active is False


def test_supervisor_fails_closed_and_stops_cleanly_on_invalid_binary() -> None:
    sup = GhostHandsDaemonSupervisor(binary_path="Z:/definitely/missing/ghost-handsd.exe")
    with pytest.raises(GhostHandsDaemonError):
        sup.start()
    assert sup.is_running() is False
    assert sup.pid is None
    sup.stop()


# ---------------------------------------------------------------------------
# 5. Honest GhostHands.status(probe_cdp=False) readiness reporting
# ---------------------------------------------------------------------------


def test_status_honest_readiness_when_kill_switch_engaged(tmp_path: Path) -> None:
    ks = tmp_path / ".ops" / "ghost_hands_kill_switch"
    ks.parent.mkdir(parents=True, exist_ok=True)
    ks.write_text("engaged", encoding="utf-8")

    gh = GhostHands(GhostHandsConfig(repo_root=tmp_path, kill_switch_path=ks))
    try:
        st = gh.status(probe_cdp=False)
    finally:
        gh.close()

    assert st.get("kill_switch_engaged") is True
    assert st.get("ready") is False


def test_status_honest_readiness_when_no_backend_available(tmp_path: Path) -> None:
    gh = GhostHands(GhostHandsConfig(repo_root=tmp_path))
    try:
        with (
            patch(
                "fractalpus.ghost_hands.daemon_supervisor.discover_ghost_hands_daemon_binary",
                side_effect=GhostHandsDaemonError("not found"),
            ),
            patch(
                "fractalpus.ghost_hands.ghost_hands.resolve_ghost_hands_cli_binary",
                return_value=None,
            ),
        ):
            st = gh.status(probe_cdp=False)
    finally:
        gh.close()

    assert st.get("daemon_available") is False
    assert st.get("ready") is False


# ---------------------------------------------------------------------------
# 6. Falsifiable LIVE Windows E2E Test (real ghost-handsd, NO mock)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only live E2E test")
def test_live_windows_e2e_isolated_hdesk_notepad_zero_focus_theft(
    tmp_path: Path,
) -> None:
    daemon_bin = _discover_live_daemon()
    if daemon_bin is None:
        pytest.skip("ghost-handsd binary not found in environment")

    matrix = DesktopMatrix(
        repo_root=tmp_path,
        auto_start_daemon=True,
    )
    gh = GhostHands(GhostHandsConfig(repo_root=tmp_path))
    daemon_pid: int | None = None
    lease = None

    try:
        lease = matrix.create_isolated_desktop("e2e-live-wire", "live E2E verification")
        assert matrix._daemon_supervisor is not None
        daemon_pid = matrix._daemon_supervisor.pid
        assert isinstance(daemon_pid, int) and daemon_pid > 0
        assert _is_pid_alive(daemon_pid), f"Daemon PID {daemon_pid} should be alive"

        before_hwnd = int(ctypes.windll.user32.GetForegroundWindow())

        charmap = Path(r"C:\Windows\System32\charmap.exe")
        target_exe = str(charmap if charmap.is_file() else Path(r"C:\Windows\System32\cmd.exe"))
        spawned = matrix.spawn_in_desktop(
            lease.desktop_name,
            target_exe,
            wait_for_window_ms=8000,
        )
        hwnd = int(spawned["hwnd"] if isinstance(spawned, dict) else spawned.hwnd)
        assert hwnd > 0

        # Real Unicode typing + click via GhostHands.computer_do
        res = gh.computer_do(
            hwnd,
            [
                {"action": "click", "x": 120, "y": 120},
                {"action": "type_text", "text": "GhostHands live E2E ✓"},
            ],
            context={"desktop_name": lease.desktop_name},
        )
        print(f"\n[LIVE E2E] computer_do result: {res!r}")

        # Capture the window and assert real non-zero pixel_hash & byte_len
        capture = matrix.capture_desktop_window(lease.desktop_name, hwnd)
        print(f"[LIVE E2E] capture: pixel_hash={capture.pixel_hash} byte_len={capture.byte_len}")
        assert capture.byte_len > 0
        assert bool(capture.pixel_hash)

        after_hwnd = int(ctypes.windll.user32.GetForegroundWindow())
        print(
            f"[LIVE E2E] daemon_pid={daemon_pid} hwnd={hwnd} "
            f"pixel_hash={capture.pixel_hash} "
            f"before_hwnd={before_hwnd} after_hwnd={after_hwnd}"
        )
        assert before_hwnd == after_hwnd, (
            f"Focus stolen! before_hwnd={before_hwnd} != after_hwnd={after_hwnd}"
        )

        # Prove fail-closed behavior with missing daemon binary
        fc = gh.computer_do(
            12345,
            [{"action": "type_text", "text": "hi"}],
            context={"daemon_binary_path": "Z:/definitely/missing/ghost-handsd.exe"},
        )
        assert fc.get("ok") is False and fc.get("executed") is False
        print(f"[LIVE E2E] fail_closed_ok={fc.get('ok')} fail_closed_executed={fc.get('executed')}")
    finally:
        gh.close()
        matrix.close()

    # Verify 0 orphan daemon PIDs after close
    if daemon_pid is not None:
        deadline = time.monotonic() + 5.0
        while _is_pid_alive(daemon_pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _is_pid_alive(daemon_pid), (
            f"Orphan daemon PID {daemon_pid} is still running after close()!"
        )
        print(f"[LIVE E2E] orphan_pids=0 (daemon_pid={daemon_pid} exited cleanly)")
