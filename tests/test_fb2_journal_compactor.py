"""Tests for FB-2 (#8903): cross-OS lock contention telemetry and atomic JSONL compactor."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.autopilot.disk_worktree_watchdog import (
    DiskWorktreeWatchdog,
    get_lock_contention_summary,
    reset_lock_contention_samples,
    worktree_claim_lock,
)
from fractalpus.autopilot.journal_compactor import (
    LockContentionSample,
    compact_jsonl_journal,
    summarize_lock_contention,
)


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_compact_missing_and_empty_journal(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.jsonl"
    receipt_missing = compact_jsonl_journal(missing, entity_key="id")
    assert receipt_missing.compacted is False
    assert receipt_missing.records_in == 0
    assert receipt_missing.records_out == 0
    assert receipt_missing.bytes_before == 0
    assert receipt_missing.bytes_after == 0
    assert receipt_missing.bytes_reclaimed == 0

    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    receipt_empty = compact_jsonl_journal(empty, entity_key="id")
    assert receipt_empty.compacted is False
    assert receipt_empty.records_in == 0
    assert receipt_empty.bytes_reclaimed == 0


def test_compact_dedup_by_entity_key_preserves_latest_and_bytes(tmp_path: Path) -> None:
    journal = tmp_path / "events.jsonl"
    lines = [
        json.dumps({"id": "a", "state": "open", "pad": "x" * 20}),
        json.dumps({"id": "b", "state": "open", "pad": "y" * 20}),
        json.dumps({"id": "a", "state": "closed", "version": 2}),
        json.dumps({"id": "b", "state": "merged", "version": 3}),
    ]
    journal.write_text("\n".join(lines) + "\n", encoding="utf-8")
    bytes_before = journal.stat().st_size

    receipt = compact_jsonl_journal(journal, entity_key="id")
    bytes_after = journal.stat().st_size

    assert receipt.compacted is True
    assert receipt.records_in == 4
    assert receipt.records_out == 2
    assert receipt.duplicates_removed == 2
    assert receipt.malformed_lines_skipped == 0
    assert receipt.bytes_before == bytes_before
    assert receipt.bytes_after == bytes_after
    assert receipt.bytes_reclaimed == bytes_before - bytes_after
    assert receipt.bytes_reclaimed > 0

    records = _read_jsonl(journal)
    assert records == [
        {"id": "a", "state": "closed", "version": 2},
        {"id": "b", "state": "merged", "version": 3},
    ]


def test_compact_tail_window_and_validation(tmp_path: Path) -> None:
    journal = tmp_path / "tail.jsonl"
    journal.write_text(
        "\n".join(json.dumps({"id": f"e{i}", "seq": i}) for i in range(5)) + "\n",
        encoding="utf-8",
    )

    receipt = compact_jsonl_journal(journal, tail_window=2)
    assert receipt.compacted is True
    assert receipt.records_in == 5
    assert receipt.records_out == 2
    assert _read_jsonl(journal) == [{"id": "e3", "seq": 3}, {"id": "e4", "seq": 4}]

    with pytest.raises(ValueError, match="tail_window"):
        compact_jsonl_journal(journal, tail_window=-1)


def test_compact_skips_and_quarantines_malformed_lines(tmp_path: Path) -> None:
    journal = tmp_path / "corrupt.jsonl"
    quarantine = tmp_path / "quarantine.jsonl"
    raw = (
        '{"id":"1","ok":true}\n'
        '{not-valid-json\n'
        '   \n'
        '{"id":"1","ok":false,"rev":2}\n'
        'truncated{"id":\n'
    )
    journal.write_text(raw, encoding="utf-8")

    receipt = compact_jsonl_journal(
        journal,
        entity_key="id",
        quarantine_path=quarantine,
    )
    assert receipt.compacted is True
    assert receipt.records_in == 2
    assert receipt.records_out == 1
    assert receipt.duplicates_removed == 1
    assert receipt.malformed_lines_skipped == 2
    assert _read_jsonl(journal) == [{"id": "1", "ok": False, "rev": 2}]
    assert quarantine.read_text(encoding="utf-8").splitlines() == [
        "{not-valid-json",
        'truncated{"id":',
    ]


def test_compact_atomic_write_failure_leaves_target_untouched(tmp_path: Path) -> None:
    journal = tmp_path / "safe.jsonl"
    original = '{"id":"a","v":1}\n{"id":"a","v":2}\n'
    journal.write_text(original, encoding="utf-8")

    with (
        patch(
            "fractalpus.autopilot.journal_compactor.atomic_write_text",
            side_effect=OSError("simulated disk error"),
        ),
        pytest.raises(OSError, match="simulated disk error"),
    ):
        compact_jsonl_journal(journal, entity_key="id")

    assert journal.read_text(encoding="utf-8") == original


def test_compact_dry_run_does_not_modify_file(tmp_path: Path) -> None:
    journal = tmp_path / "dry.jsonl"
    original = '{"id":"a","v":1}\n{"id":"a","v":2}\n'
    journal.write_text(original, encoding="utf-8")

    receipt = compact_jsonl_journal(journal, entity_key="id", dry_run=True)
    assert receipt.compacted is False
    assert receipt.duplicates_removed == 1
    assert receipt.records_in == 2
    assert receipt.records_out == 1
    assert journal.read_text(encoding="utf-8") == original


def test_summarize_lock_contention_edge_cases_and_stats() -> None:
    empty = summarize_lock_contention([])
    assert empty["count"] == 0
    assert empty["timeout_count"] == 0
    assert empty["max_wait_ms"] == 0.0
    assert empty["mean_wait_ms"] == 0.0
    assert empty["p95_wait_ms"] == 0.0

    single = summarize_lock_contention(
        [
            LockContentionSample(
                lock_name="wt.lock",
                wait_ms=12.5,
                acquired=False,
                timed_out=True,
                platform="windows",
            )
        ]
    )
    assert single["count"] == 1
    assert single["acquired_count"] == 0
    assert single["timeout_count"] == 1
    assert single["max_wait_ms"] == 12.5
    assert single["mean_wait_ms"] == 12.5
    assert single["p95_wait_ms"] == 12.5
    assert single["platforms"] == {"windows": 1}

    samples = [
        LockContentionSample(
            lock_name="wt.lock",
            wait_ms=float(i),
            acquired=(i % 10 != 0),
            timed_out=(i % 10 == 0),
            platform="linux" if i % 2 == 0 else "windows",
        )
        for i in range(1, 21)
    ]
    summary = summarize_lock_contention(samples)
    assert summary["count"] == 20
    assert summary["timeout_count"] == 2
    assert summary["acquired_count"] == 18
    assert summary["max_wait_ms"] == 20.0
    assert summary["mean_wait_ms"] == 10.5
    assert summary["p95_wait_ms"] == 19.0
    assert summary["platforms"] == {"linux": 10, "windows": 10}


def test_watchdog_wiring_records_lock_samples_and_compacts_journal(tmp_path: Path) -> None:
    reset_lock_contention_samples()
    with worktree_claim_lock(tmp_path, timeout_seconds=2.0):
        pass

    summary = get_lock_contention_summary()
    assert summary["count"] >= 1
    assert summary["acquired_count"] >= 1
    assert summary["timeout_count"] == 0
    assert summary["max_wait_ms"] >= 0.0

    watchdog = DiskWorktreeWatchdog(repo_root=tmp_path)
    assert watchdog.get_lock_contention_summary()["count"] == summary["count"]

    journal = tmp_path / "watchdog.jsonl"
    journal.write_text(
        '{"slot":"s1","status":"active"}\n{"slot":"s1","status":"retired"}\n',
        encoding="utf-8",
    )
    receipt = watchdog.compact_journal(journal, entity_key="slot")
    assert receipt.compacted is True
    assert receipt.duplicates_removed == 1
    assert _read_jsonl(journal) == [{"slot": "s1", "status": "retired"}]
