"""Tests for smartscript-depot v0.4.0 E2E parity & vision-motor crucible."""

from __future__ import annotations

import importlib.util
import json

import pytest

from fractalpus.commands import depot_crucible_cmd
from fractalpus.smartscripts.depot_v040_crucible import run_depot_v040_e2e_crucible

_HAS_SSDEPOT = importlib.util.find_spec("smartscript_depot") is not None


@pytest.mark.skipif(not _HAS_SSDEPOT, reason="optional smartscript-depot not installed")
def test_depot_v040_e2e_crucible_live() -> None:
    receipt = run_depot_v040_e2e_crucible(sterile_temp=True)

    assert receipt["ok"] is True
    assert receipt["calls_ssdepot"] is True
    assert receipt["depot_version"] == "0.4.0"

    stages = receipt["stages"]
    expected_stages = (
        "bootstrap",
        "wal_crystallize",
        "triad_cascade",
        "depot_v040_substrate",
        "vision_motor_roundtrip",
    )
    for stage_name in expected_stages:
        assert stages[stage_name]["status"] == "ok", f"Stage {stage_name} failed: {stages[stage_name]}"

    assert stages["depot_v040_substrate"]["proof_certificate"]["verified"] is True
    assert stages["vision_motor_roundtrip"]["proof_certificate"]["verified"] is True
    assert receipt["vision_motor_roundtrip_ok"] is True
    assert receipt["zero_duplicate_plumbing_verified"] is True


def test_depot_crucible_cli_json(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = depot_crucible_cmd.main(["--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["schema_version"] == "depot_v040_crucible_receipt.v1"
    assert payload["ok"] is True
    assert payload["calls_ssdepot"] is _HAS_SSDEPOT


def test_depot_v040_crucible_sterile_fallback_when_depot_absent() -> None:
    receipt = run_depot_v040_e2e_crucible(
        sterile_temp=True,
        simulate_depot_absent=True,
    )

    assert receipt["ok"] is True
    assert receipt["calls_ssdepot"] is False
    assert receipt["depot_version"] is None

    stages = receipt["stages"]
    for stage_name in ("bootstrap", "wal_crystallize", "triad_cascade"):
        assert stages[stage_name]["status"] == "ok", f"Stage {stage_name} failed: {stages[stage_name]}"
