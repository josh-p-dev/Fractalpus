"""Behavioral tests for unified organ / organ_id / capability_id schema (#9661)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.octopus_ledger.emitter import (
    LEDGER_FILENAME,
    emit_organ_event,
    read_ledger_events,
    record_organ_activation,
    summarize_ledger,
)


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.writelines(json.dumps(row) + "\n" for row in rows)


def test_emit_and_record_write_all_three_keys(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    rec1 = emit_organ_event("fractalpus.test.emit", "invoked", ops_dir=ops_dir)
    assert rec1 is not None
    assert rec1["organ"] == "fractalpus.test.emit"
    assert rec1["organ_id"] == "fractalpus.test.emit"
    assert rec1["capability_id"] == "fractalpus.test.emit"

    rec2 = record_organ_activation("fractalpus.test.record", ops_dir=ops_dir)
    assert rec2 is not None
    assert rec2["organ"] == "fractalpus.test.record"
    assert rec2["organ_id"] == "fractalpus.test.record"
    assert rec2["capability_id"] == "fractalpus.test.record"

    ledger_path = ops_dir / LEDGER_FILENAME
    raw_rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(raw_rows) == 2
    for row in raw_rows:
        assert row["organ"] == row["organ_id"] == row["capability_id"]


def test_read_ledger_events_normalizes_mixed_legacy_rows(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / LEDGER_FILENAME
    rows = [
        {"organ": "legacy.organ_only", "event_type": "invoked"},
        {"capability_id": "legacy.cap_only", "event_type": "invoked"},
        {"organ_id": "legacy.organ_id_only", "event_type": "invoked"},
        {"organ": "real.organ", "capability_id": "unknown", "event_type": "invoked"},
        {"organ": "dual.organ", "capability_id": "dual.cap", "event_type": "invoked"},
        {"organ": "unknown", "organ_id": "UNKNOWN", "capability_id": "  ", "event_type": "invoked"},
    ]
    _write_jsonl(ledger_path, rows)

    events = read_ledger_events(ledger_path=ledger_path)
    assert len(events) == len(rows)

    assert events[0]["organ"] == "legacy.organ_only"
    assert events[0]["organ_id"] == "legacy.organ_only"
    assert events[0]["capability_id"] == "legacy.organ_only"

    assert events[1]["organ"] == "legacy.cap_only"
    assert events[1]["organ_id"] == "legacy.cap_only"
    assert events[1]["capability_id"] == "legacy.cap_only"

    assert events[2]["organ"] == "legacy.organ_id_only"
    assert events[2]["organ_id"] == "legacy.organ_id_only"
    assert events[2]["capability_id"] == "legacy.organ_id_only"

    assert events[3]["organ"] == "real.organ"
    assert events[3]["organ_id"] == "real.organ"
    assert events[3]["capability_id"] == "real.organ"

    assert events[4]["organ"] == "dual.cap"
    assert events[4]["organ_id"] == "dual.cap"
    assert events[4]["capability_id"] == "dual.cap"

    assert events[5]["organ"] == "unknown"
    assert events[5]["organ_id"] == "unknown"
    assert events[5]["capability_id"] == "unknown"


def test_summarize_ledger_zero_silent_unknown_drops(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / LEDGER_FILENAME
    _write_jsonl(
        ledger_path,
        [
            {"organ": "legacy.organ_only", "event_type": "invoked"},
            {"capability_id": "legacy.cap_only", "event_type": "invoked"},
            {"organ_id": "legacy.organ_id_only", "event_type": "invoked"},
            {"organ": "real.organ", "capability_id": "unknown", "event_type": "invoked"},
        ],
    )

    summary = summarize_ledger(ledger_path=ledger_path)
    assert summary["total_events"] == 4
    assert "unknown" not in summary["by_organ"]
    expected_organs = {
        "legacy.organ_only",
        "legacy.cap_only",
        "legacy.organ_id_only",
        "real.organ",
    }
    assert expected_organs.issubset(summary["by_organ"])
    assert "unknown" not in summary["by_organ"]


def test_summarize_ledger_filters_legacy_organ_only_rows(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / LEDGER_FILENAME
    _write_jsonl(
        ledger_path,
        [
            {"organ": "target.organ", "event_type": "invoked"},
            {"organ": "other.organ", "event_type": "invoked"},
        ],
    )

    summary = summarize_ledger(ledger_path=ledger_path, organ_id="target.organ")
    assert summary["total_events"] == 1
    assert "target.organ" in summary["by_organ"]
    assert "other.organ" not in summary["by_organ"]
    assert "unknown" not in summary["by_organ"]
