"""HP-2 (#9348) Distributed Bus SQLite-WAL Contention & Writer-Starvation Failover Verifier tests."""

from __future__ import annotations

import ast
import hashlib
import json
import pathlib
import re
from datetime import datetime, timezone

from fractalpus.bus_cells.sqlite_wal_contention_crucible import (
    JOURNAL_MODE_NOT_WAL,
    ROW_COUNT_MISMATCH,
    SQLITE_LOCK_TIMEOUT,
    WALContentionReceipt,
    verify_sqlite_wal_contention_failover,
)
from fractalpus.bus_cells.wal_contention_failover_verifier import (
    SILENT_BUSY_DROP,
    WRITER_STARVATION_DETECTED,
    WALFailoverReceipt,
    compute_wal_failover_receipt_sha384,
    evaluate_wal_failover_receipt,
    run_wal_contention_failover_verifier,
    verify_wal_failover_receipt,
)

_INVENTED_CAP_RE = re.compile(r"^(HARD_CAP_|MAX_WAL_WRITERS|MAX_WORKERS|MAX_TABS|MAX_THREADS)")


def _make_base_crucible_receipt(
    *,
    db_path: str = "memory_test.db",
    journal_mode: str = "wal",
    writer_threads: int = 4,
    writes_per_thread: int = 5,
    committed_rows: int = 20,
    lock_timeouts: int = 0,
    retries_performed: int = 0,
    error_codes: tuple[str, ...] = (),
    diagnostics: tuple[str, ...] = (),
    passed: bool = True,
) -> WALContentionReceipt:
    return WALContentionReceipt(
        db_path=db_path,
        journal_mode=journal_mode,
        synchronous_mode="NORMAL",
        busy_timeout_ms=5000,
        writer_threads=writer_threads,
        reader_threads=2,
        writes_per_thread=writes_per_thread,
        expected_rows=writer_threads * writes_per_thread,
        committed_rows=committed_rows,
        reader_snapshots=3,
        lock_timeouts=lock_timeouts,
        retries_performed=retries_performed,
        p50_ms=1.0,
        p95_ms=2.0,
        p99_ms=3.0,
        duration_ms=10.0,
        passed=passed,
        error_codes=error_codes,
        diagnostics=diagnostics,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
    )


def test_wal_failover_verifier_passes_under_concurrent_burst(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "hp2_burst.db"
    writer_threads = 6
    writes_per_thread = 8
    expected_rows = writer_threads * writes_per_thread
    receipt = run_wal_contention_failover_verifier(
        db_path=db_path,
        writer_threads=writer_threads,
        reader_threads=3,
        writes_per_thread=writes_per_thread,
        busy_timeout_ms=5000,
        retry_backoff_ms=5.0,
        retry_attempts=20,
    )

    assert isinstance(receipt, WALFailoverReceipt)
    assert receipt.passed is True
    assert receipt.retry_converged is True
    assert receipt.journal_mode.lower() == "wal"
    assert receipt.expected_rows == expected_rows
    assert receipt.committed_rows == expected_rows
    assert receipt.silent_busy_drops == 0
    assert receipt.lock_timeouts == 0
    assert receipt.starved_writer_ids == ()
    assert receipt.writer_fairness_ratio == 1.0
    assert receipt.error_codes == ()
    assert len(receipt.per_writer_committed) == writer_threads
    assert all(count == writes_per_thread for count in receipt.per_writer_committed.values())
    assert len(receipt.receipt_sha384) == hashlib.sha384().digest_size * 2
    assert verify_wal_failover_receipt(receipt) is True

    # Verify JSON round-trip preserves SHA-384 digest validity.
    round_tripped = json.loads(json.dumps(receipt.to_dict()))
    assert verify_wal_failover_receipt(round_tripped) is True


def test_wal_failover_verifier_converges_under_transient_exclusive_lock(
    tmp_path: pathlib.Path,
) -> None:
    db_path = tmp_path / "hp2_transient_lock.db"
    receipt = run_wal_contention_failover_verifier(
        db_path=db_path,
        writer_threads=4,
        reader_threads=2,
        writes_per_thread=5,
        busy_timeout_ms=5000,
        retry_backoff_ms=5.0,
        retry_attempts=25,
        hold_exclusive_lock_ms=120,
    )

    assert receipt.passed is True
    assert receipt.retry_converged is True
    assert receipt.lock_timeouts == 0
    assert receipt.silent_busy_drops == 0
    assert receipt.committed_rows == 20
    assert receipt.starved_writer_ids == ()
    assert receipt.writer_fairness_ratio == 1.0
    assert verify_wal_failover_receipt(receipt) is True


def test_wal_failover_verifier_fails_closed_on_exhausted_lock_retries(
    tmp_path: pathlib.Path,
) -> None:
    db_path = tmp_path / "hp2_exhausted_lock.db"
    receipt = run_wal_contention_failover_verifier(
        db_path=db_path,
        writer_threads=3,
        reader_threads=1,
        writes_per_thread=3,
        busy_timeout_ms=0,
        retry_backoff_ms=0.0,
        retry_attempts=0,
        hold_exclusive_lock_ms=250,
    )

    assert receipt.passed is False
    assert receipt.retry_converged is False
    assert receipt.lock_timeouts > 0
    assert SQLITE_LOCK_TIMEOUT in receipt.error_codes
    assert ROW_COUNT_MISMATCH in receipt.error_codes
    assert WRITER_STARVATION_DETECTED in receipt.error_codes
    assert len(receipt.starved_writer_ids) >= 1
    assert verify_wal_failover_receipt(receipt) is True


def test_evaluate_rejects_silent_busy_drop() -> None:
    crucible = _make_base_crucible_receipt(
        writer_threads=4,
        writes_per_thread=5,
        committed_rows=18,
        lock_timeouts=0,
        passed=False,
    )
    receipt = evaluate_wal_failover_receipt(
        crucible,
        per_writer_counts={0: 5, 1: 5, 2: 4, 3: 4},
        timestamp_utc="2027-01-01T00:00:00+00:00",
    )

    assert receipt.passed is False
    assert receipt.retry_converged is False
    assert receipt.silent_busy_drops == 2
    assert SILENT_BUSY_DROP in receipt.error_codes
    assert ROW_COUNT_MISMATCH in receipt.error_codes
    assert WRITER_STARVATION_DETECTED in receipt.error_codes
    assert receipt.starved_writer_ids == (2, 3)
    assert verify_wal_failover_receipt(receipt) is True


def test_evaluate_rejects_writer_starvation_even_when_total_matches() -> None:
    crucible = _make_base_crucible_receipt(
        writer_threads=4,
        writes_per_thread=5,
        committed_rows=20,
        lock_timeouts=0,
        passed=True,
    )
    # Writer 3 starved (0 rows), writer 0 over-committed (10 rows) -> total still 20.
    receipt = evaluate_wal_failover_receipt(
        crucible,
        per_writer_counts={0: 10, 1: 5, 2: 5, 3: 0},
        timestamp_utc="2027-01-01T00:00:00+00:00",
    )

    assert receipt.passed is False
    assert receipt.retry_converged is False
    assert receipt.starved_writer_ids == (3,)
    assert receipt.writer_fairness_ratio == 0.0
    assert WRITER_STARVATION_DETECTED in receipt.error_codes
    assert verify_wal_failover_receipt(receipt) is True


def test_evaluate_rejects_non_wal_journal_mode() -> None:
    crucible = _make_base_crucible_receipt(
        journal_mode="delete",
        writer_threads=2,
        writes_per_thread=3,
        committed_rows=6,
        passed=False,
    )
    receipt = evaluate_wal_failover_receipt(
        crucible,
        per_writer_counts={0: 3, 1: 3},
        timestamp_utc="2027-01-01T00:00:00+00:00",
    )

    assert receipt.passed is False
    assert receipt.retry_converged is False
    assert JOURNAL_MODE_NOT_WAL in receipt.error_codes
    assert verify_wal_failover_receipt(receipt) is True


def test_receipt_sha384_detects_tampering_and_is_canonical() -> None:
    crucible = _make_base_crucible_receipt(
        writer_threads=2,
        writes_per_thread=2,
        committed_rows=4,
    )
    receipt = evaluate_wal_failover_receipt(
        crucible,
        per_writer_counts={0: 2, 1: 2},
        timestamp_utc="2027-01-01T00:00:00+00:00",
    )

    assert verify_wal_failover_receipt(receipt) is True

    # Key order must not alter canonical SHA-384 digest.
    d1 = receipt.to_dict(include_digest=False)
    d2 = dict(reversed(list(d1.items())))
    assert compute_wal_failover_receipt_sha384(d1) == compute_wal_failover_receipt_sha384(d2)

    # Tampering any field invalidates receipt.
    tampered = receipt.to_dict()
    tampered["committed_rows"] = 999
    assert verify_wal_failover_receipt(tampered) is False

    tampered_digest = receipt.to_dict()
    tampered_digest["receipt_sha384"] = "0" * 96
    assert verify_wal_failover_receipt(tampered_digest) is False

    bad_len = receipt.to_dict()
    bad_len["receipt_sha384"] = "deadbeef"
    assert verify_wal_failover_receipt(bad_len) is False

    assert verify_wal_failover_receipt({"not": "a receipt"}) is False
    assert verify_wal_failover_receipt("invalid") is False  # type: ignore[arg-type]


def test_crucible_entrypoint_wrapper_live_integration() -> None:
    receipt = verify_sqlite_wal_contention_failover(
        db_path=None,
        writer_threads=4,
        reader_threads=2,
        writes_per_thread=4,
        busy_timeout_ms=5000,
    )

    assert isinstance(receipt, WALFailoverReceipt)
    assert receipt.passed is True
    assert receipt.committed_rows == 16
    assert receipt.silent_busy_drops == 0
    assert receipt.starved_writer_ids == ()
    assert verify_wal_failover_receipt(receipt) is True


def test_verifier_module_has_no_invented_caps_or_datetime_utc() -> None:
    mod_path = (
        pathlib.Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "bus_cells"
        / "wal_contention_failover_verifier.py"
    )
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assert not _INVENTED_CAP_RE.match(target.id), f"Invented cap found: {target.id}"
        elif isinstance(node, ast.ImportFrom) and node.module == "datetime":
            imported = {alias.name for alias in node.names}
            assert "UTC" not in imported, "Use timezone.utc instead of datetime.UTC for Python 3.10+"
