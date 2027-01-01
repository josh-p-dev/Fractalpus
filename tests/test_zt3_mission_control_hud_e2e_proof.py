"""Tests for the Mission Control HUD E2E proof harness and CLI wiring."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands.organism_hud_cmd import cmd_organism_hud, register_parser
from fractalpus.crucibles.mission_control_hud_e2e_proof import (
    format_mission_control_hud_proof_receipt,
    run_mission_control_hud_e2e_proof,
)

_REQUIRED_KEYS = {
    "schema_version",
    "passed",
    "frame_count",
    "latency_ms",
    "sidebar_rollups_visible",
    "jargon_leaks_count",
    "leaks",
    "frames_summary",
    "live_ops_detected",
    "organism_hud_elapsed_ms",
    "timestamp_utc",
}


def _write_realistic_ops(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    win_path = "C:" + "\\Users\\" + "alice\\secret\\workspace"
    posix_path = "/" + "home/" + "alice/private"
    uuid_l0 = "11111111-2222-3333-4444-555555555555"
    uuid_l1 = "22222222-3333-4444-5555-666666666666"
    uuid_l2 = "33333333-4444-5555-6666-777777777777"
    uuid_l3 = "44444444-5555-6666-7777-888888888888"

    bus_directory = {
        "entries": {
            "@l0-portfolio": {
                "conversation_id": uuid_l0,
                "level": "L0",
                "slot": "l0-portfolio",
                "role": "portfolio",
                "status": "working",
                "epic": "Mission Control Proof",
                "note": f"cid={uuid_l0} path={win_path}",
            },
            "@l1-hud": {
                "conversation_id": uuid_l1,
                "parent_cid": uuid_l0,
                "level": "L1",
                "slot": "l1-hud",
                "role": "domain_lead",
                "status": "working",
                "epic": "HUD Verification",
                "note": f"hdesk_name=desk1 path={posix_path}",
            },
            "@l2-stream": {
                "conversation_id": uuid_l2,
                "parent_cid": uuid_l1,
                "parent_slug": "l1-hud",
                "level": "L2",
                "slot": "l2-stream",
                "role": "feature_lead",
                "status": "working",
                "epic": "HUD Verification",
                "note": f"parent_cid={uuid_l1} budget_reservation_id=res-99",
            },
            "@l3-proof": {
                "conversation_id": uuid_l3,
                "parent_cid": uuid_l1,
                "parent_slug": "l1-hud",
                "level": "L3",
                "slot": "l3-proof",
                "role": "wave_coordinator",
                "status": "in-review",
                "pr_state": "OPEN",
                "epic": "HUD Verification",
                "note": "pre_dispatch_binding=abc123",
            },
        }
    }
    (ops_dir / "bus_directory.json").write_text(
        json.dumps(bus_directory, indent=2),
        encoding="utf-8",
    )


def test_e2e_proof_with_realistic_ops(tmp_path: Path) -> None:
    _write_realistic_ops(tmp_path)
    receipt = run_mission_control_hud_e2e_proof(tmp_path, frame_count=10, latency_budget_ms=50.0)

    assert _REQUIRED_KEYS.issubset(receipt.keys())
    assert receipt["schema_version"] == "1.0"
    assert receipt["frame_count"] >= 10
    assert receipt["latency_ms"]["p95_ms"] < 50.0
    assert receipt["sidebar_rollups_visible"] is True
    assert receipt["live_ops_detected"] is True
    assert receipt["jargon_leaks_count"] == 0
    assert receipt["leaks"] == []
    assert receipt["passed"] is True
    assert receipt["timestamp_utc"].endswith("Z")
    assert len(receipt["frames_summary"]) == receipt["frame_count"]


def test_format_proof_receipt_json_and_text(tmp_path: Path) -> None:
    _write_realistic_ops(tmp_path)
    receipt = run_mission_control_hud_e2e_proof(tmp_path, frame_count=3)

    as_json = format_mission_control_hud_proof_receipt(receipt, as_json=True)
    parsed = json.loads(as_json)
    assert parsed["schema_version"] == "1.0"
    assert parsed["frame_count"] == 3

    as_text = format_mission_control_hud_proof_receipt(receipt, as_json=False)
    assert "Mission Control HUD E2E Proof: [PASS]" in as_text
    assert "Frames streamed: 3" in as_text
    assert "Sidebar rollups visible: True" in as_text


def test_cli_wiring_prove_control_room(tmp_path: Path, capsys) -> None:
    _write_realistic_ops(tmp_path)
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    args = parser.parse_args(
        ["organism-hud", "--prove-control-room", "--json", "--repo-root", str(tmp_path)]
    )
    rc = cmd_organism_hud(args)
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["passed"] is True
    assert payload["frame_count"] == 10
    assert payload["jargon_leaks_count"] == 0


def test_e2e_proof_empty_temp_ops(tmp_path: Path) -> None:
    receipt = run_mission_control_hud_e2e_proof(tmp_path, frame_count=10, latency_budget_ms=50.0)
    assert receipt["live_ops_detected"] is False
    assert receipt["frame_count"] == 10
    assert receipt["latency_ms"]["p95_ms"] < 50.0
    assert receipt["jargon_leaks_count"] == 0
    assert receipt["passed"] is True


def test_e2e_proof_live_repo_root() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    receipt = run_mission_control_hud_e2e_proof(repo_root, frame_count=10, latency_budget_ms=50.0)
    assert receipt["frame_count"] == 10
    assert receipt["latency_ms"]["p95_ms"] < 50.0
    assert receipt["jargon_leaks_count"] == 0
    assert receipt["passed"] is True
