"""Behavioral tests for Windows multi-seat & virtual-display hardware-input R&D."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

from fractalpus.commands import win_multiseat_cmd
from fractalpus.ghost_hands.hardware_experiments.common import sign_receipt
from fractalpus.ghost_hands.win_multiseat_research import (
    CANONICAL_PROVENANCES,
    RECEIPT_FILENAME,
    append_capability_ledger,
    append_graveyard_falsification,
    classify_windows_edition,
    run_win_multiseat_research,
)


def test_cli_dry_run_emits_signed_receipt_and_canonical_ledger(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_dir = tmp_path / "out"
    ledger_path = tmp_path / "capability_ledger.jsonl"
    graveyard_path = tmp_path / "graveyard.jsonl"

    rc = win_multiseat_cmd.main(
        [
            "--dry",
            "--json",
            "--output-dir",
            str(out_dir),
            "--capability-ledger",
            str(ledger_path),
            "--graveyard",
            str(graveyard_path),
        ]
    )
    assert rc == 0

    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    assert receipt["mode"] == "dry"
    assert receipt["provenance"] == "dry_run"
    assert receipt["desktop1_focus_steal_count"] == 0
    expected_avenues = {
        "avenue_1_virtual_display_idd",
        "avenue_2_isolated_desktop_human_yield",
        "avenue_3_sandbox_multisession",
        "avenue_4_hypervisor_docker_fallback",
    }
    assert expected_avenues <= set(receipt["avenues"])

    # Verify SHA-256 receipt integrity
    digest = receipt["receipt_sha256"]
    unsigned = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    assert digest == sign_receipt(unsigned)

    # Verify receipt written to output_dir
    receipt_file = out_dir / RECEIPT_FILENAME
    assert receipt_file.exists()
    assert json.loads(receipt_file.read_text(encoding="utf-8"))["receipt_sha256"] == digest

    # Verify canonical provenance in capability_ledger.jsonl
    lines = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 4
    for row in lines:
        assert row["provenance"] == "dry_run"
        assert row["provenance"] in CANONICAL_PROVENANCES


def test_append_capability_ledger_enforces_canonical_provenance(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    for prov in ("live_execution", "dry_run", "synthetic_test"):
        rec = append_capability_ledger(
            {"capability": f"cap.{prov}"},
            provenance=prov,
            ledger_path=ledger,
        )
        assert rec["provenance"] == prov

    with pytest.raises(ValueError, match="Invalid provenance"):
        append_capability_ledger(
            {"capability": "cap.bad"},
            provenance="unverified_guess",
            ledger_path=ledger,
        )


def test_append_graveyard_falsification_structure(tmp_path: Path) -> None:
    graveyard = tmp_path / "graveyard.jsonl"
    entry = append_graveyard_falsification(
        experiment_id="win_multiseat_hardware_research_4878",
        avenue="avenue_3_sandbox_multisession",
        host_os="Windows-11-Home",
        edition="Core",
        error_code="WIN11_HOME_NO_SANDBOX",
        reason="Windows 11 Home does not include Windows Sandbox.",
        graveyard_path=graveyard,
    )
    assert entry["falsified"] is True
    stored = json.loads(graveyard.read_text(encoding="utf-8").splitlines()[0])
    for key in (
        "experiment_id",
        "avenue",
        "host_os",
        "edition",
        "error_code",
        "reason",
        "timestamp_utc",
        "falsified",
    ):
        assert key in stored
    assert stored["falsified"] is True
    assert stored["error_code"] == "WIN11_HOME_NO_SANDBOX"


def test_classify_windows_edition_home_pro_unknown() -> None:
    home = classify_windows_edition("Core", "Windows 11 Home")
    assert home["tier"] == "home"
    assert home["sandbox_supported_by_edition"] is False
    assert home["rdp_host_supported"] is False

    home_sl = classify_windows_edition("CoreSingleLanguage", "Windows 11 Home Single Language")
    assert home_sl["tier"] == "home"

    pro = classify_windows_edition("Professional", "Windows 11 Pro")
    assert pro["tier"] == "pro_or_enterprise"
    assert pro["sandbox_supported_by_edition"] is True
    assert pro["rdp_host_supported"] is True

    ent = classify_windows_edition("Enterprise", "Windows 11 Enterprise")
    assert ent["tier"] == "pro_or_enterprise"

    unk = classify_windows_edition("", "")
    assert unk["tier"] == "unknown"
    assert unk["sandbox_supported_by_edition"] is False


def test_cross_platform_degradation_on_non_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    ledger = tmp_path / "ledger.jsonl"
    graveyard = tmp_path / "graveyard.jsonl"

    receipt = run_win_multiseat_research(
        live=True,
        capability_ledger_path=ledger,
        graveyard_path=graveyard,
        provenance="synthetic_test",
    )
    assert receipt["desktop1_focus_steal_count"] == 0
    assert receipt["provenance"] == "synthetic_test"
    error_codes = {f["error_code"] for f in receipt["falsifications"]}
    assert "NON_WINDOWS_HOST" in error_codes
    assert graveyard.exists()


def test_command_spec_and_subparser_registration() -> None:
    assert win_multiseat_cmd.COMMAND_SPEC.name == "win-multiseat"
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    sub = win_multiseat_cmd.register_parser(subparsers)
    assert sub is not None
    parsed = parser.parse_args(["win-multiseat", "--dry", "--json"])
    assert parsed.dry is True
    assert parsed.as_json is True
    assert parsed.func is win_multiseat_cmd.cmd_win_multiseat
