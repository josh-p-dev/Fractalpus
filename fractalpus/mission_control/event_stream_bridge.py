"""Pure-stdlib SSE event stream bridge for Mission Control cockpit.

Streams incremental deltas from `.ops/swarm_state.db` (read-only SQLite WAL)
with monotonic sequence IDs, bounded replay ring buffer for `Last-Event-ID`
resume, non-blocking per-subscriber ring queues, and automatic fallback to
incremental mtime diffing when `swarm_state.db` does not exist yet.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote


def _parse_event_id(value: int | str | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


@dataclass(frozen=True)
class EventFrame:
    """A single Server-Sent Event frame with monotonic sequence ID."""

    seq: int
    event: str
    data: dict[str, Any]

    def to_sse(self) -> str:
        payload = json.dumps(self.data, separators=(",", ":"), sort_keys=True, default=str)
        return f"id: {self.seq}\nevent: {self.event}\ndata: {payload}\n\n"


class Subscriber:
    """Non-blocking bounded ring-queue subscriber for EventStreamBridge."""

    def __init__(self, subscriber_id: int, queue_size: int = 256) -> None:
        self.subscriber_id = subscriber_id
        self.queue: deque[EventFrame] = deque(maxlen=max(1, queue_size))
        self.dropped_count: int = 0
        self.closed: bool = False
        self._cond = threading.Condition()

    def push(self, frame: EventFrame) -> bool:
        """Enqueue a frame without blocking. Drops oldest frame if full."""
        with self._cond:
            if self.closed:
                return False
            if self.queue.maxlen is not None and len(self.queue) >= self.queue.maxlen:
                self.dropped_count += 1
            self.queue.append(frame)
            self._cond.notify()
            return True

    def pop(self, timeout: float | None = None) -> EventFrame | None:
        """Pop the next frame, waiting up to `timeout` seconds."""
        with self._cond:
            if not self.queue and not self.closed:
                self._cond.wait(timeout=timeout)
            if self.queue:
                return self.queue.popleft()
            return None

    def drain(self) -> list[EventFrame]:
        """Return and remove all currently queued frames."""
        with self._cond:
            items = list(self.queue)
            self.queue.clear()
            return items

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()


class EventStreamBridge:
    """Streams real-time deltas over SSE from SQLite WAL or mtime fallback."""

    def __init__(
        self,
        ops_dir: Path | str,
        *,
        db_path: Path | str | None = None,
        fallback_paths: list[Path | str] | None = None,
        poll_interval_s: float = 0.015,
        replay_buffer_size: int = 1024,
        subscriber_queue_size: int = 256,
    ) -> None:
        self.ops_dir = Path(ops_dir)
        self.db_path = Path(db_path) if db_path is not None else self.ops_dir / "swarm_state.db"
        self.fallback_paths: list[Path] = (
            [Path(p) for p in fallback_paths]
            if fallback_paths is not None
            else [self.ops_dir / "shifts"]
        )
        self.poll_interval_s = max(0.005, float(poll_interval_s))
        self.subscriber_queue_size = max(1, int(subscriber_queue_size))

        self._lock = threading.Lock()
        self._seq: int = 0
        self._replay: deque[EventFrame] = deque(maxlen=max(1, int(replay_buffer_size)))
        self._subscribers: dict[int, Subscriber] = {}
        self._next_sub_id: int = 1

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._conn: sqlite3.Connection | None = None
        self._table_last_rowid: dict[str, int] = {}
        self._db_seeded: bool = False
        self._file_mtimes: dict[str, int] = {}
        self._mtime_seeded: bool = False
        self._active_mode: str = "sqlite_wal" if self.db_path.is_file() else "mtime_fallback"

    @property
    def mode(self) -> str:
        """Current streaming backend mode: 'sqlite_wal' or 'mtime_fallback'."""
        if self._thread is not None and self._thread.is_alive():
            return self._active_mode
        return "sqlite_wal" if self.db_path.is_file() else "mtime_fallback"

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def format_sse(self, frame: EventFrame) -> str:
        """Format an EventFrame as an SSE wire message."""
        return frame.to_sse()

    def start(self) -> None:
        """Start the background watcher thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        if self.db_path.is_file():
            self._active_mode = "sqlite_wal"
            self._ensure_sqlite_connection()
            if not self._db_seeded:
                self._poll_sqlite(seed_only=True)
        else:
            self._active_mode = "mtime_fallback"
            if not self._mtime_seeded:
                self._poll_mtime(seed_only=True)
        self._thread = threading.Thread(
            target=self._watch_loop,
            name="mc-event-stream-bridge",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the background watcher thread and close all subscribers."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None
        self._close_sqlite_connection()
        with self._lock:
            subs = list(self._subscribers.values())
            self._subscribers.clear()
        for sub in subs:
            sub.close()

    def emit(self, event: str, data: dict[str, Any]) -> EventFrame:
        """Record a monotonic event frame and push non-blocking to all subscribers."""
        with self._lock:
            self._seq += 1
            frame = EventFrame(seq=self._seq, event=event, data=data)
            self._replay.append(frame)
            subs = list(self._subscribers.values())
        for sub in subs:
            sub.push(frame)
        return frame

    def replay_since(self, last_event_id: int | str | None) -> list[EventFrame]:
        """Return buffered frames with seq > last_event_id in exact monotonic order."""
        parsed = _parse_event_id(last_event_id)
        if parsed is None:
            return []
        with self._lock:
            return [frame for frame in self._replay if frame.seq > parsed]

    def subscribe(self, last_event_id: int | str | None = None) -> Subscriber:
        """Register a subscriber, optionally replaying missed frames since last_event_id."""
        with self._lock:
            sub_id = self._next_sub_id
            self._next_sub_id += 1
            sub = Subscriber(subscriber_id=sub_id, queue_size=self.subscriber_queue_size)
            parsed = _parse_event_id(last_event_id)
            if parsed is not None:
                for frame in self._replay:
                    if frame.seq > parsed:
                        sub.push(frame)
            self._subscribers[sub_id] = sub
            return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        """Unregister and close a subscriber."""
        with self._lock:
            self._subscribers.pop(sub.subscriber_id, None)
        sub.close()

    def _watch_loop(self) -> None:
        while not self._stop_event.is_set():
            if self.db_path.is_file():
                if self._active_mode != "sqlite_wal":
                    self._active_mode = "sqlite_wal"
                    self._db_seeded = False
                    self._table_last_rowid.clear()
                self._poll_sqlite(seed_only=not self._db_seeded)
            else:
                if self._active_mode != "mtime_fallback":
                    self._close_sqlite_connection()
                    self._active_mode = "mtime_fallback"
                    self._mtime_seeded = False
                self._poll_mtime(seed_only=not self._mtime_seeded)
            self._stop_event.wait(self.poll_interval_s)

    def _ensure_sqlite_connection(self) -> sqlite3.Connection | None:
        if self._conn is not None:
            return self._conn
        try:
            encoded = quote(self.db_path.resolve().as_posix(), safe="/:")
            uri = f"file:{encoded}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=1.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            self._conn = conn
            return conn
        except sqlite3.Error:
            self._conn = None
            return None

    def _close_sqlite_connection(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _poll_sqlite(self, *, seed_only: bool = False) -> None:
        conn = self._ensure_sqlite_connection()
        if conn is None:
            return
        try:
            tables = [
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
        except sqlite3.Error:
            self._close_sqlite_connection()
            return

        for table in tables:
            quoted = table.replace('"', '""')
            if seed_only or table not in self._table_last_rowid:
                try:
                    row = conn.execute(f'SELECT MAX(rowid) FROM "{quoted}"').fetchone()
                    self._table_last_rowid[table] = int(row[0]) if row and row[0] is not None else 0
                except sqlite3.Error:
                    continue
                continue

            last_rowid = self._table_last_rowid[table]
            try:
                rows = conn.execute(
                    f'SELECT rowid AS __mc_rowid, * FROM "{quoted}" WHERE rowid > ? ORDER BY rowid ASC',
                    (last_rowid,),
                ).fetchall()
            except sqlite3.Error:
                continue

            for row in rows:
                rowid = int(row["__mc_rowid"])
                self._table_last_rowid[table] = rowid
                payload = {
                    key: row[key]
                    for key in row.keys()  # noqa: SIM118
                    if key != "__mc_rowid"
                }
                self.emit(
                    f"{table}.insert",
                    {
                        "table": table,
                        "rowid": rowid,
                        "row": payload,
                        "source": "sqlite_wal",
                    },
                )

        if seed_only:
            self._db_seeded = True

    def _poll_mtime(self, *, seed_only: bool = False) -> None:
        current: dict[str, int] = {}
        for base in self.fallback_paths:
            if not base.exists():
                continue
            if base.is_file():
                try:
                    current[str(base)] = base.stat().st_mtime_ns
                except OSError:
                    continue
            elif base.is_dir():
                for child in base.iterdir():
                    if not child.is_file():
                        continue
                    try:
                        current[str(child)] = child.stat().st_mtime_ns
                    except OSError:
                        continue

        if seed_only:
            self._file_mtimes = current
            self._mtime_seeded = True
            return

        for path_str, mtime_ns in sorted(current.items()):
            prev = self._file_mtimes.get(path_str)
            if prev is None or mtime_ns != prev:
                self._file_mtimes[path_str] = mtime_ns
                p = Path(path_str)
                self.emit(
                    "file.delta",
                    {
                        "path": path_str,
                        "name": p.name,
                        "mtime_ns": mtime_ns,
                        "kind": "created" if prev is None else "modified",
                        "source": "mtime_fallback",
                    },
                )
