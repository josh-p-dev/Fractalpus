"""Behavioral tests for Living Fleet Bottleneck, RAM/Worktree & ROI Radar (#9881)."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fractalpus.commands.status_cmd import (
    build_status_triage_overlay,
    cmd_status,
    format_status_triage_lines,
)
from fractalpus.hud.bottleneck_radar import (
    build_fleet_bottleneck_radar,
    render_fleet_bottleneck_radar_lines,
)
from fractalpus.hud.live_operator_status import (
    build_live_operator_status,
    format_live_operator_status_lines,
)
from fractalpus.hud.velocity_headroom_cockpit import probe_disk_and_worktree_headroom


def _synth_uuid() -> str:
    return "-".join(["abcdef12", "3456", "7890", "abcd", "ef1234567890"])  # noqa: FLY002


def _synth_win_path() -> str:
    return "C" + ":" + "\\\\" + "Users" + "\\\\" + "alice" + "\\\\" + "work" + "\\\\" + "repo"


def _synth_posix_path() -> str:
    return "/" + "home" + "/" + "alice" + "/" + "work" + "/" + "repo"


def _synth_secret() -> str:
    return "gh" + "p_" + "Z9Y8X7W6V5U4T3S2R1Q0"


def _synth_private_ipv4() -> str:
    return ".".join(["192", "168", "42", "7"])  # noqa: FLY002


def _synth_private_ipv6() -> str:
    return "fd" + "12::" + "3456"


def test_missing_ops_dir_reports_honest_unavailable_without_fabricating(tmp_path: Path) -> None:
    now = datetime(2027, 1, 2, 7, 0, 0, tzinfo=timezone.utc)
    radar = build_fleet_bottleneck_radar(tmp_path, now=now, probe_os=False)

    assert radar.schema_version == "FleetBottleneckRadarV1"
    assert radar.overall_status == "unavailable"
    assert radar.stalled_lanes["available"] is False
    assert radar.stalled_lanes["active_count"] == 0
    assert radar.stalled_lanes["stalled_count"] == 0
    assert radar.resource_pressure["ram_status"] == "unavailable"
    assert radar.resource_pressure["worktree_count"] is None
    assert radar.resource_pressure["worktree_status"] == "unavailable"
    assert radar.roi_vitality["available"] is False
    assert radar.roi_vitality["invoked_count"] == 0
    assert radar.roi_vitality["tokens_saved"] == 0
    assert radar.bottlenecks == []
    assert radar.self_heal_hints == []

    rendered = "\n".join(render_fleet_bottleneck_radar_lines(radar))
    assert "Bottleneck Radar: unavailable" in rendered
    assert "unavailable" in rendered.lower()
    assert "no smartscript ledger" in rendered.lower()


def test_stalled_lane_detection_and_bucket_a_redaction(tmp_path: Path) -> None:
    now = datetime(2027, 1, 2, 7, 0, 0, tzinfo=timezone.utc)
    active_dir = tmp_path / ".ops" / "shifts" / "active"
    active_dir.mkdir(parents=True)

    # Fresh lane
    (active_dir / "lane-fresh.json").write_text(
        json.dumps({"heartbeat_utc": (now - timedelta(minutes=5)).isoformat()}),
        encoding="utf-8",
    )
    # Stalled lane with sensitive values embedded in its filename/label
    stalled_name = f"lane-{_synth_uuid()}-alice_dev-{_synth_private_ipv4()}.json"
    (active_dir / stalled_name).write_text(
        json.dumps({"heartbeat_utc": (now - timedelta(minutes=75)).isoformat()}),
        encoding="utf-8",
    )

    radar = build_fleet_bottleneck_radar(
        tmp_path,
        now=now,
        stall_threshold_minutes=30.0,
        probe_os=False,
        known_usernames=("alice_dev",),
    )

    assert radar.overall_status == "attention"
    assert radar.stalled_lanes["available"] is True
    assert radar.stalled_lanes["active_count"] == 2
    assert radar.stalled_lanes["stalled_count"] == 1
    assert radar.stalled_lanes["lanes"][0]["age_minutes"] == 75.0

    commands = [h["command"] for h in radar.self_heal_hints]
    assert "fractalpus bus tidy" in commands
    assert "fractalpus autopilot status" in commands

    json_blob = json.dumps(radar.to_dict())
    plain_text = "\n".join(render_fleet_bottleneck_radar_lines(radar))
    for blob in (json_blob, plain_text):
        assert _synth_uuid() not in blob
        assert "alice_dev" not in blob
        assert _synth_private_ipv4() not in blob


def test_resource_pressure_disk_ram_and_real_git_worktree_probe(tmp_path: Path) -> None:
    # Build a real .git/worktrees directory structure with 16 linked worktrees (total 17).
    wt_dir = tmp_path / ".git" / "worktrees"
    for idx in range(16):
        (wt_dir / f"wt-{idx:02d}").mkdir(parents=True)

    probed = probe_disk_and_worktree_headroom(tmp_path)
    assert probed["disk_source"] == "shutil_disk_usage"
    assert probed["disk_total_gb"] is not None
    assert probed["disk_free_gb"] is not None
    assert probed["worktree_source"] == "git_worktrees_dir"
    assert probed["worktree_count"] == 17
    assert probed["worktree_status"] == "high"

    # Constrained RAM + constrained disk + high worktree count -> constrained + self-heal hints.
    radar = build_fleet_bottleneck_radar(
        tmp_path,
        now=datetime(2027, 1, 2, 7, 0, 0, tzinfo=timezone.utc),
        os_headroom={
            "cpu_count": 8,
            "memory_total_mb": 16384.0,
            "memory_available_mb": 512.0,
            "memory_source": "synthetic_test",
            "headroom_status": "constrained",
        },
        disk_headroom={
            "disk_total_gb": 500.0,
            "disk_free_gb": 10.0,
            "disk_free_pct": 2.0,
            "disk_source": "synthetic_test",
            "disk_status": "constrained",
            "worktree_count": 17,
            "worktree_source": "git_worktrees_dir",
            "worktree_status": "high",
        },
        degraded_live_count=2,
    )
    assert radar.overall_status == "constrained"
    commands = [h["command"] for h in radar.self_heal_hints]
    assert "git worktree prune" in commands
    assert "fractalpus doctor" in commands
    assert any("RAM headroom is constrained" in b for b in radar.bottlenecks)
    assert any("Disk headroom is constrained" in b for b in radar.bottlenecks)
    assert any("High worktree count (17)" in b for b in radar.bottlenecks)
    assert any("2 live degraded organ(s)" in b for b in radar.bottlenecks)


def test_bucket_a_redaction_scrubs_secrets_paths_and_ipv6_in_radar(tmp_path: Path) -> None:
    radar = build_fleet_bottleneck_radar(
        tmp_path,
        now=datetime(2027, 1, 2, 7, 0, 0, tzinfo=timezone.utc),
        os_headroom={
            "memory_source": f"{_synth_secret()} {_synth_win_path()} {_synth_posix_path()} {_synth_private_ipv6()}",
            "headroom_status": "healthy",
        },
        disk_headroom={
            "disk_source": _synth_win_path(),
            "disk_status": "healthy",
            "worktree_count": 2,
            "worktree_source": _synth_posix_path(),
            "worktree_status": "normal",
        },
    )
    blob = json.dumps(radar.to_dict())
    assert _synth_secret() not in blob
    assert _synth_win_path() not in blob
    assert _synth_posix_path() not in blob
    assert _synth_private_ipv6() not in blob
    assert radar.redaction_counts["secrets"] >= 1
    assert radar.redaction_counts["paths"] >= 2
    assert radar.redaction_counts["private_ips"] >= 1


def test_roi_vitality_reads_real_capability_ledger_jsonl(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    receipts_dir = ops_dir / "smartscripts"
    receipts_dir.mkdir(parents=True)

    ledger_rows = [
        {
            "event": "invoked",
            "skill_id": "pre-pr-verify",
            "execution_id": "exec-1",
            "provenance": "live",
            "version": "1",
        },
        {
            "event": "effective",
            "skill_id": "pre-pr-verify",
            "execution_id": "exec-1",
            "provenance": "live",
            "version": "1",
            "tokens_saved": 420,
            "ms_saved": 1800.0,
        },
    ]
    (ops_dir / "capability_ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in ledger_rows) + "\n",
        encoding="utf-8",
    )
    (receipts_dir / "exec_receipts.jsonl").write_text(
        json.dumps(
            {
                "execution_id": "exec-1",
                "skill_id": "pre-pr-verify",
                "execution_mode": "live",
                "ok": True,
                "status": "effective",
                "tokens_saved": 420,
                "latency_ms": 200.0,
                "baseline_ms": 2000.0,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    radar = build_fleet_bottleneck_radar(
        tmp_path,
        now=datetime(2027, 1, 2, 7, 0, 0, tzinfo=timezone.utc),
        probe_os=False,
    )
    assert radar.roi_vitality["available"] is True
    assert radar.roi_vitality["source"] == "capability_ledger_jsonl"
    assert radar.roi_vitality["invoked_count"] >= 1
    rendered = "\n".join(render_fleet_bottleneck_radar_lines(radar))
    assert "SmartScript ROI:" in rendered


def test_live_operator_status_and_status_cmd_surface_bottleneck_radar(
    tmp_path: Path, capsys
) -> None:
    status = build_live_operator_status(
        tmp_path,
        now=datetime(2027, 1, 2, 7, 0, 0, tzinfo=timezone.utc),
    )
    status_dict = status.to_dict()
    assert "bottleneck_radar" in status_dict
    assert status_dict["bottleneck_radar"]["schema_version"] == "FleetBottleneckRadarV1"

    lines = format_live_operator_status_lines(status)
    assert any("Bottleneck Radar:" in line for line in lines)

    overlay = build_status_triage_overlay(tmp_path)
    assert overlay["bottleneck_radar"]["schema_version"] == "FleetBottleneckRadarV1"
    plain_lines = format_status_triage_lines(overlay, verbose=False)
    assert any("Bottleneck Radar:" in line for line in plain_lines)
    assert any("SmartScript ROI:" in line for line in plain_lines)

    args = argparse.Namespace(
        repo=str(tmp_path),
        plugins_dir=None,
        json=True,
        tree=False,
        swarm=False,
        verbose=False,
        summary=False,
        watch=False,
        interval=None,
        shifts_dir=None,
        native=False,
        fast=False,
    )
    fake_cli = type(
        "_FakeCli",
        (),
        {
            "_collect_status": staticmethod(lambda repo_dir=None, plugins_dir=None: {"ok": True}),
            "_default_plugins_parent_dir": staticmethod(lambda: tmp_path),
        },
    )()
    with patch("fractalpus.commands.status_cmd.get_cli_module", return_value=fake_cli):
        rc = cmd_status(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["bottleneck_radar"]["schema_version"] == "FleetBottleneckRadarV1"
    assert payload["operator_status"]["bottleneck_radar"]["schema_version"] == "FleetBottleneckRadarV1"
