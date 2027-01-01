"""Behavioral tests for the ZS-3 SmartScript self-healing crucible."""

from __future__ import annotations

import argparse
import json
from unittest.mock import patch

from fractalpus.commands import depot_crucible_cmd
from fractalpus.crucibles.smartscript_self_healing_crucible import (
    format_self_healing_crucible_report_text,
    run_smartscript_self_healing_crucible,
)


def test_full_closed_loop_self_healing_crucible() -> None:
    receipt = run_smartscript_self_healing_crucible()

    assert receipt["ok"] is True
    assert receipt["errors"] == []
    assert receipt["crucible"] == "zs3-smartscript-self-healing-crucible"
    assert receipt["skill_id"] == "zs3-self-healing-demo"

    drift = receipt["drift_detection"]
    assert drift["ok"] is True
    assert drift["drifted"] is True
    assert drift["primary_kind"] != "none"

    recompile = receipt["recompile"]
    assert recompile["ok"] is True
    assert recompile["shadow_passed"] is True
    assert recompile["promoted"] is True
    assert recompile["rejected_fail_closed"] is False
    assert recompile["candidate_version"] == 2

    cutover = receipt["atomic_cutover"]
    assert cutover["ok"] is True
    assert cutover["status"] == "cutover_succeeded"
    assert cutover["rolled_back"] is False
    assert cutover["seal_valid"] is True
    assert cutover["seal_reason"] == "ok"

    rollback = receipt["rollback_proof"]
    assert rollback["ok"] is True
    assert rollback["status"] == "rolled_back"
    assert rollback["rolled_back"] is True
    assert rollback["seal_valid"] is True
    assert rollback["seal_reason"] == "ok"
    assert rollback["hash_preserved"] is True
    assert rollback["post_rollback_sha256"] == cutover["live_bundle_sha256"]

    timings = receipt["stage_timings_ms"]
    for stage in ("setup", "drift_detection", "recompile", "atomic_cutover", "rollback_proof"):
        assert stage in timings
        assert timings[stage] >= 0.0
    assert receipt["total_duration_ms"] >= 0.0

    # Ensure JSON serializable.
    roundtrip = json.loads(json.dumps(receipt))
    assert roundtrip["ok"] is True


def test_format_self_healing_crucible_report_text_pass_and_fail() -> None:
    passing = run_smartscript_self_healing_crucible()
    pass_text = format_self_healing_crucible_report_text(passing)
    assert "PASS" in pass_text
    assert "promoted=True" in pass_text
    assert "cutover_succeeded" in pass_text
    assert "rolled_back" in pass_text
    assert "hash_preserved=True" in pass_text

    failing = {
        "ok": False,
        "skill_id": "demo-fail",
        "drift_detection": {"primary_kind": "schema_drift", "drifted": True},
        "recompile": {"promoted": False, "candidate_version": 2},
        "atomic_cutover": {"status": "failed", "seal_valid": False, "seal_reason": "mismatch"},
        "rollback_proof": {"status": "rolled_back", "seal_valid": True, "hash_preserved": True},
        "total_duration_ms": 12.5,
        "errors": ["recompile_failed: shadow mismatch"],
    }
    fail_text = format_self_healing_crucible_report_text(failing)
    assert "FAIL" in fail_text
    assert "demo-fail" in fail_text
    assert "recompile_failed: shadow mismatch" in fail_text


def test_cli_self_healing_text_and_json(capsys) -> None:
    rc_text = depot_crucible_cmd.main(["--self-healing"])
    out_text = capsys.readouterr().out
    assert rc_text == 0
    assert "SmartScript Self-Healing Crucible: PASS" in out_text

    rc_json = depot_crucible_cmd.main(["--self-healing", "--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    parsed = json.loads(out_json)
    assert parsed["ok"] is True
    assert parsed["atomic_cutover"]["status"] == "cutover_succeeded"
    assert parsed["rollback_proof"]["status"] == "rolled_back"


def test_cli_default_preserves_depot_v040_behavior(capsys) -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="_cmd")
    cmd_parser = depot_crucible_cmd.register_parser(subparsers)
    args = cmd_parser.parse_args([])
    assert args.self_healing is False

    fake_receipt = {"ok": True, "crucible": "fake-v040"}
    with (
        patch.object(
            depot_crucible_cmd,
            "run_depot_v040_e2e_crucible",
            return_value=fake_receipt,
        ) as mock_v040,
        patch.object(
            depot_crucible_cmd,
            "format_crucible_report_text",
            return_value="v040-report",
        ),
    ):
        rc = depot_crucible_cmd.cmd_depot_crucible(args)
    assert rc == 0
    mock_v040.assert_called_once()
    assert "v040-report" in capsys.readouterr().out
