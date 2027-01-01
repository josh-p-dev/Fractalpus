"""Behavioral tests for FM-3 (#8972) Cross-OS Upgrade & Atomic Rollback Crucible."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fractalpus.crucibles.release_to_upgrade_crucible import (
    run_release_to_upgrade_crucible,
)
from fractalpus.crucibles.upgrade_rollback_crucible import (
    FAULT_MODES,
    JOURNAL_PHASES,
    OS_PROFILES,
    ROLLBACK_BUDGET_MS,
    UTF8_BOM,
    format_upgrade_rollback_report,
    run_upgrade_rollback_crucible,
)


def test_all_twelve_cross_os_fault_scenarios_recover_under_budget(tmp_path: Path) -> None:
    receipt = run_upgrade_rollback_crucible(tmp_path)

    assert receipt.all_recovered is True
    assert receipt.exit_code == 0
    assert receipt.total_scenarios == len(OS_PROFILES) * len(FAULT_MODES) == 12
    assert receipt.recovered_scenarios == 12
    assert receipt.corrupted_active_slots == 0
    assert receipt.max_rollback_ms < ROLLBACK_BUDGET_MS
    assert receipt.journal_bom_free is True

    seen_pairs = {(s.os_profile, s.fault_mode) for s in receipt.scenarios}
    expected_pairs = {(os_p, fm) for os_p in OS_PROFILES for fm in FAULT_MODES}
    assert seen_pairs == expected_pairs

    for scenario in receipt.scenarios:
        assert scenario.recovered is True
        assert scenario.within_budget is True
        assert scenario.rollback_ms < ROLLBACK_BUDGET_MS
        assert scenario.bytes_exact_match is True
        assert scenario.restored_sha384 == scenario.n_minus_1_sha384
        assert scenario.failure_reason is None

        # Verify actual on-disk active slot bytes match the original N-1 SHA-384.
        slot_path = Path(scenario.active_slot_path)
        assert slot_path.is_file()
        on_disk_sha384 = hashlib.sha384(slot_path.read_bytes()).hexdigest()
        assert on_disk_sha384 == scenario.n_minus_1_sha384

    report = format_upgrade_rollback_report(receipt)
    assert "PASS" in report
    assert "12/12" in report


def test_rollback_journal_is_bom_free_valid_jsonl_with_all_phases(tmp_path: Path) -> None:
    receipt = run_upgrade_rollback_crucible(tmp_path)
    journal_path = Path(receipt.journal_path)
    assert journal_path.is_file()

    raw = journal_path.read_bytes()
    assert not raw.startswith(UTF8_BOM)

    lines = raw.decode("utf-8").splitlines()
    assert len(lines) == 12 * len(JOURNAL_PHASES)

    phases_by_scenario: dict[tuple[str, str], list[str]] = {}
    for line in lines:
        entry = json.loads(line)
        key = (entry["os_profile"], entry["fault_mode"])
        phases_by_scenario.setdefault(key, []).append(entry["phase"])

    assert len(phases_by_scenario) == 12
    for phases in phases_by_scenario.values():
        assert tuple(phases) == JOURNAL_PHASES


def test_falsification_corrupted_rollback_fails_immediately(tmp_path: Path) -> None:
    def _corrupt_one_restored_slot(os_profile: str, fault_mode: str, active_slot: Path) -> None:
        if os_profile == "win32" and fault_mode == "win32_file_lock":
            data = bytearray(active_slot.read_bytes())
            data[0] ^= 0xFF
            active_slot.write_bytes(bytes(data))

    receipt = run_upgrade_rollback_crucible(
        tmp_path,
        post_rollback_hook=_corrupt_one_restored_slot,
    )

    assert receipt.all_recovered is False
    assert receipt.exit_code == 1
    assert receipt.corrupted_active_slots >= 1
    assert receipt.recovered_scenarios == 11

    failed = [s for s in receipt.scenarios if not s.recovered]
    assert len(failed) == 1
    assert failed[0].os_profile == "win32"
    assert failed[0].fault_mode == "win32_file_lock"
    assert failed[0].bytes_exact_match is False
    assert failed[0].failure_reason is not None
    assert "mismatch" in failed[0].failure_reason


def test_release_to_upgrade_crucible_wires_rollback_crucible_cleanly(tmp_path: Path) -> None:
    receipt = run_release_to_upgrade_crucible(tmp_path, include_rollback_crucible=True)

    assert receipt.all_passed is True
    assert receipt.failed_stage is None
    assert receipt.exit_code == 0
    assert receipt.census_passed == 9
    assert receipt.census_total == 9
    assert receipt.rollback_receipt is not None
    assert receipt.rollback_receipt.all_recovered is True
    assert receipt.rollback_receipt.recovered_scenarios == 12

    payload = receipt.to_dict()
    assert "rollback_receipt" in payload
    assert payload["rollback_receipt"]["all_recovered"] is True
    assert payload["rollback_receipt"]["corrupted_active_slots"] == 0
