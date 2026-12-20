from __future__ import annotations

import json
import math
import random
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

__all__ = ["ElementRecord", "ElementSearchHit", "ElementStore"]

_T = TypeVar("_T")


@dataclass
class ElementRecord:
    """Persistent metadata and locator snapshot for a discovered UI element."""

    id: int | None
    app_origin: str
    route_pattern: str
    element_key: str
    role_tag: str
    attrs: str
    visible_text: str
    bbox: Any | None
    viewport_hash: str
    locator: Any | None
    use_count: int
    fail_count: int
    demoted: bool
    last_verified_at: float


@dataclass
class ElementSearchHit:
    """Single FTS5 BM25F search hit annotated with clarity confidence."""

    record: ElementRecord
    bm25_score: float
    gap_top2: float
    clarity_score: float
    confidence: float
    bbox_valid: bool


def _build_fts_query(query: str) -> str:
    """Build a safe FTS5 MATCH expression by quoting whitespace tokens."""
    tokens: list[str] = []
    for raw in query.split():
        token = raw.strip()
        if not token:
            continue
        escaped = token.replace('"', '""')
        tokens.append(f'"{escaped}"')
    return " OR ".join(tokens)


def _is_busy_or_locked(exc: sqlite3.OperationalError) -> bool:
    """Return True when an OperationalError indicates SQLite contention."""
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _backoff_sleep(attempt: int) -> None:
    """Sleep with bounded jittered exponential backoff (capped around 50ms)."""
    base = min(0.05, 0.001 * (2 ** min(attempt, 6)))
    time.sleep(base * random.uniform(0.5, 1.5))


def _row_to_record(
    row: sqlite3.Row,
    *,
    viewport_hash: str | None = None,
) -> tuple[ElementRecord, bool]:
    """Decode a sqlite3.Row into (ElementRecord, bbox_valid)."""
    bbox_raw = row["bbox_json"]
    bbox: Any | None = json.loads(bbox_raw) if bbox_raw is not None else None
    locator_raw = row["locator_json"]
    locator: Any | None = json.loads(locator_raw) if locator_raw is not None else None

    stored_vp = str(row["viewport_hash"])
    if viewport_hash is not None:
        same_viewport = stored_vp == viewport_hash
        bbox_valid = same_viewport and (bbox is not None)
        if not same_viewport:
            bbox = None
    else:
        bbox_valid = bbox is not None

    record = ElementRecord(
        id=int(row["id"]) if row["id"] is not None else None,
        app_origin=str(row["app_origin"]),
        route_pattern=str(row["route_pattern"]),
        element_key=str(row["element_key"]),
        role_tag=str(row["role_tag"]),
        attrs=str(row["attrs"]),
        visible_text=str(row["visible_text"]),
        bbox=bbox,
        viewport_hash=stored_vp,
        locator=locator,
        use_count=int(row["use_count"]),
        fail_count=int(row["fail_count"]),
        demoted=bool(row["demoted"]),
        last_verified_at=float(row["last_verified_at"]),
    )
    return record, bbox_valid


class ElementStore:
    """WAL-backed SQLite + FTS5 store for UI element records and Tier-0 lookup."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        max_fail_count: int = 2,
        busy_timeout_ms: int = 5000,
        max_busy_retries: int = 40,
    ) -> None:
        if max_fail_count < 1:
            raise ValueError("max_fail_count must be >= 1")
        if busy_timeout_ms < 1:
            raise ValueError("busy_timeout_ms must be >= 1")
        if max_busy_retries < 0:
            raise ValueError("max_busy_retries must be >= 0")

        self.db_path = db_path
        self.max_fail_count = max_fail_count
        self.busy_timeout_ms = busy_timeout_ms
        self.max_busy_retries = max_busy_retries

        self._is_memory = str(db_path) == ":memory:"
        if not self._is_memory:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._connections: list[sqlite3.Connection] = []
        self._local = threading.local()
        self._memory_conn: sqlite3.Connection | None = None
        self._closed = False

        init_conn = self._open_connection(enable_wal=not self._is_memory)
        with self._lock:
            self._connections.append(init_conn)
            if self._is_memory:
                self._memory_conn = init_conn
            else:
                self._local.conn = init_conn

        self._init_schema()

    def __enter__(self) -> ElementStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _open_connection(self, *, enable_wal: bool) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            # Allow close() from the owning/main thread to cleanly release all
            # thread-local pooled connections (critical on Windows to unlock WAL files).
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            if enable_wal:
                for attempt in range(self.max_busy_retries + 1):
                    try:
                        conn.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as exc:
                        if _is_busy_or_locked(exc) and attempt < self.max_busy_retries:
                            _backoff_sleep(attempt)
                            continue
                        raise
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
            conn.execute("PRAGMA temp_store=MEMORY")
        except BaseException:
            conn.close()
            raise
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        if self._closed:
            raise sqlite3.ProgrammingError("ElementStore is closed")
        if self._is_memory:
            if self._memory_conn is None:
                raise sqlite3.ProgrammingError("ElementStore is closed")
            return self._memory_conn

        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn

        conn = self._open_connection(enable_wal=False)
        with self._lock:
            if self._closed:
                conn.close()
                raise sqlite3.ProgrammingError("ElementStore is closed")
            self._connections.append(conn)
            self._local.conn = conn
        return conn

    def _run_write(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        if self._is_memory:
            with self._lock:
                return self._run_write_unlocked(fn)
        with self._write_lock:
            return self._run_write_unlocked(fn)

    def _run_write_unlocked(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        for attempt in range(self.max_busy_retries + 1):
            conn = self._get_conn()
            in_tx = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                result = fn(conn)
                conn.execute("COMMIT")
                in_tx = False
                return result
            except sqlite3.OperationalError as exc:
                if in_tx or conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if _is_busy_or_locked(exc) and attempt < self.max_busy_retries:
                    _backoff_sleep(attempt)
                    continue
                raise
            except BaseException:
                if in_tx or conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
        raise sqlite3.OperationalError("database is locked")

    def _run_read(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        if self._is_memory:
            with self._lock:
                return self._run_read_unlocked(fn)
        return self._run_read_unlocked(fn)

    def _run_read_unlocked(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        for attempt in range(self.max_busy_retries + 1):
            conn = self._get_conn()
            try:
                return fn(conn)
            except sqlite3.OperationalError as exc:
                if _is_busy_or_locked(exc) and attempt < self.max_busy_retries:
                    _backoff_sleep(attempt)
                    continue
                raise
        raise sqlite3.OperationalError("database is locked")

    def _init_schema(self) -> None:
        def _create(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ui_elements_meta (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    app_origin TEXT NOT NULL,
                    route_pattern TEXT NOT NULL,
                    element_key TEXT NOT NULL,
                    role_tag TEXT NOT NULL,
                    attrs TEXT NOT NULL DEFAULT '',
                    visible_text TEXT NOT NULL DEFAULT '',
                    bbox_json TEXT,
                    viewport_hash TEXT NOT NULL DEFAULT '',
                    locator_json TEXT,
                    use_count INTEGER NOT NULL DEFAULT 0,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    demoted INTEGER NOT NULL DEFAULT 0,
                    last_verified_at REAL NOT NULL,
                    UNIQUE(app_origin, route_pattern, element_key)
                )
                """
            )
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS ui_elements_fts USING fts5(
                    role_tag, attrs, visible_text
                )
                """
            )

        self._run_write(_create)

    def upsert(
        self,
        app_origin: str,
        route_pattern: str,
        element_key: str,
        *,
        role_tag: str,
        attrs: str = "",
        visible_text: str = "",
        bbox: Any | None = None,
        viewport_hash: str = "",
        locator: Any | None = None,
        last_verified_at: float | None = None,
    ) -> ElementRecord:
        """Insert or update an element record while preserving usage/failure counters."""
        bbox_json = json.dumps(bbox) if bbox is not None else None
        locator_json = json.dumps(locator) if locator is not None else None
        ts = time.time() if last_verified_at is None else float(last_verified_at)

        def _op(conn: sqlite3.Connection) -> ElementRecord:
            conn.execute(
                """
                INSERT INTO ui_elements_meta (
                    app_origin,
                    route_pattern,
                    element_key,
                    role_tag,
                    attrs,
                    visible_text,
                    bbox_json,
                    viewport_hash,
                    locator_json,
                    last_verified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(app_origin, route_pattern, element_key) DO UPDATE SET
                    role_tag = excluded.role_tag,
                    attrs = excluded.attrs,
                    visible_text = excluded.visible_text,
                    bbox_json = excluded.bbox_json,
                    viewport_hash = excluded.viewport_hash,
                    locator_json = excluded.locator_json,
                    last_verified_at = excluded.last_verified_at
                """,
                (
                    app_origin,
                    route_pattern,
                    element_key,
                    role_tag,
                    attrs,
                    visible_text,
                    bbox_json,
                    viewport_hash,
                    locator_json,
                    ts,
                ),
            )
            row = conn.execute(
                """
                SELECT
                    id, app_origin, route_pattern, element_key, role_tag,
                    attrs, visible_text, bbox_json, viewport_hash, locator_json,
                    use_count, fail_count, demoted, last_verified_at
                FROM ui_elements_meta
                WHERE app_origin = ? AND route_pattern = ? AND element_key = ?
                """,
                (app_origin, route_pattern, element_key),
            ).fetchone()
            assert row is not None
            row_id = int(row["id"])
            conn.execute("DELETE FROM ui_elements_fts WHERE rowid = ?", (row_id,))
            conn.execute(
                """
                INSERT INTO ui_elements_fts (rowid, role_tag, attrs, visible_text)
                VALUES (?, ?, ?, ?)
                """,
                (row_id, role_tag, attrs, visible_text),
            )
            record, _ = _row_to_record(row)
            return record

        return self._run_write(_op)

    def search(
        self,
        query: str,
        *,
        app_origin: str | None = None,
        route_pattern: str | None = None,
        viewport_hash: str | None = None,
        limit: int = 5,
        include_demoted: bool = False,
    ) -> list[ElementSearchHit]:
        """Search UI elements using FTS5 BM25F (weights 5.0, 3.0, 1.0).

        SQLite's bm25() returns negative values where more negative means a
        better match. Scores are negated to non-negative values where higher
        is better.
        """
        if limit <= 0:
            return []
        fts_query = _build_fts_query(query)
        if not fts_query:
            return []

        fetch_limit = max(int(limit), 2)
        clauses = ["ui_elements_fts MATCH ?"]
        params: list[Any] = [fts_query]

        if app_origin is not None:
            clauses.append("m.app_origin = ?")
            params.append(app_origin)
        if route_pattern is not None:
            clauses.append("m.route_pattern = ?")
            params.append(route_pattern)
        if not include_demoted:
            clauses.append("m.demoted = 0")

        where_sql = " AND ".join(clauses)
        params.append(fetch_limit)

        sql = f"""
            SELECT
                m.id, m.app_origin, m.route_pattern, m.element_key, m.role_tag,
                m.attrs, m.visible_text, m.bbox_json, m.viewport_hash, m.locator_json,
                m.use_count, m.fail_count, m.demoted, m.last_verified_at,
                bm25(ui_elements_fts, 5.0, 3.0, 1.0) AS raw_bm25
            FROM ui_elements_fts
            CROSS JOIN ui_elements_meta m ON m.id = ui_elements_fts.rowid
            WHERE {where_sql}
            ORDER BY raw_bm25 ASC, m.id ASC
            LIMIT ?
        """

        def _op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(sql, params).fetchall()

        rows = self._run_read(_op)
        if not rows:
            return []

        # Negate SQLite bm25() output so higher bm25_score indicates a stronger match.
        scores = [max(0.0, -float(row["raw_bm25"])) for row in rows]
        s1 = scores[0]
        if len(scores) == 1:
            top_gap = 1.0 if s1 > 0.0 else 0.0
        else:
            s2 = scores[1]
            top_gap = max(0.0, min(1.0, (s1 - s2) / s1)) if s1 > 0.0 else 0.0
        top_clarity = math.sqrt(top_gap)

        hits: list[ElementSearchHit] = []
        for idx, row in enumerate(rows[:limit]):
            record, bbox_valid = _row_to_record(row, viewport_hash=viewport_hash)
            if idx == 0:
                gap_top2 = top_gap
                clarity_score = top_clarity
                confidence = top_clarity
            else:
                gap_top2 = 0.0
                clarity_score = 0.0
                confidence = 0.0
            hits.append(
                ElementSearchHit(
                    record=record,
                    bm25_score=scores[idx],
                    gap_top2=gap_top2,
                    clarity_score=clarity_score,
                    confidence=confidence,
                    bbox_valid=bbox_valid,
                )
            )
        return hits

    def lookup_tier0(
        self,
        query: str,
        *,
        app_origin: str,
        route_pattern: str,
        viewport_hash: str,
        min_confidence: float = 0.80,
    ) -> ElementSearchHit | None:
        """Return a high-confidence, viewport-valid Tier-0 hit or None."""
        hits = self.search(
            query,
            app_origin=app_origin,
            route_pattern=route_pattern,
            viewport_hash=viewport_hash,
            limit=2,
            include_demoted=False,
        )
        if not hits:
            return None
        top = hits[0]
        if (
            not top.record.demoted
            and top.record.fail_count < self.max_fail_count
            and top.record.viewport_hash == viewport_hash
            and top.bbox_valid
            and top.confidence >= min_confidence
        ):
            return top
        return None

    def get(
        self,
        app_origin: str,
        route_pattern: str,
        element_key: str,
        *,
        viewport_hash: str | None = None,
    ) -> ElementRecord | None:
        """Fetch a single element record, invalidating bbox on viewport mismatch."""

        def _op(conn: sqlite3.Connection) -> sqlite3.Row | None:
            return conn.execute(
                """
                SELECT
                    id, app_origin, route_pattern, element_key, role_tag,
                    attrs, visible_text, bbox_json, viewport_hash, locator_json,
                    use_count, fail_count, demoted, last_verified_at
                FROM ui_elements_meta
                WHERE app_origin = ? AND route_pattern = ? AND element_key = ?
                """,
                (app_origin, route_pattern, element_key),
            ).fetchone()

        row = self._run_read(_op)
        if row is None:
            return None
        record, _ = _row_to_record(row, viewport_hash=viewport_hash)
        return record

    def record_failure(
        self,
        app_origin: str,
        route_pattern: str,
        element_key: str,
    ) -> int:
        """Increment fail_count and demote once max_fail_count is reached."""

        def _op(conn: sqlite3.Connection) -> int:
            conn.execute(
                """
                UPDATE ui_elements_meta
                SET
                    fail_count = fail_count + 1,
                    demoted = CASE WHEN fail_count + 1 >= ? THEN 1 ELSE demoted END
                WHERE app_origin = ? AND route_pattern = ? AND element_key = ?
                """,
                (self.max_fail_count, app_origin, route_pattern, element_key),
            )
            row = conn.execute(
                """
                SELECT fail_count
                FROM ui_elements_meta
                WHERE app_origin = ? AND route_pattern = ? AND element_key = ?
                """,
                (app_origin, route_pattern, element_key),
            ).fetchone()
            return int(row["fail_count"]) if row is not None else 0

        return self._run_write(_op)

    def record_success(
        self,
        app_origin: str,
        route_pattern: str,
        element_key: str,
    ) -> int:
        """Increment use_count, reset failure/demotion state, and refresh timestamp."""
        ts = time.time()

        def _op(conn: sqlite3.Connection) -> int:
            conn.execute(
                """
                UPDATE ui_elements_meta
                SET
                    use_count = use_count + 1,
                    fail_count = 0,
                    demoted = 0,
                    last_verified_at = ?
                WHERE app_origin = ? AND route_pattern = ? AND element_key = ?
                """,
                (ts, app_origin, route_pattern, element_key),
            )
            row = conn.execute(
                """
                SELECT use_count
                FROM ui_elements_meta
                WHERE app_origin = ? AND route_pattern = ? AND element_key = ?
                """,
                (app_origin, route_pattern, element_key),
            ).fetchone()
            return int(row["use_count"]) if row is not None else 0

        return self._run_write(_op)

    def close(self) -> None:
        """Close all tracked SQLite connections cleanly (idempotent)."""
        with self._lock:
            self._closed = True
            conns = self._connections
            self._connections = []
            self._memory_conn = None
            for conn in conns:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._local = threading.local()
