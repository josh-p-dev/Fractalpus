"""Cached ops loading, pure-Python board resolution, and SQLite/JSON pheromone queries."""

from __future__ import annotations

import importlib
import json
import math
import sqlite3
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.memory_cone_cells.cone_matching import (
    _SCAR_KINDS,
    _ConeProfile,
    _is_structurally_eligible,
    _json_pheromone_matches_cone,
    _pheromone_scope_matches_cone,
)
from fractalpus.research.bitemporal_pyramid import (
    BiTemporalHypergraph,
    BiTemporalRecord,
    normalize_bitemporal_record,
)
from fractalpus.stigmergic_board.pheromone import Pheromone
from fractalpus.stigmergic_board.privacy import sanitize_public_text

_BOARD_SUBDIR = "fractalpus_stigmergy"
_DB_FILENAME = "board.sqlite3"
_DEFAULT_JSON_PHEROMONE_DECAY = 0.05

# Process-local cache keyed by resolved ops_dir string.
_CACHE_LOCK = threading.Lock()


def _get_facade() -> Any | None:
    """Resolve the backward-compatible facade module for runtime monkeypatch parity."""
    mod = sys.modules.get("fractalpus.memory_cone_injector")
    if mod is not None:
        return mod
    try:
        return importlib.import_module("fractalpus.memory_cone_injector")
    except ImportError:
        return None


@dataclass
class PheromoneEntry:
    """Minimal decaying pheromone record for read-only cone injection."""

    key: str
    kind: str
    strength: float
    deposited_at: float
    agent_id: str = "system"
    reason: str = ""
    ttl_s: float | None = None

    def decayed_strength(self, now: float, decay_rate: float) -> float:
        dt = max(0.0, float(now) - float(self.deposited_at))
        if self.ttl_s is not None and dt >= self.ttl_s:
            return 0.0
        return float(self.strength) * math.exp(-float(decay_rate) * dt)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PheromoneEntry:
        return cls(
            key=str(data["key"]),
            kind=str(data["kind"]),
            strength=float(data["strength"]),
            deposited_at=float(data["deposited_at"]),
            agent_id=str(data.get("agent_id", "system")),
            reason=str(data.get("reason", "")),
            ttl_s=float(data["ttl_s"]) if data.get("ttl_s") is not None else None,
        )


@dataclass
class _CachedOpsState:
    signature: tuple[tuple[str, int, int], ...]
    hypergraph: BiTemporalHypergraph
    records_by_id: dict[str, BiTemporalRecord]
    scar_ids: frozenset[str]
    revoked_record_ids: frozenset[str]
    json_pheromones: tuple[PheromoneEntry, ...]
    ppr_cache: dict[tuple[Any, ...], Any]


@dataclass(frozen=True)
class _PprCandidate:
    record_id: str
    score: float
    hop_distance: int


_OPS_CACHE: dict[str, _CachedOpsState] = {}
_SQLITE_CACHE: dict[str, tuple[tuple[int, int, int, int], tuple[dict[str, Any], ...]]] = {}
_REVOCATION_CACHE: dict[
    str,
    tuple[tuple[tuple[str, int, int], ...], frozenset[str], frozenset[str], dict[str, str], bool],
] = {}
_REVOCATION_REL_PATHS: tuple[Path, ...] = (
    Path("capsule_ledger.json"),
    Path("capsule_ledger.jsonl"),
    Path("capsules") / "ledger.json",
    Path("capsules") / "ledger.jsonl",
    Path("capsules") / "revoked.json",
    Path("revoked_capsules.json"),
)


def _resolve_git_common_dir_pure(base: Path) -> Path | None:
    """Resolve the Git common directory without spawning subprocesses."""
    resolved = base.resolve()
    for parent in (resolved, *resolved.parents):
        dot_git = parent / ".git"
        try:
            if dot_git.is_dir():
                return dot_git.resolve()
            if dot_git.is_file():
                content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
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
                    common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    if common_raw:
                        common = Path(common_raw)
                        if not common.is_absolute():
                            return (gitdir / common).resolve()
                        return common.resolve()
                return gitdir
        except (OSError, ValueError):
            return None
    return None


def _resolve_board_db_path(
    repo_root: Path,
    ops_dir: Path,
    board_dir: str | Path | None,
) -> Path | None:
    """Resolve ``board.sqlite3`` without touching env vars or global config."""
    if board_dir is not None:
        candidate = Path(board_dir) / _DB_FILENAME
        return candidate if candidate.is_file() else None

    git_common = _resolve_git_common_dir_pure(repo_root)
    if git_common is not None:
        candidate = git_common / _BOARD_SUBDIR / _DB_FILENAME
        if candidate.is_file():
            return candidate

    fallback = ops_dir / _BOARD_SUBDIR / _DB_FILENAME
    return fallback if fallback.is_file() else None


def _stat_sig(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size)


def _compute_ops_signature(ops_dir: Path) -> tuple[tuple[str, int, int], ...]:
    sigs: list[tuple[str, int, int]] = []
    for rel in (
        Path("research") / "prior_art_pyramid.jsonl",
        Path("graveyard.jsonl"),
        Path("causal_graveyard.json"),
    ):
        sig = _stat_sig(ops_dir / rel)
        if sig is not None:
            sigs.append(sig)

    ph_dir = ops_dir / "pheromones"
    if ph_dir.is_dir():
        try:
            for child in sorted(ph_dir.glob("*.pheromones.json")):
                sig = _stat_sig(child)
                if sig is not None:
                    sigs.append(sig)
        except OSError:
            pass

    sigs.sort(key=lambda item: item[0])
    return tuple(sigs)


def _load_ops_state_cached(ops_dir: Path) -> tuple[_CachedOpsState, bool]:
    cache_key = str(ops_dir.resolve())
    sig = _compute_ops_signature(ops_dir)
    facade = _get_facade()
    cache_lock = getattr(facade, "_CACHE_LOCK", _CACHE_LOCK)
    ops_cache = getattr(facade, "_OPS_CACHE", _OPS_CACHE)

    with cache_lock:
        existing = ops_cache.get(cache_key)
        if existing is not None and existing.signature == sig:
            return existing, True

    graph = BiTemporalHypergraph()
    records_by_id: dict[str, BiTemporalRecord] = {}
    scar_ids: set[str] = set()
    revoked_record_ids: set[str] = set()

    def _ingest_dict(raw: Mapping[str, Any], *, force_scar: bool = False) -> None:
        raw_rid = str(raw.get("record_id") or raw.get("id") or "").strip()
        is_revoked_tombstone = raw.get("revoked") is True or any(
            str(raw.get(k) or "").strip().lower() == "revoked"
            for k in ("status", "state", "capsule_status")
        )
        if is_revoked_tombstone:
            if raw_rid:
                revoked_record_ids.add(raw_rid)
                records_by_id.pop(raw_rid, None)
            return
        if not _is_structurally_eligible(raw):
            return
        try:
            rec = normalize_bitemporal_record(raw)
        except (TypeError, ValueError):
            return
        if rec.record_id in revoked_record_ids:
            return
        graph.add_record(rec)
        records_by_id[rec.record_id] = rec
        if force_scar or rec.kind.lower() in _SCAR_KINDS:
            scar_ids.add(rec.record_id)

    pyramid_path = ops_dir / "research" / "prior_art_pyramid.jsonl"
    if pyramid_path.is_file():
        try:
            with pyramid_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, Mapping):
                        _ingest_dict(obj, force_scar=False)
        except OSError:
            pass

    graveyard_path = ops_dir / "graveyard.jsonl"
    if graveyard_path.is_file():
        try:
            with graveyard_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, Mapping):
                        _ingest_dict(obj, force_scar=True)
        except OSError:
            pass

    causal_path = ops_dir / "causal_graveyard.json"
    if causal_path.is_file():
        try:
            data = json.loads(causal_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            data = None
        if isinstance(data, Mapping):
            scars = data.get("scars")
            if isinstance(scars, list):
                for item in scars:
                    if isinstance(item, Mapping):
                        _ingest_dict(item, force_scar=True)

    json_pheromones: list[PheromoneEntry] = []
    ph_dir = ops_dir / "pheromones"
    if ph_dir.is_dir():
        try:
            for ph_file in sorted(ph_dir.glob("*.pheromones.json")):
                try:
                    raw = json.loads(ph_file.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(raw, Mapping):
                    continue
                entries = raw.get("entries")
                if not isinstance(entries, list):
                    continue
                for item in entries:
                    if not isinstance(item, Mapping):
                        continue
                    try:
                        json_pheromones.append(PheromoneEntry.from_dict(item))
                    except (KeyError, TypeError, ValueError):
                        continue
        except OSError:
            pass

    new_state = _CachedOpsState(
        signature=sig,
        hypergraph=graph,
        records_by_id=records_by_id,
        scar_ids=frozenset(scar_ids),
        revoked_record_ids=frozenset(revoked_record_ids),
        json_pheromones=tuple(json_pheromones),
        ppr_cache={},
    )
    with cache_lock:
        ops_cache[cache_key] = new_state
    return new_state, False


def _sqlite_db_sig(db_path: Path) -> tuple[int, int, int, int]:
    try:
        st_db = db_path.stat()
        db_m, db_s = st_db.st_mtime_ns, st_db.st_size
    except OSError:
        db_m, db_s = 0, 0
    wal_path = db_path.with_name(db_path.name + "-wal")
    try:
        st_wal = wal_path.stat()
        wal_m, wal_s = st_wal.st_mtime_ns, st_wal.st_size
    except OSError:
        wal_m, wal_s = 0, 0
    return (db_m, db_s, wal_m, wal_s)


def _load_sqlite_rows_cached(db_path: Path) -> tuple[dict[str, Any], ...]:
    """Load sanitized active-candidate rows from ``board.sqlite3`` with WAL-aware caching.

    Always closes the read-only SQLite connection immediately so Windows temp
    directories and concurrent writers are never blocked.
    """
    cache_key = str(db_path.resolve())
    sig = _sqlite_db_sig(db_path)
    facade = _get_facade()
    cache_lock = getattr(facade, "_CACHE_LOCK", _CACHE_LOCK)
    sqlite_cache = getattr(facade, "_SQLITE_CACHE", _SQLITE_CACHE)
    with cache_lock:
        cached = sqlite_cache.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1]

    uri = db_path.resolve().as_uri() + "?mode=ro"
    sql = (
        "SELECT pheromone_id, kind, scope, summary, evidence, author_cid, worktree_id, "
        "created_at, ttl_seconds, strength, access_count, superseded_by, tags_json "
        "FROM pheromones WHERE superseded_by IS NULL"
    )
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.05)
        conn.row_factory = sqlite3.Row
        raw_rows = conn.execute(sql).fetchall()
    except sqlite3.Error:
        return ()
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    parsed_rows: list[dict[str, Any]] = []
    for row in raw_rows:
        raw_summary = str(row["summary"] or "").strip()
        if not raw_summary:
            continue
        parsed_rows.append(
            {
                "pheromone_id": str(row["pheromone_id"]),
                "kind": str(row["kind"]),
                "scope": str(row["scope"] or ""),
                "summary": raw_summary,
                "evidence": row["evidence"],
                "author_cid": str(row["author_cid"] or ""),
                "worktree_id": str(row["worktree_id"] or ""),
                "created_at": float(row["created_at"]),
                "ttl_seconds": float(row["ttl_seconds"]),
                "strength": float(row["strength"]),
                "access_count": int(row["access_count"]),
                "superseded_by": row["superseded_by"],
                "tags_json": str(row["tags_json"] or "[]"),
            }
        )

    result = tuple(parsed_rows)
    with cache_lock:
        sqlite_cache[cache_key] = (sig, result)
    return result


def _query_sqlite_pheromones(
    db_path: Path,
    profile: _ConeProfile,
    eval_ts: float,
    *,
    as_of_given: bool,
) -> list[dict[str, Any]]:
    rows = _load_sqlite_rows_cached(db_path)
    hits: list[dict[str, Any]] = []
    for row in rows:
        created_at = row["created_at"]
        ttl_seconds = row["ttl_seconds"]
        if (created_at + ttl_seconds) <= eval_ts:
            continue
        if as_of_given and created_at > eval_ts:
            continue
        raw_scope = row["scope"]
        if profile.globs and not _pheromone_scope_matches_cone(raw_scope, profile):
            continue
        safe_scope = sanitize_public_text(raw_scope)
        if profile.globs and safe_scope != raw_scope and not _pheromone_scope_matches_cone(safe_scope, profile):
            continue
        safe_summary = sanitize_public_text(row["summary"]).strip()
        if not safe_summary:
            continue
        raw_evidence = row["evidence"]
        safe_evidence = sanitize_public_text(str(raw_evidence)) if raw_evidence is not None else None
        try:
            raw_tags = json.loads(row["tags_json"])
        except (TypeError, json.JSONDecodeError):
            raw_tags = []
        safe_tags = tuple(
            sanitize_public_text(str(t)) for t in raw_tags if t is not None and str(t).strip()
        )
        try:
            ph = Pheromone(
                pheromone_id=row["pheromone_id"],
                kind=row["kind"],  # type: ignore[arg-type]
                scope=safe_scope,
                summary=safe_summary,
                evidence=safe_evidence,
                author_cid=sanitize_public_text(row["author_cid"]),
                worktree_id=sanitize_public_text(row["worktree_id"]),
                created_at=created_at,
                ttl_seconds=ttl_seconds,
                strength=row["strength"],
                access_count=row["access_count"],
                superseded_by=row["superseded_by"],
                tags=safe_tags,
            )
        except (TypeError, ValueError):
            continue

        eff = ph.effective_strength(eval_ts)
        if eff <= 0.0:
            continue
        hits.append(
            {
                "pheromone_id": ph.pheromone_id,
                "kind": ph.kind,
                "scope": ph.scope,
                "summary": safe_summary,
                "effective_strength": round(eff, 6),
                "source": "sqlite_board",
                "created_at": ph.created_at,
                "ttl_seconds": ph.ttl_seconds,
            }
        )
    return hits


def _query_json_pheromones(
    entries: tuple[PheromoneEntry, ...],
    profile: _ConeProfile,
    eval_ts: float,
    *,
    as_of_given: bool,
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for entry in entries:
        if as_of_given and eval_ts < entry.deposited_at:
            continue
        if not _json_pheromone_matches_cone(entry, profile):
            continue
        eff = entry.decayed_strength(eval_ts, _DEFAULT_JSON_PHEROMONE_DECAY)
        if eff <= 0.0:
            continue
        safe_scope = sanitize_public_text(entry.key)
        raw_summary = entry.reason.strip() if entry.reason.strip() else entry.key
        safe_summary = sanitize_public_text(raw_summary).strip()
        if not safe_summary:
            continue
        hits.append(
            {
                "pheromone_id": f"json-{entry.kind}-{safe_scope}",
                "kind": entry.kind,
                "scope": safe_scope,
                "summary": safe_summary,
                "effective_strength": round(eff, 6),
                "source": "json_blackboard",
                "created_at": entry.deposited_at,
                "ttl_s": entry.ttl_s,
            }
        )
    return hits
