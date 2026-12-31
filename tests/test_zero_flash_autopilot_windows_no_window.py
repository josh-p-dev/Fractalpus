"""Behavioral tests for zero-flash Windows daemon subprocess guards and CLI resolution."""

from __future__ import annotations

import importlib
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus import subprocess_utils
from fractalpus.autopilot import daemon_supervisor
from fractalpus.autopilot.heartbeat_cells.daemon import HeartbeatSupervisorDaemon
from fractalpus.autopilot.proprioception import reflexes
from fractalpus.autopilot.stuck_swarm_detector import StuckSwarmDetector
from scripts import windows_no_window_gate

EXPECTED_STRICT_RUNTIME_ROOTS: tuple[str, ...] = (
    "fractalpus/bus",
    "fractalpus/autopilot",
    "fractalpus/upgrade_cells",
    "fractalpus/release_train",
    "fractalpus/smartscripts",
    "fractalpus/rsi",
    "fractalpus/ci_bottleneck_sensor.py",
    "fractalpus/immune",
    "fractalpus/quality",
    "fractalpus/release_parity_mirror.py",
    "fractalpus/auditor_cells",
    "fractalpus/architect",
    "fractalpus/consolidation",
    "fractalpus/chaos",
    "fractalpus/downstream_transfer_gate.py",
    "fractalpus/podcast",
)


def _make_fake_python_pair(tmp_path: Path) -> tuple[Path, Path]:
    py_exe = tmp_path / "python.exe"
    pyw_exe = tmp_path / "pythonw.exe"
    py_exe.write_bytes(b"")
    pyw_exe.write_bytes(b"")
    return py_exe, pyw_exe


def _install_recording_popen(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[tuple[tuple[Any, ...], dict[str, Any]]]]:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _FakePopen:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            calls.append((args, dict(kwargs)))
            self.pid = 42424

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    return _FakePopen, calls


def _make_fake_completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["fake"], returncode=returncode, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# 1. install_daemon_silent_subprocess_guard / uninstall
# ---------------------------------------------------------------------------


def test_guard_returns_false_on_non_win32(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_popen, _ = _install_recording_popen(monkeypatch)
    try:
        installed = daemon_supervisor.install_daemon_silent_subprocess_guard(platform="linux")
        assert installed is False
        assert subprocess.Popen is orig_popen
    finally:
        daemon_supervisor.uninstall_daemon_silent_subprocess_guard()


def test_guard_disabled_by_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_popen, _ = _install_recording_popen(monkeypatch)
    monkeypatch.setenv("FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", "1")
    try:
        installed = daemon_supervisor.install_daemon_silent_subprocess_guard(platform="win32")
        assert installed is False
        assert subprocess.Popen is orig_popen
    finally:
        daemon_supervisor.uninstall_daemon_silent_subprocess_guard()


def test_guard_is_idempotent_and_uninstalls_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_popen, _ = _install_recording_popen(monkeypatch)
    monkeypatch.delenv("FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", raising=False)
    try:
        first = daemon_supervisor.install_daemon_silent_subprocess_guard(platform="win32")
        wrapped_once = subprocess.Popen
        second = daemon_supervisor.install_daemon_silent_subprocess_guard(platform="win32")
        wrapped_twice = subprocess.Popen

        assert first is True
        assert second is True
        assert wrapped_once is not orig_popen
        assert wrapped_twice is wrapped_once
    finally:
        daemon_supervisor.uninstall_daemon_silent_subprocess_guard()
        assert subprocess.Popen is orig_popen


def test_guard_enforces_no_window_startupinfo_and_strips_conflicting_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, calls = _install_recording_popen(monkeypatch)
    monkeypatch.delenv("FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    try:
        assert daemon_supervisor.install_daemon_silent_subprocess_guard(platform="win32") is True
        conflicting = (
            subprocess_utils.WIN32_DETACHED_PROCESS
            | subprocess_utils.WIN32_CREATE_NEW_CONSOLE
        )
        subprocess.Popen(["cmd.exe", "/c", "exit 0"], creationflags=conflicting)

        assert len(calls) == 1
        _, kwargs = calls[0]
        flags = kwargs["creationflags"]
        assert flags & subprocess_utils.WIN32_CREATE_NO_WINDOW
        assert not (flags & subprocess_utils.WIN32_DETACHED_PROCESS)
        assert not (flags & subprocess_utils.WIN32_CREATE_NEW_CONSOLE)

        if hasattr(subprocess, "STARTUPINFO"):
            si = kwargs["startupinfo"]
            startf_useshowwindow = int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
            sw_hide = int(getattr(subprocess, "SW_HIDE", 0))
            assert si.dwFlags & startf_useshowwindow
            assert si.wShowWindow == sw_hide
    finally:
        daemon_supervisor.uninstall_daemon_silent_subprocess_guard()


def test_guard_respects_allow_console_window_and_pops_kwarg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, calls = _install_recording_popen(monkeypatch)
    monkeypatch.delenv("FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    try:
        assert daemon_supervisor.install_daemon_silent_subprocess_guard(platform="win32") is True
        subprocess.Popen(["cmd.exe", "/c", "exit 0"], allow_console_window=True)

        assert len(calls) == 1
        _, kwargs = calls[0]
        assert "allow_console_window" not in kwargs
        flags = int(kwargs.get("creationflags", 0))
        assert not (flags & subprocess_utils.WIN32_CREATE_NO_WINDOW)
    finally:
        daemon_supervisor.uninstall_daemon_silent_subprocess_guard()


# ---------------------------------------------------------------------------
# 2. Windowless fractalpus CLI resolution across default runtime paths
# ---------------------------------------------------------------------------


def test_resolve_windowless_fractalpus_cli_cmd_prefers_pythonw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_exe, pyw_exe = _make_fake_python_pair(tmp_path)
    monkeypatch.setattr(sys, "executable", str(py_exe))
    monkeypatch.setattr(sys, "platform", "win32")

    resolved = subprocess_utils.resolve_windowless_fractalpus_cli_cmd(
        ["fractalpus", "bus", "send", "--to", "abc"],
        platform="win32",
    )
    assert resolved[0] == str(pyw_exe)
    assert resolved[1:4] == ["-B", "-m", "fractalpus.cli"]
    assert resolved[4:] == ["bus", "send", "--to", "abc"]


def test_stuck_swarm_detector_deliver_bus_message_uses_windowless_cmd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_exe, pyw_exe = _make_fake_python_pair(tmp_path)
    monkeypatch.setattr(sys, "executable", str(py_exe))
    monkeypatch.setattr(sys, "platform", "win32")

    captured: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((list(cmd), dict(kwargs)))
        return _make_fake_completed(0)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    detector = StuckSwarmDetector(repo_root=tmp_path, clock=lambda: 1000.0)
    receipt = detector._deliver_bus_message("cid-123", "stuck_swarm_nudge", {"cid": "cid-123"})

    assert receipt["sent"] is True
    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd[0] == str(pyw_exe)
    assert cmd[0].lower() != "fractalpus"
    assert kwargs["creationflags"] & subprocess_utils.WIN32_CREATE_NO_WINDOW


def test_stuck_swarm_detector_sweep_zombies_uses_windowless_cmd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_exe, pyw_exe = _make_fake_python_pair(tmp_path)
    monkeypatch.setattr(sys, "executable", str(py_exe))
    monkeypatch.setattr(sys, "platform", "win32")

    captured: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((list(cmd), dict(kwargs)))
        return _make_fake_completed(0)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    detector = StuckSwarmDetector(
        repo_root=tmp_path,
        clock=lambda: 2000.0,
        zombie_archive_age_sec=60.0,
    )
    cards = {
        "zombie-cid": {
            "cid": "zombie-cid",
            "level": "L2",
            "status": "done",
            "done": True,
            "done_at": 1000.0,
            "archived": False,
        }
    }
    state: dict[str, Any] = {"lanes": {}, "cos_alerts": {}, "archived_zombies": {}}
    events = detector._sweep_zombies(cards, state, now=2000.0)

    assert len(events) == 1
    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd[0] == str(pyw_exe)
    assert cmd[0].lower() != "fractalpus"
    assert kwargs["creationflags"] & subprocess_utils.WIN32_CREATE_NO_WINDOW


def test_heartbeat_daemon_default_run_cmd_uses_windowless_cmd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_exe, pyw_exe = _make_fake_python_pair(tmp_path)
    monkeypatch.setattr(sys, "executable", str(py_exe))
    monkeypatch.setattr(sys, "platform", "win32")

    captured: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((list(cmd), dict(kwargs)))
        return _make_fake_completed(0)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    daemon = HeartbeatSupervisorDaemon(repo_root=tmp_path)
    daemon._default_run_cmd(["fractalpus", "bus", "status"])

    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd[0] == str(pyw_exe)
    assert cmd[0].lower() != "fractalpus"
    assert kwargs["creationflags"] & subprocess_utils.WIN32_CREATE_NO_WINDOW


def test_reflexes_default_transport_fallback_uses_windowless_cmd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_exe, pyw_exe = _make_fake_python_pair(tmp_path)
    monkeypatch.setattr(sys, "executable", str(py_exe))
    monkeypatch.setattr(sys, "platform", "win32")

    failing_mod = types.ModuleType("fractalpus.bus_cells.durable_inbox_cell")

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("durable inbox unavailable")

    failing_mod.write_durable_inbox_sentinel = _boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus_cells.durable_inbox_cell", failing_mod)

    captured: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((list(cmd), dict(kwargs)))
        return _make_fake_completed(0)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    receipt = reflexes._default_transport("cid-456", "hello", ops_dir=tmp_path)

    assert receipt["ok"] is True
    assert receipt["transport"] == "cli_bus_send"
    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd[0] == str(pyw_exe)
    assert cmd[0].lower() != "fractalpus"
    assert kwargs["creationflags"] & subprocess_utils.WIN32_CREATE_NO_WINDOW


def test_reflexes_default_tidy_runner_uses_windowless_cmd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_exe, pyw_exe = _make_fake_python_pair(tmp_path)
    monkeypatch.setattr(sys, "executable", str(py_exe))
    monkeypatch.setattr(sys, "platform", "win32")

    captured: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((list(cmd), dict(kwargs)))
        return _make_fake_completed(0)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    receipt = reflexes._default_tidy_runner()

    assert receipt["ok"] is True
    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd[0] == str(pyw_exe)
    assert cmd[0].lower() != "fractalpus"
    assert kwargs["creationflags"] & subprocess_utils.WIN32_CREATE_NO_WINDOW


# ---------------------------------------------------------------------------
# 3. windows_no_window_gate AST checks & STRICT_RUNTIME_ROOTS coverage
# ---------------------------------------------------------------------------


def test_windows_no_window_gate_catches_violation_and_passes_compliant(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad.py"
    bad_file.write_text(
        "import subprocess\n\ndef f():\n    return subprocess.run(['echo', 'hi'])\n",
        encoding="utf-8",
    )
    good_file = tmp_path / "good.py"
    good_file.write_text(
        "import subprocess\n"
        "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n\n"
        "def f():\n"
        "    subprocess.run(['echo', 'hi'], **windows_silent_subprocess_kwargs())\n"
        "    subprocess.run(['echo', 'ok'], creationflags=subprocess.CREATE_NO_WINDOW)\n",
        encoding="utf-8",
    )

    bad_violations = windows_no_window_gate.scan_file(bad_file)
    good_violations = windows_no_window_gate.scan_file(good_file)

    assert len(bad_violations) == 1
    assert bad_violations[0]["call"] == "subprocess.run"
    assert good_violations == []


def test_windows_no_window_gate_strict_roots_and_all_strict_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for root in EXPECTED_STRICT_RUNTIME_ROOTS:
        assert root in windows_no_window_gate.STRICT_RUNTIME_ROOTS
    assert len(windows_no_window_gate.STRICT_RUNTIME_ROOTS) == 16

    monkeypatch.setattr(windows_no_window_gate, "scan_file", lambda _p: [])
    assert windows_no_window_gate.main(["--all-strict", "--json"]) == 0
    importlib.invalidate_caches()
