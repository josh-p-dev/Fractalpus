"""Tests for Zero-Shelfware Live Activation & routing_economy cold-start initialization (#4596)."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from fractalpus.bus_cells import role_routing_cell
from fractalpus.commands.cli_cells.install_status_cell import (
    _collect_living_organs_telemetry,
    cmd_status,
)
from fractalpus.routing_economy import RoutingEconomy


def test_routing_economy_cold_start_bootstraps_state_file(tmp_path: Path) -> None:
    state_path = tmp_path / ".ops" / "routing_economy_state.json"
    assert not state_path.exists()

    econ = RoutingEconomy(state_path=state_path)
    assert econ.mode == "active"
    assert state_path.is_file()

    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "unified_routing_economy_v2"
    assert payload["mode"] == "active"
    assert "bai_racer" in payload
    assert "dual" in payload


def test_route_model_for_role_cold_start_never_reports_unavailable(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    state_path = ops_dir / "routing_economy_state.json"
    assert not state_path.exists()

    model = role_routing_cell.route_model_for_role(
        "l3",
        "builder",
        cwd=tmp_path,
        emit_ledger=True,
    )
    assert isinstance(model, str) and model

    policy = role_routing_cell.get_last_dispatch_policy()
    econ = policy.get("routing_economy")
    assert isinstance(econ, dict)
    assert econ["invoked"] is True
    assert econ["fallback_reason"] != "routing_economy_unavailable"
    assert econ["state_exists"] is True
    assert Path(econ["state_path"]) == state_path
    assert state_path.is_file()


def test_living_organs_telemetry_collects_wave9_organs_fast(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    (ops / "smartscripts").mkdir(parents=True, exist_ok=True)

    # Seed realistic organ files
    RoutingEconomy(state_path=ops / "routing_economy_state.json")
    (ops / "smartscripts" / "pulse.json").write_text('{"name": "pulse"}\n', encoding="utf-8")
    (ops / "smartscripts" / "hits.jsonl").write_text('{"id":"pulse"}\n{"id":"pulse"}\n', encoding="utf-8")
    (ops / "ghost_hands_live_telemetry.jsonl").write_text('{"action":"click"}\n', encoding="utf-8")
    (ops / "board_runway_alert.json").write_text(
        json.dumps({"status": "warning", "message": "2 tickets remaining"}),
        encoding="utf-8",
    )
    (ops / "release_parity.json").write_text('{"ok": true}\n', encoding="utf-8")
    (ops / "role_tournament.jsonl").write_text('{"winner": "builder"}\n', encoding="utf-8")
    (ops / "reopen_radar.jsonl").write_text('{"idea": "x"}\n{"idea": "y"}\n', encoding="utf-8")

    t0 = time.perf_counter()
    organs = _collect_living_organs_telemetry(tmp_path)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 200.0
    assert organs["routing_economy"]["status"] == "active"
    assert organs["routing_economy"]["state_exists"] is True
    assert organs["smartscripts"]["status"] == "active"
    assert organs["smartscripts"]["active_count"] == 1
    assert organs["smartscripts"]["recent_hits"] == 2
    assert organs["ghost_hands"]["telemetry_events"] == 1
    assert organs["board_runway"]["status"] == "warning"
    assert organs["board_runway"]["alert_present"] is True
    assert "2 tickets remaining" in organs["board_runway"]["summary"]
    assert organs["release_parity"]["status"] == "active"
    assert organs["role_tournament"]["status"] == "active"
    assert organs["role_tournament"]["entries"] == 1
    assert organs["reopen_radar"]["status"] == "active"
    assert organs["reopen_radar"]["entries"] == 2


def test_cmd_status_surfaces_living_organs_json_and_text(tmp_path: Path, capsys: object) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    RoutingEconomy(state_path=ops / "routing_economy_state.json")
    (ops / "board_runway_alert.json").write_text(
        json.dumps({"status": "ok", "message": "runway healthy"}),
        encoding="utf-8",
    )

    args_json = argparse.Namespace(
        repo=str(tmp_path),
        plugins_dir=str(tmp_path / "plugins"),
        json=True,
    )
    rc_json = cmd_status(args_json)
    assert rc_json == 0
    out_json = capsys.readouterr().out  # type: ignore[attr-defined]
    parsed = json.loads(out_json)
    assert "living_organs" in parsed
    assert parsed["living_organs"]["routing_economy"]["status"] == "active"
    assert parsed["living_organs"]["board_runway"]["summary"] == "runway healthy"

    args_text = argparse.Namespace(
        repo=str(tmp_path),
        plugins_dir=str(tmp_path / "plugins"),
        json=False,
    )
    rc_text = cmd_status(args_text)
    assert rc_text == 0
    out_text = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "Living Organs Telemetry:" in out_text
    assert "routing_economy" in out_text
    assert "board_runway" in out_text
    assert "runway healthy" in out_text
