"""Adaptive non-blocking SQLite WAL checkpoint compactor (pure Python stdlib)."""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_ALLOWED_MODES = frozenset({"PASSIVE", "TRUNCATE", "RESTART"})
_WAL_HEADER_BYTES = 32
_WAL_FRAME_HEADER_BYTES = 24
_DEFAULT_PAGE_SIZE = 4096


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _wal_file_path(db_path: Path | str) -> Path:
    return Path(f"{db_path}-wal")


def _read_wal_bytes(db_path: Path | str) -> int:
    try:
        return _wal_file_path(db_path).stat().st_size
    except OSError:
        return 0


def _compute_wal_pages(wal_bytes: int, page_size: int) -> int:
    if wal_bytes <= _WAL_HEADER_BYTES:
        return 0
    frame_stride = max(1, page_size + _WAL_FRAME_HEADER_BYTES)
    return max(1, (wal_bytes - _WAL_HEADER_BYTES) // frame_stride)


@dataclass(frozen=True)
class WalCompactorConfig:
    """Configuration for adaptive SQLite WAL checkpoint compaction."""

    wal_threshold_bytes: int = 4 * 1024 * 1024
    wal_threshold_pages: int = 1024
    idle_truncate_seconds: float = 30.0
    check_interval_writes: int = 16
    min_checkpoint_interval_s: float = 0.5
    enabled: bool = True


@dataclass(frozen=True)
class WalCompactionReceipt:
    """Structured receipt emitted for each WAL checkpoint compaction attempt."""

    db_path: str
    mode: str
    triggered: bool
    reason: str
    wal_bytes_before: int
    wal_bytes_after: int
    wal_pages_before: int
    wal_pages_after: int
    page_size: int
    busy: int
    log_frames: int
    checkpointed_frames: int
    duration_ms: float
    bytes_reclaimed: int
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dictionary."""
        return {
            "db_path": self.db_path,
            "mode": self.mode,
            "triggered": self.triggered,
            "reason": self.reason,
            "wal_bytes_before": self.wal_bytes_before,
            "wal_bytes_after": self.wal_bytes_after,
            "wal_pages_before": self.wal_pages_before,
            "wal_pages_after": self.wal_pages_after,
            "page_size": self.page_size,
            "busy": self.busy,
            "log_frames": self.log_frames,
            "checkpointed_frames": self.checkpointed_frames,
            "duration_ms": self.duration_ms,
            "bytes_reclaimed": self.bytes_reclaimed,
            "timestamp_utc": self.timestamp_utc,
        }


def inspect_wal(db_path: Path | str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Inspect current ``<db_path>-wal`` size, page size, and estimated WAL frames."""
    wal_path = _wal_file_path(db_path)
    wal_bytes = _read_wal_bytes(db_path)
    page_size = _DEFAULT_PAGE_SIZE
    if conn is not None:
        try:
            row = conn.execute("PRAGMA page_size;").fetchone()
            if row is not None and row[0]:
                page_size = max(512, int(row[0]))
        except sqlite3.Error:
            page_size = _DEFAULT_PAGE_SIZE
    wal_pages = _compute_wal_pages(wal_bytes, page_size)
    return {
        "db_path": str(db_path),
        "wal_path": str(wal_path),
        "wal_bytes": wal_bytes,
        "wal_pages": wal_pages,
        "page_size": page_size,
    }


class AdaptiveWalCompactor:
    """Non-blocking adaptive SQLite WAL checkpoint compactor.

    Uses ``PASSIVE`` checkpoints during active writes so concurrent readers and
    writers are never stalled, escalating to ``TRUNCATE`` only during idle windows.
    """

    def __init__(
        self,
        db_path: Path | str,
        *,
        config: WalCompactorConfig | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.config = config or WalCompactorConfig()
        self._lock = threading.Lock()
        self._write_count = 0
        self._check_count = 0
        self._compaction_count = 0
        self._busy_count = 0
        self._total_bytes_reclaimed = 0
        self._total_checkpointed_frames = 0
        self._last_write_mono = time.monotonic()
        self._last_checkpoint_mono = 0.0
        self._last_busy = 0
        self._last_receipt: WalCompactionReceipt | None = None

    def should_compact(
        self,
        wal_bytes: int,
        wal_pages: int,
        *,
        force: bool = False,
    ) -> tuple[bool, str]:
        """Return ``(should_compact, reason)`` for the observed WAL metrics."""
        if force:
            return True, "forced"
        if not self.config.enabled:
            return False, "disabled"
        if wal_bytes >= max(0, int(self.config.wal_threshold_bytes)):
            return True, "wal_bytes_threshold"
        if wal_pages >= max(0, int(self.config.wal_threshold_pages)):
            return True, "wal_pages_threshold"
        return False, "below_threshold"

    def choose_mode(
        self,
        *,
        idle_seconds: float,
        allow_truncate: bool = True,
        busy_last_attempt: int = 0,
    ) -> str:
        """Select checkpoint mode: ``PASSIVE`` by default, ``TRUNCATE`` when idle."""
        if (
            allow_truncate
            and busy_last_attempt == 0
            and idle_seconds >= max(0.0, float(self.config.idle_truncate_seconds))
        ):
            return "TRUNCATE"
        return "PASSIVE"

    def _validate_mode(self, mode: str) -> str:
        normalized = mode.strip().upper()
        if normalized not in _ALLOWED_MODES:
            allowed = ", ".join(sorted(_ALLOWED_MODES))
            raise ValueError(f"Unsupported WAL checkpoint mode {mode!r}; expected one of: {allowed}")
        return normalized

    def compact(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        db_path: Path | str | None = None,
        mode: str | None = None,
        force: bool = False,
        allow_truncate: bool = True,
        reason: str = "",
    ) -> WalCompactionReceipt:
        """Execute a WAL checkpoint and return a structured receipt."""
        target_db = Path(db_path) if db_path is not None else self.db_path
        now_mono = time.monotonic()
        idle_seconds = max(0.0, now_mono - self._last_write_mono)

        chosen_mode = (
            self._validate_mode(mode)
            if mode is not None
            else self.choose_mode(
                idle_seconds=idle_seconds,
                allow_truncate=allow_truncate,
                busy_last_attempt=self._last_busy,
            )
        )

        owns_conn = False
        active_conn = conn
        if active_conn is None:
            active_conn = sqlite3.connect(str(target_db), timeout=1.0)
            owns_conn = True

        started = time.perf_counter()
        busy = 0
        log_frames = 0
        checkpointed_frames = 0
        before_info = inspect_wal(target_db, conn=active_conn)
        wal_bytes_before = int(before_info["wal_bytes"])
        wal_pages_before = int(before_info["wal_pages"])
        page_size = int(before_info["page_size"])
        effective_reason = reason or ("forced" if force else "manual")

        try:
            row = active_conn.execute(f"PRAGMA wal_checkpoint({chosen_mode});").fetchone()
            if row is not None:
                busy = int(row[0] or 0)
                log_frames = int(row[1] or 0)
                checkpointed_frames = int(row[2] or 0)
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                busy = 1
                effective_reason = f"{effective_reason}:busy"
            else:
                raise
        finally:
            if owns_conn:
                active_conn.close()

        duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
        wal_bytes_after = _read_wal_bytes(target_db)
        wal_pages_after = _compute_wal_pages(wal_bytes_after, page_size)
        bytes_reclaimed = max(0, wal_bytes_before - wal_bytes_after)

        receipt = WalCompactionReceipt(
            db_path=str(target_db),
            mode=chosen_mode,
            triggered=True,
            reason=effective_reason,
            wal_bytes_before=wal_bytes_before,
            wal_bytes_after=wal_bytes_after,
            wal_pages_before=wal_pages_before,
            wal_pages_after=wal_pages_after,
            page_size=page_size,
            busy=busy,
            log_frames=log_frames,
            checkpointed_frames=checkpointed_frames,
            duration_ms=duration_ms,
            bytes_reclaimed=bytes_reclaimed,
            timestamp_utc=_utc_now_iso(),
        )

        self._last_checkpoint_mono = time.monotonic()
        self._last_busy = busy
        self._compaction_count += 1
        if busy:
            self._busy_count += 1
        self._total_bytes_reclaimed += bytes_reclaimed
        self._total_checkpointed_frames += checkpointed_frames
        self._last_receipt = receipt
        return receipt

    def note_write(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        db_path: Path | str | None = None,
        force: bool = False,
    ) -> WalCompactionReceipt | None:
        """Record a committed write and opportunistically run non-blocking compaction."""
        now_mono = time.monotonic()
        if not self._lock.acquire(blocking=False):
            return None
        try:
            self._write_count += 1
            self._last_write_mono = now_mono
            if not self.config.enabled and not force:
                return None

            interval = max(1, int(self.config.check_interval_writes))
            if not force and (self._write_count % interval) != 0:
                return None

            cooldown = max(0.0, float(self.config.min_checkpoint_interval_s))
            if not force and self._last_checkpoint_mono > 0.0 and (now_mono - self._last_checkpoint_mono) < cooldown:
                return None

            self._check_count += 1
            target_db = Path(db_path) if db_path is not None else self.db_path
            info = inspect_wal(target_db, conn=conn)
            should_run, reason = self.should_compact(
                int(info["wal_bytes"]),
                int(info["wal_pages"]),
                force=force,
            )
            if not should_run:
                return None

            return self.compact(
                conn=conn,
                db_path=target_db,
                mode="PASSIVE",
                force=force,
                allow_truncate=False,
                reason=reason,
            )
        finally:
            self._lock.release()

    def maybe_compact_idle(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> WalCompactionReceipt | None:
        """Escalate to ``TRUNCATE`` when the idle window has elapsed and WAL is non-empty."""
        if not self.config.enabled:
            return None
        if not self._lock.acquire(blocking=False):
            return None
        try:
            now_mono = time.monotonic()
            idle_seconds = max(0.0, now_mono - self._last_write_mono)
            if idle_seconds < max(0.0, float(self.config.idle_truncate_seconds)):
                return None
            target_db = Path(db_path) if db_path is not None else self.db_path
            if _read_wal_bytes(target_db) <= 0:
                return None
            return self.compact(
                conn=conn,
                db_path=target_db,
                mode="TRUNCATE",
                allow_truncate=True,
                reason="idle_window_truncate",
            )
        finally:
            self._lock.release()

    def stats(self) -> dict[str, Any]:
        """Return cumulative compactor telemetry and latest receipt."""
        return {
            "db_path": str(self.db_path),
            "enabled": self.config.enabled,
            "write_count": self._write_count,
            "check_count": self._check_count,
            "compaction_count": self._compaction_count,
            "busy_count": self._busy_count,
            "total_bytes_reclaimed": self._total_bytes_reclaimed,
            "total_checkpointed_frames": self._total_checkpointed_frames,
            "last_busy": self._last_busy,
            "last_receipt": self._last_receipt.to_dict() if self._last_receipt is not None else None,
        }


def compact_wal(
    db_path: Path | str,
    *,
    conn: sqlite3.Connection | None = None,
    mode: str | None = None,
    force: bool = True,
    allow_truncate: bool = True,
    config: WalCompactorConfig | None = None,
) -> WalCompactionReceipt:
    """Convenience wrapper to compact a SQLite WAL file and return its receipt."""
    compactor = AdaptiveWalCompactor(db_path, config=config)
    return compactor.compact(
        conn=conn,
        db_path=db_path,
        mode=mode,
        force=force,
        allow_truncate=allow_truncate,
    )
