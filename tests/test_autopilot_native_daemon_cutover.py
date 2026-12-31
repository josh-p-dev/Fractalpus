"""Behavioral tests for native Blood daemon cutover and interval clamp fix (#7088)."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fractalpus.autopilot import native_hub_bridge as bridge
from fractalpus.commands import autopilot_cmd


def _make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    autopilot_cmd.register_parser(sub)
    return parser


def test_select_engine_prefers_native_when_supported(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fractalpus-nativew.exe"
    fake_bin.write_bytes(b"stub")
    ok_proc = SimpleNamespace(returncode=0, stdout="usage: hub-run", stderr="")
    with patch.object(subprocess, "run", return_value=ok_proc):
        receipt = bridge.select_hub_daemon_engine(native_bin=fake_bin)
    assert receipt["engine"] == bridge.NATIVE_DAEMON_ENGINE
    assert receipt["used_native"] is True
    assert receipt["binary_path"] == str(fake_bin)
    assert receipt["fallback_reason"] is None
    assert isinstance(receipt["spawn_kwargs"], dict)


def test_select_engine_opt_out_flag_and_env(tmp_path: Path, monkeypatch) -> None:
    fake_bin = tmp_path / "fractalpus-nativew.exe"
    fake_bin.write_bytes(b"stub")
    r_flag = bridge.select_hub_daemon_engine(python_hub=True, native_bin=fake_bin)
    assert r_flag["engine"] == bridge.PYTHON_FALLBACK_ENGINE
    assert r_flag["used_native"] is False
    assert r_flag["fallback_reason"] == "python_hub_opt_out"

    monkeypatch.setenv(bridge.ENV_PYTHON_HUB, "1")
    r_env = bridge.select_hub_daemon_engine(native_bin=fake_bin)
    assert r_env["engine"] == bridge.PYTHON_FALLBACK_ENGINE
    assert r_env["used_native"] is False
    assert r_env["fallback_reason"] == "python_hub_opt_out"


def test_select_engine_fallback_when_missing_or_unsupported(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.exe"
    r_missing = bridge.select_hub_daemon_engine(native_bin=missing)
    assert r_missing["engine"] == bridge.PYTHON_FALLBACK_ENGINE
    assert r_missing["used_native"] is False
    assert r_missing["fallback_reason"] == "binary_not_found"

    fake_bin = tmp_path / "fractalpus-nativew.exe"
    fake_bin.write_bytes(b"stub")
    bad_proc = SimpleNamespace(
        returncode=1,
        stdout="",
        stderr='{"ok":false,"error":"unknown_subcommand"}',
    )
    with patch.object(subprocess, "run", return_value=bad_proc):
        r_unsupported = bridge.select_hub_daemon_engine(native_bin=fake_bin)
    assert r_unsupported["engine"] == bridge.PYTHON_FALLBACK_ENGINE
    assert r_unsupported["used_native"] is False
    assert r_unsupported["fallback_reason"] == "unsupported_subcommand"


def test_benchmark_daemon_resources_ratio_and_honesty() -> None:
    measured = bridge.benchmark_daemon_resources(
        native_rss_mb=2.0,
        python_rss_mb=50.0,
        native_cpu_pct=0.02,
        python_cpu_pct=1.4,
    )
    assert measured["honesty_status"] == "measured"
    assert measured["ram_ratio"] == 25.0
    assert measured["meets_ram_target_20x"] is True
    assert measured["meets_cpu_target_idle"] is True

    incomplete = bridge.benchmark_daemon_resources(native_rss_mb=None, python_rss_mb=50.0)
    assert incomplete["honesty_status"] == "incomplete"
    assert incomplete["ram_ratio"] is None
    assert incomplete["meets_ram_target_20x"] is False


def test_hub_run_default_interval_is_five_seconds() -> None:
    parser = _make_parser()
    args = parser.parse_args(["autopilot", "hub-run"])
    assert args.interval == 5.0

    captured: dict[str, float] = {}

    class _FakeHub:
        def __init__(self, *, state_path=None, poll_interval: float = 0.0) -> None:
            captured["poll_interval"] = poll_interval

        def run_forever(self, *, max_cycles=None) -> dict[str, object]:
            return {"ok": True}

    bare_args = argparse.Namespace(hub_state=None, max_cycles=1, json=False)
    with patch("fractalpus.autopilot.multi_repo_hub.MultiRepoAutopilotHub", _FakeHub):
        rc = autopilot_cmd.cmd_autopilot_hub_run(bare_args)
    assert rc == 0
    assert captured["poll_interval"] == 5.0


def test_autopilot_start_does_not_clamp_interval_to_quarter_second(tmp_path: Path) -> None:
    parser = _make_parser()
    args = parser.parse_args(
        ["autopilot", "start", "--repo", str(tmp_path), "--interval", "5.0", "--python-hub"]
    )
    assert args.python_hub is True
    captured: dict[str, object] = {}

    def _fake_start_preferred(*, poll_interval: float, python_hub: bool = False):
        captured["poll_interval"] = poll_interval
        captured["python_hub"] = python_hub
        return {
            "ok": True,
            "status": "running",
            "pid": 12345,
            "hub_mode": True,
            "engine": bridge.PYTHON_FALLBACK_ENGINE,
            "used_native": False,
            "fallback_reason": "python_hub_opt_out",
        }

    fake_sup = SimpleNamespace(stop=lambda timeout=3.0: {"was_running": False})
    with (
        patch("fractalpus.autopilot.daemon_supervisor.AutopilotDaemonSupervisor", return_value=fake_sup),
        patch("fractalpus.autopilot.multi_repo_hub.enroll_repo", return_value={"repo_dir": str(tmp_path)}),
        patch.object(bridge, "start_preferred_hub_daemon", _fake_start_preferred),
    ):
        rc = autopilot_cmd.cmd_autopilot_start(args)
    assert rc == 0
    assert captured["poll_interval"] == 5.0
    assert captured["python_hub"] is True


def test_windows_silent_kwargs_present_in_selection(tmp_path: Path) -> None:
    receipt = bridge.select_hub_daemon_engine(native_bin=tmp_path / "missing.exe")
    kwargs = receipt["spawn_kwargs"]
    if os.name == "nt":
        assert "creationflags" in kwargs
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
    else:
        assert isinstance(kwargs, dict)
