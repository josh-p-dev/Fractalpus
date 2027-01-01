"""Behavioral tests for DK-2 (#8570): post-upgrade degraded-organ alarm reconciler."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.vitals import DegradedOrganReconcileResult, reconcile_degraded_organs
from fractalpus.vitals.degraded_organ_reconciler import RESOLUTION_REASON_IMPORTABLE
from hooks.pre_invocation_cells.loud_organ_alarm import check_degraded_organs_alarm


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_jsonl(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def test_missing_or_empty_log_returns_zero_counts(tmp_path: Path) -> None:
    missing_result = reconcile_degraded_organs(tmp_path)
    assert isinstance(missing_result, DegradedOrganReconcileResult)
    assert missing_result.resolved_count == 0
    assert missing_result.remaining_count == 0
    assert missing_result.resolved_modules == []
    assert missing_result.dry_run is False

    log_path = tmp_path / "degraded_organs.jsonl"
    log_path.write_text("\n   \n", encoding="utf-8")
    empty_result = reconcile_degraded_organs(tmp_path)
    assert empty_result.resolved_count == 0
    assert empty_result.remaining_count == 0
    assert empty_result.resolved_modules == []


def test_archives_importable_modules_with_receipts_and_is_idempotent(tmp_path: Path) -> None:
    ts = _now_utc_iso()
    single_quoted = json.dumps(
        {
            "organ": "hook_a",
            "utc": ts,
            "error": "ModuleNotFoundError: No module named 'fractalpus._paths'",
            "extra": "keep-me",
        }
    )
    double_quoted = json.dumps(
        {
            "organ": "hook_b",
            "utc": ts,
            "message": 'ImportError: No module named "fractalpus._paths"',
        }
    )
    log_path = tmp_path / "degraded_organs.jsonl"
    resolved_path = tmp_path / "degraded_organs.resolved.jsonl"
    _write_jsonl(log_path, [single_quoted, double_quoted])

    result = reconcile_degraded_organs(tmp_path)
    assert result.resolved_count == 2
    assert result.remaining_count == 0
    assert result.resolved_modules == ["fractalpus._paths"]
    assert result.to_dict()["resolved_count"] == 2
    assert result.to_dict()["remaining_count"] == 0
    assert result.to_dict()["resolved_modules"] == ["fractalpus._paths"]

    archived_rows = [
        json.loads(line)
        for line in resolved_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(archived_rows) == 2
    for row in archived_rows:
        assert row["resolved_module"] == "fractalpus._paths"
        assert row["resolution_reason"] == RESOLUTION_REASON_IMPORTABLE
        assert isinstance(row["resolved_at_utc"], str) and row["resolved_at_utc"].endswith("Z")
    assert archived_rows[0]["extra"] == "keep-me"
    assert archived_rows[1]["organ"] == "hook_b"
    assert log_path.read_text(encoding="utf-8") == ""

    # Second run is strictly idempotent.
    second = reconcile_degraded_organs(tmp_path)
    assert second.resolved_count == 0
    assert second.remaining_count == 0
    assert second.resolved_modules == []


def test_preserves_missing_module_row(tmp_path: Path) -> None:
    missing_line = json.dumps(
        {
            "organ": "missing_organ",
            "utc": _now_utc_iso(),
            "error": "ModuleNotFoundError: No module named 'fractalpus._nonexistent_xyz'",
        }
    )
    log_path = tmp_path / "degraded_organs.jsonl"
    _write_jsonl(log_path, [missing_line])

    result = reconcile_degraded_organs(tmp_path)
    assert result.resolved_count == 0
    assert result.remaining_count == 1
    assert result.resolved_modules == []
    assert log_path.read_text(encoding="utf-8").splitlines() == [missing_line]
    assert not (tmp_path / "degraded_organs.resolved.jsonl").exists()


def test_preserves_non_import_and_malformed_lines_verbatim(tmp_path: Path) -> None:
    non_import_line = json.dumps(
        {
            "organ": "net_organ",
            "utc": _now_utc_iso(),
            "error": "TimeoutError: socket closed",
        }
    )
    malformed_line = "{not valid json at all"
    non_dict_line = "[1, 2, 3]"
    resolved_line = json.dumps(
        {
            "organ": "stale_organ",
            "utc": _now_utc_iso(),
            "reason": "No module named 'fractalpus._paths'",
        }
    )
    log_path = tmp_path / "degraded_organs.jsonl"
    _write_jsonl(log_path, [non_import_line, malformed_line, non_dict_line, resolved_line])

    result = reconcile_degraded_organs(tmp_path)
    assert result.resolved_count == 1
    assert result.remaining_count == 3
    assert result.resolved_modules == ["fractalpus._paths"]

    remaining = log_path.read_text(encoding="utf-8").splitlines()
    assert remaining == [non_import_line, malformed_line, non_dict_line]


def test_dry_run_does_not_modify_files(tmp_path: Path) -> None:
    line = json.dumps(
        {
            "organ": "stale_organ",
            "utc": _now_utc_iso(),
            "error": "ModuleNotFoundError: No module named 'fractalpus._paths'",
        }
    )
    log_path = tmp_path / "degraded_organs.jsonl"
    resolved_path = tmp_path / "degraded_organs.resolved.jsonl"
    _write_jsonl(log_path, [line])
    before = log_path.read_text(encoding="utf-8")

    result = reconcile_degraded_organs(tmp_path, dry_run=True)
    assert result.dry_run is True
    assert result.resolved_count == 1
    assert result.remaining_count == 0
    assert result.resolved_modules == ["fractalpus._paths"]
    assert log_path.read_text(encoding="utf-8") == before
    assert not resolved_path.exists()


def test_loud_organ_alarm_clears_stale_rows_and_keeps_real_offenders(tmp_path: Path) -> None:
    ts = _now_utc_iso()
    stale_lines = [
        json.dumps(
            {
                "organ": "stale_hook",
                "utc": ts,
                "error": "ModuleNotFoundError: No module named 'fractalpus._paths'",
            }
        )
        for _ in range(3)
    ]
    log_path = tmp_path / "degraded_organs.jsonl"
    _write_jsonl(log_path, stale_lines)

    assert check_degraded_organs_alarm(tmp_path, threshold=3) is None
    assert log_path.read_text(encoding="utf-8") == ""
    assert (tmp_path / "degraded_organs.resolved.jsonl").is_file()

    # Now combine stale resolved rows with a genuinely broken organ meeting threshold.
    real_lines = [
        json.dumps(
            {
                "organ": "real_broken",
                "utc": ts,
                "error": "ModuleNotFoundError: No module named 'fractalpus._nonexistent_xyz'",
            }
        )
        for _ in range(3)
    ]
    _write_jsonl(log_path, stale_lines + real_lines)

    alarm = check_degraded_organs_alarm(tmp_path, threshold=3)
    assert alarm is not None
    assert "[LOUD_ORGAN_ALARM]" in alarm
    assert "real_broken=3" in alarm
    assert "stale_hook" not in alarm
