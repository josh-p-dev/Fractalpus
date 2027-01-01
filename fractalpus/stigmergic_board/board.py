"""Live Stigmergic Cross-Worktree Discovery Blackboard.

Uses SQLite WAL mode for lock-free concurrent reads, atomic multi-process
writes on Windows/POSIX, and sub-5ms hierarchical prefix recall across
isolated Git worktrees sharing a common Git directory.
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import subprocess
import threading
import time
import uuid
import weakref
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fractalpus.stigmergic_board.pheromone import (
    DEFAULT_DECAY_LAMBDA,
    DEFAULT_REINFORCE_ALPHA,
    DEFAULT_TTL_SECONDS,
    VALID_PHEROMONE_KINDS,
    Pheromone,
    PheromoneKind,
    _compute_decay_python,
    normalize_scope,
    resolve_stigmergy_s0_binary,
)
from fractalpus.stigmergic_board.privacy import _emit_stigmergy_decision_effect

_ORGAN_ID = "fractalpus.stigmergic_board.board"
_BOARD_SUBDIR = "fractalpus_stigmergy"
_DB_FILENAME = "board.sqlite3"

# SQLite lock-wait timeout (ms) and transient busy-retry parameters.
# These are NOT concurrency, queue, or entry-count caps; both are env-governed
# via FRACTALPUS_STIGMERGY_BUSY_TIMEOUT_MS and FRACTALPUS_STIGMERGY_WRITE_RETRIES.
_DEFAULT_BUSY_TIMEOUT_MS = 5000
_DEFAULT_WRITE_RETRY_ATTEMPTS = 12
_SCORE_SIGNALS_ARG_MAX_CHARS = 8192
_WIN32_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _get_busy_timeout_ms() -> int:
    return _env_positive_int("FRACTALPUS_STIGMERGY_BUSY_TIMEOUT_MS", _DEFAULT_BUSY_TIMEOUT_MS)


def _get_write_retry_attempts() -> int:
    return _env_positive_int("FRACTALPUS_STIGMERGY_WRITE_RETRIES", _DEFAULT_WRITE_RETRY_ATTEMPTS)


_BUSY_TIMEOUT_MS = _get_busy_timeout_ms()
_WRITE_RETRY_ATTEMPTS = _get_write_retry_attempts()

_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS pheromones (
        pheromone_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK(kind IN ('repel', 'attract', 'claim')),
        scope TEXT NOT NULL,
        summary TEXT NOT NULL,
        evidence TEXT,
        author_cid TEXT NOT NULL DEFAULT '',
        worktree_id TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        ttl_seconds REAL NOT NULL,
        strength REAL NOT NULL,
        access_count INTEGER NOT NULL DEFAULT 0,
        superseded_by TEXT,
        tags_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pheromones_scope_kind
        ON pheromones(scope, kind)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pheromones_active
        ON pheromones(superseded_by, created_at)
    """,
)


def _resolve_git_common_dir_fast(base: Path) -> Path | None:
    """Resolve the Git common directory in pure Python without spawning git.

    Handles both normal repositories (``.git`` directory) and linked worktrees
    (``.git`` file containing ``gitdir: <path>`` with optional ``commondir``).
    """
    for parent in (base, *base.parents):
        dot_git = parent / ".git"
        if dot_git.is_dir():
            return dot_git.resolve()
        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8").strip()
                if not content.startswith("gitdir:"):
                    return None
                gitdir_raw = content.split(":", 1)[1].strip()
                if not gitdir_raw:
                    return None
                gitdir = Path(gitdir_raw)
                if not gitdir.is_absolute():
                    gitdir = (parent / gitdir).resolve()
                else:
                    gitdir = gitdir.resolve()
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    common_raw = commondir_file.read_text(encoding="utf-8").strip()
                    if common_raw:
                        common = Path(common_raw)
                        if not common.is_absolute():
                            return (gitdir / common).resolve()
                        return common.resolve()
                return gitdir
            except (OSError, ValueError):
                return None
    return None


def resolve_shared_board_dir(
    repo_path: str | Path | None = None,
    board_dir: str | Path | None = None,
    ops_dir: str | Path | None = None,
) -> Path:
    """Resolve the canonical shared board directory across sibling Git worktrees.

    Resolution order:
    1. Explicit ``board_dir`` argument.
    2. ``FRACTALPUS_STIGMERGY_DIR`` environment variable.
    3. Explicit ``ops_dir`` argument (``<ops_dir>/fractalpus_stigmergy``).
    4. Pure-Python ``.git`` / ``gitdir`` / ``commondir`` walk (``< 0.2ms``).
    5. Fallback ``git rev-parse --git-common-dir`` if pure-Python lookup fails.
    6. Fallback ``<repo_path or cwd>/.ops/fractalpus_stigmergy``.
    """
    if board_dir is not None:
        return Path(board_dir).resolve()

    env_dir = os.environ.get("FRACTALPUS_STIGMERGY_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()

    if ops_dir is not None:
        return Path(ops_dir).resolve() / _BOARD_SUBDIR

    base = Path(repo_path).resolve() if repo_path is not None else Path.cwd().resolve()
    fast_common = _resolve_git_common_dir_fast(base)
    if fast_common is not None:
        return fast_common / _BOARD_SUBDIR

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(base),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            if raw:
                common = Path(raw)
                if not common.is_absolute():
                    common = (base / common).resolve()
                else:
                    common = common.resolve()
                return common / _BOARD_SUBDIR
    except (OSError, subprocess.SubprocessError):
        pass

    return base / ".ops" / _BOARD_SUBDIR


def _ancestor_scopes(scope: str) -> list[str]:
    """Return all ancestor prefixes of a normalized slash-delimited scope."""
    parts = scope.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _cone_match_rank(scope: str, norm_prefix: str) -> int:
    """Return cone-memory match specificity: 3=exact, 2=child, 1=ancestor/open, 0=unrelated."""
    if not norm_prefix:
        return 1
    if scope == norm_prefix:
        return 3
    if scope.startswith(f"{norm_prefix}/"):
        return 2
    if norm_prefix.startswith(f"{scope}/"):
        return 1
    return 0


def _score_signals_python(
    pheromones: Sequence[Pheromone],
    *,
    now: float,
    min_strength: float,
    decay_lambda: float,
    reinforce_alpha: float,
    norm_prefix: str,
) -> dict[str, Any]:
    """Pure-Python scoring and repel-vs-attract arbitration with full Blood S0 parity."""
    scored_entries: list[tuple[float, float, dict[str, Any]]] = []
    by_scope: dict[str, list[float]] = {}

    for ph in pheromones:
        eff, _reason = _compute_decay_python(
            strength=ph.strength,
            created_at=ph.created_at,
            ttl_seconds=ph.ttl_seconds,
            access_count=ph.access_count,
            now=now,
            decay_lambda=decay_lambda,
            reinforce_alpha=reinforce_alpha,
            superseded=ph.superseded_by is not None,
        )
        if eff < min_strength:
            continue
        cone_match = _cone_match_rank(ph.scope, norm_prefix)
        scored_entries.append(
            (
                eff,
                ph.created_at,
                {
                    "pheromone_id": ph.pheromone_id,
                    "effective_strength": eff,
                    "cone_match": cone_match,
                },
            )
        )
        bucket = by_scope.setdefault(ph.scope, [0.0, 0.0, 0.0])
        if ph.kind == "attract":
            bucket[0] += eff
        elif ph.kind == "repel":
            bucket[1] += eff
        else:
            bucket[2] += eff

    scored_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    scores = [item[2] for item in scored_entries]
    ranked_ids = [item["pheromone_id"] for item in scores]

    scope_arbitration: list[dict[str, Any]] = []
    for scope_key in sorted(by_scope):
        attract_score, repel_score, claim_score = by_scope[scope_key]
        net_score = attract_score + 0.5 * claim_score - repel_score
        if net_score > 0.0:
            verdict = "attract"
        elif net_score < 0.0:
            verdict = "repel"
        else:
            verdict = "neutral"
        scope_arbitration.append(
            {
                "scope": scope_key,
                "attract_score": attract_score,
                "repel_score": repel_score,
                "claim_score": claim_score,
                "net_score": net_score,
                "verdict": verdict,
            }
        )

    return {
        "ok": True,
        "engine": "python_fallback",
        "ranked_ids": ranked_ids,
        "scores": scores,
        "scope_arbitration": scope_arbitration,
    }


def score_signals_s0(
    pheromones: Sequence[Pheromone],
    *,
    now: float,
    min_strength: float = 0.05,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
    reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
    prefix: str = "",
    repo_root: str | Path | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Score, rank, and arbitrate pheromones via Blood S0 binary with Python fallback.

    Returns ``{"ok": True, "engine": "blood_s0" | "python_fallback",
    "ranked_ids": [...], "scores": [...], "scope_arbitration": [...]}``.
    """
    norm_prefix = normalize_scope(prefix) if prefix else ""
    bin_path = resolve_stigmergy_s0_binary(repo_root=repo_root)
    if bin_path is not None:
        payload = {
            "now": float(now),
            "min_strength": float(min_strength),
            "decay_lambda": float(decay_lambda),
            "reinforce_alpha": float(reinforce_alpha),
            "prefix": norm_prefix,
            "signals": [
                {
                    "pheromone_id": ph.pheromone_id,
                    "kind": ph.kind,
                    "scope": ph.scope,
                    "created_at": float(ph.created_at),
                    "ttl_seconds": float(ph.ttl_seconds),
                    "strength": float(ph.strength),
                    "access_count": int(ph.access_count),
                    "superseded": ph.superseded_by is not None,
                }
                for ph in pheromones
            ],
        }
        payload_json = json.dumps(payload, separators=(",", ":"))
        if len(payload_json) <= _SCORE_SIGNALS_ARG_MAX_CHARS:
            cmd = [str(bin_path), "score-signals", payload_json]
            stdin_data: str | None = None
        else:
            cmd = [str(bin_path), "score-signals"]
            stdin_data = payload_json

        try:
            proc = subprocess.run(
                cmd,
                input=stdin_data,
                capture_output=True,
                text=True,
                shell=False,
                check=False,
                timeout=timeout_s,
                creationflags=_WIN32_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout.strip())
                if (
                    isinstance(data, dict)
                    and data.get("ok") is True
                    and isinstance(data.get("ranked_ids"), list)
                    and isinstance(data.get("scores"), list)
                    and isinstance(data.get("scope_arbitration"), list)
                ):
                    return {
                        "ok": True,
                        "engine": "blood_s0",
                        "ranked_ids": list(data["ranked_ids"]),
                        "scores": list(data["scores"]),
                        "scope_arbitration": list(data["scope_arbitration"]),
                    }
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass

    return _score_signals_python(
        pheromones,
        now=float(now),
        min_strength=float(min_strength),
        decay_lambda=float(decay_lambda),
        reinforce_alpha=float(reinforce_alpha),
        norm_prefix=norm_prefix,
    )


def _row_to_pheromone(row: sqlite3.Row) -> Pheromone:
    tags_raw = json.loads(row["tags_json"]) if row["tags_json"] else []
    return Pheromone(
        pheromone_id=row["pheromone_id"],
        kind=row["kind"],
        scope=row["scope"],
        summary=row["summary"],
        evidence=row["evidence"],
        author_cid=row["author_cid"],
        worktree_id=row["worktree_id"],
        created_at=float(row["created_at"]),
        ttl_seconds=float(row["ttl_seconds"]),
        strength=float(row["strength"]),
        access_count=int(row["access_count"]),
        superseded_by=row["superseded_by"],
        tags=tuple(tags_raw),
    )


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _close_conn_map(
    conns: dict[int, sqlite3.Connection],
    lock: threading.Lock,
    timeouts: dict[int, int] | None = None,
) -> None:
    with lock:
        items = list(conns.values())
        conns.clear()
        if timeouts is not None:
            timeouts.clear()
    for conn in items:
        try:
            conn.close()
        except Exception:
            pass


class StigmergicBoard:
    """Cross-worktree stigmergic discovery blackboard backed by SQLite WAL."""

    def __init__(
        self,
        *,
        board_dir: str | Path | None = None,
        repo_path: str | Path | None = None,
    ) -> None:
        self.board_dir: Path = resolve_shared_board_dir(repo_path=repo_path, board_dir=board_dir)
        self.board_dir.mkdir(parents=True, exist_ok=True)
        self.db_path: Path = self.board_dir / _DB_FILENAME
        self._conn_lock = threading.Lock()
        self._thread_conns: dict[int, sqlite3.Connection] = {}
        self._thread_timeouts: dict[int, int] = {}
        self._finalizer = weakref.finalize(
            self,
            _close_conn_map,
            self._thread_conns,
            self._conn_lock,
            self._thread_timeouts,
        )
        self._init_schema()

    def close(self) -> None:
        """Close all cached per-thread SQLite connections (idempotent)."""
        self._finalizer()

    def _evict_thread_conn(self, tid: int, conn: sqlite3.Connection) -> None:
        with self._conn_lock:
            if self._thread_conns.get(tid) is conn:
                self._thread_conns.pop(tid, None)
                self._thread_timeouts.pop(tid, None)
        try:
            conn.close()
        except Exception:
            pass

    def _infer_ops_dir(self) -> Path | None:
        if self.board_dir.name == _BOARD_SUBDIR and self.board_dir.parent.name == ".ops":
            return self.board_dir.parent
        return None

    @contextmanager
    def _connect(self):
        tid = threading.get_ident()
        busy_timeout_ms = _get_busy_timeout_ms()
        with self._conn_lock:
            conn = self._thread_conns.get(tid)
            cached_timeout = self._thread_timeouts.get(tid)

        if conn is None:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=busy_timeout_ms / 1000.0,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            try:
                conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA temp_store=MEMORY")
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            with self._conn_lock:
                self._thread_conns[tid] = conn
                self._thread_timeouts[tid] = busy_timeout_ms
        elif cached_timeout != busy_timeout_ms:
            conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
            with self._conn_lock:
                self._thread_timeouts[tid] = busy_timeout_ms

        try:
            yield conn
        except (sqlite3.DatabaseError, sqlite3.ProgrammingError) as exc:
            if (isinstance(exc, sqlite3.OperationalError) and _is_busy_error(exc)) or isinstance(
                exc, sqlite3.IntegrityError
            ):
                raise
            self._evict_thread_conn(tid, conn)
            raise

    def _run_write(self, fn):
        retry_attempts = _get_write_retry_attempts()
        last_exc: Exception | None = None
        for attempt in range(retry_attempts):
            try:
                with self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        result = fn(conn)
                        conn.execute("COMMIT")
                        return result
                    except Exception:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc):
                    raise
                last_exc = exc
                time.sleep(min(0.05, 0.002 * (attempt + 1)) + random.uniform(0.0, 0.003))
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Write failed without capturing an exception")

    def _init_schema(self) -> None:
        # PRAGMA journal_mode=WAL cannot run inside an explicit transaction.
        retry_attempts = _get_write_retry_attempts()
        for attempt in range(retry_attempts):
            try:
                with self._connect() as conn:
                    conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc) or attempt == retry_attempts - 1:
                    raise
                time.sleep(min(0.05, 0.002 * (attempt + 1)) + random.uniform(0.0, 0.003))

        def _setup(conn: sqlite3.Connection) -> None:
            for stmt in _SCHEMA_SQL:
                conn.execute(stmt)

        self._run_write(_setup)

    def post(
        self,
        *,
        kind: PheromoneKind,
        scope: str,
        summary: str,
        evidence: str | None = None,
        author_cid: str = "",
        worktree_id: str = "",
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        strength: float = 1.0,
        tags: Iterable[str] = (),
        created_at: float | None = None,
        pheromone_id: str | None = None,
    ) -> Pheromone:
        """Persist a new pheromone atomically to the shared board."""
        pheromone = Pheromone.create(
            kind=kind,
            scope=scope,
            summary=summary,
            evidence=evidence,
            author_cid=author_cid,
            worktree_id=worktree_id or os.path.basename(os.getcwd()),
            ttl_seconds=ttl_seconds,
            strength=strength,
            tags=tuple(tags),
            created_at=created_at,
            pheromone_id=pheromone_id,
        )

        def _insert(conn: sqlite3.Connection) -> Pheromone:
            conn.execute(
                """
                INSERT INTO pheromones (
                    pheromone_id, kind, scope, summary, evidence,
                    author_cid, worktree_id, created_at, ttl_seconds,
                    strength, access_count, superseded_by, tags_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pheromone.pheromone_id,
                    pheromone.kind,
                    pheromone.scope,
                    pheromone.summary,
                    pheromone.evidence,
                    pheromone.author_cid,
                    pheromone.worktree_id,
                    pheromone.created_at,
                    pheromone.ttl_seconds,
                    pheromone.strength,
                    pheromone.access_count,
                    pheromone.superseded_by,
                    json.dumps(list(pheromone.tags)),
                ),
            )
            return pheromone

        result = self._run_write(_insert)
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="post",
            consumer_id="fractalpus.stigmergic_board",
            activation_mechanism="fractalpus/stigmergic_board/board.py:StigmergicBoard.post",
            before="unposted",
            after=f"posted:{result.kind}",
            receipt_id=result.pheromone_id,
            effective=True,
            ops_dir=self._infer_ops_dir(),
        )
        return result

    def get(self, pheromone_id: str) -> Pheromone | None:
        """Fetch a single pheromone by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pheromones WHERE pheromone_id = ?",
                (str(pheromone_id),),
            ).fetchone()
            result = _row_to_pheromone(row) if row is not None else None
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="get",
            consumer_id="fractalpus.stigmergic_board",
            activation_mechanism="fractalpus/stigmergic_board/board.py:StigmergicBoard.get",
            before="lookup",
            after=f"found:{result.kind}" if result else "miss",
            receipt_id=result.pheromone_id if result else f"get_miss:{pheromone_id}",
            effective=result is not None,
            ops_dir=self._infer_ops_dir(),
        )
        return result

    def reinforce(
        self,
        pheromone_id: str,
        *,
        now: float | None = None,
        ttl_seconds: float | None = None,
        strength_boost: float = 0.0,
    ) -> Pheromone | None:
        """Reinforce an active pheromone (increment access_count and refresh TTL)."""
        ts = time.time() if now is None else float(now)

        def _update(conn: sqlite3.Connection) -> Pheromone | None:
            row = conn.execute(
                "SELECT * FROM pheromones WHERE pheromone_id = ?",
                (str(pheromone_id),),
            ).fetchone()
            if row is None:
                return None
            current = _row_to_pheromone(row)
            if current.superseded_by is not None or current.is_expired(ts):
                return None
            updated = current.reinforce(
                now=ts,
                ttl_seconds=ttl_seconds,
                strength_boost=strength_boost,
            )
            conn.execute(
                """
                UPDATE pheromones
                   SET access_count = ?, ttl_seconds = ?, strength = ?
                 WHERE pheromone_id = ?
                """,
                (
                    updated.access_count,
                    updated.ttl_seconds,
                    updated.strength,
                    updated.pheromone_id,
                ),
            )
            return updated

        updated = self._run_write(_update)
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="reinforce",
            consumer_id="fractalpus.stigmergic_board",
            activation_mechanism="fractalpus/stigmergic_board/board.py:StigmergicBoard.reinforce",
            before="active",
            after=f"access:{updated.access_count}" if updated else "miss",
            receipt_id=updated.pheromone_id if updated else f"reinforce_miss:{pheromone_id}",
            effective=updated is not None,
            ops_dir=self._infer_ops_dir(),
        )
        return updated

    def supersede(self, pheromone_id: str, new_id: str | None = None) -> bool:
        """Mark a pheromone as superseded so it vanishes from recall immediately."""
        replacement = (new_id or f"superseded-{uuid.uuid4().hex[:8]}").strip()

        def _mark(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                """
                UPDATE pheromones
                   SET superseded_by = ?
                 WHERE pheromone_id = ? AND superseded_by IS NULL
                """,
                (replacement, str(pheromone_id)),
            )
            return cur.rowcount > 0

        marked = self._run_write(_mark)
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="supersede",
            consumer_id="fractalpus.stigmergic_board",
            activation_mechanism="fractalpus/stigmergic_board/board.py:StigmergicBoard.supersede",
            before="active",
            after=f"superseded:{replacement}" if marked else "unchanged",
            receipt_id=f"supersede:{pheromone_id}:{replacement}",
            effective=bool(marked),
            ops_dir=self._infer_ops_dir(),
        )
        return marked

    def recall(
        self,
        prefix: str = "",
        *,
        kind: PheromoneKind | None = None,
        tags: Iterable[str] | None = None,
        min_strength: float = 0.05,
        now: float | None = None,
        reinforce_hits: bool = False,
        decay_lambda: float = DEFAULT_DECAY_LAMBDA,
        reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
    ) -> list[Pheromone]:
        """Recall active pheromones matching exact, ancestor, or child scope prefixes."""
        ts = time.time() if now is None else float(now)
        if kind is not None and kind not in VALID_PHEROMONE_KINDS:
            raise ValueError(f"Invalid pheromone kind {kind!r}")
        required_tags = frozenset(str(t).strip() for t in (tags or ()) if str(t).strip())
        norm_prefix = normalize_scope(prefix) if prefix else ""

        clauses = ["superseded_by IS NULL", "(created_at + ttl_seconds) > ?"]
        params: list[Any] = [ts]

        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)

        if norm_prefix:
            ancestors = _ancestor_scopes(norm_prefix)
            scope_parts = ["scope = ?", "scope LIKE ?"]
            params.extend([norm_prefix, f"{norm_prefix}/%"])
            if ancestors:
                placeholders = ", ".join("?" for _ in ancestors)
                scope_parts.append(f"scope IN ({placeholders})")
                params.extend(ancestors)
            clauses.append(f"({' OR '.join(scope_parts)})")

        sql = f"SELECT * FROM pheromones WHERE {' AND '.join(clauses)}"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        candidates: dict[str, Pheromone] = {}
        for row in rows:
            ph = _row_to_pheromone(row)
            if required_tags and not required_tags.issubset(ph.tags):
                continue
            candidates[ph.pheromone_id] = ph

        score_result = score_signals_s0(
            list(candidates.values()),
            now=ts,
            min_strength=min_strength,
            decay_lambda=decay_lambda,
            reinforce_alpha=reinforce_alpha,
            prefix=norm_prefix,
        )
        hits = [
            candidates[pid]
            for pid in score_result["ranked_ids"]
            if pid in candidates
        ]
        result = hits

        if reinforce_hits and hits:
            reinforced_hits: list[Pheromone] = []

            def _reinforce_batch(conn: sqlite3.Connection) -> None:
                for ph in hits:
                    upd = ph.reinforce(now=ts)
                    conn.execute(
                        """
                        UPDATE pheromones
                           SET access_count = ?, ttl_seconds = ?, strength = ?
                         WHERE pheromone_id = ?
                        """,
                        (upd.access_count, upd.ttl_seconds, upd.strength, upd.pheromone_id),
                    )
                    reinforced_hits.append(upd)

            self._run_write(_reinforce_batch)
            result = reinforced_hits

        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="recall",
            consumer_id="fractalpus.autopilot.daemon_supervisor",
            activation_mechanism="fractalpus/stigmergic_board/board.py:StigmergicBoard.recall",
            before="query",
            after=f"hits:{len(result)}",
            receipt_id=f"recall:{len(result)}",
            effective=bool(result),
            ops_dir=self._infer_ops_dir(),
        )
        return result

    def sweep_expired(self, now: float | None = None) -> int:
        """Prune expired and superseded pheromones from the board."""
        ts = time.time() if now is None else float(now)

        def _prune(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                DELETE FROM pheromones
                 WHERE superseded_by IS NOT NULL
                    OR (created_at + ttl_seconds) <= ?
                """,
                (ts,),
            )
            return int(cur.rowcount)

        removed = self._run_write(_prune)
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="sweep_expired",
            consumer_id="fractalpus.stigmergic_board",
            activation_mechanism="fractalpus/stigmergic_board/board.py:StigmergicBoard.sweep_expired",
            before="unpruned",
            after=f"removed:{removed}",
            receipt_id=f"sweep:{removed}",
            effective=removed > 0,
            ops_dir=self._infer_ops_dir(),
        )
        return removed

    def export_snapshot(
        self,
        path: str | Path | None = None,
        *,
        now: float | None = None,
    ) -> Path:
        """Atomically export active pheromones to a JSON snapshot file."""
        ts = time.time() if now is None else float(now)
        target = Path(path) if path is not None else (self.board_dir / "snapshot.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        active = self.recall(prefix="", min_strength=0.0, now=ts)
        payload = {
            "generated_at": ts,
            "board_dir": str(self.board_dir),
            "count": len(active),
            "pheromones": [ph.to_dict(now=ts) for ph in active],
        }
        tmp = target.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, target)
        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="export_snapshot",
            consumer_id="fractalpus.stigmergic_board",
            activation_mechanism="fractalpus/stigmergic_board/board.py:StigmergicBoard.export_snapshot",
            before="in_db",
            after=f"snapshot:{len(active)}",
            receipt_id=f"snapshot:{len(active)}",
            effective=True,
            ops_dir=self._infer_ops_dir(),
        )
        return target

    def digest_for_agent(
        self,
        prefix: str = "",
        *,
        kind: PheromoneKind | None = None,
        use_jev: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Build a concise agent-ready digest of active pheromones for ``prefix``.

        Optionally invokes hosted ``jev-1.16.0`` via ``ask_pack`` when
        ``use_jev=True`` and ``JEV_API_KEY`` is configured; otherwise returns a
        clean deterministic fallback digest.
        """
        from fractalpus.budget.ledger import (
            HOSTED_JEV_MODEL_ID,
            HOSTED_JEV_PRICING_BASIS,
            estimate_hosted_jev_cost_usd,
        )

        ts = time.time() if now is None else float(now)
        norm_prefix = normalize_scope(prefix) if prefix else ""
        hits = self.recall(prefix=prefix, kind=kind, now=ts)
        s0_score = score_signals_s0(hits, now=ts, min_strength=0.0, prefix=norm_prefix)
        grouped: dict[str, list[dict[str, Any]]] = {
            "repel": [],
            "attract": [],
            "claim": [],
        }
        for ph in hits:
            grouped[ph.kind].append(ph.to_dict(now=ts))

        replay_summary: dict[str, Any] = {
            "episode_count": 0,
            "motifs": [],
            "ranked_episodes": [],
            "skipped_privacy_count": 0,
        }
        thermo_summary: dict[str, Any] | None = None
        if hits:
            from fractalpus.stigmergic_board.hippocampal_replay_index import (
                HippocampalReplayIndex,
                PrivacyAirlockError,
                ReplayEpisode,
            )
            from fractalpus.stigmergic_board.swarm_thermodynamics import (
                CandidateArm,
                SwarmThermodynamicsController,
            )

            replay_index = HippocampalReplayIndex(now_fn=lambda: ts, state_path=None)
            skipped_privacy = 0
            by_scope: dict[str, list[float]] = {}
            for ph in hits:
                eff = ph.effective_strength(ts)
                bucket = by_scope.setdefault(ph.scope, [0.0, 0.0, 0.0])
                if ph.kind == "attract":
                    bucket[0] += eff
                elif ph.kind == "repel":
                    bucket[1] += eff
                else:
                    bucket[2] += eff
                is_repel = ph.kind == "repel"
                episode = ReplayEpisode(
                    episode_id=f"board:{ph.pheromone_id}",
                    motif_key=ph.scope,
                    summary=ph.summary,
                    outcome="failure" if is_repel else "routine",
                    expected_prob=0.85 if is_repel else 0.5,
                    observed_outcome=0.0 if is_repel else max(0.0, min(1.0, ph.strength)),
                    timestamp_epoch=ph.created_at,
                    source="stigmergic_board",
                    tags=ph.tags,
                    metadata={
                        "kind": ph.kind,
                        "pheromone_id": ph.pheromone_id,
                        "strength": ph.strength,
                    },
                )
                try:
                    replay_index.ingest_episode(episode)
                except PrivacyAirlockError:
                    skipped_privacy += 1
            replay_result = replay_index.run_sleep_replay(top_k=20, min_support=1, now_epoch=ts)
            replay_summary = {
                "schema_version": replay_result["schema_version"],
                "episode_count": replay_result["episode_count"],
                "motifs": replay_result["motifs"],
                "ranked_episodes": replay_result["ranked_episodes"],
                "provenance_digest": replay_result["provenance_digest"],
                "skipped_privacy_count": skipped_privacy,
            }

            controller = SwarmThermodynamicsController(board=self)
            candidates = [
                CandidateArm(
                    arm_id=scope_key,
                    scope=scope_key,
                    pheromone_strength=vals[0] + 0.5 * vals[2],
                    energy_cost=0.0,
                    repel_strength=vals[1],
                    safe=True,
                )
                for scope_key, vals in sorted(by_scope.items())
            ]
            try:
                route_receipt = controller.route(candidates)
                thermo_summary = route_receipt.to_dict()
                thermo_summary["evaporation_rate"] = controller.evaporation_rate()
                thermo_summary["reinforcement_rate"] = controller.reinforcement_rate()
            except ValueError:
                thermo_summary = None

        claim_contention: dict[str, Any] | None = None
        if hits and grouped["claim"]:
            from fractalpus.stigmergic_board.contention_breaker import (
                resolve_claim_contention as _resolve_claims,
            )

            claim_contention = _resolve_claims(
                hits,
                now=ts,
                use_jev=use_jev,
                ops_dir=self._infer_ops_dir(),
            ).to_dict()

        base_digest: dict[str, Any] = {
            "prefix": norm_prefix,
            "count": len(hits),
            "digest_mode": "deterministic_fallback",
            "model": HOSTED_JEV_MODEL_ID,
            "pricing_basis": HOSTED_JEV_PRICING_BASIS,
            "estimated_cost_usd": estimate_hosted_jev_cost_usd(0, 0),
            "grouped": grouped,
            "replay_summary": replay_summary,
            "thermodynamics": thermo_summary,
            "claim_contention": claim_contention,
            "scope_arbitration": s0_score["scope_arbitration"],
            "s0_engine": s0_score["engine"],
        }

        api_key = os.environ.get("JEV_API_KEY", "").strip()
        if use_jev and api_key and hits:
            try:
                from fractalpus.jev_adapter import ask_pack

                state = {
                    "task": "stigmergic_board_digest",
                    "prefix": base_digest["prefix"],
                    "pheromones": [
                        {
                            "id": ph.pheromone_id,
                            "kind": ph.kind,
                            "scope": ph.scope,
                            "summary": ph.summary,
                        }
                        for ph in hits
                    ],
                }
                questions = [
                    {
                        "id": "has_blocking_hazard",
                        "type": "noul",
                        "instructions": "Is there an active repel hazard in this scope?",
                    }
                ]
                decision = ask_pack(
                    state,
                    questions,
                    model=HOSTED_JEV_MODEL_ID,
                    caller_scope="fractalpus.stigmergic_board.digest",
                )
                if getattr(decision, "status", None) == "ok":
                    in_tok = getattr(decision, "input_tokens", None)
                    out_tok = getattr(decision, "output_tokens", 0)
                    base_digest["digest_mode"] = "hosted_jev"
                    base_digest["estimated_cost_usd"] = estimate_hosted_jev_cost_usd(in_tok, out_tok)
                    base_digest["jev_decision"] = getattr(decision, "answers", None)
            except Exception:
                base_digest["digest_mode"] = "deterministic_fallback"

        _emit_stigmergy_decision_effect(
            organ_id=_ORGAN_ID,
            action="digest_for_agent",
            consumer_id="fractalpus.stigmergic_board",
            activation_mechanism="fractalpus/stigmergic_board/board.py:StigmergicBoard.digest_for_agent",
            before="active_board",
            after=f"digest:{base_digest['digest_mode']}:{len(hits)}",
            receipt_id=f"digest:{base_digest['digest_mode']}:{len(hits)}",
            effective=bool(hits),
            ops_dir=self._infer_ops_dir(),
        )
        return base_digest

    def resolve_claim_contention(
        self,
        prefix: str = "",
        *,
        min_strength: float = 0.05,
        now: float | None = None,
        decay_lambda: float = DEFAULT_DECAY_LAMBDA,
        reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
        use_jev: bool = False,
        suppress_losers: bool = False,
    ) -> dict[str, Any]:
        """Evaluate and optionally suppress competing claim pheromones under ``prefix``."""
        from fractalpus.stigmergic_board.contention_breaker import (
            resolve_claim_contention as _resolve_claims,
        )

        ts = time.time() if now is None else float(now)
        claims = self.recall(
            prefix=prefix,
            kind="claim",
            min_strength=0.0,
            now=ts,
            decay_lambda=decay_lambda,
            reinforce_alpha=reinforce_alpha,
        )
        receipt = _resolve_claims(
            claims,
            now=ts,
            min_strength=min_strength,
            decay_lambda=decay_lambda,
            reinforce_alpha=reinforce_alpha,
            use_jev=use_jev,
            ops_dir=self._infer_ops_dir(),
        )
        if suppress_losers:
            for dec in receipt.decisions:
                if dec.winner is None:
                    continue
                for loser_id in dec.suppressed_ids:
                    self.supersede(loser_id, dec.winner.pheromone_id)
        return receipt.to_dict()

    def build_clue_header(
        self,
        scopes: str | Iterable[str] = (),
        *,
        max_bytes: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Assemble a bounded MemoRAG System-1 clue header from active repel pheromones."""
        from fractalpus.stigmergic_board.memorag_clue_index import MemoRAGClueIndex

        index = MemoRAGClueIndex(board=self)
        scope_arg: str | tuple[str, ...] = scopes if isinstance(scopes, str) else tuple(scopes)
        header = index.build_clue_header(scope_arg, max_bytes=max_bytes, now=now)
        return header.to_dict()
