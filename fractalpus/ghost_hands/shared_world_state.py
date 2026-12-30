"""Python bridge and fail-closed parity layer for the S0 Shared World-State Fabric."""

from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self, TypeVar

_T = TypeVar("_T")

_SQLITE_LOCK_MAX_ATTEMPTS = 20


def _is_sqlite_lock_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _sqlite_retry(fn: Callable[[], _T], *, max_attempts: int = _SQLITE_LOCK_MAX_ATTEMPTS) -> _T:
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_lock_error(exc) or attempt >= max_attempts:
                raise
            time.sleep(0.005 * attempt + random.uniform(0.0, 0.005))
    raise RuntimeError("unreachable")

__all__ = [
    "AtlasEntry",
    "AtlasLookupResult",
    "FabricMetrics",
    "LeaseResult",
    "ResourceLease",
    "SharedWorldStateFabric",
]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _default_binary_path() -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    exe = "world_state_s0.exe" if os.name == "nt" else "world_state_s0"
    return repo_root / "native" / "world_state_s0" / "target" / "release" / exe


def _compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(slots=True)
class ResourceLease:
    resource_kind: str
    resource_id: str
    agent_id: str
    lease_token: str
    generation: int
    acquired_at_ms: int
    expires_at_ms: int


@dataclass(slots=True)
class AtlasEntry:
    key: str
    kind: str
    payload_json: str
    dirty_hash: str
    author_agent_id: str
    generation: int
    updated_at_ms: int
    ttl_ms: int


@dataclass(slots=True)
class FabricMetrics:
    active_leases: int
    leases_granted: int
    lease_conflicts: int
    atlas_entries: int
    atlas_hits: int
    atlas_misses: int
    atlas_hit_rate: float
    generation: int
    used_native: bool
    binary_sha256: str
    fallback_reason: str


@dataclass(slots=True)
class LeaseResult:
    ok: bool
    status: str
    lease: ResourceLease | None = None
    holder_agent_id: str = ""
    expires_at_ms: int = 0
    generation: int = 0


@dataclass(slots=True)
class AtlasLookupResult:
    ok: bool
    status: str
    entry: AtlasEntry | None = None
    age_ms: int = 0


class SharedWorldStateFabric:
    """Shared multi-agent world-state fabric with native S0 dispatch and pure-Python parity.

    Supports both in-memory thread-safe mode (``db_path=None``) and multi-process
    SQLite WAL mode (``db_path=<path>``) with zero artificial concurrency caps.
    """

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        binary_path: str | Path | None = None,
        expected_sha256: str | None = None,
        prefer_native: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._db_path: Path | None = Path(db_path) if db_path is not None else None
        self._conn: sqlite3.Connection | None = None

        # In-memory parity state (used when db_path is None)
        self._leases: dict[tuple[str, str], ResourceLease] = {}
        self._atlas: dict[str, AtlasEntry] = {}
        self._generation: int = 0
        self._leases_granted: int = 0
        self._lease_conflicts: int = 0
        self._atlas_hits: int = 0
        self._atlas_misses: int = 0

        # Native backend state
        self._proc: subprocess.Popen[str] | None = None
        self._used_native: bool = False
        self._binary_sha256: str = ""
        self._fallback_reason: str = ""

        if self._db_path is not None:
            self._init_sqlite(self._db_path)

        self._init_native(
            binary_path=binary_path,
            expected_sha256=expected_sha256,
            prefer_native=prefer_native,
        )

    @property
    def used_native(self) -> bool:
        return self._used_native

    @property
    def binary_sha256(self) -> str:
        return self._binary_sha256

    @property
    def fallback_reason(self) -> str:
        return self._fallback_reason

    def _init_sqlite(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute("PRAGMA busy_timeout = 30000")

        def _init_schema() -> None:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leases (
                    resource_kind TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    acquired_at_ms INTEGER NOT NULL,
                    expires_at_ms INTEGER NOT NULL,
                    PRIMARY KEY (resource_kind, resource_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS atlas (
                    key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    dirty_hash TEXT NOT NULL,
                    author_agent_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL,
                    ttl_ms INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS counters (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    generation INTEGER NOT NULL,
                    leases_granted INTEGER NOT NULL,
                    lease_conflicts INTEGER NOT NULL,
                    atlas_hits INTEGER NOT NULL,
                    atlas_misses INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO counters
                    (id, generation, leases_granted, lease_conflicts, atlas_hits, atlas_misses)
                VALUES (1, 0, 0, 0, 0, 0)
                """
            )

        _sqlite_retry(_init_schema)
        self._conn = conn

    def _sqlite_tx(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        assert self._conn is not None
        conn = self._conn

        def _attempt() -> _T:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return _sqlite_retry(_attempt)

    def _init_native(
        self,
        *,
        binary_path: str | Path | None,
        expected_sha256: str | None,
        prefer_native: bool,
    ) -> None:
        if not prefer_native:
            self._used_native = False
            self._binary_sha256 = ""
            self._fallback_reason = "native_disabled"
            return

        candidate = Path(binary_path) if binary_path is not None else _default_binary_path()
        if not candidate.is_file():
            self._used_native = False
            self._binary_sha256 = ""
            self._fallback_reason = "binary_not_found"
            return

        actual_sha256 = _compute_sha256(candidate)
        self._binary_sha256 = actual_sha256

        if expected_sha256 is not None and actual_sha256.lower() != expected_sha256.strip().lower():
            self._used_native = False
            self._fallback_reason = "sha256_mismatch"
            return

        try:
            proc = subprocess.Popen(
                [str(candidate)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            self._used_native = False
            self._fallback_reason = f"native_spawn_error:{exc}"
            return

        self._proc = proc
        self._used_native = True
        self._fallback_reason = ""

    def _native_call(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            return None
        try:
            proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                raise BrokenPipeError("native process closed stdout")
            data = json.loads(line)
            if not isinstance(data, dict):
                raise TypeError("native response was not a JSON object")
            return data
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            self._disable_native("native_io_error")
            return None

    def _disable_native(self, reason: str) -> None:
        self._used_native = False
        self._fallback_reason = reason
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass

    def acquire_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        ttl_ms: int,
        now_ms: int | None = None,
    ) -> LeaseResult:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "acquire_lease",
                        "resource_kind": resource_kind,
                        "resource_id": resource_id,
                        "agent_id": agent_id,
                        "ttl_ms": int(ttl_ms),
                        "now_ms": ts,
                    }
                )
                if resp is not None:
                    lease_data = resp.get("lease")
                    lease = ResourceLease(**lease_data) if isinstance(lease_data, dict) else None
                    return LeaseResult(
                        ok=bool(resp.get("ok", False)),
                        status=str(resp.get("status", "UNKNOWN")),
                        lease=lease,
                        holder_agent_id=str(resp.get("holder_agent_id", "")),
                        expires_at_ms=int(resp.get("expires_at_ms", 0)),
                        generation=int(resp.get("generation", 0)),
                    )

            if self._conn is not None:
                return self._sqlite_acquire_lease(resource_kind, resource_id, agent_id, int(ttl_ms), ts)
            return self._mem_acquire_lease(resource_kind, resource_id, agent_id, int(ttl_ms), ts)

    def _mem_acquire_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        ttl_ms: int,
        now_ms: int,
    ) -> LeaseResult:
        key = (resource_kind, resource_id)
        existing = self._leases.get(key)
        if existing is not None and now_ms < existing.expires_at_ms and existing.agent_id != agent_id:
            self._lease_conflicts += 1
            return LeaseResult(
                ok=False,
                status="LEASE_CONFLICT",
                lease=None,
                holder_agent_id=existing.agent_id,
                expires_at_ms=existing.expires_at_ms,
                generation=existing.generation,
            )

        self._generation += 1
        self._leases_granted += 1
        token = existing.lease_token if (existing is not None and existing.agent_id == agent_id) else uuid.uuid4().hex
        lease = ResourceLease(
            resource_kind=resource_kind,
            resource_id=resource_id,
            agent_id=agent_id,
            lease_token=token,
            generation=self._generation,
            acquired_at_ms=now_ms,
            expires_at_ms=now_ms + ttl_ms,
        )
        self._leases[key] = lease
        return LeaseResult(
            ok=True,
            status="LEASE_GRANTED",
            lease=lease,
            holder_agent_id=agent_id,
            expires_at_ms=lease.expires_at_ms,
            generation=lease.generation,
        )

    def _sqlite_acquire_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        ttl_ms: int,
        now_ms: int,
    ) -> LeaseResult:
        def _tx(conn: sqlite3.Connection) -> LeaseResult:
            row = conn.execute(
                """
                SELECT agent_id, lease_token, generation, acquired_at_ms, expires_at_ms
                FROM leases
                WHERE resource_kind = ? AND resource_id = ?
                """,
                (resource_kind, resource_id),
            ).fetchone()

            if row is not None:
                holder, existing_token, existing_gen, _, expires_at = row
                if now_ms < expires_at and holder != agent_id:
                    conn.execute(
                        "UPDATE counters SET lease_conflicts = lease_conflicts + 1 WHERE id = 1"
                    )
                    return LeaseResult(
                        ok=False,
                        status="LEASE_CONFLICT",
                        lease=None,
                        holder_agent_id=holder,
                        expires_at_ms=expires_at,
                        generation=existing_gen,
                    )
                token = existing_token if holder == agent_id else uuid.uuid4().hex
            else:
                token = uuid.uuid4().hex

            conn.execute(
                """
                UPDATE counters
                SET generation = generation + 1, leases_granted = leases_granted + 1
                WHERE id = 1
                """
            )
            gen = int(conn.execute("SELECT generation FROM counters WHERE id = 1").fetchone()[0])
            expires_at_ms = now_ms + ttl_ms
            conn.execute(
                """
                INSERT INTO leases
                    (resource_kind, resource_id, agent_id, lease_token, generation, acquired_at_ms, expires_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(resource_kind, resource_id) DO UPDATE SET
                    agent_id = excluded.agent_id,
                    lease_token = excluded.lease_token,
                    generation = excluded.generation,
                    acquired_at_ms = excluded.acquired_at_ms,
                    expires_at_ms = excluded.expires_at_ms
                """,
                (resource_kind, resource_id, agent_id, token, gen, now_ms, expires_at_ms),
            )
            lease = ResourceLease(
                resource_kind=resource_kind,
                resource_id=resource_id,
                agent_id=agent_id,
                lease_token=token,
                generation=gen,
                acquired_at_ms=now_ms,
                expires_at_ms=expires_at_ms,
            )
            return LeaseResult(
                ok=True,
                status="LEASE_GRANTED",
                lease=lease,
                holder_agent_id=agent_id,
                expires_at_ms=expires_at_ms,
                generation=gen,
            )

        return self._sqlite_tx(_tx)

    def renew_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
        ttl_ms: int,
        now_ms: int | None = None,
    ) -> LeaseResult:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "renew_lease",
                        "resource_kind": resource_kind,
                        "resource_id": resource_id,
                        "agent_id": agent_id,
                        "lease_token": lease_token,
                        "ttl_ms": int(ttl_ms),
                        "now_ms": ts,
                    }
                )
                if resp is not None:
                    lease_data = resp.get("lease")
                    lease = ResourceLease(**lease_data) if isinstance(lease_data, dict) else None
                    return LeaseResult(
                        ok=bool(resp.get("ok", False)),
                        status=str(resp.get("status", "UNKNOWN")),
                        lease=lease,
                        holder_agent_id=str(resp.get("holder_agent_id", "")),
                        expires_at_ms=int(resp.get("expires_at_ms", 0)),
                        generation=int(resp.get("generation", 0)),
                    )

            if self._conn is not None:
                return self._sqlite_renew_lease(
                    resource_kind, resource_id, agent_id, lease_token, int(ttl_ms), ts
                )
            return self._mem_renew_lease(
                resource_kind, resource_id, agent_id, lease_token, int(ttl_ms), ts
            )

    def _mem_renew_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
        ttl_ms: int,
        now_ms: int,
    ) -> LeaseResult:
        key = (resource_kind, resource_id)
        existing = self._leases.get(key)
        if existing is None:
            return LeaseResult(ok=False, status="LEASE_NOT_FOUND")
        if now_ms >= existing.expires_at_ms:
            self._leases.pop(key, None)
            return LeaseResult(
                ok=False,
                status="LEASE_EXPIRED",
                holder_agent_id=existing.agent_id,
                expires_at_ms=existing.expires_at_ms,
                generation=existing.generation,
            )
        if existing.agent_id != agent_id or existing.lease_token != lease_token:
            return LeaseResult(
                ok=False,
                status="LEASE_CONFLICT",
                holder_agent_id=existing.agent_id,
                expires_at_ms=existing.expires_at_ms,
                generation=existing.generation,
            )

        self._generation += 1
        lease = ResourceLease(
            resource_kind=resource_kind,
            resource_id=resource_id,
            agent_id=agent_id,
            lease_token=lease_token,
            generation=self._generation,
            acquired_at_ms=now_ms,
            expires_at_ms=now_ms + ttl_ms,
        )
        self._leases[key] = lease
        return LeaseResult(
            ok=True,
            status="LEASE_RENEWED",
            lease=lease,
            holder_agent_id=agent_id,
            expires_at_ms=lease.expires_at_ms,
            generation=lease.generation,
        )

    def _sqlite_renew_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
        ttl_ms: int,
        now_ms: int,
    ) -> LeaseResult:
        def _tx(conn: sqlite3.Connection) -> LeaseResult:
            row = conn.execute(
                """
                SELECT agent_id, lease_token, generation, expires_at_ms
                FROM leases
                WHERE resource_kind = ? AND resource_id = ?
                """,
                (resource_kind, resource_id),
            ).fetchone()
            if row is None:
                return LeaseResult(ok=False, status="LEASE_NOT_FOUND")

            holder, existing_token, existing_gen, expires_at = row
            if now_ms >= expires_at:
                conn.execute(
                    "DELETE FROM leases WHERE resource_kind = ? AND resource_id = ?",
                    (resource_kind, resource_id),
                )
                return LeaseResult(
                    ok=False,
                    status="LEASE_EXPIRED",
                    holder_agent_id=holder,
                    expires_at_ms=expires_at,
                    generation=existing_gen,
                )
            if holder != agent_id or existing_token != lease_token:
                return LeaseResult(
                    ok=False,
                    status="LEASE_CONFLICT",
                    holder_agent_id=holder,
                    expires_at_ms=expires_at,
                    generation=existing_gen,
                )

            conn.execute("UPDATE counters SET generation = generation + 1 WHERE id = 1")
            gen = int(conn.execute("SELECT generation FROM counters WHERE id = 1").fetchone()[0])
            new_expires = now_ms + ttl_ms
            conn.execute(
                """
                UPDATE leases
                SET generation = ?, acquired_at_ms = ?, expires_at_ms = ?
                WHERE resource_kind = ? AND resource_id = ?
                """,
                (gen, now_ms, new_expires, resource_kind, resource_id),
            )
            lease = ResourceLease(
                resource_kind=resource_kind,
                resource_id=resource_id,
                agent_id=agent_id,
                lease_token=lease_token,
                generation=gen,
                acquired_at_ms=now_ms,
                expires_at_ms=new_expires,
            )
            return LeaseResult(
                ok=True,
                status="LEASE_RENEWED",
                lease=lease,
                holder_agent_id=agent_id,
                expires_at_ms=new_expires,
                generation=gen,
            )

        return self._sqlite_tx(_tx)

    def release_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
    ) -> LeaseResult:
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "release_lease",
                        "resource_kind": resource_kind,
                        "resource_id": resource_id,
                        "agent_id": agent_id,
                        "lease_token": lease_token,
                    }
                )
                if resp is not None:
                    lease_data = resp.get("lease")
                    lease = ResourceLease(**lease_data) if isinstance(lease_data, dict) else None
                    return LeaseResult(
                        ok=bool(resp.get("ok", False)),
                        status=str(resp.get("status", "UNKNOWN")),
                        lease=lease,
                        holder_agent_id=str(resp.get("holder_agent_id", "")),
                        expires_at_ms=int(resp.get("expires_at_ms", 0)),
                        generation=int(resp.get("generation", 0)),
                    )

            if self._conn is not None:
                return self._sqlite_release_lease(resource_kind, resource_id, agent_id, lease_token)
            return self._mem_release_lease(resource_kind, resource_id, agent_id, lease_token)

    def _mem_release_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
    ) -> LeaseResult:
        key = (resource_kind, resource_id)
        existing = self._leases.get(key)
        if existing is None:
            return LeaseResult(ok=False, status="LEASE_NOT_FOUND")
        if existing.agent_id != agent_id or existing.lease_token != lease_token:
            return LeaseResult(
                ok=False,
                status="LEASE_CONFLICT",
                holder_agent_id=existing.agent_id,
                expires_at_ms=existing.expires_at_ms,
                generation=existing.generation,
            )
        self._leases.pop(key, None)
        return LeaseResult(
            ok=True,
            status="LEASE_RELEASED",
            lease=None,
            holder_agent_id=agent_id,
            expires_at_ms=existing.expires_at_ms,
            generation=existing.generation,
        )

    def _sqlite_release_lease(
        self,
        resource_kind: str,
        resource_id: str,
        agent_id: str,
        lease_token: str,
    ) -> LeaseResult:
        def _tx(conn: sqlite3.Connection) -> LeaseResult:
            row = conn.execute(
                """
                SELECT agent_id, lease_token, generation, expires_at_ms
                FROM leases
                WHERE resource_kind = ? AND resource_id = ?
                """,
                (resource_kind, resource_id),
            ).fetchone()
            if row is None:
                return LeaseResult(ok=False, status="LEASE_NOT_FOUND")

            holder, existing_token, existing_gen, expires_at = row
            if holder != agent_id or existing_token != lease_token:
                return LeaseResult(
                    ok=False,
                    status="LEASE_CONFLICT",
                    holder_agent_id=holder,
                    expires_at_ms=expires_at,
                    generation=existing_gen,
                )

            conn.execute(
                "DELETE FROM leases WHERE resource_kind = ? AND resource_id = ?",
                (resource_kind, resource_id),
            )
            return LeaseResult(
                ok=True,
                status="LEASE_RELEASED",
                lease=None,
                holder_agent_id=agent_id,
                expires_at_ms=expires_at,
                generation=existing_gen,
            )

        return self._sqlite_tx(_tx)

    def put_atlas(
        self,
        key: str,
        kind: str,
        payload_json: str,
        dirty_hash: str,
        author_agent_id: str,
        ttl_ms: int,
        now_ms: int | None = None,
    ) -> AtlasEntry:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "put_atlas",
                        "key": key,
                        "kind": kind,
                        "payload_json": payload_json,
                        "dirty_hash": dirty_hash,
                        "author_agent_id": author_agent_id,
                        "ttl_ms": int(ttl_ms),
                        "now_ms": ts,
                    }
                )
                if resp is not None and isinstance(resp.get("entry"), dict):
                    return AtlasEntry(**resp["entry"])

            if self._conn is not None:
                return self._sqlite_put_atlas(
                    key, kind, payload_json, dirty_hash, author_agent_id, int(ttl_ms), ts
                )
            return self._mem_put_atlas(
                key, kind, payload_json, dirty_hash, author_agent_id, int(ttl_ms), ts
            )

    def _mem_put_atlas(
        self,
        key: str,
        kind: str,
        payload_json: str,
        dirty_hash: str,
        author_agent_id: str,
        ttl_ms: int,
        now_ms: int,
    ) -> AtlasEntry:
        self._generation += 1
        entry = AtlasEntry(
            key=key,
            kind=kind,
            payload_json=payload_json,
            dirty_hash=dirty_hash,
            author_agent_id=author_agent_id,
            generation=self._generation,
            updated_at_ms=now_ms,
            ttl_ms=ttl_ms,
        )
        self._atlas[key] = entry
        return entry

    def _sqlite_put_atlas(
        self,
        key: str,
        kind: str,
        payload_json: str,
        dirty_hash: str,
        author_agent_id: str,
        ttl_ms: int,
        now_ms: int,
    ) -> AtlasEntry:
        def _tx(conn: sqlite3.Connection) -> AtlasEntry:
            conn.execute("UPDATE counters SET generation = generation + 1 WHERE id = 1")
            gen = int(conn.execute("SELECT generation FROM counters WHERE id = 1").fetchone()[0])
            conn.execute(
                """
                INSERT INTO atlas
                    (key, kind, payload_json, dirty_hash, author_agent_id, generation, updated_at_ms, ttl_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    kind = excluded.kind,
                    payload_json = excluded.payload_json,
                    dirty_hash = excluded.dirty_hash,
                    author_agent_id = excluded.author_agent_id,
                    generation = excluded.generation,
                    updated_at_ms = excluded.updated_at_ms,
                    ttl_ms = excluded.ttl_ms
                """,
                (key, kind, payload_json, dirty_hash, author_agent_id, gen, now_ms, ttl_ms),
            )
            return AtlasEntry(
                key=key,
                kind=kind,
                payload_json=payload_json,
                dirty_hash=dirty_hash,
                author_agent_id=author_agent_id,
                generation=gen,
                updated_at_ms=now_ms,
                ttl_ms=ttl_ms,
            )

        return self._sqlite_tx(_tx)

    def get_atlas(
        self,
        key: str,
        expected_dirty_hash: str = "",
        now_ms: int | None = None,
    ) -> AtlasLookupResult:
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "get_atlas",
                        "key": key,
                        "expected_dirty_hash": expected_dirty_hash,
                        "now_ms": ts,
                    }
                )
                if resp is not None:
                    entry_data = resp.get("entry")
                    entry = AtlasEntry(**entry_data) if isinstance(entry_data, dict) else None
                    return AtlasLookupResult(
                        ok=bool(resp.get("ok", False)),
                        status=str(resp.get("status", "UNKNOWN")),
                        entry=entry,
                        age_ms=int(resp.get("age_ms", 0)),
                    )

            if self._conn is not None:
                return self._sqlite_get_atlas(key, expected_dirty_hash, ts)
            return self._mem_get_atlas(key, expected_dirty_hash, ts)

    def _mem_get_atlas(
        self,
        key: str,
        expected_dirty_hash: str,
        now_ms: int,
    ) -> AtlasLookupResult:
        entry = self._atlas.get(key)
        if entry is None:
            self._atlas_misses += 1
            return AtlasLookupResult(ok=False, status="ATLAS_MISS", entry=None, age_ms=0)

        age_ms = now_ms - entry.updated_at_ms
        if age_ms > entry.ttl_ms:
            self._atlas.pop(key, None)
            self._atlas_misses += 1
            return AtlasLookupResult(ok=False, status="ATLAS_EXPIRED", entry=None, age_ms=age_ms)

        if expected_dirty_hash and expected_dirty_hash != entry.dirty_hash:
            self._atlas_misses += 1
            return AtlasLookupResult(
                ok=False,
                status="DIRTY_HASH_MISMATCH",
                entry=None,
                age_ms=age_ms,
            )

        self._atlas_hits += 1
        return AtlasLookupResult(ok=True, status="ATLAS_HIT", entry=entry, age_ms=age_ms)

    def _sqlite_get_atlas(
        self,
        key: str,
        expected_dirty_hash: str,
        now_ms: int,
    ) -> AtlasLookupResult:
        def _tx(conn: sqlite3.Connection) -> AtlasLookupResult:
            row = conn.execute(
                """
                SELECT key, kind, payload_json, dirty_hash, author_agent_id, generation, updated_at_ms, ttl_ms
                FROM atlas
                WHERE key = ?
                """,
                (key,),
            ).fetchone()
            if row is None:
                conn.execute("UPDATE counters SET atlas_misses = atlas_misses + 1 WHERE id = 1")
                return AtlasLookupResult(ok=False, status="ATLAS_MISS", entry=None, age_ms=0)

            entry = AtlasEntry(*row)
            age_ms = now_ms - entry.updated_at_ms
            if age_ms > entry.ttl_ms:
                conn.execute("DELETE FROM atlas WHERE key = ?", (key,))
                conn.execute("UPDATE counters SET atlas_misses = atlas_misses + 1 WHERE id = 1")
                return AtlasLookupResult(ok=False, status="ATLAS_EXPIRED", entry=None, age_ms=age_ms)

            if expected_dirty_hash and expected_dirty_hash != entry.dirty_hash:
                conn.execute("UPDATE counters SET atlas_misses = atlas_misses + 1 WHERE id = 1")
                return AtlasLookupResult(
                    ok=False,
                    status="DIRTY_HASH_MISMATCH",
                    entry=None,
                    age_ms=age_ms,
                )

            conn.execute("UPDATE counters SET atlas_hits = atlas_hits + 1 WHERE id = 1")
            return AtlasLookupResult(ok=True, status="ATLAS_HIT", entry=entry, age_ms=age_ms)

        return self._sqlite_tx(_tx)

    def invalidate_atlas(self, key_or_dirty_hash: str) -> int:
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "invalidate_atlas",
                        "key_or_dirty_hash": key_or_dirty_hash,
                    }
                )
                if resp is not None:
                    return int(resp.get("removed_count", 0))

            if self._conn is not None:
                return self._sqlite_invalidate_atlas(key_or_dirty_hash)
            return self._mem_invalidate_atlas(key_or_dirty_hash)

    def _mem_invalidate_atlas(self, key_or_dirty_hash: str) -> int:
        to_delete = [
            k
            for k, entry in self._atlas.items()
            if k == key_or_dirty_hash or entry.dirty_hash == key_or_dirty_hash
        ]
        for k in to_delete:
            self._atlas.pop(k, None)
        return len(to_delete)

    def _sqlite_invalidate_atlas(self, key_or_dirty_hash: str) -> int:
        def _tx(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                "DELETE FROM atlas WHERE key = ? OR dirty_hash = ?",
                (key_or_dirty_hash, key_or_dirty_hash),
            )
            return int(cur.rowcount or 0)

        return self._sqlite_tx(_tx)

    def metrics(self) -> FabricMetrics:
        with self._lock:
            if self._used_native:
                resp = self._native_call({"op": "metrics"})
                if resp is not None:
                    m = resp.get("metrics") if isinstance(resp.get("metrics"), dict) else resp
                    hits = int(m.get("atlas_hits", 0))
                    misses = int(m.get("atlas_misses", 0))
                    total = hits + misses
                    hit_rate = float(hits / total) if total > 0 else 0.0
                    return FabricMetrics(
                        active_leases=int(m.get("active_leases", 0)),
                        leases_granted=int(m.get("leases_granted", 0)),
                        lease_conflicts=int(m.get("lease_conflicts", 0)),
                        atlas_entries=int(m.get("atlas_entries", 0)),
                        atlas_hits=hits,
                        atlas_misses=misses,
                        atlas_hit_rate=hit_rate,
                        generation=int(m.get("generation", 0)),
                        used_native=self._used_native,
                        binary_sha256=self._binary_sha256,
                        fallback_reason=self._fallback_reason,
                    )

            if self._conn is not None:
                return self._sqlite_metrics()
            return self._mem_metrics()

    def _mem_metrics(self) -> FabricMetrics:
        total = self._atlas_hits + self._atlas_misses
        hit_rate = float(self._atlas_hits / total) if total > 0 else 0.0
        return FabricMetrics(
            active_leases=len(self._leases),
            leases_granted=self._leases_granted,
            lease_conflicts=self._lease_conflicts,
            atlas_entries=len(self._atlas),
            atlas_hits=self._atlas_hits,
            atlas_misses=self._atlas_misses,
            atlas_hit_rate=hit_rate,
            generation=self._generation,
            used_native=self._used_native,
            binary_sha256=self._binary_sha256,
            fallback_reason=self._fallback_reason,
        )

    def _sqlite_metrics(self) -> FabricMetrics:
        def _tx(conn: sqlite3.Connection) -> FabricMetrics:
            active_leases = int(conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0])
            atlas_entries = int(conn.execute("SELECT COUNT(*) FROM atlas").fetchone()[0])
            generation, leases_granted, lease_conflicts, atlas_hits, atlas_misses = conn.execute(
                """
                SELECT generation, leases_granted, lease_conflicts, atlas_hits, atlas_misses
                FROM counters
                WHERE id = 1
                """
            ).fetchone()
            total = atlas_hits + atlas_misses
            hit_rate = float(atlas_hits / total) if total > 0 else 0.0
            return FabricMetrics(
                active_leases=active_leases,
                leases_granted=int(leases_granted),
                lease_conflicts=int(lease_conflicts),
                atlas_entries=atlas_entries,
                atlas_hits=int(atlas_hits),
                atlas_misses=int(atlas_misses),
                atlas_hit_rate=hit_rate,
                generation=int(generation),
                used_native=self._used_native,
                binary_sha256=self._binary_sha256,
                fallback_reason=self._fallback_reason,
            )

        return self._sqlite_tx(_tx)

    def close(self) -> None:
        with self._lock:
            self._disable_native(self._fallback_reason)
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
