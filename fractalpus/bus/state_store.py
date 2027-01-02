"""SQLite WAL event-sourced bus state store (pure Python stdlib)."""

from __future__ import annotations

import json
import os
import random
import sqlite3
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar

from fractalpus.bus.wal_compactor import (
    AdaptiveWalCompactor,
    WalCompactionReceipt,
    WalCompactorConfig,
)

_T = TypeVar("_T")

SCHEMA_VERSION = 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shift_cards (
    conversation_id TEXT PRIMARY KEY,
    slot TEXT,
    level TEXT,
    role TEXT,
    status TEXT,
    parent_cid TEXT,
    epic TEXT,
    issue TEXT,
    branch TEXT,
    worktree TEXT,
    updated_utc TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shift_cards_slot ON shift_cards (slot);
CREATE INDEX IF NOT EXISTS idx_shift_cards_status ON shift_cards (status);
CREATE INDEX IF NOT EXISTS idx_shift_cards_parent_cid ON shift_cards (parent_cid);
CREATE INDEX IF NOT EXISTS idx_shift_cards_epic ON shift_cards (epic);
CREATE INDEX IF NOT EXISTS idx_shift_cards_issue ON shift_cards (issue);

CREATE TABLE IF NOT EXISTS forwarding_aliases (
    alias TEXT PRIMARY KEY,
    target_cid TEXT NOT NULL,
    updated_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forwarding_aliases_target_cid ON forwarding_aliases (target_cid);

CREATE TABLE IF NOT EXISTS leases (
    resource_key TEXT PRIMARY KEY,
    owner_cid TEXT NOT NULL,
    acquired_utc TEXT NOT NULL,
    expires_utc TEXT,
    metadata_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leases_owner_cid ON leases (owner_cid);
CREATE INDEX IF NOT EXISTS idx_leases_expires_utc ON leases (expires_utc);

CREATE TABLE IF NOT EXISTS inbox_cursors (
    consumer_cid TEXT PRIMARY KEY,
    cursor_offset INTEGER NOT NULL,
    last_message_id TEXT,
    updated_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bus_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    conversation_id TEXT,
    slot TEXT,
    created_utc TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bus_events_conversation_id ON bus_events (conversation_id);
CREATE INDEX IF NOT EXISTS idx_bus_events_event_type ON bus_events (event_type);
CREATE INDEX IF NOT EXISTS idx_bus_events_created_utc ON bus_events (created_utc);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    normalized = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def default_state_db_path(
    ops_dir: Path | str | None = None,
    *,
    tenant_id: str | None = None,
) -> Path:
    """Return the default SQLite WAL state DB path under ``ops_dir``."""
    base = Path(ops_dir or ".ops")
    if tenant_id is not None:
        from fractalpus.bus.tenant_isolation import (
            assert_within_tenant_root,
            resolve_isolated_ops_dir,
        )

        isolated_ops = resolve_isolated_ops_dir(base, tenant_id)
        return assert_within_tenant_root(isolated_ops / "swarm_state.db", isolated_ops)
    return base / "swarm_state.db"


class BusStateStore:
    """Event-sourced bus state store backed by SQLite in WAL mode."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        ops_dir: Path | str | None = None,
        busy_timeout_ms: int = 5000,
        max_retries: int = 12,
        wal_compactor: AdaptiveWalCompactor | None = None,
        wal_compactor_config: WalCompactorConfig | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_state_db_path(ops_dir)
        self.ops_dir = Path(ops_dir) if ops_dir is not None else self.db_path.parent
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.max_retries = max(1, int(max_retries))
        self._initialized = False
        self.wal_compactor = wal_compactor or AdaptiveWalCompactor(
            self.db_path,
            config=wal_compactor_config,
        )

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        timeout_s = max(0.1, self.busy_timeout_ms / 1000.0)
        conn = sqlite3.connect(str(self.db_path), timeout=timeout_s)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms};")
        if not self._initialized:
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _run_with_retry(self, fn: Callable[[sqlite3.Connection], _T], *, write: bool = False) -> _T:
        last_exc: sqlite3.OperationalError | None = None
        for attempt in range(self.max_retries):
            conn: sqlite3.Connection | None = None
            committed = False
            try:
                conn = self._connect()
                if write:
                    conn.execute("BEGIN IMMEDIATE;")
                result = fn(conn)
                if write:
                    conn.commit()
                    committed = True
                    try:
                        self.wal_compactor.note_write(conn=conn, db_path=self.db_path)
                    except (sqlite3.Error, OSError, ValueError):
                        pass
                return result
            except sqlite3.OperationalError as exc:
                if write and conn is not None and not committed:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt + 1 < self.max_retries:
                    last_exc = exc
                    backoff = min(0.25, 0.005 * (1.5**attempt))
                    time.sleep(backoff + random.uniform(0.0, backoff))
                    continue
                raise
            finally:
                if conn is not None:
                    conn.close()
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("unreachable retry state")

    def compact_wal(
        self,
        *,
        mode: str | None = None,
        force: bool = False,
        allow_truncate: bool = True,
    ) -> WalCompactionReceipt:
        """Run a WAL checkpoint via the attached :class:`AdaptiveWalCompactor`."""
        self._ensure_initialized()
        return self._run_with_retry(
            lambda conn: self.wal_compactor.compact(
                conn=conn,
                db_path=self.db_path,
                mode=mode,
                force=force,
                allow_truncate=allow_truncate,
            ),
            write=False,
        )

    def wal_compaction_stats(self) -> dict[str, Any]:
        """Return cumulative WAL compaction metrics and latest receipt."""
        return self.wal_compactor.stats()

    def _ensure_initialized(self) -> None:
        if not self._initialized:
            self.initialize()

    def initialize(self) -> dict[str, Any]:
        """Create schema tables and indexes idempotently."""
        def _init(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.executescript(_SCHEMA_SQL)
            now = _utc_now_iso()
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, applied_utc) VALUES (?, ?);",
                (SCHEMA_VERSION, now),
            )
            conn.commit()
            mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
            mode = str(mode_row[0]) if mode_row is not None else ""
            ver_row = conn.execute("SELECT MAX(version) FROM schema_migrations;").fetchone()
            version = int(ver_row[0]) if ver_row is not None and ver_row[0] is not None else 0
            return {
                "db_path": str(self.db_path),
                "schema_version": version,
                "journal_mode": mode,
            }

        info = self._run_with_retry(_init, write=False)
        self._initialized = True
        return info

    def journal_mode(self) -> str:
        """Return the active SQLite journal mode."""
        self._ensure_initialized()

        def _query(conn: sqlite3.Connection) -> str:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]) if row is not None else ""

        return self._run_with_retry(_query, write=False)

    def upsert_shift_card(self, card: Mapping[str, Any]) -> dict[str, Any]:
        """Insert or update a shift card record keyed by ``conversation_id``."""
        self._ensure_initialized()
        data = dict(card)
        cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
        if not cid:
            raise ValueError("shift card requires a non-empty conversation_id")
        data["conversation_id"] = cid
        updated_utc = str(data.get("updated_utc") or _utc_now_iso())
        data["updated_utc"] = updated_utc
        payload_json = json.dumps(data, sort_keys=True, ensure_ascii=True)

        def _write(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute(
                """
                INSERT INTO shift_cards (
                    conversation_id, slot, level, role, status,
                    parent_cid, epic, issue, branch, worktree,
                    updated_utc, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    slot = excluded.slot,
                    level = excluded.level,
                    role = excluded.role,
                    status = excluded.status,
                    parent_cid = excluded.parent_cid,
                    epic = excluded.epic,
                    issue = excluded.issue,
                    branch = excluded.branch,
                    worktree = excluded.worktree,
                    updated_utc = excluded.updated_utc,
                    payload_json = excluded.payload_json;
                """,
                (
                    cid,
                    data.get("slot"),
                    data.get("level"),
                    data.get("role"),
                    data.get("status"),
                    data.get("parent_cid"),
                    data.get("epic"),
                    data.get("issue"),
                    data.get("branch"),
                    data.get("worktree"),
                    updated_utc,
                    payload_json,
                ),
            )
            return data

        return self._run_with_retry(_write, write=True)

    def get_shift_card(self, conversation_id: str) -> dict[str, Any] | None:
        """Fetch a shift card by ``conversation_id``."""
        self._ensure_initialized()

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT payload_json FROM shift_cards WHERE conversation_id = ?;",
                (conversation_id,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(str(row["payload_json"]))

        return self._run_with_retry(_query, write=False)

    def list_shift_cards(
        self,
        *,
        status: str | None = None,
        parent_cid: str | None = None,
        slot: str | None = None,
        epic: str | None = None,
        issue: str | None = None,
    ) -> list[dict[str, Any]]:
        """List shift cards matching the provided optional filters."""
        self._ensure_initialized()
        clauses: list[str] = []
        params: list[Any] = []
        for col, val in (
            ("status", status),
            ("parent_cid", parent_cid),
            ("slot", slot),
            ("epic", epic),
            ("issue", issue),
        ):
            if val is not None:
                clauses.append(f"{col} = ?")
                params.append(val)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT payload_json FROM shift_cards {where_sql} ORDER BY updated_utc DESC, conversation_id ASC;"

        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [json.loads(str(row["payload_json"])) for row in rows]

        return self._run_with_retry(_query, write=False)

    def upsert_forwarding_alias(
        self,
        alias: str,
        target_cid: str,
        *,
        updated_utc: str | None = None,
    ) -> None:
        """Insert or update a forwarding alias mapping."""
        self._ensure_initialized()
        ts = updated_utc or _utc_now_iso()

        def _write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO forwarding_aliases (alias, target_cid, updated_utc)
                VALUES (?, ?, ?)
                ON CONFLICT(alias) DO UPDATE SET
                    target_cid = excluded.target_cid,
                    updated_utc = excluded.updated_utc;
                """,
                (alias, target_cid, ts),
            )

        self._run_with_retry(_write, write=True)

    def resolve_forwarding_alias(self, alias: str) -> str | None:
        """Resolve a forwarding alias to its target conversation ID."""
        self._ensure_initialized()

        def _query(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT target_cid FROM forwarding_aliases WHERE alias = ?;",
                (alias,),
            ).fetchone()
            return str(row["target_cid"]) if row is not None else None

        return self._run_with_retry(_query, write=False)

    def acquire_lease(
        self,
        resource_key: str,
        owner_cid: str,
        *,
        ttl_s: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> bool:
        """Acquire or renew a lease if unheld, expired, or already owned by ``owner_cid``."""
        self._ensure_initialized()
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=ttl_s)).isoformat() if ttl_s is not None else None
        meta_json = json.dumps(dict(metadata) if metadata is not None else {}, sort_keys=True, ensure_ascii=True)

        def _write(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT owner_cid, expires_utc FROM leases WHERE resource_key = ?;",
                (resource_key,),
            ).fetchone()
            if row is not None:
                existing_owner = str(row["owner_cid"])
                existing_exp = _parse_iso(str(row["expires_utc"]) if row["expires_utc"] is not None else None)
                is_expired = existing_exp is not None and existing_exp <= now_dt
                if existing_owner != owner_cid and not is_expired:
                    return False
                conn.execute(
                    """
                    UPDATE leases
                    SET owner_cid = ?, acquired_utc = ?, expires_utc = ?, metadata_json = ?
                    WHERE resource_key = ?;
                    """,
                    (owner_cid, now_iso, expires_iso, meta_json, resource_key),
                )
                return True
            conn.execute(
                """
                INSERT INTO leases (resource_key, owner_cid, acquired_utc, expires_utc, metadata_json)
                VALUES (?, ?, ?, ?, ?);
                """,
                (resource_key, owner_cid, now_iso, expires_iso, meta_json),
            )
            return True

        return self._run_with_retry(_write, write=True)

    def release_lease(self, resource_key: str, owner_cid: str | None = None) -> bool:
        """Release a lease, optionally restricting release to ``owner_cid``."""
        self._ensure_initialized()

        def _write(conn: sqlite3.Connection) -> bool:
            if owner_cid is None:
                cur = conn.execute("DELETE FROM leases WHERE resource_key = ?;", (resource_key,))
            else:
                cur = conn.execute(
                    "DELETE FROM leases WHERE resource_key = ? AND owner_cid = ?;",
                    (resource_key, owner_cid),
                )
            return cur.rowcount > 0

        return self._run_with_retry(_write, write=True)

    def get_lease(self, resource_key: str) -> dict[str, Any] | None:
        """Return lease state for ``resource_key`` if present and not expired."""
        self._ensure_initialized()
        now_dt = datetime.now(timezone.utc)

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT resource_key, owner_cid, acquired_utc, expires_utc, metadata_json
                FROM leases WHERE resource_key = ?;
                """,
                (resource_key,),
            ).fetchone()
            if row is None:
                return None
            exp_raw = str(row["expires_utc"]) if row["expires_utc"] is not None else None
            exp_dt = _parse_iso(exp_raw)
            if exp_dt is not None and exp_dt <= now_dt:
                return None
            return {
                "resource_key": str(row["resource_key"]),
                "owner_cid": str(row["owner_cid"]),
                "acquired_utc": str(row["acquired_utc"]),
                "expires_utc": exp_raw,
                "metadata": json.loads(str(row["metadata_json"])),
            }

        return self._run_with_retry(_query, write=False)

    def upsert_inbox_cursor(
        self,
        consumer_cid: str,
        cursor_offset: int,
        *,
        last_message_id: str = "",
        updated_utc: str | None = None,
    ) -> None:
        """Insert or update an inbox cursor for ``consumer_cid``."""
        self._ensure_initialized()
        ts = updated_utc or _utc_now_iso()

        def _write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO inbox_cursors (consumer_cid, cursor_offset, last_message_id, updated_utc)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(consumer_cid) DO UPDATE SET
                    cursor_offset = excluded.cursor_offset,
                    last_message_id = excluded.last_message_id,
                    updated_utc = excluded.updated_utc;
                """,
                (consumer_cid, int(cursor_offset), str(last_message_id), ts),
            )

        self._run_with_retry(_write, write=True)

    def get_inbox_cursor(self, consumer_cid: str) -> dict[str, Any] | None:
        """Fetch an inbox cursor record for ``consumer_cid``."""
        self._ensure_initialized()

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT consumer_cid, cursor_offset, last_message_id, updated_utc
                FROM inbox_cursors WHERE consumer_cid = ?;
                """,
                (consumer_cid,),
            ).fetchone()
            if row is None:
                return None
            return {
                "consumer_cid": str(row["consumer_cid"]),
                "cursor_offset": int(row["cursor_offset"]),
                "last_message_id": str(row["last_message_id"] or ""),
                "updated_utc": str(row["updated_utc"]),
            }

        return self._run_with_retry(_query, write=False)

    def append_event(
        self,
        event_type: str,
        *,
        conversation_id: str = "",
        slot: str = "",
        payload: Mapping[str, Any] | None = None,
        created_utc: str | None = None,
    ) -> int:
        """Append an immutable event to ``bus_events`` and return its row ID."""
        self._ensure_initialized()
        ts = created_utc or _utc_now_iso()
        payload_json = json.dumps(dict(payload) if payload is not None else {}, sort_keys=True, ensure_ascii=True)

        def _write(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                INSERT INTO bus_events (event_type, conversation_id, slot, created_utc, payload_json)
                VALUES (?, ?, ?, ?, ?);
                """,
                (event_type, conversation_id, slot, ts, payload_json),
            )
            return int(cur.lastrowid or 0)

        return self._run_with_retry(_write, write=True)

    def list_events(
        self,
        *,
        conversation_id: str | None = None,
        event_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List recent bus events ordered by ascending event ID."""
        self._ensure_initialized()
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id is not None:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT id, event_type, conversation_id, slot, created_utc, payload_json "
            f"FROM bus_events {where_sql} ORDER BY id DESC LIMIT ?;"
        )
        params.append(max(0, int(limit)))

        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(sql, tuple(params)).fetchall()
            items = [
                {
                    "id": int(row["id"]),
                    "event_type": str(row["event_type"]),
                    "conversation_id": str(row["conversation_id"] or ""),
                    "slot": str(row["slot"] or ""),
                    "created_utc": str(row["created_utc"]),
                    "payload": json.loads(str(row["payload_json"])),
                }
                for row in rows
            ]
            items.reverse()
            return items

        return self._run_with_retry(_query, write=False)

    def migrate_legacy_json_to_store(self, *, ops_dir: Path | str | None = None) -> dict[str, Any]:
        """Idempotently import legacy shift card and inbox cursor JSON files."""
        self._ensure_initialized()
        root = Path(ops_dir) if ops_dir is not None else self.ops_dir
        shifts_dir = root / "shifts"
        inbox_dir = root / "bus_inbox"
        migrated_cards = 0
        migrated_cursors = 0
        skipped_files = 0

        if shifts_dir.is_dir():
            for path in sorted(shifts_dir.glob("*.json")):
                if path.name.endswith(".lock.lock") or path.name.endswith(".tmp"):
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    skipped_files += 1
                    continue
                if not isinstance(raw, dict):
                    skipped_files += 1
                    continue
                if not (raw.get("conversation_id") or raw.get("cid")):
                    raw["conversation_id"] = path.stem
                self.upsert_shift_card(raw)
                migrated_cards += 1

        if inbox_dir.is_dir():
            for path in sorted(inbox_dir.glob("*.cursor.json")):
                if path.name.endswith(".lock.lock") or path.name.endswith(".tmp"):
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    skipped_files += 1
                    continue
                if not isinstance(raw, dict):
                    skipped_files += 1
                    continue
                consumer_cid = str(raw.get("consumer_cid") or path.name[: -len(".cursor.json")])
                offset = int(raw.get("cursor_offset") or raw.get("offset") or 0)
                last_msg_id = str(raw.get("last_message_id") or "")
                updated_utc = str(raw.get("updated_utc") or _utc_now_iso())
                self.upsert_inbox_cursor(
                    consumer_cid,
                    offset,
                    last_message_id=last_msg_id,
                    updated_utc=updated_utc,
                )
                migrated_cursors += 1

        return {
            "ops_dir": str(root),
            "migrated_cards": migrated_cards,
            "migrated_cursors": migrated_cursors,
            "skipped_files": skipped_files,
        }

    def project_card_json(self, conversation_id: str, *, shifts_dir: Path | str | None = None) -> Path | None:
        """Atomically write a shift card JSON projection without creating lock files."""
        card = self.get_shift_card(conversation_id)
        if card is None:
            return None
        target_dir = Path(shifts_dir) if shifts_dir is not None else (self.ops_dir / "shifts")
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / f"{conversation_id}.json"
        payload = json.dumps(card, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=f".{conversation_id}.", suffix=".tmp", dir=str(target_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
            os.replace(tmp_name, target_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target_path


def get_state_store(
    db_path: Path | str | None = None,
    *,
    ops_dir: Path | str | None = None,
    busy_timeout_ms: int = 5000,
    max_retries: int = 12,
    wal_compactor: AdaptiveWalCompactor | None = None,
    wal_compactor_config: WalCompactorConfig | None = None,
) -> BusStateStore:
    """Create and initialize a :class:`BusStateStore` instance."""
    store = BusStateStore(
        db_path=db_path,
        ops_dir=ops_dir,
        busy_timeout_ms=busy_timeout_ms,
        max_retries=max_retries,
        wal_compactor=wal_compactor,
        wal_compactor_config=wal_compactor_config,
    )
    store.initialize()
    return store


def migrate_legacy_json_to_store(
    *,
    ops_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Convenience wrapper to migrate legacy JSON state into SQLite WAL."""
    store = get_state_store(db_path=db_path, ops_dir=ops_dir)
    return store.migrate_legacy_json_to_store(ops_dir=ops_dir)


def project_card_json(
    conversation_id: str,
    *,
    shifts_dir: Path | str | None = None,
    ops_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> Path | None:
    """Convenience wrapper to project a shift card from SQLite to JSON atomically."""
    store = get_state_store(db_path=db_path, ops_dir=ops_dir)
    return store.project_card_json(conversation_id, shifts_dir=shifts_dir)


_INITIALIZED_DB_PATHS: set[str] = set()


def record_bus_event_safe(
    event_type: str,
    *,
    conversation_id: str = "",
    slot: str = "",
    payload: Mapping[str, Any] | None = None,
    created_utc: str | None = None,
    db_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> int | None:
    """Best-effort event append that returns the event ID or ``None`` on error."""
    try:
        resolved_path = Path(db_path) if db_path is not None else default_state_db_path(ops_dir)
        key = str(resolved_path.resolve())
        store = BusStateStore(db_path=resolved_path, ops_dir=ops_dir)
        if key in _INITIALIZED_DB_PATHS and resolved_path.is_file():
            store._initialized = True
        else:
            store.initialize()
            _INITIALIZED_DB_PATHS.add(key)
        return store.append_event(
            event_type,
            conversation_id=conversation_id,
            slot=slot,
            payload=payload,
            created_utc=created_utc,
        )
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return None
