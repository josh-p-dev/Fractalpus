"""Behavioral tests for degraded organ self-healing reconciler."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.epistemic.capability_radar import CapabilityRadar
from fractalpus.epistemic.degraded_organ_healer import (
    DegradedOrganReconcileReport,
    reconcile_degraded_organs,
)

BROKEN_MODULE = "nonexistent_pkg_bj1_probe.missing_mod"


def test_missing_state_file_returns_empty_report_without_creating_file(tmp_path: Path) -> None:
    state_file = tmp_path / "degraded_organs.json"
    assert not state_file.exists()

    report = reconcile_degraded_organs(state_file)

    assert isinstance(report, DegradedOrganReconcileReport)
    assert report.persisted is False
    assert report.total_checked == 0
    assert report.healed_count == 0
    assert report.still_degraded_count == 0
    assert report.results == ()
    assert not state_file.exists()


def test_stale_importable_stdlib_entry_is_healed_and_cleared(tmp_path: Path) -> None:
    state_file = tmp_path / "degraded_organs.json"
    state_file.write_text(
        json.dumps(
            {
                "degraded_organs": {
                    "organ_json": {
                        "module_path": "json",
                        "exception_type": "ImportError",
                        "exception_message": "stale transient failure",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = reconcile_degraded_organs(state_file)

    assert report.persisted is True
    assert report.total_checked == 1
    assert report.healed_count == 1
    assert report.still_degraded_count == 0
    result = report.results[0]
    assert result.organ_id == "organ_json"
    assert result.module_path == "json"
    assert result.status == "healed"
    assert result.cleared is True
    assert result.previous_error == "stale transient failure"
    assert result.exception_type is None
    assert result.exception_message is None

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted["degraded_organs"] == {}


def test_broken_module_remains_with_fresh_diagnostics(tmp_path: Path) -> None:
    state_file = tmp_path / "degraded_organs.json"
    state_file.write_text(
        json.dumps(
            {
                "degraded_organs": {
                    "organ_missing": {
                        "module_path": BROKEN_MODULE,
                        "exception_type": "OldError",
                        "exception_message": "old message",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = reconcile_degraded_organs(state_file)

    assert report.persisted is True
    assert report.total_checked == 1
    assert report.healed_count == 0
    assert report.still_degraded_count == 1
    result = report.results[0]
    assert result.organ_id == "organ_missing"
    assert result.module_path == BROKEN_MODULE
    assert result.status == "still_degraded"
    assert result.cleared is False
    assert result.previous_error == "old message"
    assert result.exception_type in {"ModuleNotFoundError", "ImportError"}
    assert result.exception_message is not None
    assert "nonexistent_pkg_bj1_probe" in result.exception_message

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    entry = persisted["degraded_organs"]["organ_missing"]
    assert entry["exception_type"] == result.exception_type
    assert entry["exception_message"] == result.exception_message
    assert entry["last_probed_utc"] == report.checked_utc


def test_mixed_dict_state_heals_only_stale_entry_and_keeps_broken(tmp_path: Path) -> None:
    state_file = tmp_path / "degraded_organs.json"
    state_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "degraded_organs": {
                    "organ_math": {"module_path": "math", "error": "transient"},
                    "organ_broken": {"module_path": BROKEN_MODULE, "error": "still missing"},
                },
            }
        ),
        encoding="utf-8",
    )

    report = reconcile_degraded_organs(state_file)

    assert report.persisted is True
    assert report.total_checked == 2
    assert report.healed_count == 1
    assert report.still_degraded_count == 1

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == 1
    assert "organ_math" not in persisted["degraded_organs"]
    assert "organ_broken" in persisted["degraded_organs"]
    assert persisted["degraded_organs"]["organ_broken"]["last_probed_utc"] == report.checked_utc


def test_dry_run_reports_healing_without_mutating_file(tmp_path: Path) -> None:
    state_file = tmp_path / "degraded_organs.json"
    original_text = json.dumps(
        {
            "degraded_organs": {
                "organ_json": {"module_path": "json", "error": "stale"},
                "organ_broken": {"module_path": BROKEN_MODULE, "error": "broken"},
            }
        },
        indent=2,
    )
    state_file.write_text(original_text, encoding="utf-8")

    report = reconcile_degraded_organs(state_file, dry_run=True)

    assert report.persisted is False
    assert report.total_checked == 2
    assert report.healed_count == 1
    assert report.still_degraded_count == 1
    assert state_file.read_text(encoding="utf-8") == original_text


def test_list_format_degraded_organs_entries_are_reconciled(tmp_path: Path) -> None:
    state_file = tmp_path / "degraded_organs.json"
    state_file.write_text(
        json.dumps(
            {
                "degraded_organs": [
                    "json",
                    {"organ_id": "organ_broken", "module_path": BROKEN_MODULE, "error": "missing"},
                    {"organ_id": "organ_math", "module_path": "math"},
                ]
            }
        ),
        encoding="utf-8",
    )

    report = reconcile_degraded_organs(state_file)

    assert report.persisted is True
    assert report.total_checked == 3
    assert report.healed_count == 2
    assert report.still_degraded_count == 1

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    remaining = persisted["degraded_organs"]
    assert isinstance(remaining, list)
    assert len(remaining) == 1
    assert remaining[0]["organ_id"] == "organ_broken"
    assert remaining[0]["module_path"] == BROKEN_MODULE
    assert remaining[0]["last_probed_utc"] == report.checked_utc
    assert remaining[0]["exception_type"] in {"ModuleNotFoundError", "ImportError"}


def test_capability_radar_reconcile_degraded_organs_state_end_to_end(tmp_path: Path) -> None:
    radar_path = tmp_path / "radar.jsonl"
    state_file = radar_path.parent / "degraded_organs.json"
    state_file.write_text(
        json.dumps(
            {
                "degraded_organs": {
                    "organ_json": {"module_path": "json", "error": "old"},
                    "organ_broken": {"module_path": BROKEN_MODULE, "error": "still broken"},
                }
            }
        ),
        encoding="utf-8",
    )

    radar = CapabilityRadar(radar_path=radar_path)
    report = radar.reconcile_degraded_organs_state()

    assert isinstance(report, DegradedOrganReconcileReport)
    assert report.persisted is True
    assert report.total_checked == 2
    assert report.healed_count == 1
    assert report.still_degraded_count == 1

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert "organ_stale" not in persisted["degraded_organs"]
    assert "organ_broken" in persisted["degraded_organs"]
    assert persisted["degraded_organs"]["organ_broken"]["last_probed_utc"] == report.checked_utc
