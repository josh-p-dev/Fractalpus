"""Behavioral E2E tests for Ghost Hands Zero-AXTree Multi-App Dogfood Gauntlet."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.gh_gauntlet_cmd import COMMAND_SPEC, cmd_gh_gauntlet, register_parser
from fractalpus.ghost_hands.defect_emitter import load_defects_jsonl
from fractalpus.ghost_hands.defect_ticket import validate_defect_ticket
from fractalpus.ghost_hands.dogfood_native_gui import EXIT_OK, EXIT_P0_CHAOS_BREACH
from fractalpus.ghost_hands.zero_axtree_gauntlet import (
    PROVENANCE_SYNTHETIC_HEADLESS,
    SCENARIO_NAMES,
    FaultInjectionConfig,
    ZeroAxTreeGauntlet,
    assert_private_artifacts_dir,
)


def test_all_four_adversarial_scenarios_pass_cleanly(tmp_path: Path) -> None:
    defects_path = tmp_path / ".ops" / "defects" / "zero_axtree_gauntlet.jsonl"
    artifacts_dir = tmp_path / ".ops" / "captures" / "zero_axtree_gauntlet"

    gauntlet = ZeroAxTreeGauntlet(
        mode=PROVENANCE_SYNTHETIC_HEADLESS,
        defects_jsonl=defects_path,
        artifacts_dir=artifacts_dir,
    )
    report = gauntlet.run()

    assert report.passed is True
    assert report.exit_code == EXIT_OK
    assert report.provenance == PROVENANCE_SYNTHETIC_HEADLESS
    assert [s.scenario for s in report.scenarios] == list(SCENARIO_NAMES)
    assert all(s.passed for s in report.scenarios)
    assert all(s.steps_executed > 0 and s.assertions_passed > 0 for s in report.scenarios)
    assert report.defects_emitted == 0
    assert report.defects_deduplicated == 0
    assert not defects_path.exists()


def test_fault_injection_emits_redacted_defects_and_deduplicates(tmp_path: Path) -> None:
    defects_path = tmp_path / ".ops" / "defects" / "zero_axtree_gauntlet.jsonl"
    artifacts_dir = tmp_path / ".ops" / "captures" / "zero_axtree_gauntlet"

    faults = FaultInjectionConfig(
        inject_click_miss=True,
        inject_modal_bleed=True,
        extra_sensitive_evidence="leaked_email=alice@example.com api_key=sk-secret1234567890",
    )

    # First run: emits 2 verified defects (P1 missed_click + P0 foreground_modal_bleed)
    gauntlet_1 = ZeroAxTreeGauntlet(
        defects_jsonl=defects_path,
        artifacts_dir=artifacts_dir,
        faults=faults,
    )
    report_1 = gauntlet_1.run()

    assert report_1.passed is False
    assert report_1.exit_code == EXIT_P0_CHAOS_BREACH
    assert report_1.defects_emitted == 2
    assert report_1.defects_deduplicated == 0
    assert len(report_1.defect_tickets) == 2

    for ticket in report_1.defect_tickets:
        assert validate_defect_ticket(ticket, require_receipt=True) == []
        assert "alice@example.com" not in ticket["observed_evidence"]
        assert "sk-secret1234567890" not in ticket["observed_evidence"]

    stored_1 = load_defects_jsonl([defects_path])
    assert len(stored_1) == 2
    raw_text = defects_path.read_text(encoding="utf-8")
    assert "alice@example.com" not in raw_text
    assert "sk-secret1234567890" not in raw_text

    # Second identical run: zero duplicate spam — deduplicated by deterministic fingerprint
    gauntlet_2 = ZeroAxTreeGauntlet(
        defects_jsonl=defects_path,
        artifacts_dir=artifacts_dir,
        faults=faults,
    )
    report_2 = gauntlet_2.run()

    assert report_2.exit_code == EXIT_P0_CHAOS_BREACH
    assert report_2.defects_emitted == 0
    assert report_2.defects_deduplicated == 2

    stored_2 = load_defects_jsonl([defects_path])
    assert len(stored_2) == 2
    assert all(int(rec["occurrence_count"]) == 2 for rec in stored_2)


def test_hard_privacy_rail_blocks_non_private_artifact_paths() -> None:
    repo_src_path = Path(__file__).resolve().parents[1] / "fractalpus" / "cul" / "captures"
    with pytest.raises(ValueError, match="Hard Privacy Rail"):
        assert_private_artifacts_dir(repo_src_path)


def test_cli_cell_discovery_and_json_execution(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = discover_commands()
    assert "gh-gauntlet" in registry
    assert COMMAND_SPEC.name == "gh-gauntlet"

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    register_parser(subparsers)

    defects_path = tmp_path / ".ops" / "defects" / "cli_gauntlet.jsonl"
    artifacts_dir = tmp_path / ".ops" / "captures" / "cli_gauntlet"

    args = parser.parse_args(
        [
            "gh-gauntlet",
            "--defects-out",
            str(defects_path),
            "--artifacts-dir",
            str(artifacts_dir),
            "--json",
        ]
    )
    rc = cmd_gh_gauntlet(args)
    assert rc == EXIT_OK

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["passed"] is True
    assert payload["provenance"] == PROVENANCE_SYNTHETIC_HEADLESS
    assert len(payload["scenarios"]) == 4
