"""Behavioral tests for SING-42A degraded organ healer & phantom-completion shield.

Verifies end-to-end integration of ``detect_phantom_completions`` inside
``reconcile_degraded_organs`` using real temporary ``.ops/`` state and receipt
files on disk (fail-closed quarantine, zero false-positive healing blocks).
"""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.epistemic.degraded_organ_healer import (
    DegradedOrganReconcileReport,
    reconcile_degraded_organs,
)
from fractalpus.epistemic.phantom_completion_detector import (
    PhantomCompletionFinding,
    detect_phantom_completions_from_bundle,
)

BROKEN_MODULE = "nonexistent_pkg_sing42a_probe.missing_mod"


def _write_json(path: Path, payload: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def test_zero_diff_done_receipt_quarantined_as_degraded_phantom(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    receipt_file = _write_json(
        ops_dir / "receipts" / "phantom_zero.json",
        {
            "done_receipt": {"status": "done", "files_changed": []},
            "diff_stats": {"modified_lines": 0, "files_changed": []},
            "test_receipt": {"exit_code": 0, "passed": 3, "skipped": 0},
        },
    )
    state_file = _write_json(
        ops_dir / "degraded_organs.json",
        {
            "degraded_organs": {
                "organ_phantom_zero": {
                    "module_path": "json",
                    "error": "previous transient failure",
                    "receipt_path": str(receipt_file.relative_to(ops_dir)),
                }
            }
        },
    )

    report = reconcile_degraded_organs(state_file)

    assert isinstance(report, DegradedOrganReconcileReport)
    assert report.persisted is True
    assert report.total_checked == 1
    assert report.healed_count == 0
    assert report.still_degraded_count == 1
    assert report.phantom_degraded_count == 1

    result = report.results[0]
    assert result.organ_id == "organ_phantom_zero"
    assert result.status == "degraded_phantom"
    assert result.cleared is False
    assert result.exception_type == "PhantomCompletionDetected"
    assert result.receipt_source == str(receipt_file)
    assert any(
        isinstance(f, PhantomCompletionFinding) and f.kind == "zero_diff_claim"
        for f in result.phantom_findings
    )
    assert len(result.recovery_steps) >= 2
    assert any("quarantined" in step.lower() for step in result.recovery_steps)

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    entry = persisted["degraded_organs"]["organ_phantom_zero"]
    assert entry["status"] == "degraded_phantom"
    assert entry["quarantined"] is True
    assert entry["phantom_findings"][0]["kind"] == "zero_diff_claim"
    assert entry["recovery_steps"] == list(result.recovery_steps)


def test_skipped_only_inline_receipt_never_marked_healthy(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    state_file = _write_json(
        ops_dir / "degraded_organs.json",
        {
            "degraded_organs": {
                "organ_skipped": {
                    "module_path": "math",
                    "done_receipt": {"status": "completed", "files_changed": ["src/a.py"]},
                    "diff_stats": {"modified_lines": 18, "files_changed": ["src/a.py"]},
                    "test_receipt": {"exit_code": 0, "passed": 0, "skipped": 7},
                }
            }
        },
    )

    report = reconcile_degraded_organs(state_file)

    assert report.healed_count == 0
    assert report.still_degraded_count == 1
    assert report.phantom_degraded_count == 1
    result = report.results[0]
    assert result.status == "degraded_phantom"
    assert result.cleared is False
    assert {f.kind for f in result.phantom_findings} == {"skipped_only_verification"}
    assert "zero tests actually executed" in result.phantom_findings[0].evidence

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert "organ_skipped" in persisted["degraded_organs"]


def test_convention_receipt_discovery_catches_diff_mismatch(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    convention_receipt = _write_json(
        ops_dir / "receipts" / "organ_mismatch.json",
        {
            "status": "done",
            "files_changed": ["fractalpus/a.py", "fractalpus/ghost.py"],
            "diff_stats": {"modified_lines": 10, "files_changed": ["fractalpus/a.py"]},
            "test_receipt": {"exit_code": 0, "passed": 4, "skipped": 0},
        },
    )
    state_file = _write_json(
        ops_dir / "degraded_organs.json",
        {
            "degraded_organs": {
                "organ_mismatch": {"module_path": "json", "error": "stale"}
            }
        },
    )

    report = reconcile_degraded_organs(state_file)

    assert report.phantom_degraded_count == 1
    result = report.results[0]
    assert result.status == "degraded_phantom"
    assert result.cleared is False
    assert result.receipt_source == str(convention_receipt)
    mismatch_findings = [
        f for f in result.phantom_findings if f.kind == "claimed_vs_actual_diff_mismatch"
    ]
    assert len(mismatch_findings) == 1
    assert "fractalpus/ghost.py" in mismatch_findings[0].evidence


def test_corrupt_explicit_receipt_fails_closed(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    corrupt_file = ops_dir / "receipts" / "broken.json"
    corrupt_file.parent.mkdir(parents=True, exist_ok=True)
    corrupt_file.write_text("{not valid json", encoding="utf-8")

    state_file = _write_json(
        ops_dir / "degraded_organs.json",
        {
            "degraded_organs": {
                "organ_corrupt": {
                    "module_path": "json",
                    "receipt_path": "receipts/broken.json",
                }
            }
        },
    )

    report = reconcile_degraded_organs(state_file)

    assert report.healed_count == 0
    assert report.still_degraded_count == 1
    assert report.phantom_degraded_count == 1
    result = report.results[0]
    assert result.status == "degraded_phantom"
    assert result.cleared is False
    assert result.phantom_findings[0].kind == "unverifiable_receipt"
    assert str(corrupt_file) in result.phantom_findings[0].evidence


def test_healthy_organ_with_verifiable_receipt_heals_cleanly(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    receipt_file = _write_json(
        ops_dir / "receipts" / "organ_healthy.json",
        {
            "done_receipt": {"status": "done", "files_changed": ["fractalpus/ok.py"]},
            "diff_stats": {"modified_lines": 22, "files_changed": ["fractalpus/ok.py"]},
            "test_receipt": {"exit_code": 0, "passed": 5, "skipped": 0},
        },
    )
    state_file = _write_json(
        ops_dir / "degraded_organs.json",
        {
            "degraded_organs": {
                "organ_healthy": {
                    "module_path": "json",
                    "error": "transient blip",
                    "receipt_path": str(receipt_file.relative_to(ops_dir)),
                }
            }
        },
    )

    report = reconcile_degraded_organs(state_file)

    assert report.persisted is True
    assert report.total_checked == 1
    assert report.healed_count == 1
    assert report.still_degraded_count == 0
    assert report.phantom_degraded_count == 0

    result = report.results[0]
    assert result.status == "healed"
    assert result.cleared is True
    assert result.phantom_findings == ()
    assert result.recovery_steps == ()
    assert result.receipt_source == str(receipt_file)

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted["degraded_organs"] == {}


def test_mixed_list_state_reconciles_each_organ_accurately(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "receipts" / "healthy_list_organ.json",
        {
            "done_receipt": {"status": "completed", "files_changed": ["src/h.py"]},
            "diff_stats": {"insertions": 8, "deletions": 2, "files_changed": ["src/h.py"]},
            "test_receipt": {"exit_code": 0, "passed": 2, "skipped": 0},
        },
    )
    _write_json(
        ops_dir / "receipts" / "phantom_list_organ.json",
        {
            "done_receipt": {"status": "done", "files_changed": []},
            "diff_stats": {"modified_lines": 0, "files_changed": []},
            "test_receipt": {"exit_code": 0, "passed": 0, "skipped": 1},
        },
    )
    state_file = _write_json(
        ops_dir / "degraded_organs.json",
        {
            "degraded_organs": [
                {"organ_id": "healthy_list_organ", "module_path": "json"},
                {"organ_id": "phantom_list_organ", "module_path": "math"},
                {"organ_id": "broken_list_organ", "module_path": BROKEN_MODULE},
                "collections",
            ]
        },
    )

    report = reconcile_degraded_organs(state_file)

    assert report.total_checked == 4
    assert report.healed_count == 2
    assert report.still_degraded_count == 2
    assert report.phantom_degraded_count == 1

    by_id = {r.organ_id: r for r in report.results}
    assert by_id["healthy_list_organ"].status == "healed"
    assert by_id["collections"].status == "healed"
    assert by_id["phantom_list_organ"].status == "degraded_phantom"
    assert by_id["broken_list_organ"].status == "still_degraded"
    assert {f.kind for f in by_id["phantom_list_organ"].phantom_findings} == {
        "zero_diff_claim",
        "skipped_only_verification",
    }

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    remaining_ids = {item["organ_id"] for item in persisted["degraded_organs"]}
    assert remaining_ids == {"phantom_list_organ", "broken_list_organ"}


def test_organ_receipts_kwarg_and_dry_run_serialization(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    state_file = _write_json(
        ops_dir / "degraded_organs.json",
        {
            "degraded_organs": {
                "organ_arg": {"module_path": "json", "error": "stale"},
            }
        },
    )
    original_text = state_file.read_text(encoding="utf-8")

    report = reconcile_degraded_organs(
        state_file,
        dry_run=True,
        organ_receipts={
            "organ_arg": {
                "done_receipt": {"status": "done", "files_changed": ["a.py"]},
                "diff_stats": {"modified_lines": 0, "files_changed": []},
                "test_receipt": {"exit_code": 0, "passed": 1, "skipped": 0},
            }
        },
    )

    assert report.persisted is False
    assert state_file.read_text(encoding="utf-8") == original_text
    assert report.phantom_degraded_count == 1

    payload = report.to_dict()
    assert payload["phantom_degraded_count"] == 1
    assert payload["results"][0]["status"] == "degraded_phantom"
    assert payload["results"][0]["receipt_source"] == "organ_receipts:organ_arg"
    assert len(payload["results"][0]["phantom_findings"]) == 2
    assert len(payload["results"][0]["recovery_steps"]) >= 2


def test_bundle_helper_supports_wrapped_and_flat_payloads() -> None:
    wrapped_findings = detect_phantom_completions_from_bundle(
        {
            "done_receipt": {"status": "done", "files_changed": ["x.py"]},
            "diff_stats": {"modified_lines": 5, "files_changed": ["x.py"]},
            "test_receipt": {"exit_code": 0, "passed": 1, "skipped": 0},
        }
    )
    assert wrapped_findings == []

    flat_findings = detect_phantom_completions_from_bundle(
        {
            "status": "completed",
            "files_changed": ["missing.py"],
            "diff_stats": {"modified_lines": 0, "files_changed": []},
            "test_receipt": {"exit_code": 0, "passed": 0, "skipped": 3},
        }
    )
    assert {f.kind for f in flat_findings} == {
        "zero_diff_claim",
        "skipped_only_verification",
        "claimed_vs_actual_diff_mismatch",
    }
