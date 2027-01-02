"""Adversarial falsification tests for SING-27A (#9819) autopilot native fast-path."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.commands import autopilot_cmd

REPO_ROOT = Path(__file__).resolve().parents[1]
CELL_PATH = REPO_ROOT / "fractalpus" / "autopilot" / "native_dispatch_cell.py"


def _load_cell():
    spec = importlib.util.spec_from_file_location("_test_native_dispatch_cell", CELL_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cell_is_pure_stdlib_and_zero_heavy_imports() -> None:
    """Importing native_dispatch_cell in a clean interpreter must not load daemon_supervisor."""
    code = (
        "import importlib.util, json, sys; "
        f"spec = importlib.util.spec_from_file_location('cell', {str(CELL_PATH)!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "heavy = [m for m in sys.modules if m in {"
        "'fractalpus.autopilot', 'fractalpus.autopilot.daemon_supervisor', "
        "'fractalpus.autopilot.multi_repo_hub', 'fractalpus.autopilot.merge_train_v2'}]; "
        "print(json.dumps({'heavy': heavy}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["heavy"] == []


@pytest.mark.parametrize(
    ("cmd_name", "native_payload"),
    [
        (
            "cmd_autopilot_status",
            {
                "ok": True,
                "status": "running",
                "pid": 4242,
                "alive": True,
                "hub_mode": True,
            },
        ),
        (
            "cmd_autopilot_tick",
            {
                "ok": True,
                "dry_run": True,
                "elapsed_ms": 1.5,
                "heartbeat": {"ok": True},
                "worktree_hygiene": {"ok": True},
            },
        ),
    ],
)
def test_cmd_short_circuits_without_importing_daemon_supervisor(
    tmp_path: Path,
    cmd_name: str,
    native_payload: dict[str, object],
) -> None:
    """With a stub native binary, status & tick return native telemetry with zero heavy imports."""
    fake_bin = tmp_path / "fractalpus-native.exe"
    fake_bin.write_bytes(b"stub")

    driver = (
        "import argparse, json, subprocess, sys, types; "
        "from fractalpus.commands import autopilot_cmd; "
        f"payload = {native_payload!r}; "
        "fake_proc = types.SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr=''); "
        "orig_run = subprocess.run; "
        "subprocess.run = lambda *a, **kw: fake_proc; "
        "args = argparse.Namespace("
        f"repo={str(tmp_path)!r}, shifts_dir=None, all_repos=False, "
        "dry_run=True, json=True, interval=5.0, preset=None, "
        "subsystems=None, force_merge_train=False); "
        f"rc = getattr(autopilot_cmd, {cmd_name!r})(args); "
        "heavy = [m for m in sys.modules if m in {"
        "'fractalpus.autopilot', 'fractalpus.autopilot.daemon_supervisor', "
        "'fractalpus.autopilot.multi_repo_hub', 'fractalpus.autopilot.merge_train_v2'}]; "
        "subprocess.run = orig_run; "
        "sys.stderr.write(json.dumps({'rc': rc, 'heavy': heavy}))"
    )
    env = dict(os.environ)
    env["FRACTALPUS_AUTOPILOT_BIN"] = str(fake_bin)
    env["FRACTALPUS_AUTOPILOT_NATIVE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", driver],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        check=True,
    )
    out = json.loads(proc.stdout)
    meta = json.loads(proc.stderr)
    assert meta["rc"] == 0
    assert meta["heavy"] == []
    assert out["used_native"] is True
    assert isinstance(out["latency_ms"], (int, float))
    assert out["latency_ms"] >= 0.0
    assert out["fallback_reason"] is None
    assert out["backend"] == "native_blood_s0"


def test_dispatch_fallback_binary_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cell = _load_cell()
    monkeypatch.delenv(cell.ENV_AUTOPILOT_BIN, raising=False)
    monkeypatch.delenv(cell.ENV_NATIVE_BIN, raising=False)
    monkeypatch.delenv(cell.ENV_AUTOPILOT_NATIVE, raising=False)

    missing = tmp_path / "does-not-exist"
    res_status = cell.dispatch_autopilot_status_native(tmp_path, native_bin=missing)
    res_tick = cell.dispatch_autopilot_tick_native(tmp_path, native_bin=missing, dry_run=True)

    for res in (res_status, res_tick):
        assert res["used_native"] is False
        assert res["latency_ms"] >= 0.0
        assert res["fallback_reason"] == "binary_not_found"


@pytest.mark.parametrize("disabled_val", ["0", "false", "no", "off", "FALSE"])
def test_dispatch_fallback_native_disabled_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disabled_val: str,
) -> None:
    cell = _load_cell()
    fake_bin = tmp_path / "fractalpus-native.exe"
    fake_bin.write_bytes(b"stub")
    monkeypatch.setenv(cell.ENV_AUTOPILOT_NATIVE, disabled_val)

    res_status = cell.dispatch_autopilot_status_native(tmp_path, native_bin=fake_bin)
    res_tick = cell.dispatch_autopilot_tick_native(tmp_path, native_bin=fake_bin)

    for res in (res_status, res_tick):
        assert res["used_native"] is False
        assert res["latency_ms"] >= 0.0
        assert res["fallback_reason"] == "native_disabled"


def test_dispatch_fallback_prefer_native_false(tmp_path: Path) -> None:
    cell = _load_cell()
    fake_bin = tmp_path / "fractalpus-native.exe"
    fake_bin.write_bytes(b"stub")

    res = cell.dispatch_autopilot_status_native(
        tmp_path, native_bin=fake_bin, prefer_native=False
    )
    assert res["used_native"] is False
    assert res["latency_ms"] >= 0.0
    assert res["fallback_reason"] == "native_disabled"


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode", "expected_reason"),
    [
        ("", "boom", 3, "nonzero_exit:3"),
        ("", '{"ok":false,"error":"unknown_subcommand"}', 1, "unsupported_subcommand"),
        ('{"ok":false,"error":"unknown_subcommand"}', "", 0, "unsupported_subcommand"),
        ("not json at all", "", 0, "malformed_json"),
        ('{"ok": true, "elapsed_ms": NaN}', "", 0, "malformed_json"),
        ('{"ok": true, "elapsed_ms": Infinity}', "", 0, "malformed_json"),
        ('{"ok": true, "elapsed_ms": -Infinity}', "", 0, "malformed_json"),
        ("[1, 2, 3]", "", 0, "schema_mismatch"),
        ('{"ok": false, "error": "internal_failure"}', "", 0, "schema_mismatch"),
    ],
)
def test_dispatch_fallback_error_classification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    stderr: str,
    returncode: int,
    expected_reason: str,
) -> None:
    cell = _load_cell()
    monkeypatch.delenv(cell.ENV_AUTOPILOT_NATIVE, raising=False)
    fake_bin = tmp_path / "fractalpus-native.exe"
    fake_bin.write_bytes(b"stub")
    fake_proc = SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    with patch.object(cell.subprocess, "run", return_value=fake_proc):
        res_status = cell.dispatch_autopilot_status_native(tmp_path, native_bin=fake_bin)
        res_tick = cell.dispatch_autopilot_tick_native(
            tmp_path, native_bin=fake_bin, dry_run=True
        )

    for res in (res_status, res_tick):
        assert res["used_native"] is False
        assert res["latency_ms"] >= 0.0
        assert res["fallback_reason"] == expected_reason


def test_dispatch_fallback_timeout_and_os_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cell = _load_cell()
    monkeypatch.delenv(cell.ENV_AUTOPILOT_NATIVE, raising=False)
    fake_bin = tmp_path / "fractalpus-native.exe"
    fake_bin.write_bytes(b"stub")

    with patch.object(
        cell.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired(cmd=[str(fake_bin)], timeout=0.1),
    ):
        res_timeout = cell.dispatch_autopilot_status_native(
            tmp_path, native_bin=fake_bin, timeout_s=0.1
        )
    assert res_timeout["used_native"] is False
    assert res_timeout["latency_ms"] >= 0.0
    assert res_timeout["fallback_reason"] == "timeout"

    with patch.object(cell.subprocess, "run", side_effect=PermissionError("denied")):
        res_os = cell.dispatch_autopilot_tick_native(tmp_path, native_bin=fake_bin)
    assert res_os["used_native"] is False
    assert res_os["latency_ms"] >= 0.0
    assert res_os["fallback_reason"] == "os_error:PermissionError"


def test_cmd_autopilot_status_python_fallback_attaches_telemetry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_AUTOPILOT_NATIVE", "0")
    args = argparse.Namespace(
        repo=str(tmp_path),
        shifts_dir=None,
        all_repos=False,
        json=True,
    )
    fake_sup = SimpleNamespace(
        pid_path=tmp_path / ".ops" / "autopilot_daemon.pid",
        status_path=tmp_path / ".ops" / "autopilot_daemon.json",
        status=lambda: {"status": "stopped", "alive": False, "tick_count": 0},
    )
    with (
        patch(
            "fractalpus.autopilot.daemon_supervisor.AutopilotDaemonSupervisor",
            return_value=fake_sup,
        ),
        patch(
            "fractalpus.autopilot.heartbeat_cells.watchdog_v2.inspect_honest_autopilot_status",
            return_value={"status": "stopped", "alive": False, "tick_count": 0},
        ),
        patch(
            "fractalpus.autopilot.multi_repo_hub.inspect_hub_status",
            return_value={"hub_alive": False, "repo_enrolled": False, "enrolled_repos_count": 0},
        ),
    ):
        rc = autopilot_cmd.cmd_autopilot_status(args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["used_native"] is False
    assert payload["latency_ms"] >= 0.0
    assert payload["fallback_reason"] == "native_disabled"
    assert payload["status"] == "stopped"


def test_cmd_autopilot_tick_python_fallback_attaches_telemetry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_AUTOPILOT_NATIVE", "0")
    args = argparse.Namespace(
        repo=str(tmp_path),
        dry_run=True,
        json=True,
        interval=5.0,
        preset=None,
        subsystems=None,
        force_merge_train=False,
        shifts_dir=None,
    )
    fake_sup = SimpleNamespace(
        tick=lambda dry_run=False, force_all=True: {
            "status": "ok",
            "dry_run": dry_run,
            "tick_count": 1,
            "duration_ms": 12.3,
            "last_errors": [],
        }
    )
    with patch(
        "fractalpus.autopilot.daemon_supervisor.AutopilotDaemonSupervisor",
        return_value=fake_sup,
    ):
        rc = autopilot_cmd.cmd_autopilot_tick(args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["used_native"] is False
    assert payload["latency_ms"] >= 0.0
    assert payload["fallback_reason"] == "native_disabled"
    assert payload["tick_count"] == 1


def test_native_dispatch_cell_passes_windows_no_window_and_no_invented_caps() -> None:
    source = CELL_PATH.read_text(encoding="utf-8")
    assert "CREATE_NO_WINDOW" in source
    for banned in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS"):
        assert banned not in source
