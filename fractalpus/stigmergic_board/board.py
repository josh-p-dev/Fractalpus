"""Live Stigmergic Cross-Worktree Discovery Blackboard.

Uses SQLite WAL mode for lock-free concurrent reads, atomic multi-process
writes on Windows/POSIX, and sub-5ms hierarchical prefix recall across
isolated Git worktrees sharing a common Git directory.
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
import json
import os
from pathlib import Path
import random
import sqlite3
import subprocess
import time
from typing import Any
import uuid

from fractalpus.stigmergic_board.pheromone import (
    DEFAULT_DECAY_LAMBDA,
    DEFAULT_REINFORCE_ALPHA,
    DEFAULT_TTL_SECONDS,
    Pheromone,
    PheromoneKind,
    VALID_PHEROMONE_KINDS,
    normalize_scope,
)

_BOARD_SUBDIR = "fractalpus_stigmergy"
_DB_FILENAME = "board.sqlite3"
_BUSY_TIMEOUT_MS = 5000
_WRITE_RETRY_ATTEMPTS = 12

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
        self._init_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=_BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
            yield conn
        finally:
            conn.close()

    def _run_write(self, fn):
        last_exc: Exception | None = None
        for attempt in range(_WRITE_RETRY_ATTEMPTS):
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
        for attempt in range(_WRITE_RETRY_ATTEMPTS):
            try:
                with self._connect() as conn:
                    conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc) or attempt == _WRITE_RETRY_ATTEMPTS - 1:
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

        return self._run_write(_insert)

    def get(self, pheromone_id: str) -> Pheromone | None:
        """Fetch a single pheromone by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pheromones WHERE pheromone_id = ?",
                (str(pheromone_id),),
            ).fetchone()
            return _row_to_pheromone(row) if row is not None else None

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

        return self._run_write(_update)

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

        return self._run_write(_mark)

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

        scored: list[tuple[float, float, Pheromone]] = []
        for row in rows:
            ph = _row_to_pheromone(row)
            if required_tags and not required_tags.issubset(ph.tags):
                continue
            eff = ph.effective_strength(
                ts,
                decay_lambda=decay_lambda,
                reinforce_alpha=reinforce_alpha,
            )
            if eff >= min_strength:
                scored.append((eff, ph.created_at, ph))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        hits = [item[2] for item in scored]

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
            return reinforced_hits

        return hits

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

        return self._run_write(_prune)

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
        hits = self.recall(prefix=prefix, kind=kind, now=ts)
        grouped: dict[str, list[dict[str, Any]]] = {
            "repel": [],
            "attract": [],
            "claim": [],
        }
        for ph in hits:
            grouped[ph.kind].append(ph.to_dict(now=ts))

        base_digest: dict[str, Any] = {
            "prefix": normalize_scope(prefix) if prefix else "",
            "count": len(hits),
            "digest_mode": "deterministic_fallback",
            "model": HOSTED_JEV_MODEL_ID,
            "pricing_basis": HOSTED_JEV_PRICING_BASIS,
            "estimated_cost_usd": estimate_hosted_jev_cost_usd(0, 0),
            "grouped": grouped,
        }

        api_key = os.environ.get("JEV_API_KEY", "").strip()
        if not use_jev or not api_key or not hits:
            return base_digest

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

        return base_digest
