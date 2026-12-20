"""Materialized SQLite WAL state index for the Fractalpus Swarm Cockpit.

Provides fast, idempotent event ingestion and sub-5ms vitals/lanes queries
using Python 3.10+ stdlib only. Accepts duck-typed ``SwarmEvent`` objects
via ``.to_dict()`` or plain ``dict[str, Any]`` payloads without importing
``event_bus.py``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

ERROR_STATUSES: frozenset[str] = frozenset(
    {"error", "failed", "failure", "timeout", "crash", "crashed"}
)
RESET_STATUSES: frozenset[str] = frozenset(
    {"ok", "completed", "done", "success", "passed"}
)
INACTIVE_LANE_STATUSES: frozenset[str] = frozenset(
    {"completed", "done", "retired", "closed", "archived"}
)

_ID_QUERY_CHUNK_SIZE = 900

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS lanes (
    lane_id TEXT PRIMARY KEY,
    actor_id TEXT,
    level TEXT,
    role TEXT,
    status TEXT,
    task_id TEXT,
    correlation_id TEXT,
    correlation_kind TEXT,
    total_events INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    failure_streak INTEGER NOT NULL DEFAULT 0,
    measured_cost_usd REAL NOT NULL DEFAULT 0.0,
    unmeasured_cost_events INTEGER NOT NULL DEFAULT 0,
    zero_cost_events INTEGER NOT NULL DEFAULT 0,
    last_event_id INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    lane_id TEXT,
    correlation_id TEXT,
    correlation_kind TEXT,
    status TEXT,
    updated_at REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS vitals_counters (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    total_events INTEGER NOT NULL DEFAULT 0,
    total_errors INTEGER NOT NULL DEFAULT 0,
    measured_cost_usd REAL NOT NULL DEFAULT 0.0,
    unmeasured_cost_events INTEGER NOT NULL DEFAULT 0,
    zero_cost_events INTEGER NOT NULL DEFAULT 0,
    direct_correlations INTEGER NOT NULL DEFAULT 0,
    inferred_correlations INTEGER NOT NULL DEFAULT 0,
    last_event_id INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS event_log (
    event_id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    event_type TEXT,
    actor_id TEXT,
    level TEXT,
    role TEXT,
    lane_id TEXT,
    task_id TEXT,
    correlation_id TEXT,
    correlation_kind TEXT,
    cost_usd REAL,
    status TEXT
);

CREATE INDEX IF NOT EXISTS idx_event_log_lane_event
    ON event_log(lane_id, event_id);

CREATE INDEX IF NOT EXISTS idx_event_log_type_ts
    ON event_log(event_type, timestamp);

INSERT OR IGNORE INTO vitals_counters (
    id,
    total_events,
    total_errors,
    measured_cost_usd,
    unmeasured_cost_events,
    zero_cost_events,
    direct_correlations,
    inferred_correlations,
    last_event_id,
    updated_at
) VALUES (1, 0, 0, 0.0, 0, 0, 0, 0, 0, 0.0);
"""


def _normalize_event(event: Any) -> dict[str, Any]:
    """Convert a duck-typed SwarmEvent or mapping into a normalized dict."""
    if hasattr(event, "to_dict") and callable(event.to_dict):
        raw = event.to_dict()
    elif isinstance(event, Mapping):
        raw = event
    else:
        raise TypeError(
            f"Expected dict/Mapping or object with to_dict(), got {type(event).__name__}"
        )

    if "event_id" not in raw:
        raise ValueError("Event payload missing required field 'event_id'")

    raw_event_id = raw["event_id"]
    if isinstance(raw_event_id, bool):
        raise TypeError("event_id must be an int, not bool")
    event_id = int(raw_event_id)

    raw_cost = raw.get("cost_usd")
    if isinstance(raw_cost, bool):
        raise TypeError("cost_usd must be float, int, or None, not bool")
    if raw_cost is None:
        cost_usd: float | None = None
    else:
        cost_usd = float(raw_cost)

    raw_ts = raw.get("timestamp")
    if raw_ts is None:
        timestamp = time.time()
    elif isinstance(raw_ts, bool):
        raise TypeError("timestamp must be numeric, not bool")
    else:
        timestamp = float(raw_ts)

    def _opt_str(value: Any) -> str | None:
        return None if value is None else str(value)

    correlation_kind = _opt_str(raw.get("correlation_kind"))
    if correlation_kind is not None:
        correlation_kind = correlation_kind.lower()

    status = _opt_str(raw.get("status"))

    return {
        "event_id": event_id,
        "timestamp": timestamp,
        "event_type": _opt_str(raw.get("event_type")),
        "actor_id": _opt_str(raw.get("actor_id")),
        "level": _opt_str(raw.get("level")),
        "role": _opt_str(raw.get("role")),
        "lane_id": _opt_str(raw.get("lane_id")),
        "task_id": _opt_str(raw.get("task_id")),
        "correlation_id": _opt_str(raw.get("correlation_id")),
        "correlation_kind": correlation_kind,
        "cost_usd": cost_usd,
        "status": status,
    }


def _chunked(items: Sequence[Any], size: int) -> list[Sequence[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


class StateIndex:
    """Thread-safe materialized SQLite WAL state index for swarm events."""

    def __init__(self, db_path: str | Path, *, timeout: float = 5.0) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        busy_ms = max(0, int(round(float(timeout) * 1000.0)))
        self._conn = sqlite3.connect(
            str(self._db_path),
            timeout=timeout,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute(f"PRAGMA busy_timeout={busy_ms}")
            self._conn.executescript(_SCHEMA_SQL)

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("StateIndex connection is closed")

    def ingest_event(self, event: Any) -> None:
        """Ingest a single event (SwarmEvent via ``.to_dict()`` or dict)."""
        self.ingest_batch([event])

    def ingest_batch(self, events: Sequence[Any]) -> int:
        """Bulk-ingest events idempotently inside a single transaction.

        Returns the number of newly inserted (non-duplicate) events.
        """
        if not events:
            return 0

        # Normalize and deduplicate within the incoming batch first.
        seen_ids: set[int] = set()
        normalized: list[dict[str, Any]] = []
        for event in events:
            rec = _normalize_event(event)
            eid = rec["event_id"]
            if eid in seen_ids:
                continue
            seen_ids.add(eid)
            normalized.append(rec)

        if not normalized:
            return 0

        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                candidate_ids = [rec["event_id"] for rec in normalized]
                existing_ids: set[int] = set()
                for chunk in _chunked(candidate_ids, _ID_QUERY_CHUNK_SIZE):
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"SELECT event_id FROM event_log WHERE event_id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    existing_ids.update(int(row[0]) for row in rows)

                new_events = [
                    rec for rec in normalized if rec["event_id"] not in existing_ids
                ]
                if not new_events:
                    self._conn.execute("COMMIT")
                    return 0

                # Load existing state for lanes touched by this batch.
                touched_lanes = list(
                    {rec["lane_id"] for rec in new_events if rec["lane_id"] is not None}
                )
                lane_states: dict[str, dict[str, Any]] = {}
                for chunk in _chunked(touched_lanes, _ID_QUERY_CHUNK_SIZE):
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"SELECT * FROM lanes WHERE lane_id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for row in rows:
                        lane_states[row["lane_id"]] = dict(row)

                # Aggregate vitals deltas, lane states, and task states in Python.
                total_events_delta = 0
                total_errors_delta = 0
                measured_cost_delta = 0.0
                unmeasured_cost_delta = 0
                zero_cost_delta = 0
                direct_corr_delta = 0
                inferred_corr_delta = 0
                max_event_id = 0
                max_updated_at = 0.0

                event_log_rows: list[tuple[Any, ...]] = []
                task_updates: dict[str, tuple[Any, ...]] = {}
                dirty_lanes: set[str] = set()

                for rec in new_events:
                    eid = rec["event_id"]
                    ts = rec["timestamp"]
                    cost = rec["cost_usd"]
                    status = rec["status"]
                    status_lower = status.lower() if status is not None else ""
                    is_error = status_lower in ERROR_STATUSES
                    is_reset = status_lower in RESET_STATUSES
                    corr_kind = rec["correlation_kind"]

                    event_log_rows.append(
                        (
                            eid,
                            ts,
                            rec["event_type"],
                            rec["actor_id"],
                            rec["level"],
                            rec["role"],
                            rec["lane_id"],
                            rec["task_id"],
                            rec["correlation_id"],
                            corr_kind,
                            cost,
                            status,
                        )
                    )

                    total_events_delta += 1
                    if is_error:
                        total_errors_delta += 1

                    if cost is None:
                        unmeasured_cost_delta += 1
                    elif cost == 0.0:
                        zero_cost_delta += 1
                    else:
                        measured_cost_delta += cost

                    if corr_kind == "direct":
                        direct_corr_delta += 1
                    elif corr_kind == "inferred":
                        inferred_corr_delta += 1

                    if eid > max_event_id:
                        max_event_id = eid
                    if ts > max_updated_at:
                        max_updated_at = ts

                    lane_id = rec["lane_id"]
                    if lane_id is not None:
                        dirty_lanes.add(lane_id)
                        state = lane_states.get(lane_id)
                        if state is None:
                            state = {
                                "lane_id": lane_id,
                                "actor_id": rec["actor_id"],
                                "level": rec["level"],
                                "role": rec["role"],
                                "status": status,
                                "task_id": rec["task_id"],
                                "correlation_id": rec["correlation_id"],
                                "correlation_kind": corr_kind,
                                "total_events": 0,
                                "error_count": 0,
                                "failure_streak": 0,
                                "measured_cost_usd": 0.0,
                                "unmeasured_cost_events": 0,
                                "zero_cost_events": 0,
                                "last_event_id": 0,
                                "updated_at": 0.0,
                            }
                            lane_states[lane_id] = state
                        else:
                            if rec["actor_id"] is not None:
                                state["actor_id"] = rec["actor_id"]
                            if rec["level"] is not None:
                                state["level"] = rec["level"]
                            if rec["role"] is not None:
                                state["role"] = rec["role"]
                            if status is not None:
                                state["status"] = status
                            if rec["task_id"] is not None:
                                state["task_id"] = rec["task_id"]
                            if rec["correlation_id"] is not None:
                                state["correlation_id"] = rec["correlation_id"]
                            if corr_kind is not None:
                                state["correlation_kind"] = corr_kind

                        state["total_events"] += 1
                        if is_error:
                            state["error_count"] += 1
                            state["failure_streak"] += 1
                        elif is_reset:
                            state["failure_streak"] = 0

                        if cost is None:
                            state["unmeasured_cost_events"] += 1
                        elif cost == 0.0:
                            state["zero_cost_events"] += 1
                        else:
                            state["measured_cost_usd"] += cost

                        if eid > state["last_event_id"]:
                            state["last_event_id"] = eid
                        if ts > state["updated_at"]:
                            state["updated_at"] = ts

                    task_id = rec["task_id"]
                    if task_id is not None:
                        task_updates[task_id] = (
                            task_id,
                            lane_id,
                            rec["correlation_id"],
                            corr_kind,
                            status,
                            ts,
                        )

                lane_upsert_rows = [
                    (
                        s["lane_id"],
                        s["actor_id"],
                        s["level"],
                        s["role"],
                        s["status"],
                        s["task_id"],
                        s["correlation_id"],
                        s["correlation_kind"],
                        s["total_events"],
                        s["error_count"],
                        s["failure_streak"],
                        s["measured_cost_usd"],
                        s["unmeasured_cost_events"],
                        s["zero_cost_events"],
                        s["last_event_id"],
                        s["updated_at"],
                    )
                    for lid in dirty_lanes
                    for s in (lane_states[lid],)
                ]

                self._conn.executemany(
                    """
                    INSERT INTO event_log (
                        event_id,
                        timestamp,
                        event_type,
                        actor_id,
                        level,
                        role,
                        lane_id,
                        task_id,
                        correlation_id,
                        correlation_kind,
                        cost_usd,
                        status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    event_log_rows,
                )

                if lane_upsert_rows:
                    self._conn.executemany(
                        """
                        INSERT INTO lanes (
                            lane_id,
                            actor_id,
                            level,
                            role,
                            status,
                            task_id,
                            correlation_id,
                            correlation_kind,
                            total_events,
                            error_count,
                            failure_streak,
                            measured_cost_usd,
                            unmeasured_cost_events,
                            zero_cost_events,
                            last_event_id,
                            updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(lane_id) DO UPDATE SET
                            actor_id = excluded.actor_id,
                            level = excluded.level,
                            role = excluded.role,
                            status = excluded.status,
                            task_id = excluded.task_id,
                            correlation_id = excluded.correlation_id,
                            correlation_kind = excluded.correlation_kind,
                            total_events = excluded.total_events,
                            error_count = excluded.error_count,
                            failure_streak = excluded.failure_streak,
                            measured_cost_usd = excluded.measured_cost_usd,
                            unmeasured_cost_events = excluded.unmeasured_cost_events,
                            zero_cost_events = excluded.zero_cost_events,
                            last_event_id = excluded.last_event_id,
                            updated_at = excluded.updated_at
                        """,
                        lane_upsert_rows,
                    )

                if task_updates:
                    self._conn.executemany(
                        """
                        INSERT INTO tasks (
                            task_id,
                            lane_id,
                            correlation_id,
                            correlation_kind,
                            status,
                            updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(task_id) DO UPDATE SET
                            lane_id = COALESCE(excluded.lane_id, tasks.lane_id),
                            correlation_id = COALESCE(excluded.correlation_id, tasks.correlation_id),
                            correlation_kind = COALESCE(excluded.correlation_kind, tasks.correlation_kind),
                            status = COALESCE(excluded.status, tasks.status),
                            updated_at = MAX(tasks.updated_at, excluded.updated_at)
                        """,
                        list(task_updates.values()),
                    )

                self._conn.execute(
                    """
                    UPDATE vitals_counters SET
                        total_events = total_events + ?,
                        total_errors = total_errors + ?,
                        measured_cost_usd = measured_cost_usd + ?,
                        unmeasured_cost_events = unmeasured_cost_events + ?,
                        zero_cost_events = zero_cost_events + ?,
                        direct_correlations = direct_correlations + ?,
                        inferred_correlations = inferred_correlations + ?,
                        last_event_id = MAX(last_event_id, ?),
                        updated_at = MAX(updated_at, ?)
                    WHERE id = 1
                    """,
                    (
                        total_events_delta,
                        total_errors_delta,
                        measured_cost_delta,
                        unmeasured_cost_delta,
                        zero_cost_delta,
                        direct_corr_delta,
                        inferred_corr_delta,
                        max_event_id,
                        max_updated_at,
                    ),
                )

                self._conn.execute("COMMIT")
                return len(new_events)
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def get_vitals(self) -> dict[str, Any]:
        """Return materialized swarm vitals from the singleton counter row and lanes table."""
        with self._lock:
            self._ensure_open()
            counter = self._conn.execute(
                "SELECT * FROM vitals_counters WHERE id = 1"
            ).fetchone()
            lane_rows = self._conn.execute(
                "SELECT lane_id, level, status, failure_streak FROM lanes"
            ).fetchall()

        active_lanes = 0
        lanes_by_level: dict[str, int] = {}
        failure_streaks: dict[str, int] = {}

        for row in lane_rows:
            status = row["status"]
            status_lower = status.lower() if status is not None else ""
            if status_lower not in INACTIVE_LANE_STATUSES:
                active_lanes += 1

            level = row["level"]
            level_key = level if level is not None else "unknown"
            lanes_by_level[level_key] = lanes_by_level.get(level_key, 0) + 1

            streak = int(row["failure_streak"])
            if streak > 0:
                failure_streaks[row["lane_id"]] = streak

        return {
            "total_events": int(counter["total_events"]),
            "total_errors": int(counter["total_errors"]),
            "measured_cost_usd": float(counter["measured_cost_usd"]),
            "unmeasured_cost_events": int(counter["unmeasured_cost_events"]),
            "zero_cost_events": int(counter["zero_cost_events"]),
            "active_lanes": active_lanes,
            "lanes_by_level": lanes_by_level,
            "failure_streaks": failure_streaks,
            "correlation_breakdown": {
                "direct": int(counter["direct_correlations"]),
                "inferred": int(counter["inferred_correlations"]),
            },
            "last_event_id": int(counter["last_event_id"]),
            "updated_at": float(counter["updated_at"]),
        }

    def get_lanes(
        self,
        *,
        level: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return lane state dicts filtered by optional level/status, ordered by lane_id."""
        clauses: list[str] = []
        params: list[Any] = []
        if level is not None:
            clauses.append("level = ?")
            params.append(level)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)

        sql = "SELECT * FROM lanes"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY lane_id"

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        """Close the SQLite connection idempotently."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()
