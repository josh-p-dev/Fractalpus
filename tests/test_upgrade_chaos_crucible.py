"""Real behavioral chaos-crucible tests for atomic upgrade fault injection."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import discover_commands
from fractalpus.upgrade_cells.upgrade_chaos_crucible import (
    ALL_SCENARIOS,
    SCENARIO_CORRUPT_WHEEL,
    SCENARIO_POWER_LOSS,
    SCENARIO_WINERROR_32,
    compute_directory_digest,
    count_nul_filled_files,
    run_corrupt_wheel_scenario,
    run_power_loss_scenario,
    run_upgrade_chaos_crucible,
    run_winerror32_lock_scenario,
)


def _assert_common_scenario_invariants(result: dict[str, Any], expected_scenario: str) -> None:
    assert result["name"] == expected_scenario
    assert result["ok"] is True
    assert result["prior_state_intact"] is True
    assert result["pre_fault_digest"] == result["post_fault_digest"]
    assert result["nul_files_found"] == 0
    assert result["retry_converged"] is True
    assert result["active_version_before"] == "sandbox-prev"
    assert result["active_version_after_fault"] == "sandbox-prev"
    assert result["active_version_after_retry"] == "sandbox-next"
    assert result["post_retry_digest"] != result["pre_fault_digest"]


def test_directory_digest_and_nul_detection_helpers(tmp_path: Path) -> None:
    sample_dir = tmp_path / "payload"
    sample_dir.mkdir()
    target = sample_dir / "module.py"
    target.write_text("VALUE = 'sandbox-prev'\n", encoding="utf-8")

    digest_before = compute_directory_digest(sample_dir)
    assert isinstance(digest_before, str) and len(digest_before) == 64
    assert count_nul_filled_files(sample_dir) == 0

    target.write_text("VALUE = 'sandbox-next'\n", encoding="utf-8")
    digest_after = compute_directory_digest(sample_dir)
    assert digest_after != digest_before
    assert count_nul_filled_files(sample_dir) == 0

    corrupted = sample_dir / "corrupted.bin"
    corrupted.write_bytes(b"\x00" * 64)
    assert count_nul_filled_files(sample_dir) == 1


def test_mid_write_power_loss_scenario_preserves_prior_state_and_recovers(tmp_path: Path) -> None:
    result = run_power_loss_scenario(sandbox_root=tmp_path / "power_loss")
    _assert_common_scenario_invariants(result, SCENARIO_POWER_LOSS)
    fault_info = str(result.get("fault_injected", "")).lower()
    assert fault_info


def test_winerror_32_lock_contention_scenario_preserves_prior_state_and_recovers(
    tmp_path: Path,
) -> None:
    result = run_winerror32_lock_scenario(sandbox_root=tmp_path / "winerror32")
    _assert_common_scenario_invariants(result, SCENARIO_WINERROR_32)
    fault_info = str(result.get("fault_injected", "")).lower()
    assert any(token in fault_info for token in ("lock", "winerror", "32", "sharing", "contention"))


def test_corrupt_wheel_sha256_failure_rejects_before_activation_and_recovers(
    tmp_path: Path,
) -> None:
    result = run_corrupt_wheel_scenario(sandbox_root=tmp_path / "corrupt_wheel")
    _assert_common_scenario_invariants(result, SCENARIO_CORRUPT_WHEEL)
    fault_info = str(result.get("fault_injected", "")).lower()
    assert any(token in fault_info for token in ("sha256", "sha-256", "digest", "hash", "corrupt"))


def test_run_upgrade_chaos_crucible_executes_all_three_scenarios() -> None:
    expected_core = {
        SCENARIO_POWER_LOSS,
        SCENARIO_WINERROR_32,
        SCENARIO_CORRUPT_WHEEL,
    }
    assert expected_core.issubset(set(ALL_SCENARIOS))

    report = run_upgrade_chaos_crucible()
    assert report["ok"] is True
    assert report["scenarios_passed"] == len(ALL_SCENARIOS)
    assert report["scenarios_failed"] == 0
    assert report["total_nul_files"] == 0

    results = report.get("results") or report.get("scenarios")
    assert isinstance(results, list) and len(results) == len(ALL_SCENARIOS)
    seen = {entry["scenario"] for entry in results}
    assert seen == set(ALL_SCENARIOS)


def test_upgrade_chaos_cli_entrypoint_writes_valid_json_report(tmp_path: Path) -> None:
    registry = discover_commands(reload=True)
    assert "upgrade-chaos" in registry
    spec = registry["upgrade-chaos"]
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    report_path = tmp_path / "report.json"
    args = parser.parse_args(
        ["upgrade-chaos", "--json", "--output", str(report_path)]
    )
    exit_code = spec.handler(args)

    assert exit_code == 0
    assert report_path.is_file()
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["scenarios_passed"] == len(ALL_SCENARIOS)
    assert payload["scenarios_failed"] == 0
    assert payload["total_nul_files"] == 0
