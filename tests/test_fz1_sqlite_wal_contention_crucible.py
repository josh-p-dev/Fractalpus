"""FZ-1 Live Multi-Agent SQLite-WAL Contention & Zero-Lock-Timeout Stress Crucible tests."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.bus_cells.durable_inbox_cell import verify_durable_inbox_wal_contention
from fractalpus.bus_cells.sqlite_wal_contention_crucible import (
    JOURNAL_MODE_NOT_WAL,
    ROW_COUNT_MISMATCH,
    SQLITE_LOCK_TIMEOUT,
    WALContentionReceipt,
    run_sqlite_wal_contention_crucible,
)


def _parse_utc_iso8601(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timezone.utc.utcoffset(parsed)
    return parsed


def test_sqlite_wal_contention_crucible_passes_under_concurrency(tmp_path: Path) -> None:
    db_path = tmp_path / "wal_stress.db"
    receipt = run_sqlite_wal_contention_crucible(
        db_path=db_path,
        writer_threads=8,
        reader_threads=4,
        writes_per_thread=10,
        busy_timeout_ms=5000,
        retry_attempts=20,
    )

    assert isinstance(receipt, WALContentionReceipt)
    assert receipt.passed is True
    assert receipt.journal_mode.lower() == "wal"
    assert receipt.lock_timeouts == 0
    assert receipt.committed_rows == receipt.expected_rows == 80
    assert receipt.reader_snapshots > 0
    assert 0.0 <= receipt.p50_ms <= receipt.p95_ms <= receipt.p99_ms
    assert receipt.error_codes == ()

    payload = receipt.to_dict()
    serialized = json.dumps(payload)
    assert isinstance(serialized, str) and serialized
    assert isinstance(payload.get("timestamp_utc"), str)
    _parse_utc_iso8601(payload["timestamp_utc"])
    assert JOURNAL_MODE_NOT_WAL not in receipt.error_codes
    assert ROW_COUNT_MISMATCH not in receipt.error_codes


def test_sqlite_wal_contention_crucible_fails_closed_on_external_exclusive_lock(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "locked.db"
    init_conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        init_conn.execute("PRAGMA journal_mode=WAL")
        init_conn.execute(
            "CREATE TABLE IF NOT EXISTS wal_crucible_messages ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT)"
        )
    finally:
        init_conn.close()

    blocker = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        receipt = run_sqlite_wal_contention_crucible(
            db_path=db_path,
            writer_threads=2,
            reader_threads=1,
            writes_per_thread=3,
            busy_timeout_ms=0,
            retry_attempts=0,
            retry_backoff_ms=0.0,
        )
    finally:
        try:
            blocker.execute("ROLLBACK")
        finally:
            blocker.close()

    assert receipt.passed is False
    assert receipt.lock_timeouts > 0
    assert SQLITE_LOCK_TIMEOUT in receipt.error_codes
    assert receipt.committed_rows < receipt.expected_rows
    assert len(receipt.diagnostics) > 0
    joined = " ".join(receipt.diagnostics).lower()
    assert "lock" in joined or "busy" in joined


def test_sqlite_wal_contention_crucible_fails_closed_on_held_lock_param(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "held_lock.db"
    receipt = run_sqlite_wal_contention_crucible(
        db_path=db_path,
        writer_threads=2,
        reader_threads=1,
        writes_per_thread=2,
        busy_timeout_ms=0,
        retry_attempts=0,
        retry_backoff_ms=0.0,
        hold_exclusive_lock_ms=250,
    )

    assert receipt.passed is False
    assert receipt.lock_timeouts > 0
    assert SQLITE_LOCK_TIMEOUT in receipt.error_codes


def test_durable_inbox_cell_wired_wal_contention_verifier(tmp_path: Path) -> None:
    receipt = verify_durable_inbox_wal_contention(
        db_path=tmp_path / "wired.db",
        writer_threads=4,
        reader_threads=2,
        writes_per_thread=5,
        busy_timeout_ms=5000,
        ops_dir=tmp_path / ".ops",
    )

    assert isinstance(receipt, WALContentionReceipt)
    assert receipt.passed is True
    assert receipt.committed_rows == 20
    assert receipt.lock_timeouts == 0
    assert receipt.journal_mode.lower() == "wal"


def test_sqlite_wal_contention_crucible_validates_inputs() -> None:
    with pytest.raises(ValueError):
        run_sqlite_wal_contention_crucible(writer_threads=0)
    with pytest.raises(ValueError):
        run_sqlite_wal_contention_crucible(synchronous="BOGUS")
    with pytest.raises(ValueError):
        run_sqlite_wal_contention_crucible(busy_timeout_ms=-1)
