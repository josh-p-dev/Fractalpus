"""Live multi-agent SQLite-WAL contention and zero-lock-timeout stress crucible."""
from __future__ import annotations

import dataclasses
import math
import pathlib
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any

SQLITE_LOCK_TIMEOUT = "SQLITE_LOCK_TIMEOUT"
JOURNAL_MODE_NOT_WAL = "JOURNAL_MODE_NOT_WAL"
ROW_COUNT_MISMATCH = "ROW_COUNT_MISMATCH"

_VALID_SYNCHRONOUS_MODES = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})
_SYNC_CODE_TO_NAME: dict[int, str] = {
    0: "OFF",
    1: "NORMAL",
    2: "FULL",
    3: "EXTRA",
}


@dataclasses.dataclass(frozen=True)
class WALContentionReceipt:
    """Receipt returned by `run_sqlite_wal_contention_crucible`."""

    db_path: str
    journal_mode: str
    synchronous_mode: str
    busy_timeout_ms: int
    writer_threads: int
    reader_threads: int
    writes_per_thread: int
    expected_rows: int
    committed_rows: int
    reader_snapshots: int
    lock_timeouts: int
    retries_performed: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    duration_ms: float
    passed: bool
    error_codes: tuple[str, ...]
    diagnostics: tuple[str, ...]
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        return {
            "db_path": self.db_path,
            "journal_mode": self.journal_mode,
            "synchronous_mode": self.synchronous_mode,
            "busy_timeout_ms": self.busy_timeout_ms,
            "writer_threads": self.writer_threads,
            "reader_threads": self.reader_threads,
            "writes_per_thread": self.writes_per_thread,
            "expected_rows": self.expected_rows,
            "committed_rows": self.committed_rows,
            "reader_snapshots": self.reader_snapshots,
            "lock_timeouts": self.lock_timeouts,
            "retries_performed": self.retries_performed,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "duration_ms": self.duration_ms,
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "diagnostics": list(self.diagnostics),
            "timestamp_utc": self.timestamp_utc,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_lock_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 3)
    weight = rank - lo
    value = ordered[lo] + (ordered[hi] - ordered[lo]) * weight
    return round(value, 3)


def _validate_args(
    *,
    writer_threads: int,
    reader_threads: int,
    writes_per_thread: int,
    busy_timeout_ms: int,
    retry_backoff_ms: float,
    retry_attempts: int,
    synchronous: str,
    hold_exclusive_lock_ms: int,
) -> str:
    if writer_threads < 1:
        raise ValueError("writer_threads must be >= 1")
    if reader_threads < 0:
        raise ValueError("reader_threads must be >= 0")
    if writes_per_thread < 1:
        raise ValueError("writes_per_thread must be >= 1")
    if busy_timeout_ms < 0:
        raise ValueError("busy_timeout_ms must be >= 0")
    if retry_backoff_ms < 0:
        raise ValueError("retry_backoff_ms must be >= 0")
    if retry_attempts < 0:
        raise ValueError("retry_attempts must be >= 0")
    if hold_exclusive_lock_ms < 0:
        raise ValueError("hold_exclusive_lock_ms must be >= 0")
    sync_upper = str(synchronous).strip().upper()
    if sync_upper not in _VALID_SYNCHRONOUS_MODES:
        raise ValueError(
            f"synchronous must be one of {sorted(_VALID_SYNCHRONOUS_MODES)}, got {synchronous!r}"
        )
    return sync_upper


def _open_connection(target_db: pathlib.Path, busy_timeout_ms: int) -> sqlite3.Connection:
    return sqlite3.connect(
        str(target_db),
        timeout=busy_timeout_ms / 1000.0,
        isolation_level=None,
    )


def _configure_connection(
    conn: sqlite3.Connection,
    sync_upper: str,
    busy_timeout_ms: int,
) -> tuple[str, str]:
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    jm_row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    journal_mode = str(jm_row[0]) if jm_row else ""
    conn.execute(f"PRAGMA synchronous={sync_upper}")
    sync_row = conn.execute("PRAGMA synchronous").fetchone()
    if sync_row is None:
        synchronous_mode = sync_upper
    else:
        raw_sync = sync_row[0]
        if isinstance(raw_sync, int):
            synchronous_mode = _SYNC_CODE_TO_NAME.get(raw_sync, str(raw_sync))
        else:
            synchronous_mode = str(raw_sync).upper()
    return journal_mode, synchronous_mode


def run_sqlite_wal_contention_crucible(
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
) -> WALContentionReceipt:
    """Execute a live multi-threaded SQLite-WAL contention stress test."""
    sync_upper = _validate_args(
        writer_threads=writer_threads,
        reader_threads=reader_threads,
        writes_per_thread=writes_per_thread,
        busy_timeout_ms=busy_timeout_ms,
        retry_backoff_ms=retry_backoff_ms,
        retry_attempts=retry_attempts,
        synchronous=synchronous,
        hold_exclusive_lock_ms=hold_exclusive_lock_ms,
    )

    started = time.perf_counter()
    expected_rows = writer_threads * writes_per_thread
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="fp_wal_crucible_")
        target_db = pathlib.Path(temp_dir.name) / "crucible.db"
    else:
        target_db = pathlib.Path(db_path)
        target_db.parent.mkdir(parents=True, exist_ok=True)

    try:
        return _execute_crucible(
            target_db=target_db,
            writer_threads=writer_threads,
            reader_threads=reader_threads,
            writes_per_thread=writes_per_thread,
            expected_rows=expected_rows,
            busy_timeout_ms=busy_timeout_ms,
            retry_backoff_ms=retry_backoff_ms,
            retry_attempts=retry_attempts,
            sync_upper=sync_upper,
            hold_exclusive_lock_ms=hold_exclusive_lock_ms,
            started=started,
        )
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def _execute_crucible(
    *,
    target_db: pathlib.Path,
    writer_threads: int,
    reader_threads: int,
    writes_per_thread: int,
    expected_rows: int,
    busy_timeout_ms: int,
    retry_backoff_ms: float,
    retry_attempts: int,
    sync_upper: str,
    hold_exclusive_lock_ms: int,
    started: float,
) -> WALContentionReceipt:
    journal_mode = ""
    synchronous_mode = sync_upper
    lock_timeouts = 0
    retries_performed = 0
    reader_snapshots = 0
    committed_rows = 0
    latencies_ms: list[float] = []
    error_codes: list[str] = []
    diagnostics: list[str] = []
    state_lock = threading.Lock()

    def record_error(code: str, message: str) -> None:
        with state_lock:
            if code not in error_codes:
                error_codes.append(code)
            diagnostics.append(message)

    init_conn: sqlite3.Connection | None = None
    try:
        init_conn = _open_connection(target_db, busy_timeout_ms)
        journal_mode, synchronous_mode = _configure_connection(
            init_conn, sync_upper, busy_timeout_ms
        )
        init_conn.execute(
            "CREATE TABLE IF NOT EXISTS wal_crucible_messages ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "writer_id INTEGER NOT NULL, "
            "seq INTEGER NOT NULL, "
            "payload TEXT NOT NULL, "
            "ts_utc TEXT NOT NULL)"
        )
    except sqlite3.OperationalError as exc:
        if _is_lock_error(exc):
            lock_timeouts += 1
            record_error(SQLITE_LOCK_TIMEOUT, f"init lock/busy error: {exc}")
        else:
            record_error("SQLITE_OPERATIONAL_ERROR", f"init operational error: {exc}")
        duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
        return WALContentionReceipt(
            db_path=str(target_db),
            journal_mode=journal_mode,
            synchronous_mode=synchronous_mode,
            busy_timeout_ms=busy_timeout_ms,
            writer_threads=writer_threads,
            reader_threads=reader_threads,
            writes_per_thread=writes_per_thread,
            expected_rows=expected_rows,
            committed_rows=0,
            reader_snapshots=0,
            lock_timeouts=lock_timeouts,
            retries_performed=0,
            p50_ms=0.0,
            p95_ms=0.0,
            p99_ms=0.0,
            duration_ms=duration_ms,
            passed=False,
            error_codes=tuple(error_codes),
            diagnostics=tuple(diagnostics),
            timestamp_utc=_utc_now_iso(),
        )
    finally:
        if init_conn is not None:
            init_conn.close()

    if journal_mode.lower() != "wal":
        record_error(
            JOURNAL_MODE_NOT_WAL,
            f"expected WAL journal_mode, got {journal_mode!r}",
        )

    blocker_ready = threading.Event()
    blocker_thread: threading.Thread | None = None
    if hold_exclusive_lock_ms > 0:
        def _blocker() -> None:
            bconn: sqlite3.Connection | None = None
            try:
                bconn = _open_connection(target_db, busy_timeout_ms)
                bconn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
                bconn.execute("BEGIN EXCLUSIVE")
                blocker_ready.set()
                time.sleep(hold_exclusive_lock_ms / 1000.0)
            except sqlite3.OperationalError as exc:
                record_error(SQLITE_LOCK_TIMEOUT, f"blocker lock error: {exc}")
                blocker_ready.set()
            finally:
                if bconn is not None:
                    try:
                        if bconn.in_transaction:
                            bconn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    bconn.close()

        blocker_thread = threading.Thread(target=_blocker, name="wal-crucible-blocker")
        blocker_thread.start()
        blocker_ready.wait(timeout=max(5.0, (busy_timeout_ms + hold_exclusive_lock_ms) / 1000.0))

    barrier = threading.Barrier(writer_threads + reader_threads)
    writers_done = threading.Event()

    def _writer(writer_id: int) -> None:
        nonlocal lock_timeouts, retries_performed
        wconn: sqlite3.Connection | None = None
        local_latencies: list[float] = []
        local_retries = 0
        local_timeouts = 0
        try:
            wconn = _open_connection(target_db, busy_timeout_ms)
            wconn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            wconn.execute(f"PRAGMA synchronous={sync_upper}")
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc):
                with state_lock:
                    lock_timeouts += 1
                record_error(SQLITE_LOCK_TIMEOUT, f"writer-{writer_id} connect locked/busy: {exc}")
            else:
                record_error("SQLITE_OPERATIONAL_ERROR", f"writer-{writer_id} connect error: {exc}")
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return

        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            if wconn is not None:
                wconn.close()
            return

        try:
            for seq in range(writes_per_thread):
                payload = f"writer={writer_id}:seq={seq}"
                ts_utc = _utc_now_iso()
                t0 = time.perf_counter()
                committed = False
                for attempt in range(retry_attempts + 1):
                    try:
                        wconn.execute("BEGIN IMMEDIATE")
                        wconn.execute(
                            "INSERT INTO wal_crucible_messages "
                            "(writer_id, seq, payload, ts_utc) VALUES (?, ?, ?, ?)",
                            (writer_id, seq, payload, ts_utc),
                        )
                        wconn.execute("COMMIT")
                        local_latencies.append((time.perf_counter() - t0) * 1000.0)
                        committed = True
                        break
                    except sqlite3.OperationalError as exc:
                        if wconn.in_transaction:
                            try:
                                wconn.execute("ROLLBACK")
                            except sqlite3.Error:
                                pass
                        if _is_lock_error(exc) and attempt < retry_attempts:
                            local_retries += 1
                            if retry_backoff_ms > 0:
                                time.sleep(retry_backoff_ms / 1000.0)
                            continue
                        if _is_lock_error(exc):
                            local_timeouts += 1
                            record_error(
                                SQLITE_LOCK_TIMEOUT,
                                f"writer-{writer_id} seq={seq} locked/busy after {attempt} retries: {exc}",
                            )
                        else:
                            record_error(
                                "SQLITE_OPERATIONAL_ERROR",
                                f"writer-{writer_id} seq={seq} error: {exc}",
                            )
                        break
                if not committed and wconn.in_transaction:
                    try:
                        wconn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
        finally:
            wconn.close()
            with state_lock:
                latencies_ms.extend(local_latencies)
                retries_performed += local_retries
                lock_timeouts += local_timeouts

    def _reader(reader_id: int) -> None:
        nonlocal reader_snapshots, lock_timeouts
        rconn: sqlite3.Connection | None = None
        local_snapshots = 0
        local_timeouts = 0
        try:
            rconn = _open_connection(target_db, busy_timeout_ms)
            rconn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc):
                with state_lock:
                    lock_timeouts += 1
                record_error(SQLITE_LOCK_TIMEOUT, f"reader-{reader_id} connect locked/busy: {exc}")
            else:
                record_error("SQLITE_OPERATIONAL_ERROR", f"reader-{reader_id} connect error: {exc}")
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return

        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            if rconn is not None:
                rconn.close()
            return

        try:
            while True:
                done_now = writers_done.is_set()
                try:
                    rconn.execute(
                        "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM wal_crucible_messages"
                    ).fetchone()
                    local_snapshots += 1
                except sqlite3.OperationalError as exc:
                    if _is_lock_error(exc):
                        local_timeouts += 1
                        record_error(
                            SQLITE_LOCK_TIMEOUT,
                            f"reader-{reader_id} snapshot locked/busy: {exc}",
                        )
                    else:
                        record_error(
                            "SQLITE_OPERATIONAL_ERROR",
                            f"reader-{reader_id} snapshot error: {exc}",
                        )
                if done_now:
                    break
                time.sleep(0.001)
        finally:
            rconn.close()
            with state_lock:
                reader_snapshots += local_snapshots
                lock_timeouts += local_timeouts

    writer_list = [
        threading.Thread(target=_writer, args=(wid,), name=f"wal-crucible-w{wid}")
        for wid in range(writer_threads)
    ]
    reader_list = [
        threading.Thread(target=_reader, args=(rid,), name=f"wal-crucible-r{rid}")
        for rid in range(reader_threads)
    ]

    for t in reader_list:
        t.start()
    for t in writer_list:
        t.start()

    for t in writer_list:
        t.join()
    writers_done.set()
    for t in reader_list:
        t.join()
    if blocker_thread is not None:
        blocker_thread.join()

    verify_conn: sqlite3.Connection | None = None
    try:
        verify_conn = _open_connection(target_db, busy_timeout_ms)
        verify_conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        row = verify_conn.execute("SELECT COUNT(*) FROM wal_crucible_messages").fetchone()
        committed_rows = int(row[0]) if row else 0
    except sqlite3.OperationalError as exc:
        if _is_lock_error(exc):
            lock_timeouts += 1
            record_error(SQLITE_LOCK_TIMEOUT, f"final row count locked/busy: {exc}")
        else:
            record_error("SQLITE_OPERATIONAL_ERROR", f"final row count error: {exc}")
    finally:
        if verify_conn is not None:
            verify_conn.close()

    if committed_rows != expected_rows:
        record_error(
            ROW_COUNT_MISMATCH,
            f"expected {expected_rows} committed rows, observed {committed_rows}",
        )

    duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
    passed = (
        journal_mode.lower() == "wal"
        and lock_timeouts == 0
        and committed_rows == expected_rows
        and not error_codes
    )
    return WALContentionReceipt(
        db_path=str(target_db),
        journal_mode=journal_mode,
        synchronous_mode=synchronous_mode,
        busy_timeout_ms=busy_timeout_ms,
        writer_threads=writer_threads,
        reader_threads=reader_threads,
        writes_per_thread=writes_per_thread,
        expected_rows=expected_rows,
        committed_rows=committed_rows,
        reader_snapshots=reader_snapshots,
        lock_timeouts=lock_timeouts,
        retries_performed=retries_performed,
        p50_ms=_percentile(latencies_ms, 50.0),
        p95_ms=_percentile(latencies_ms, 95.0),
        p99_ms=_percentile(latencies_ms, 99.0),
        duration_ms=duration_ms,
        passed=passed,
        error_codes=tuple(error_codes),
        diagnostics=tuple(diagnostics),
        timestamp_utc=_utc_now_iso(),
    )


def verify_sqlite_wal_contention_failover(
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
) -> Any:
    """Live entrypoint helper delegating to ``wal_contention_failover_verifier``."""
    from fractalpus.bus_cells.wal_contention_failover_verifier import (
        run_wal_contention_failover_verifier,
    )

    return run_wal_contention_failover_verifier(
        db_path=db_path,
        writer_threads=writer_threads,
        reader_threads=reader_threads,
        writes_per_thread=writes_per_thread,
        busy_timeout_ms=busy_timeout_ms,
        retry_backoff_ms=retry_backoff_ms,
        retry_attempts=retry_attempts,
        synchronous=synchronous,
        hold_exclusive_lock_ms=hold_exclusive_lock_ms,
    )
