"""Behavioral tests for the live multi-train velocity & OS headroom cockpit."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.hud.live_operator_status import (
    build_live_operator_status,
    format_live_operator_status_lines,
)
from fractalpus.hud.velocity_headroom_cockpit import (
    compute_velocity_headroom_snapshot,
    render_velocity_headroom_panel,
)


def _fake_win_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "repo"


def test_empty_snapshot_does_not_fabricate_metrics() -> None:
    snap = compute_velocity_headroom_snapshot(
        trains=[],
        window_minutes=None,
        now=datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
        probe_os=False,
    )
    data = snap.to_dict()
    assert data["train_count"] == 0
    assert data["active_train_count"] == 0
    assert data["total_prs_merged"] == 0
    assert data["prs_per_minute"] is None
    assert data["prs_per_hour"] is None
    assert data["cpu_count"] is None
    assert data["memory_total_mb"] is None
    assert data["memory_available_mb"] is None
    assert data["headroom_status"] == "unavailable"


def test_multi_train_velocity_and_headroom_computation() -> None:
    snap = compute_velocity_headroom_snapshot(
        trains=[
            {"name": "alpha", "status": "active", "prs_merged": 12, "epics_closed": 3},
            {"name": "beta", "status": "idle", "prs_merged": 6, "epics_closed": 1},
        ],
        window_minutes=30.0,
        os_headroom={
            "cpu_count": 8,
            "load_avg_1m": 1.2,
            "memory_total_mb": 16384.0,
            "memory_available_mb": 8192.0,
            "memory_source": "synthetic_probe",
            "headroom_status": "healthy",
        },
        now=datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
    )
    assert snap.train_count == 2
    assert snap.active_train_count == 1
    assert snap.total_prs_merged == 18
    assert snap.total_epics_closed == 4
    assert snap.prs_per_minute == 0.6
    assert snap.prs_per_hour == 36.0
    assert snap.cpu_count == 8
    assert snap.headroom_status == "healthy"


def test_render_panel_plain_english_ansi_and_redaction(tmp_path: Path) -> None:
    secret = "sk-" + "test1234567890abcdef1234567890"
    private_ip = "192.168." + "1.42"
    snap = compute_velocity_headroom_snapshot(
        trains=[
            {
                "name": f"train-{secret}-{private_ip}",
                "status": f"active at {_fake_win_path()}",
                "prs_merged": 4,
            }
        ],
        window_minutes=20.0,
        probe_os=False,
    )
    json_out = tmp_path / "cockpit.json"
    plain_panel = render_velocity_headroom_panel(snap, use_ansi=False, json_path=json_out)
    assert "\x1b[" not in plain_panel
    assert "Velocity & OS Headroom Cockpit" in plain_panel
    assert secret not in plain_panel
    assert private_ip not in plain_panel
    assert _fake_win_path() not in plain_panel
    assert json_out.is_file()
    exported = json.loads(json_out.read_text(encoding="utf-8"))
    assert exported["train_count"] == 1
    assert exported["total_prs_merged"] == 4

    ansi_panel = render_velocity_headroom_panel(snap, use_ansi=True)
    assert "\x1b[" in ansi_panel


def test_live_operator_status_integration(tmp_path: Path) -> None:
    status = build_live_operator_status(
        tmp_path,
        trains=[{"name": "delta", "status": "active", "prs_merged": 5}],
        now=datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
    )
    data = status.to_dict()
    assert isinstance(data["velocity_headroom"], dict)
    assert data["velocity_headroom"]["train_count"] == 1
    assert data["velocity_headroom"]["total_prs_merged"] == 5
    assert "Velocity & OS Headroom Cockpit" in data["velocity_headroom"]["panel"]

    lines = format_live_operator_status_lines(status)
    assert any(line.strip().startswith("Headroom:") for line in lines)
