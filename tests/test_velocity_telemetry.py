"""Unit tests for scripts/velocity_telemetry.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import velocity_telemetry as vt  # noqa: E402


def test_empty_and_no_duration_inputs() -> None:
    empty = vt.summarize_records([])
    assert empty["total_records"] == 0
    assert empty["merge_count"] == 0
    assert empty["pass_count"] == 0
    assert empty["fail_count"] == 0
    assert empty["unknown_count"] == 0
    assert empty["pass_rate"] == 0.0
    assert empty["fail_rate"] == 0.0
    assert empty["ci_duration_median_s"] is None
    assert empty["ci_duration_p90_s"] is None
    assert empty["gear_shift"] == "hold"

    no_duration = vt.summarize_records([{"status": "unknown"}])
    assert no_duration["total_records"] == 1
    assert no_duration["unknown_count"] == 1
    assert no_duration["pass_rate"] == 0.0
    assert no_duration["fail_rate"] == 0.0
    assert no_duration["ci_duration_median_s"] is None
    assert no_duration["ci_duration_p90_s"] is None
    assert no_duration["gear_shift"] == "hold"


def test_mixed_records_and_ms_conversion() -> None:
    records = [
        {"ci_status": "pass", "merged": True, "ci_duration_s": 100.0},
        {"conclusion": "success", "merged_at": "2026-12-21T00:00:00Z", "ci_duration_ms": 200000},
        {"status": "failed", "merged": False, "duration_ms": 300000},
        {"status": "merged", "duration_seconds": 400.0},
    ]
    summary = vt.summarize_records(records)
    assert summary["total_records"] == 4
    assert summary["merge_count"] == 3
    assert summary["pass_count"] == 2
    assert summary["fail_count"] == 1
    assert summary["unknown_count"] == 1
    assert summary["pass_rate"] == round(2 / 3, 4)
    assert summary["fail_rate"] == round(1 / 3, 4)
    assert summary["ci_duration_median_s"] == 250.0
    assert summary["ci_duration_p90_s"] == 370.0


def test_gear_shift_decisions() -> None:
    hold_records = [
        {"ci_status": "pass", "merged": True, "ci_duration_s": 120.0}
        for _ in range(3)
    ]
    assert vt.summarize_records(hold_records)["gear_shift"] == "hold"

    scale_up_records = [
        {"ci_status": "pass", "merged": True, "ci_duration_s": 120.0}
        for _ in range(5)
    ]
    assert vt.summarize_records(scale_up_records)["gear_shift"] == "scale_up"

    low_pass_records = [
        {"ci_status": "pass", "merged": True, "ci_duration_s": 60.0},
        {"ci_status": "fail", "merged": False, "ci_duration_s": 60.0},
    ]
    assert vt.summarize_records(low_pass_records)["gear_shift"] == "scale_down"

    high_p90_records = [
        {"ci_status": "pass", "merged": True, "ci_duration_s": 700.0}
        for _ in range(5)
    ]
    assert vt.summarize_records(high_p90_records)["gear_shift"] == "scale_down"


def test_input_formats(tmp_path: Path) -> None:
    rec_a = {"ci_status": "pass", "merged": True, "ci_duration_s": 50.0}
    rec_b = {"ci_status": "fail", "merged": False, "ci_duration_s": 150.0}

    list_file = tmp_path / "list.json"
    list_file.write_text(json.dumps([rec_a, rec_b]), encoding="utf-8")
    assert len(vt.load_records([str(list_file)])) == 2

    receipts_file = tmp_path / "receipts.json"
    receipts_file.write_text(json.dumps({"receipts": [rec_a, rec_b]}), encoding="utf-8")
    assert len(vt.load_records([str(receipts_file)])) == 2

    records_file = tmp_path / "records.json"
    records_file.write_text(json.dumps({"records": [rec_a, rec_b]}), encoding="utf-8")
    assert len(vt.load_records([str(records_file)])) == 2

    single_file = tmp_path / "single.json"
    single_file.write_text(json.dumps(rec_a), encoding="utf-8")
    loaded_single = vt.load_records([str(single_file)])
    assert len(loaded_single) == 1
    assert loaded_single[0]["ci_status"] == "pass"

    jsonl_file = tmp_path / "events.jsonl"
    jsonl_file.write_text(
        f"{json.dumps(rec_a)}\n\n{json.dumps(rec_b)}\n",
        encoding="utf-8",
    )
    assert len(vt.load_records([str(jsonl_file)])) == 2


def test_cli_formats_output_and_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_file = tmp_path / "data.json"
    data_file.write_text(
        json.dumps([{"ci_status": "pass", "merged": True, "ci_duration_s": 90.0}]),
        encoding="utf-8",
    )

    rc = vt.main([str(data_file), "--format", "text"])
    assert rc == 0
    out_text = capsys.readouterr().out
    assert "| Metric | Value |" in out_text
    assert "| gear_shift | hold |" in out_text

    rc = vt.main([str(data_file), "--format", "json", "--pretty"])
    assert rc == 0
    out_json = capsys.readouterr().out
    assert "\n  \"total_records\": 1," in out_json
    parsed = json.loads(out_json)
    assert parsed["total_records"] == 1

    out_path = tmp_path / "nested" / "summary.json"
    rc = vt.main([str(data_file), "--format", "json", "--output", str(out_path)])
    assert rc == 0
    assert json.loads(out_path.read_text(encoding="utf-8"))["ci_duration_median_s"] == 90.0

    rc = vt.main([str(tmp_path / "missing.json")])
    assert rc != 0
    capsys.readouterr()

    invalid_file = tmp_path / "invalid.json"
    invalid_file.write_text("{not-json", encoding="utf-8")
    rc = vt.main([str(invalid_file)])
    assert rc != 0
    capsys.readouterr()

    rc = vt.main([])
    assert rc != 0
