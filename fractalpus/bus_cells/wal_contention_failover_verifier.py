"""Distributed bus SQLite-WAL contention and writer-starvation failover verifier.

Pure Python 3.10+ stdlib only (uses ``datetime.timezone.utc``, never ``UTC``).
Emits canonical CNSA 2.0 SHA-384 receipts verified with constant-time comparison.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import pathlib
import sqlite3
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus_cells.sqlite_wal_contention_crucible import (
    JOURNAL_MODE_NOT_WAL,
    ROW_COUNT_MISMATCH,
    SQLITE_LOCK_TIMEOUT,
    WALContentionReceipt,
    run_sqlite_wal_contention_crucible,
)

WRITER_STARVATION_DETECTED = "WRITER_STARVATION_DETECTED"
SILENT_BUSY_DROP = "SILENT_BUSY_DROP"
RECEIPT_INTEGRITY_ERROR = "RECEIPT_INTEGRITY_ERROR"
WAL_FAILOVER_OK = "WAL_FAILOVER_OK"

__all__ = [
    "JOURNAL_MODE_NOT_WAL",
    "RECEIPT_INTEGRITY_ERROR",
    "ROW_COUNT_MISMATCH",
    "SILENT_BUSY_DROP",
    "SQLITE_LOCK_TIMEOUT",
    "WAL_FAILOVER_OK",
    "WRITER_STARVATION_DETECTED",
    "WALFailoverReceipt",
    "audit_per_writer_commits",
    "compute_wal_failover_receipt_sha384",
    "evaluate_wal_failover_receipt",
    "run_wal_contention_failover_verifier",
    "verify_wal_failover_receipt",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_wal_failover_receipt_sha384(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-384 hex digest over receipt payload excluding ``receipt_sha384``."""
    filtered = {k: v for k, v in payload.items() if k != "receipt_sha384"}
    digest = hashlib.sha384(_canonical_json(filtered).encode("utf-8")).hexdigest()
    return digest


@dataclasses.dataclass(frozen=True)
class WALFailoverReceipt:
    """Signed SHA-384 verification receipt for SQLite-WAL contention & failover."""

    db_path: str
    journal_mode: str
    synchronous_mode: str
    busy_timeout_ms: int
    writer_threads: int
    reader_threads: int
    writes_per_thread: int
    hold_exclusive_lock_ms: int
    expected_rows: int
    committed_rows: int
    silent_busy_drops: int
    lock_timeouts: int
    retries_performed: int
    retry_converged: bool
    starved_writer_ids: tuple[int, ...]
    per_writer_committed: dict[str, int]
    writer_fairness_ratio: float
    reader_snapshots: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    duration_ms: float
    passed: bool
    error_codes: tuple[str, ...]
    diagnostics: tuple[str, ...]
    crucible_receipt: dict[str, Any]
    timestamp_utc: str
    receipt_sha384: str

    def to_dict(self, *, include_digest: bool = True) -> dict[str, Any]:
        """Serialize receipt to a deterministic JSON-compatible dictionary."""
        data: dict[str, Any] = {
            "db_path": self.db_path,
            "journal_mode": self.journal_mode,
            "synchronous_mode": self.synchronous_mode,
            "busy_timeout_ms": self.busy_timeout_ms,
            "writer_threads": self.writer_threads,
            "reader_threads": self.reader_threads,
            "writes_per_thread": self.writes_per_thread,
            "hold_exclusive_lock_ms": self.hold_exclusive_lock_ms,
            "expected_rows": self.expected_rows,
            "committed_rows": self.committed_rows,
            "silent_busy_drops": self.silent_busy_drops,
            "lock_timeouts": self.lock_timeouts,
            "retries_performed": self.retries_performed,
            "retry_converged": self.retry_converged,
            "starved_writer_ids": list(self.starved_writer_ids),
            "per_writer_committed": {
                str(k): int(v) for k, v in sorted(self.per_writer_committed.items(), key=lambda kv: int(kv[0]))
            },
            "writer_fairness_ratio": self.writer_fairness_ratio,
            "reader_snapshots": self.reader_snapshots,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "duration_ms": self.duration_ms,
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "diagnostics": list(self.diagnostics),
            "crucible_receipt": dict(self.crucible_receipt),
            "timestamp_utc": self.timestamp_utc,
        }
        if include_digest:
            data["receipt_sha384"] = self.receipt_sha384
        return data


def verify_wal_failover_receipt(receipt: WALFailoverReceipt | Mapping[str, Any]) -> bool:
    """Verify canonical SHA-384 receipt digest using constant-time comparison."""
    payload: Mapping[str, Any]
    if isinstance(receipt, WALFailoverReceipt):
        payload = receipt.to_dict(include_digest=True)
    elif isinstance(receipt, Mapping):
        payload = receipt
    else:
        return False

    actual = payload.get("receipt_sha384")
    if not isinstance(actual, str) or len(actual) != 96:
        return False
    try:
        expected = compute_wal_failover_receipt_sha384(payload)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, actual)


def audit_per_writer_commits(
    db_path: pathlib.Path | str,
    *,
    writer_threads: int,
    writes_per_thread: int,
    busy_timeout_ms: int = 5000,
) -> tuple[dict[int, int], tuple[int, ...], int, list[str]]:
    """Audit committed row counts per ``writer_id`` directly from ``wal_crucible_messages``."""
    target_db = pathlib.Path(db_path)
    counts: dict[int, int] = {wid: 0 for wid in range(writer_threads)}
    diagnostics: list[str] = []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            str(target_db),
            timeout=max(0.0, busy_timeout_ms / 1000.0),
            isolation_level=None,
        )
        conn.execute(f"PRAGMA busy_timeout={int(max(0, busy_timeout_ms))}")
        rows = conn.execute(
            "SELECT writer_id, COUNT(*) FROM wal_crucible_messages GROUP BY writer_id"
        ).fetchall()
        for raw_wid, raw_count in rows:
            wid = int(raw_wid)
            counts[wid] = int(raw_count)
    except sqlite3.OperationalError as exc:
        diagnostics.append(f"per-writer audit operational error: {exc}")
    finally:
        if conn is not None:
            conn.close()

    starved = tuple(
        wid for wid in range(writer_threads) if counts.get(wid, 0) < writes_per_thread
    )
    total_rows = sum(counts.values())
    return counts, starved, total_rows, diagnostics


def evaluate_wal_failover_receipt(
    crucible_receipt: WALContentionReceipt,
    *,
    per_writer_counts: Mapping[int, int],
    hold_exclusive_lock_ms: int = 0,
    audit_diagnostics: list[str] | tuple[str, ...] = (),
    timestamp_utc: str | None = None,
) -> WALFailoverReceipt:
    """Evaluate crucible metrics and per-writer commit audit into a signed failover receipt."""
    error_codes: list[str] = list(crucible_receipt.error_codes)
    diagnostics: list[str] = list(crucible_receipt.diagnostics)
    diagnostics.extend(audit_diagnostics)

    def _add_error(code: str, message: str) -> None:
        if code not in error_codes:
            error_codes.append(code)
        diagnostics.append(message)

    normalized_counts: dict[int, int] = {
        wid: int(per_writer_counts.get(wid, 0))
        for wid in range(crucible_receipt.writer_threads)
    }
    for raw_wid, raw_count in per_writer_counts.items():
        wid = int(raw_wid)
        if wid not in normalized_counts:
            normalized_counts[wid] = int(raw_count)

    starved_writer_ids = tuple(
        wid
        for wid in range(crucible_receipt.writer_threads)
        if normalized_counts.get(wid, 0) < crucible_receipt.writes_per_thread
    )
    if starved_writer_ids:
        detail = ", ".join(
            f"writer-{wid}={normalized_counts.get(wid, 0)}/{crucible_receipt.writes_per_thread}"
            for wid in starved_writer_ids
        )
        _add_error(
            WRITER_STARVATION_DETECTED,
            f"starved writers detected: {detail}",
        )

    audited_total = sum(normalized_counts.values())
    expected_rows = crucible_receipt.expected_rows
    committed_rows = crucible_receipt.committed_rows
    missing_rows = max(0, expected_rows - committed_rows)

    if committed_rows != expected_rows or audited_total != expected_rows:
        _add_error(
            ROW_COUNT_MISMATCH,
            f"expected {expected_rows} rows, receipt={committed_rows}, audited={audited_total}",
        )

    silent_busy_drops = 0
    if missing_rows > 0 and crucible_receipt.lock_timeouts == 0:
        silent_busy_drops = missing_rows
        _add_error(
            SILENT_BUSY_DROP,
            f"{silent_busy_drops} expected writes missing with zero recorded lock_timeouts",
        )
    elif audited_total < committed_rows and crucible_receipt.lock_timeouts == 0:
        silent_busy_drops = committed_rows - audited_total
        _add_error(
            SILENT_BUSY_DROP,
            f"per-writer audit observed {audited_total} < committed {committed_rows}",
        )

    if crucible_receipt.journal_mode.lower() != "wal":
        _add_error(
            JOURNAL_MODE_NOT_WAL,
            f"expected WAL journal_mode, got {crucible_receipt.journal_mode!r}",
        )

    if crucible_receipt.lock_timeouts > 0:
        _add_error(
            SQLITE_LOCK_TIMEOUT,
            f"{crucible_receipt.lock_timeouts} lock timeouts occurred during contention run",
        )

    writer_values = [normalized_counts.get(wid, 0) for wid in range(crucible_receipt.writer_threads)]
    max_committed = max(writer_values, default=0)
    min_committed = min(writer_values, default=0)
    fairness_ratio = round(min_committed / max_committed, 6) if max_committed > 0 else 0.0

    retry_converged = (
        crucible_receipt.journal_mode.lower() == "wal"
        and crucible_receipt.lock_timeouts == 0
        and missing_rows == 0
        and audited_total == expected_rows
        and not starved_writer_ids
    )
    passed = (
        retry_converged
        and silent_busy_drops == 0
        and not error_codes
    )

    ts = timestamp_utc if timestamp_utc is not None else _utc_now_iso()
    per_writer_str = {str(k): int(v) for k, v in sorted(normalized_counts.items())}
    unsigned_payload: dict[str, Any] = {
        "db_path": crucible_receipt.db_path,
        "journal_mode": crucible_receipt.journal_mode,
        "synchronous_mode": crucible_receipt.synchronous_mode,
        "busy_timeout_ms": crucible_receipt.busy_timeout_ms,
        "writer_threads": crucible_receipt.writer_threads,
        "reader_threads": crucible_receipt.reader_threads,
        "writes_per_thread": crucible_receipt.writes_per_thread,
        "hold_exclusive_lock_ms": hold_exclusive_lock_ms,
        "expected_rows": expected_rows,
        "committed_rows": committed_rows,
        "silent_busy_drops": silent_busy_drops,
        "lock_timeouts": crucible_receipt.lock_timeouts,
        "retries_performed": crucible_receipt.retries_performed,
        "retry_converged": retry_converged,
        "starved_writer_ids": list(starved_writer_ids),
        "per_writer_committed": per_writer_str,
        "writer_fairness_ratio": fairness_ratio,
        "reader_snapshots": crucible_receipt.reader_snapshots,
        "p50_ms": crucible_receipt.p50_ms,
        "p95_ms": crucible_receipt.p95_ms,
        "p99_ms": crucible_receipt.p99_ms,
        "duration_ms": crucible_receipt.duration_ms,
        "passed": passed,
        "error_codes": list(error_codes),
        "diagnostics": list(diagnostics),
        "crucible_receipt": crucible_receipt.to_dict(),
        "timestamp_utc": ts,
    }
    digest = compute_wal_failover_receipt_sha384(unsigned_payload)

    return WALFailoverReceipt(
        db_path=crucible_receipt.db_path,
        journal_mode=crucible_receipt.journal_mode,
        synchronous_mode=crucible_receipt.synchronous_mode,
        busy_timeout_ms=crucible_receipt.busy_timeout_ms,
        writer_threads=crucible_receipt.writer_threads,
        reader_threads=crucible_receipt.reader_threads,
        writes_per_thread=crucible_receipt.writes_per_thread,
        hold_exclusive_lock_ms=hold_exclusive_lock_ms,
        expected_rows=expected_rows,
        committed_rows=committed_rows,
        silent_busy_drops=silent_busy_drops,
        lock_timeouts=crucible_receipt.lock_timeouts,
        retries_performed=crucible_receipt.retries_performed,
        retry_converged=retry_converged,
        starved_writer_ids=starved_writer_ids,
        per_writer_committed=per_writer_str,
        writer_fairness_ratio=fairness_ratio,
        reader_snapshots=crucible_receipt.reader_snapshots,
        p50_ms=crucible_receipt.p50_ms,
        p95_ms=crucible_receipt.p95_ms,
        p99_ms=crucible_receipt.p99_ms,
        duration_ms=crucible_receipt.duration_ms,
        passed=passed,
        error_codes=tuple(error_codes),
        diagnostics=tuple(diagnostics),
        crucible_receipt=crucible_receipt.to_dict(),
        timestamp_utc=ts,
        receipt_sha384=digest,
    )


def run_wal_contention_failover_verifier(
    *,
    db_path: pathlib.Path | str | None = None,
    writer_threads: int = 8,
    reader_threads: int = 4,
    writes_per_thread: int = 12,
    busy_timeout_ms: int = 5000,
    retry_backoff_ms: float = 5.0,
    retry_attempts: int = 20,
    synchronous: str = "NORMAL",
    hold_exclusive_lock_ms: int = 0,
) -> WALFailoverReceipt:
    """Run live SQLite-WAL contention burst and verify 0% silent drops & zero writer starvation."""
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="fp_wal_failover_")
        target_db = pathlib.Path(temp_dir.name) / "wal_failover.db"
    else:
        target_db = pathlib.Path(db_path)
        target_db.parent.mkdir(parents=True, exist_ok=True)

    try:
        crucible_receipt = run_sqlite_wal_contention_crucible(
            db_path=target_db,
            writer_threads=writer_threads,
            reader_threads=reader_threads,
            writes_per_thread=writes_per_thread,
            busy_timeout_ms=busy_timeout_ms,
            retry_backoff_ms=retry_backoff_ms,
            retry_attempts=retry_attempts,
            synchronous=synchronous,
            hold_exclusive_lock_ms=hold_exclusive_lock_ms,
        )
        per_writer_counts, _starved, _total, audit_diags = audit_per_writer_commits(
            target_db,
            writer_threads=writer_threads,
            writes_per_thread=writes_per_thread,
            busy_timeout_ms=busy_timeout_ms,
        )
        return evaluate_wal_failover_receipt(
            crucible_receipt,
            per_writer_counts=per_writer_counts,
            hold_exclusive_lock_ms=hold_exclusive_lock_ms,
            audit_diagnostics=audit_diags,
        )
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
