"""Live read-only data collectors for the Fractalpus Mission Control cockpit.

Pure stdlib collectors with graceful fallbacks and honest ``observed`` flags.
Never hangs when optional external binaries (e.g., ``gh``) or sibling modules
(e.g., ``fractalpus.cost_arbitrage``) are unavailable.

This module is a thin compatibility facade re-exporting symbols from
``data_helpers``, ``data_collectors``, ``data_telemetry``, and
``data_live_feed``.
"""

from __future__ import annotations

import os
import shutil  # noqa: F401  # re-exported for test patch compatibility
import sqlite3
import subprocess  # noqa: F401  # re-exported for test patch compatibility
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .data_collectors import (
    _collect_decisions,
    _collect_recent_handoffs,
    _extract_bus_entries,
    _parse_astra_status_and_verdict,
    collect_cost_status,
    collect_ghost_hands_status,
    collect_handoffs_status,
    collect_prs_and_ci,
    collect_smartscripts_catalog,
    collect_substrates_status,
    collect_swarm_status,
    collect_worktrees_status,
)
from .data_helpers import (
    _DEFAULT_SUBPROCESS_TIMEOUT_S,
    _MAX_READ_BYTES,
    _MAX_TAIL_READ_BYTES,
    LIVE_FEED_SCHEMA_VERSION,
    PLAIN_SUMMARY_SCHEMA_VERSION,
    SCHEMA_VERSION,
    _normalize_level,
    _prefer_local_ops_dir,
    _read_installed_version,
    _read_json_safe,
    _read_jsonl_safe,
    _read_jsonl_tail_safe,
    _resolve_gh_timeout_s,
    _resolve_ops_dir,
    _resolve_repo_root,
    _resolve_runtime_paths,
    _safe_finite_float,
    _safe_nonneg_int,
    _utc_now_iso,
    _validate_loopback_watch_url,
)
from .data_live_feed import (
    _BEARER_TOKEN_RE,
    _CID_RE,
    _JWT_TOKEN_RE,
    _LEVEL_LABELS,
    _POSIX_HOME_PATH_RE,
    _SECRET_PREFIX_RE,
    _TILDE_PATH_RE,
    _UUID_RE,
    _WHITESPACE_RE,
    _WIN_PATH_RE,
    LiveMissionFeed,
    _clean_headline_fragment,
    collect_live_feed_delta,
    format_plain_english_event,
    scrub_live_feed_payload,
    scrub_live_feed_text,
)
from .data_telemetry import (
    _discover_read_share_candidates,
    _extract_seat_entries,
    _normalize_seat_health_status,
    _probe_hub_flavor,
    _read_pid_file,
    _summarize_active_waves,
    collect_autopilot_health,
    collect_backlog_runway,
    collect_cost_savings_roi,
    collect_hdesk_seat_health,
    collect_hub_runtime_status,
    collect_read_share_metrics,
    collect_release_train_status,
    collect_world_state_summary,
)
from .event_stream_bridge import (
    EventFrame,
    EventStreamBridge,
    Subscriber,
)

__all__ = [
    "LIVE_FEED_SCHEMA_VERSION",
    "PLAIN_SUMMARY_SCHEMA_VERSION",
    "SCHEMA_VERSION",
    "_BEARER_TOKEN_RE",
    "_CID_RE",
    "_DEFAULT_SUBPROCESS_TIMEOUT_S",
    "_JWT_TOKEN_RE",
    "_LEVEL_LABELS",
    "_MAX_READ_BYTES",
    "_MAX_TAIL_READ_BYTES",
    "_POSIX_HOME_PATH_RE",
    "_SECRET_PREFIX_RE",
    "_TILDE_PATH_RE",
    "_UUID_RE",
    "_WHITESPACE_RE",
    "_WIN_PATH_RE",
    "EventFrame",
    "EventStreamBridge",
    "LiveMissionFeed",
    "Subscriber",
    "_clean_headline_fragment",
    "_collect_decisions",
    "_collect_recent_handoffs",
    "_discover_read_share_candidates",
    "_extract_bus_entries",
    "_extract_seat_entries",
    "_normalize_level",
    "_normalize_seat_health_status",
    "_parse_astra_status_and_verdict",
    "_prefer_local_ops_dir",
    "_probe_hub_flavor",
    "_read_installed_version",
    "_read_json_safe",
    "_read_jsonl_safe",
    "_read_jsonl_tail_safe",
    "_read_pid_file",
    "_resolve_gh_timeout_s",
    "_resolve_ops_dir",
    "_resolve_repo_root",
    "_resolve_runtime_paths",
    "_safe_finite_float",
    "_safe_nonneg_int",
    "_summarize_active_waves",
    "_utc_now_iso",
    "_validate_loopback_watch_url",
    "build_telemetry_hud_summary",
    "clear_snapshot_cache",
    "collect_autopilot_health",
    "collect_backlog_runway",
    "collect_cost_savings_roi",
    "collect_cost_status",
    "collect_event_delta",
    "collect_ghost_hands_status",
    "collect_handoffs_status",
    "collect_hdesk_seat_health",
    "collect_hub_runtime_status",
    "collect_live_feed_delta",
    "collect_plain_english_summary",
    "collect_prs_and_ci",
    "collect_read_share_metrics",
    "collect_release_train_status",
    "collect_smartscripts_catalog",
    "collect_snapshot",
    "collect_substrates_status",
    "collect_swarm_status",
    "collect_worktrees_status",
    "collect_world_state_summary",
    "create_event_stream_bridge",
    "format_plain_english_event",
    "scrub_live_feed_payload",
    "scrub_live_feed_text",
]

_SHIFT_SENTINEL_FILES = ("pcp_card.json", "DONE.json", "shift_state.json")


@dataclass(frozen=True)
class _CacheEntry:
    fingerprint: tuple[Any, ...]
    payload: dict[str, Any]
    git_sig: tuple[Any, ...] = ()


def _stat_file_sig(path: Path) -> tuple[int, int] | None:
    """Return ``(st_mtime_ns, st_size)`` or ``None`` when unavailable."""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _compute_git_worktree_sig(root: Path) -> tuple[Any, ...]:
    """Fast stat signature for ``.git`` metadata so worktrees refresh on git changes."""
    git_path = root / ".git"
    sig = _stat_file_sig(git_path)
    if sig is None:
        return (None, None)
    if git_path.is_dir():
        return (sig, _stat_file_sig(git_path / "worktrees"))
    return (sig, None)


def _fast_ops_dir(root: Path) -> Path:
    """Fast local-first ``.ops`` resolution avoiding repeated config_loader overhead."""
    local_ops = root / ".ops"
    if local_ops.is_dir():
        return local_ops
    return _resolve_ops_dir(root)


def _scan_dir_sigs(directory: Path) -> tuple[tuple[str, int, int], ...]:
    """Return sorted ``(name, st_mtime_ns, st_size)`` tuples for direct entries."""
    items: list[tuple[str, int, int]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                    items.append((entry.name, st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
    except OSError:
        return ()
    items.sort()
    return tuple(items)


def _scan_shifts_sigs(shifts_dir: Path) -> tuple[Any, ...]:
    """Scan ``.ops/shifts`` direct entries plus 1-level child sentinel files."""
    if not shifts_dir.is_dir():
        return ()
    direct: list[tuple[Any, ...]] = []
    try:
        with os.scandir(shifts_dir) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                    sentinels: list[tuple[str, int, int]] = []
                    if entry.is_dir(follow_symlinks=False):
                        child_dir = Path(entry.path)
                        for fname in _SHIFT_SENTINEL_FILES:
                            sig = _stat_file_sig(child_dir / fname)
                            if sig is not None:
                                sentinels.append((fname, sig[0], sig[1]))
                    direct.append(
                        (entry.name, st.st_mtime_ns, st.st_size, tuple(sentinels))
                    )
                except OSError:
                    continue
    except OSError:
        return ()
    direct.sort()
    return tuple(direct)


class _SnapshotCache:
    """Thread-safe event-driven snapshot cache with zero fixed TTL expiry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[Any, ...], _CacheEntry] = {}
        self._db_conns: dict[str, tuple[sqlite3.Connection, int, int]] = {}

    def _close_conn_locked(self, key: str) -> None:
        rec = self._db_conns.pop(key, None)
        if rec is None:
            return
        conn = rec[0]
        try:
            conn.close()
        except sqlite3.Error:
            pass

    def _read_sqlite_data_version(self, db_path: Path) -> int | None:
        """Read ``PRAGMA data_version`` via a lightweight read-only WAL connection."""
        key = str(db_path)
        try:
            st = db_path.stat()
        except OSError:
            with self._lock:
                self._close_conn_locked(key)
            return None

        db_dev, db_ino = st.st_dev, st.st_ino
        with self._lock:
            existing = self._db_conns.get(key)
            if existing is not None and (existing[1] != db_dev or existing[2] != db_ino):
                self._close_conn_locked(key)
                existing = None

            conn: sqlite3.Connection | None = existing[0] if existing is not None else None
            if conn is None:
                try:
                    encoded = quote(db_path.resolve().as_posix(), safe="/:")
                    uri = f"file:{encoded}?mode=ro"
                    conn = sqlite3.connect(
                        uri,
                        uri=True,
                        check_same_thread=False,
                        timeout=0.5,
                    )
                    conn.execute("PRAGMA query_only=ON")
                    self._db_conns[key] = (conn, db_dev, db_ino)
                except (OSError, sqlite3.Error):
                    return None

            try:
                row = conn.execute("PRAGMA data_version").fetchone()
            except sqlite3.Error:
                self._close_conn_locked(key)
                return None

            return int(row[0]) if row is not None and row[0] is not None else None

    def compute_fingerprint(self, root: Path) -> tuple[Any, ...]:
        """Compute a fast state fingerprint for ``root``'s resolved ``.ops`` dir."""
        ops_dir = _fast_ops_dir(root)
        ops_sig = _stat_file_sig(ops_dir)
        if ops_sig is None:
            # Clean up any previously tracked DB connection if ops_dir disappeared.
            self._read_sqlite_data_version(ops_dir / "swarm_state.db")
            return (str(ops_dir), False, (), (), None)

        ops_entries = _scan_dir_sigs(ops_dir)
        ops_map = {name: (mtime_ns, size) for name, mtime_ns, size in ops_entries}
        shifts_entries = _scan_shifts_sigs(ops_dir / "shifts") if "shifts" in ops_map else ()

        db_sig = ops_map.get("swarm_state.db")
        wal_sig = ops_map.get("swarm_state.db-wal")
        shm_sig = ops_map.get("swarm_state.db-shm")
        db_path = ops_dir / "swarm_state.db"
        data_version = (
            self._read_sqlite_data_version(db_path) if db_sig is not None else None
        )
        if db_sig is None:
            with self._lock:
                self._close_conn_locked(str(db_path))

        sqlite_token = (data_version, db_sig, wal_sig, shm_sig)
        return (str(ops_dir), True, ops_entries, shifts_entries, sqlite_token)

    def fetch(
        self,
        key: tuple[Any, ...],
        root: Path,
        builder: Callable[[dict[str, Any] | None, tuple[Any, ...] | None], dict[str, Any]],
        *,
        use_cache: bool,
        track_git_sig: bool = False,
    ) -> dict[str, Any]:
        """Return a shallow copy of the snapshot with cache telemetry attached."""
        if not use_cache:
            t_refresh = time.perf_counter()
            payload = builder(None, None)
            refresh_ms = (time.perf_counter() - t_refresh) * 1000.0
            result = dict(payload)
            result["cache_hit"] = False
            result["cache_telemetry"] = {
                "cache_hit": False,
                "invalidation_reason": "bypassed",
                "fingerprint_ms": 0.0,
                "refresh_ms": round(refresh_ms, 4),
            }
            return result

        t_fp = time.perf_counter()
        fingerprint = self.compute_fingerprint(root)
        git_sig = _compute_git_worktree_sig(root) if track_git_sig else ()
        fingerprint_ms = (time.perf_counter() - t_fp) * 1000.0

        with self._lock:
            entry = self._entries.get(key)
            if (
                entry is not None
                and entry.fingerprint == fingerprint
                and (not track_git_sig or entry.git_sig == git_sig)
            ):
                result = dict(entry.payload)
                result["cache_hit"] = True
                result["cache_telemetry"] = {
                    "cache_hit": True,
                    "invalidation_reason": None,
                    "fingerprint_ms": round(fingerprint_ms, 4),
                    "refresh_ms": 0.0,
                }
                return result
            reason = "cold" if entry is None else "state_changed"
            prev_payload = entry.payload if entry is not None else None
            prev_git_sig = entry.git_sig if entry is not None else None

        t_refresh = time.perf_counter()
        payload = builder(prev_payload, prev_git_sig)
        refresh_ms = (time.perf_counter() - t_refresh) * 1000.0

        with self._lock:
            self._entries[key] = _CacheEntry(
                fingerprint=fingerprint,
                payload=payload,
                git_sig=git_sig,
            )

        result = dict(payload)
        result["cache_hit"] = False
        result["cache_telemetry"] = {
            "cache_hit": False,
            "invalidation_reason": reason,
            "fingerprint_ms": round(fingerprint_ms, 4),
            "refresh_ms": round(refresh_ms, 4),
        }
        return result

    def clear(self) -> None:
        """Clear all cached snapshots and close cached read-only SQLite connections."""
        with self._lock:
            self._entries.clear()
            for key in list(self._db_conns):
                self._close_conn_locked(key)


_SNAPSHOT_CACHE = _SnapshotCache()


def _compute_state_fingerprint(repo_root: Path | str | None = None) -> tuple[Any, ...]:
    """Compute event-driven invalidation fingerprint for ``repo_root``."""
    return _SNAPSHOT_CACHE.compute_fingerprint(_resolve_repo_root(repo_root))


def clear_snapshot_cache() -> None:
    """Clear the Mission Control snapshot cache and close read-only SQLite handles."""
    _SNAPSHOT_CACHE.clear()


def _build_plain_english_summary(root: Path) -> dict[str, Any]:
    swarm = collect_swarm_status(root)
    return {
        "schema_version": PLAIN_SUMMARY_SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "backlog_runway": collect_backlog_runway(root),
        "active_waves": _summarize_active_waves(swarm),
        "release_train": collect_release_train_status(root),
        "autopilot_health": collect_autopilot_health(root),
        "cost_savings_roi": collect_cost_savings_roi(root),
        "live_feed": collect_live_feed_delta(root),
    }


def collect_plain_english_summary(
    repo_root: Path | str | None = None,
    *,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Build a fast (<2s), $0 local plain-English Mission Control summary.

    Deliberately skips slow external ``gh`` queries and ``git worktree list``.
    """
    root = _resolve_repo_root(repo_root)
    return _SNAPSHOT_CACHE.fetch(
        ("summary", str(root)),
        root,
        lambda _prev, _prev_git: _build_plain_english_summary(root),
        use_cache=use_cache,
    )


def _build_snapshot(
    root: Path,
    *,
    include_prs: bool,
    prev_payload: dict[str, Any] | None = None,
    prev_git_sig: tuple[Any, ...] | None = None,
) -> dict[str, Any]:
    handoffs_bundle = collect_handoffs_status(root, include_prs=include_prs)
    if prev_payload is not None and "smartscripts" in prev_payload:
        smartscripts = prev_payload["smartscripts"]
    else:
        smartscripts = collect_smartscripts_catalog(root)

    cur_git_sig = _compute_git_worktree_sig(root) if prev_payload is not None else None
    if (
        prev_payload is not None
        and prev_git_sig is not None
        and cur_git_sig == prev_git_sig
        and "worktrees" in prev_payload
    ):
        worktrees = prev_payload["worktrees"]
    else:
        worktrees = collect_worktrees_status(root)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "repo_root": str(root),
        "swarm": collect_swarm_status(root),
        "substrates": collect_substrates_status(root),
        "prs_ci": handoffs_bundle["prs_ci"],
        "smartscripts": smartscripts,
        "ghost_hands": collect_ghost_hands_status(root),
        "handoffs": {
            "observed": handoffs_bundle["observed"],
            "count": handoffs_bundle["handoff_count"],
            "items": handoffs_bundle["handoffs"],
        },
        "decisions": handoffs_bundle["decisions"],
        "worktrees": worktrees,
        "cost": collect_cost_status(root),
        "backlog_runway": collect_backlog_runway(root),
        "release_train": collect_release_train_status(root),
        "autopilot_health": collect_autopilot_health(root),
        "cost_savings_roi": collect_cost_savings_roi(root),
        "world_state": collect_world_state_summary(root),
        "live_feed": collect_live_feed_delta(root),
    }


def collect_snapshot(
    repo_root: Path | str | None = None,
    *,
    include_prs: bool = True,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Build unified live Mission Control JSON snapshot."""
    root = _resolve_repo_root(repo_root)
    return _SNAPSHOT_CACHE.fetch(
        ("snapshot", str(root), bool(include_prs)),
        root,
        lambda prev, prev_git: _build_snapshot(
            root,
            include_prs=include_prs,
            prev_payload=prev,
            prev_git_sig=prev_git,
        ),
        use_cache=use_cache,
        track_git_sig=True,
    )


def create_event_stream_bridge(
    repo_root: Path | str | None = None,
    **kwargs: Any,
) -> EventStreamBridge:
    """Create an ``EventStreamBridge`` bound to the resolved ``.ops`` directory."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _resolve_ops_dir(root)
    return EventStreamBridge(ops_dir, **kwargs)


def collect_event_delta(
    repo_root: Path | str | None = None,
    *,
    last_event_id: int | str | None = None,
) -> list[dict[str, Any]]:
    """Return replayable SSE event frames since ``last_event_id``."""
    bridge = create_event_stream_bridge(repo_root)
    frames = bridge.replay_since(last_event_id)
    return [{"seq": frame.seq, "event": frame.event, "data": frame.data} for frame in frames]


def _compute_percentile(sorted_vals: list[float], pct: float) -> float | None:
    """Compute exact linear-interpolated percentile from a sorted list of samples."""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = rank - lo
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac
    return round(val, 2)


def _load_telemetry_hud_records(ops_dir: Path) -> list[dict[str, Any]]:
    """Load real telemetry receipt rows from ``ops_dir`` without double-counting."""
    collected: list[dict[str, Any]] = []
    cap_path = ops_dir / "capability_ledger.jsonl"
    if cap_path.is_file():
        rows, _ = _read_jsonl_tail_safe(cap_path)
        for row in rows:
            if isinstance(row, dict) and str(row.get("state") or "").strip().lower() != "invoked":
                collected.append(row)

    for rel in (
        Path("smartscripts") / "exec_receipts.jsonl",
        Path("jev_receipts.jsonl"),
        Path("openrouter") / "receipts.jsonl",
    ):
        path = ops_dir / rel
        if path.is_file():
            rows, _ = _read_jsonl_tail_safe(path)
            for row in rows:
                if isinstance(row, dict):
                    collected.append(row)
    return collected


def build_telemetry_hud_summary(
    repo_root: Path | str | None = None,
    *,
    records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a plain-English token, cache-savings, cost USD, and P50/P95 latency HUD summary.

    When ``records`` is ``None``, reads local receipt JSONL files under the resolved
    ``.ops/`` directory. Never fabricates latency or cost estimates when empty.
    """
    if records is None:
        root = _resolve_repo_root(repo_root)
        ops_dir = _prefer_local_ops_dir(root)
        rows = _load_telemetry_hud_records(ops_dir)
    else:
        rows = [r for r in records if isinstance(r, dict)]

    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    total_tokens = 0
    cache_savings_tokens = 0
    cache_savings_usd = 0.0
    cost_usd = 0.0
    latencies: list[float] = []

    for row in rows:
        in_tok = _safe_nonneg_int(
            row.get("input_tokens") if row.get("input_tokens") is not None else row.get("prompt_tokens"),
            0,
        )
        out_tok = _safe_nonneg_int(
            row.get("output_tokens") if row.get("output_tokens") is not None else row.get("completion_tokens"),
            0,
        )
        cache_tok = _safe_nonneg_int(
            row.get("cache_read_tokens")
            if row.get("cache_read_tokens") is not None
            else (row.get("cached_tokens") if row.get("cached_tokens") is not None else row.get("cache_hit_tokens")),
            0,
        )
        row_total = row.get("total_tokens")
        tot_tok = (
            _safe_nonneg_int(row_total, in_tok + out_tok + cache_tok)
            if row_total is not None
            else (in_tok + out_tok + cache_tok)
        )
        saved_tok_raw = row.get("cache_savings_tokens")
        saved_tok = _safe_nonneg_int(saved_tok_raw, cache_tok) if saved_tok_raw is not None else cache_tok

        input_tokens += in_tok
        output_tokens += out_tok
        cache_read_tokens += cache_tok
        total_tokens += tot_tok
        cache_savings_tokens += saved_tok

        spend_raw = (
            row.get("cost_usd")
            if row.get("cost_usd") is not None
            else (row.get("cost_usd_est") if row.get("cost_usd_est") is not None else row.get("spend_usd"))
        )
        spend_num = _safe_finite_float(spend_raw)
        if spend_num is not None and spend_num >= 0:
            cost_usd += spend_num

        saved_usd_num = _safe_finite_float(row.get("cache_savings_usd"))
        if saved_usd_num is not None and saved_usd_num >= 0:
            cache_savings_usd += saved_usd_num

        lat_raw = (
            row.get("latency_ms")
            if row.get("latency_ms") is not None
            else (row.get("duration_ms") if row.get("duration_ms") is not None else row.get("elapsed_ms"))
        )
        lat_num = _safe_finite_float(lat_raw)
        if lat_num is not None and lat_num >= 0:
            latencies.append(lat_num)

    latencies.sort()
    p50 = _compute_percentile(latencies, 50.0)
    p95 = _compute_percentile(latencies, 95.0)
    cost_usd = round(cost_usd, 6)
    cache_savings_usd = round(cache_savings_usd, 6)
    observed = len(rows) > 0

    if not observed:
        plain_english = "No telemetry recorded yet."
    else:
        lat_part = (
            f"latency p50={p50:.1f}ms p95={p95:.1f}ms ({len(latencies)} samples)"
            if p50 is not None and p95 is not None
            else "latency no samples recorded"
        )
        plain_english = (
            f"{len(rows)} record(s) | "
            f"tokens total={total_tokens:,} (in={input_tokens:,}, out={output_tokens:,}, cache={cache_read_tokens:,}) | "
            f"cache savings={cache_savings_tokens:,} tok (${cache_savings_usd:.4f}) | "
            f"cost=${cost_usd:.4f} | "
            f"{lat_part}"
        )

    return {
        "schema_version": 1,
        "observed": observed,
        "record_count": len(rows),
        "tokens": {
            "input": input_tokens,
            "output": output_tokens,
            "cache_read": cache_read_tokens,
            "total": total_tokens,
        },
        "cache_savings": {
            "tokens": cache_savings_tokens,
            "usd": cache_savings_usd,
        },
        "cost_usd": cost_usd,
        "latency_ms": {
            "sample_count": len(latencies),
            "p50": p50,
            "p95": p95,
        },
        "plain_english": plain_english,
    }
