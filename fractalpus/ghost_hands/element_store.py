from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

__all__ = [
    "DEFAULT_DRIFT_HALF_LIFE_SEC",
    "ElementRecord",
    "ElementSearchHit",
    "ElementStore",
    "SharedElementAnchor",
    "compute_drift_decayed_confidence",
    "compute_semantic_fingerprint",
]

DEFAULT_DRIFT_HALF_LIFE_SEC: float = 86400.0

_STABLE_SEMANTIC_ATTRS: frozenset[str] = frozenset(
    {
        "role",
        "data-action",
        "data-testid",
        "aria-label",
        "name",
        "type",
        "action",
        "source",
    }
)
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)
_HEX_SESSION_TOKEN_RE = re.compile(r"\b[0-9a-f]{16,}\b", re.IGNORECASE)
_KV_TOKEN_RE = re.compile(
    r"""([A-Za-z_][A-Za-z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"']+))"""
)

_T = TypeVar("_T")


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    latency_ms: float = 0.0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.element_store"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            latency_ms=float(latency_ms),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _collapse_norm(value: Any) -> str:
    """Lowercase and collapse consecutive whitespace."""
    return " ".join(str(value).lower().split())


def _normalize_attr_value(value: Any) -> str:
    """Normalize a stable attribute value by stripping UUIDs and long hex tokens."""
    text = str(value).lower()
    text = _UUID_RE.sub("", text)
    text = _HEX_SESSION_TOKEN_RE.sub("", text)
    return " ".join(text.split())


def _extract_stable_attrs(attrs: str) -> list[tuple[str, str]]:
    """Extract sorted stable semantic (key, value) pairs from JSON or k=v strings."""
    if not attrs:
        return []
    stripped = str(attrs).strip()
    if not stripped:
        return []

    stable: dict[str, str] = {}
    parsed_json: dict[Any, Any] | None = None
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            candidate = json.loads(stripped)
            if isinstance(candidate, dict):
                parsed_json = candidate
        except (ValueError, TypeError):
            parsed_json = None

    if parsed_json is not None:
        for raw_key, raw_val in parsed_json.items():
            key = str(raw_key).strip().lower()
            if key in _STABLE_SEMANTIC_ATTRS and raw_val is not None:
                norm_val = _normalize_attr_value(raw_val)
                if norm_val:
                    stable[key] = norm_val
    else:
        for match in _KV_TOKEN_RE.finditer(stripped):
            key = match.group(1).strip().lower()
            if key not in _STABLE_SEMANTIC_ATTRS:
                continue
            if match.group(2) is not None:
                raw_val = match.group(2)
            elif match.group(3) is not None:
                raw_val = match.group(3)
            else:
                raw_val = match.group(4) or ""
            norm_val = _normalize_attr_value(raw_val)
            if norm_val:
                stable[key] = norm_val

    return sorted(stable.items())


def compute_semantic_fingerprint(
    role_tag: str,
    attrs: str = "",
    visible_text: str = "",
    *,
    app_family: str = "",
    semantic_intent: str = "",
) -> str:
    """Compute a deterministic 64-char lowercase hex SHA-256 semantic fingerprint."""
    payload = {
        "app_family": _collapse_norm(app_family),
        "role_tag": _collapse_norm(role_tag),
        "semantic_intent": _collapse_norm(semantic_intent),
        "stable_attrs": _extract_stable_attrs(attrs),
        "visible_text": _collapse_norm(visible_text),
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_drift_decayed_confidence(
    base_confidence: float,
    elapsed_sec: float,
    *,
    half_life_sec: float = DEFAULT_DRIFT_HALF_LIFE_SEC,
    fail_count: int = 0,
) -> float:
    """Compute deterministic drift-decayed confidence with failure penalty."""
    base = max(0.0, min(1.0, float(base_confidence)))
    dt = max(0.0, float(elapsed_sec))
    hl = max(1e-6, float(half_life_sec))
    fails = max(0, int(fail_count))
    ratio = dt / hl
    time_decay = 0.0 if ratio > 1074.0 else (2.0 ** (-ratio))
    fail_penalty = 0.65 ** fails
    return round(max(0.0, min(1.0, base * time_decay * fail_penalty)), 6)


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
    semantic_fingerprint: str = ""
    app_family: str = ""
    base_confidence: float = 1.0
    drift_half_life_sec: float = DEFAULT_DRIFT_HALF_LIFE_SEC
    shared_reuse_count: int = 0
    roi_norm_milli: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class SharedElementAnchor:
    """Cross-app semantic element match annotated with drift-decayed confidence."""

    record: ElementRecord
    semantic_fingerprint: str
    app_family: str
    base_confidence: float
    decayed_confidence: float
    drift_age_sec: float
    exact_fingerprint_match: bool
    cross_app_reuse: bool
    shared_reuse_count: int
    roi_norm_milli: tuple[int, int, int, int] | None = None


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

    row_keys = set(row.keys())
    semantic_fingerprint = (
        str(row["semantic_fingerprint"])
        if "semantic_fingerprint" in row_keys and row["semantic_fingerprint"] is not None
        else ""
    )
    app_family = (
        str(row["app_family"])
        if "app_family" in row_keys and row["app_family"] is not None
        else ""
    )
    base_confidence = (
        float(row["base_confidence"])
        if "base_confidence" in row_keys and row["base_confidence"] is not None
        else 1.0
    )
    drift_half_life_sec = (
        float(row["drift_half_life_sec"])
        if "drift_half_life_sec" in row_keys and row["drift_half_life_sec"] is not None
        else DEFAULT_DRIFT_HALF_LIFE_SEC
    )
    shared_reuse_count = (
        int(row["shared_reuse_count"])
        if "shared_reuse_count" in row_keys and row["shared_reuse_count"] is not None
        else 0
    )
    roi_norm_milli: tuple[int, int, int, int] | None = None
    if "roi_norm_milli_json" in row_keys and row["roi_norm_milli_json"] is not None:
        raw_roi = json.loads(row["roi_norm_milli_json"])
        if isinstance(raw_roi, (list, tuple)) and len(raw_roi) == 4:
            roi_norm_milli = (int(raw_roi[0]), int(raw_roi[1]), int(raw_roi[2]), int(raw_roi[3]))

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
        semantic_fingerprint=semantic_fingerprint,
        app_family=app_family,
        base_confidence=base_confidence,
        drift_half_life_sec=drift_half_life_sec,
        shared_reuse_count=shared_reuse_count,
        roi_norm_milli=roi_norm_milli,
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
                    semantic_fingerprint TEXT NOT NULL DEFAULT '',
                    app_family TEXT NOT NULL DEFAULT '',
                    base_confidence REAL NOT NULL DEFAULT 1.0,
                    drift_half_life_sec REAL NOT NULL DEFAULT 86400.0,
                    shared_reuse_count INTEGER NOT NULL DEFAULT 0,
                    roi_norm_milli_json TEXT,
                    UNIQUE(app_origin, route_pattern, element_key)
                )
                """
            )
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(ui_elements_meta)").fetchall()
            }
            migrations = (
                ("semantic_fingerprint", "TEXT NOT NULL DEFAULT ''"),
                ("app_family", "TEXT NOT NULL DEFAULT ''"),
                ("base_confidence", "REAL NOT NULL DEFAULT 1.0"),
                ("drift_half_life_sec", f"REAL NOT NULL DEFAULT {DEFAULT_DRIFT_HALF_LIFE_SEC}"),
                ("shared_reuse_count", "INTEGER NOT NULL DEFAULT 0"),
                ("roi_norm_milli_json", "TEXT"),
            )
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    conn.execute(
                        f"ALTER TABLE ui_elements_meta ADD COLUMN {col_name} {col_def}"
                    )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ui_elements_semantic_fp
                ON ui_elements_meta(semantic_fingerprint, app_family, demoted)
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
        app_family: str = "",
        semantic_intent: str = "",
        semantic_fingerprint: str | None = None,
        base_confidence: float = 1.0,
        drift_half_life_sec: float = DEFAULT_DRIFT_HALF_LIFE_SEC,
        roi_norm_milli: tuple[int, int, int, int] | None = None,
    ) -> ElementRecord:
        """Insert or update an element record while preserving usage/failure counters."""
        bbox_json = json.dumps(bbox) if bbox is not None else None
        locator_json = json.dumps(locator) if locator is not None else None
        roi_norm_milli_json: str | None = None
        if roi_norm_milli is not None:
            from fractalpus.ghost_hands.gta1_grounding_judge import RoiNormMilli

            validated_roi = RoiNormMilli.from_tuple(roi_norm_milli)
            roi_norm_milli_json = json.dumps(list(validated_roi.to_tuple()))
        ts = time.time() if last_verified_at is None else float(last_verified_at)
        norm_fp = (semantic_fingerprint or "").strip().lower()
        if not norm_fp:
            norm_fp = compute_semantic_fingerprint(
                role_tag,
                attrs,
                visible_text,
                app_family=app_family,
                semantic_intent=semantic_intent,
            )
        norm_app_family = str(app_family)
        clamped_base_conf = max(0.0, min(1.0, float(base_confidence)))
        clamped_half_life = max(1e-6, float(drift_half_life_sec))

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
                    last_verified_at,
                    semantic_fingerprint,
                    app_family,
                    base_confidence,
                    drift_half_life_sec,
                    roi_norm_milli_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(app_origin, route_pattern, element_key) DO UPDATE SET
                    role_tag = excluded.role_tag,
                    attrs = excluded.attrs,
                    visible_text = excluded.visible_text,
                    bbox_json = excluded.bbox_json,
                    viewport_hash = excluded.viewport_hash,
                    locator_json = excluded.locator_json,
                    last_verified_at = excluded.last_verified_at,
                    semantic_fingerprint = excluded.semantic_fingerprint,
                    app_family = excluded.app_family,
                    base_confidence = excluded.base_confidence,
                    drift_half_life_sec = excluded.drift_half_life_sec,
                    roi_norm_milli_json = excluded.roi_norm_milli_json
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
                    norm_fp,
                    norm_app_family,
                    clamped_base_conf,
                    clamped_half_life,
                    roi_norm_milli_json,
                ),
            )
            row = conn.execute(
                """
                SELECT
                    id, app_origin, route_pattern, element_key, role_tag,
                    attrs, visible_text, bbox_json, viewport_hash, locator_json,
                    use_count, fail_count, demoted, last_verified_at,
                    semantic_fingerprint, app_family, base_confidence,
                    drift_half_life_sec, shared_reuse_count, roi_norm_milli_json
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

        t0 = time.perf_counter()
        record = self._run_write(_op)
        _emit_organ_decision_effect(
            action="upsert",
            consumer_id="ghost_hands.element_store.tier0_cache_consumer",
            activation_mechanism="fractalpus/ghost_hands/element_store.py:upsert",
            before="element_unindexed",
            after=f"upserted:{record.element_key}",
            receipt_id=f"upsert:{record.id or record.element_key}",
            effective=True,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return record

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
                m.semantic_fingerprint, m.app_family, m.base_confidence,
                m.drift_half_life_sec, m.shared_reuse_count, m.roi_norm_milli_json,
                bm25(ui_elements_fts, 5.0, 3.0, 1.0) AS raw_bm25
            FROM ui_elements_fts
            CROSS JOIN ui_elements_meta m ON m.id = ui_elements_fts.rowid
            WHERE {where_sql}
            ORDER BY raw_bm25 ASC, m.id ASC
            LIMIT ?
        """

        t0 = time.perf_counter()

        def _op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(sql, params).fetchall()

        rows = self._run_read(_op)
        hits: list[ElementSearchHit] = []
        if rows:
            # Negate SQLite bm25() output so higher bm25_score indicates a stronger match.
            scores = [max(0.0, -float(row["raw_bm25"])) for row in rows]
            s1 = scores[0]
            if len(scores) == 1:
                top_gap = 1.0 if s1 > 0.0 else 0.0
            else:
                s2 = scores[1]
                top_gap = max(0.0, min(1.0, (s1 - s2) / s1)) if s1 > 0.0 else 0.0
            top_clarity = math.sqrt(top_gap)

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
        _emit_organ_decision_effect(
            action="search",
            consumer_id="ghost_hands.grounding_cascade.element_search_consumer",
            activation_mechanism="fractalpus/ghost_hands/element_store.py:search",
            before="query_unmatched",
            after=f"hits:{len(hits)}",
            receipt_id=f"search:{len(hits)}",
            effective=bool(hits),
            latency_ms=(time.perf_counter() - t0) * 1000.0,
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
        t0 = time.perf_counter()
        hits = self.search(
            query,
            app_origin=app_origin,
            route_pattern=route_pattern,
            viewport_hash=viewport_hash,
            limit=2,
            include_demoted=False,
        )
        top: ElementSearchHit | None = None
        if hits:
            candidate = hits[0]
            if (
                not candidate.record.demoted
                and candidate.record.fail_count < self.max_fail_count
                and candidate.record.viewport_hash == viewport_hash
                and candidate.bbox_valid
                and candidate.confidence >= min_confidence
            ):
                top = candidate
        _emit_organ_decision_effect(
            action="lookup_tier0",
            consumer_id="ghost_hands.grounding_cascade.tier0_consumer",
            activation_mechanism="fractalpus/ghost_hands/element_store.py:lookup_tier0",
            before="tier0_miss",
            after="tier0_hit" if top is not None else "tier0_miss",
            receipt_id=f"tier0:{top.record.element_key if top is not None else 'miss'}",
            effective=top is not None,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return top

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
                    use_count, fail_count, demoted, last_verified_at,
                    semantic_fingerprint, app_family, base_confidence,
                    drift_half_life_sec, shared_reuse_count, roi_norm_milli_json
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

        def _op(conn: sqlite3.Connection) -> tuple[int, int]:
            cursor = conn.execute(
                """
                UPDATE ui_elements_meta
                SET
                    fail_count = fail_count + 1,
                    demoted = CASE WHEN fail_count + 1 >= ? THEN 1 ELSE demoted END
                WHERE app_origin = ? AND route_pattern = ? AND element_key = ?
                """,
                (self.max_fail_count, app_origin, route_pattern, element_key),
            )
            updated = max(0, int(cursor.rowcount or 0))
            if updated <= 0:
                return (0, 0)
            row = conn.execute(
                """
                SELECT fail_count
                FROM ui_elements_meta
                WHERE app_origin = ? AND route_pattern = ? AND element_key = ?
                """,
                (app_origin, route_pattern, element_key),
            ).fetchone()
            return (updated, int(row["fail_count"]) if row is not None else 0)

        t0 = time.perf_counter()
        updated, count = self._run_write(_op)
        effective = updated > 0
        _emit_organ_decision_effect(
            action="record_failure",
            consumer_id="ghost_hands.element_store.demotion_consumer",
            activation_mechanism="fractalpus/ghost_hands/element_store.py:record_failure",
            before="fail_unrecorded",
            after=f"fail_count:{count}" if effective else "updated:0",
            receipt_id=f"fail:{element_key}:{count}" if effective else f"fail:{element_key}:not_found",
            effective=effective,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            detail={
                "updated": updated,
                "status": "updated" if effective else "not_found",
                "fail_count": count,
            },
        )
        return count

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

        t0 = time.perf_counter()
        use_count = self._run_write(_op)
        _emit_organ_decision_effect(
            action="record_success",
            consumer_id="ghost_hands.element_store.confidence_consumer",
            activation_mechanism="fractalpus/ghost_hands/element_store.py:record_success",
            before="use_unrecorded",
            after=f"use_count:{use_count}",
            receipt_id=f"success:{element_key}:{use_count}",
            effective=use_count > 0,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return use_count

    def lookup_shared_anchor(
        self,
        *,
        semantic_fingerprint: str | None = None,
        query: str | None = None,
        role_tag: str = "",
        attrs: str = "",
        visible_text: str = "",
        app_family: str | None = None,
        semantic_intent: str = "",
        requesting_app_origin: str | None = None,
        min_decayed_confidence: float = 0.50,
        now: float | None = None,
        limit: int = 5,
        include_demoted: bool = False,
    ) -> list[SharedElementAnchor]:
        """Find cross-app semantic element anchors ranked by match quality and decay."""
        if limit <= 0:
            return []

        t0 = time.perf_counter()
        ts = time.time() if now is None else float(now)
        target_fp = (semantic_fingerprint or "").strip().lower()
        if not target_fp and any(
            str(part).strip() for part in (role_tag, attrs, visible_text, semantic_intent)
        ):
            target_fp = compute_semantic_fingerprint(
                role_tag,
                attrs,
                visible_text,
                app_family=app_family or "",
                semantic_intent=semantic_intent,
            )

        anchors: list[SharedElementAnchor] = []
        seen_keys: set[tuple[str, str, str]] = set()

        if target_fp:
            clauses = ["semantic_fingerprint = ?"]
            params: list[Any] = [target_fp]
            if app_family is not None:
                clauses.append("app_family = ?")
                params.append(app_family)
            if not include_demoted:
                clauses.append("demoted = 0")
            where_sql = " AND ".join(clauses)
            sql = f"""
                SELECT
                    id, app_origin, route_pattern, element_key, role_tag,
                    attrs, visible_text, bbox_json, viewport_hash, locator_json,
                    use_count, fail_count, demoted, last_verified_at,
                    semantic_fingerprint, app_family, base_confidence,
                    drift_half_life_sec, shared_reuse_count, roi_norm_milli_json
                FROM ui_elements_meta
                WHERE {where_sql}
            """

            def _op_exact(conn: sqlite3.Connection) -> list[sqlite3.Row]:
                return conn.execute(sql, params).fetchall()

            for row in self._run_read(_op_exact):
                record, _ = _row_to_record(row)
                key = (record.app_origin, record.route_pattern, record.element_key)
                seen_keys.add(key)
                drift_age_sec = max(0.0, ts - record.last_verified_at)
                decayed = compute_drift_decayed_confidence(
                    record.base_confidence,
                    drift_age_sec,
                    half_life_sec=record.drift_half_life_sec,
                    fail_count=record.fail_count,
                )
                if decayed < min_decayed_confidence:
                    continue
                anchors.append(
                    SharedElementAnchor(
                        record=record,
                        semantic_fingerprint=record.semantic_fingerprint,
                        app_family=record.app_family,
                        base_confidence=record.base_confidence,
                        decayed_confidence=decayed,
                        drift_age_sec=drift_age_sec,
                        exact_fingerprint_match=True,
                        cross_app_reuse=bool(
                            requesting_app_origin
                            and record.app_origin != requesting_app_origin
                        ),
                        shared_reuse_count=record.shared_reuse_count,
                        roi_norm_milli=record.roi_norm_milli,
                    )
                )

        if query and len(anchors) < limit:
            fts_hits = self.search(
                query,
                limit=max(limit * 3, 10),
                include_demoted=include_demoted,
            )
            for hit in fts_hits:
                record = hit.record
                key = (record.app_origin, record.route_pattern, record.element_key)
                if key in seen_keys:
                    continue
                if app_family is not None and record.app_family != app_family:
                    continue
                seen_keys.add(key)
                drift_age_sec = max(0.0, ts - record.last_verified_at)
                raw_decayed = compute_drift_decayed_confidence(
                    record.base_confidence,
                    drift_age_sec,
                    half_life_sec=record.drift_half_life_sec,
                    fail_count=record.fail_count,
                )
                exact_match = bool(target_fp and record.semantic_fingerprint == target_fp)
                if exact_match:
                    decayed = raw_decayed
                else:
                    scale = max(0.5, float(hit.confidence))
                    decayed = round(max(0.0, min(1.0, raw_decayed * scale)), 6)
                if decayed < min_decayed_confidence:
                    continue
                anchors.append(
                    SharedElementAnchor(
                        record=record,
                        semantic_fingerprint=record.semantic_fingerprint,
                        app_family=record.app_family,
                        base_confidence=record.base_confidence,
                        decayed_confidence=decayed,
                        drift_age_sec=drift_age_sec,
                        exact_fingerprint_match=exact_match,
                        cross_app_reuse=bool(
                            requesting_app_origin
                            and record.app_origin != requesting_app_origin
                        ),
                        shared_reuse_count=record.shared_reuse_count,
                        roi_norm_milli=record.roi_norm_milli,
                    )
                )

        anchors.sort(
            key=lambda anchor: (
                anchor.exact_fingerprint_match,
                anchor.decayed_confidence,
                anchor.record.use_count + anchor.record.shared_reuse_count,
            ),
            reverse=True,
        )
        anchors = anchors[:limit]
        _emit_organ_decision_effect(
            action="lookup_shared_anchor",
            consumer_id="ghost_hands.grounding_cascade.cross_app_anchor_consumer",
            activation_mechanism="fractalpus/ghost_hands/element_store.py:lookup_shared_anchor",
            before="anchor_unmatched",
            after=f"anchors:{len(anchors)}",
            receipt_id=f"shared_anchor:{len(anchors)}",
            effective=bool(anchors),
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return anchors

    def record_shared_reuse(
        self,
        app_origin: str,
        route_pattern: str,
        element_key: str,
        *,
        now: float | None = None,
    ) -> int:
        """Atomically record a cross-app shared reuse and refresh last_verified_at."""
        ts = time.time() if now is None else float(now)

        def _op(conn: sqlite3.Connection) -> int:
            conn.execute(
                """
                UPDATE ui_elements_meta
                SET
                    shared_reuse_count = shared_reuse_count + 1,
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
                SELECT shared_reuse_count
                FROM ui_elements_meta
                WHERE app_origin = ? AND route_pattern = ? AND element_key = ?
                """,
                (app_origin, route_pattern, element_key),
            ).fetchone()
            return int(row["shared_reuse_count"]) if row is not None else 0

        t0 = time.perf_counter()
        reuse_count = self._run_write(_op)
        _emit_organ_decision_effect(
            action="record_shared_reuse",
            consumer_id="ghost_hands.element_store.shared_reuse_consumer",
            activation_mechanism="fractalpus/ghost_hands/element_store.py:record_shared_reuse",
            before="reuse_unrecorded",
            after=f"shared_reuse_count:{reuse_count}",
            receipt_id=f"shared_reuse:{element_key}:{reuse_count}",
            effective=reuse_count > 0,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return reuse_count

    def get_decayed_confidence(
        self,
        app_origin: str,
        route_pattern: str,
        element_key: str,
        *,
        now: float | None = None,
    ) -> float | None:
        """Return drift-decayed confidence for an element, or None if not found."""
        record = self.get(app_origin, route_pattern, element_key)
        if record is None:
            return None
        ts = time.time() if now is None else float(now)
        drift_age_sec = max(0.0, ts - record.last_verified_at)
        return compute_drift_decayed_confidence(
            record.base_confidence,
            drift_age_sec,
            half_life_sec=record.drift_half_life_sec,
            fail_count=record.fail_count,
        )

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
