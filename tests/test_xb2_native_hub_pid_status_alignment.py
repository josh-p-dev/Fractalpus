"""Tests for XB-2 (#7361): Native Blood hub-run PID-file schema alignment with autopilot status."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fractalpus.autopilot.cross_os_proc import ProcessIdentity, inspect_pid_lock


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_blood_singleton_defines_canonical_hub_pid_helpers() -> None:
    src = (_repo_root() / "fractalpus-native" / "autopilot" / "singleton.blood").read_text(
        encoding="utf-8"
    )
    assert "pub struct HubPidPayload" in src
    assert "pub fn derive_hub_pid_path" in src
    assert "pub fn write_hub_pid_file" in src
    assert "pub fn remove_hub_pid_file" in src
    assert "std.sys.Fs.write_atomic" in src


def test_blood_hub_run_wires_hub_state_and_pid_file_lifecycle() -> None:
    src = (_repo_root() / "fractalpus-native" / "autopilot" / "main.blood").read_text(
        encoding="utf-8"
    )
    assert '"--hub-state"' in src
    assert '"--pid-file"' in src
    assert "derive_hub_pid_path(hub_state_path)" in src
    assert "write_hub_pid_file(" in src
    assert "remove_hub_pid_file(" in src


def test_hub_pid_payload_round_trips_inspect_pid_lock_as_active(tmp_path: Path) -> None:
    """Payload emitted by Blood `HubPidPayload` is accepted as `status=active` by `inspect_pid_lock`."""
    fake_pid = os.getpid()
    pid_path = tmp_path / "autopilot_hub.pid"
    payload = {
        "pid": fake_pid,
        "started_utc": "epoch:1700000000",
        "started_epoch": 1700000000,
        "cmdline": ["fractalpus-native", "autopilot", "hub-run"],
        "repo_dir": "",
        "platform": "win32",
        "engine": "native_blood",
    }
    pid_path.write_text(json.dumps(payload), encoding="utf-8")

    inspection = inspect_pid_lock(
        pid_path,
        pid_alive_fn=lambda pid: pid == fake_pid,
        identity_fn=lambda pid: ProcessIdentity(
            pid=pid,
            create_time=None,
            cmdline=("fractalpus-native", "autopilot", "hub-run"),
        ),
    )
    assert inspection.is_active is True
    assert inspection.status == "active"
    assert inspection.pid == fake_pid
