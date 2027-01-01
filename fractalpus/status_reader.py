"""Read-only, stdlib-only Fractalpus status reader and formatter.

Implements ``status_view.v1`` with strict honesty, cost, schema-drift,
performance, and Dad-mode output invariants. Pure Python 3.10+ stdlib,
``python -I`` safe, zero subprocesses, zero network calls, zero disk writes.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "status_view.v1"
COMMAND_NAME = "fractalpus status"

MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB
JSONL_TAIL_BYTES = 256 * 1024  # 256 KiB
MAX_SUMMARY_BYTES = 2047
MIN_INTERVAL_SECONDS = 0.5
DEFAULT_INTERVAL_SECONDS = 2.0
DEFAULT_STALE_SHIFT_SECONDS = 4 * 3600  # 4 hours without update -> stale/historical
PERMISSION_RETRY_DELAY_S = 0.025  # 25ms
THREADPOOL_MIN_FILES = 64


def _compute_status_reader_workers(total_files: int) -> int:
    """Scale ThreadPoolExecutor worker count from host CPU headroom with no hardcoded cap."""
    if total_files <= 1:
        return 1
    cpu_headroom = max(1, (os.cpu_count() or 4) * 4)
    return min(total_files, cpu_headroom)

JSONL_STREAMS = (
    "routing_ledger.jsonl",
    "cognitive_traces.jsonl",
    "ghost_hands_outcomes.jsonl",
    "ghost_hands_outcomes.jsonl",
    "wire_audit.jsonl",
    "wave8_scars.jsonl",
)

UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)
INTERNAL_KV_RE = re.compile(r"\b(?:cid|slot)=[^\s,;)]+", re.IGNORECASE)
INTERNAL_JARGON_STRIP_RE = re.compile(
    r"\b(?:conflict[-_ ]?cone|MAST[-_ ]?tagged|S[0-2])\b",
    re.IGNORECASE,
)
JARGON_RE = re.compile(r"\b(?:pcp_card|headRefOid|MAST)\b", re.IGNORECASE)
BRACES_RE = re.compile(r"[{}]")
EMPTY_PARENS_RE = re.compile(r"\(\s*\)")


def _resolve_ops_dir(root: Path, *, filename: str | None = None) -> Path:
    """Resolve the effective ``.ops/`` directory (worktree-inheritance aware).

    Delegates to ``fractalpus.config_loader.resolve_ops_root`` (then
    ``scripts.config_loader.resolve_ops_root``), falling back to
    ``root / ".ops"`` so ``python -I`` / isolated runs never crash.

    Strictly scopes non-git directories (e.g. an empty stranger temp dir) and
    standalone git repo roots to ``root / ".ops"`` so unrelated parent or temp
    ``.ops/`` shift-card fixtures never bleed into ``fractalpus status``.
    """
    is_linked_worktree = (root / ".git").is_file()
    if not is_linked_worktree:
        if (root / ".ops").is_dir() or (root / ".git").is_dir():
            return root / ".ops"
        # Not a git repo root and no local .ops: only inherit if inside a git repo.
        has_git_ancestor = any((anc / ".git").exists() for anc in root.parents)
        if not has_git_ancestor:
            return root / ".ops"

    mod_names = ("fractalpus.config_loader", "scripts.config_loader")
    for mod_name in mod_names:
        try:
            mod = sys.modules.get(mod_name)
            if mod is None:
                mod = __import__(mod_name, fromlist=["resolve_ops_root"])
            resolver = getattr(mod, "resolve_ops_root", None)
            if callable(resolver):
                resolved = resolver(root, filename=filename)
                if resolved is not None:
                    return Path(resolved)
        except Exception:
            continue
    return root / ".ops"


def _iter_jsonl_tail_lines(
    path: Path,
    *,
    tail_bytes: int = MAX_FILE_BYTES,
) -> tuple[list[bytes], str, str | None, tuple[int, int] | None]:
    """Read raw non-empty lines from the bounded tail of a JSONL file."""
    data, state, detail, truncated_head, stat_key = _read_bytes_with_retry(
        path, tail_bytes=tail_bytes
    )
    if state != "ok" or data is None:
        return [], state, detail, None
    if truncated_head:
        nl = data.find(b"\n")
        if nl == -1:
            return [], "ok", None, stat_key
        data = data[nl + 1 :]
    return data.splitlines(), "ok", None, stat_key


def _count_jsonl_receipts(
    path: Path,
    *,
    cache: dict[str, tuple[tuple[int, int], Any]] | None = None,
) -> tuple[int, str, str | None]:
    """Count valid JSON object lines in an optional receipt JSONL file.

    Uses a bounded read (<= 2 MiB) and stream-parses lines without retaining
    a list of decoded dicts. Never degrades ``exit_code``.
    """
    cache_key = f"count:{MAX_FILE_BYTES}:{path}"
    if cache is not None:
        try:
            st = path.stat()
            stat_key = (st.st_mtime_ns, st.st_size)
            cached = cache.get(cache_key)
            if cached is not None and cached[0] == stat_key:
                return int(cached[1]), "ok", None
        except (FileNotFoundError, PermissionError, OSError):
            pass

    raw_lines, state, detail, stat_key = _iter_jsonl_tail_lines(
        path, tail_bytes=MAX_FILE_BYTES
    )
    if state == "missing":
        if cache is not None:
            cache.pop(cache_key, None)
        return 0, "missing", None
    if state != "ok":
        if cache is not None:
            cache.pop(cache_key, None)
        return 0, state, detail

    count = 0
    bad_lines = 0
    loads = json.loads
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            bad_lines += 1
            continue
        if isinstance(obj, dict):
            count += 1
        else:
            bad_lines += 1

    if bad_lines > 0:
        if cache is not None:
            cache.pop(cache_key, None)
        return count, "corrupt", f"{bad_lines} corrupt JSONL line(s)"
    if cache is not None and stat_key is not None:
        cache[cache_key] = (stat_key, count)
    return count, "ok", None


def _read_jev_receipts(
    path: Path,
    *,
    cache: dict[str, tuple[tuple[int, int], Any]] | None = None,
) -> tuple[int, float, int, str, str | None]:
    """Read hosted Jev API receipt JSONL and sum numeric ``cost_usd_est`` values.

    Returns ``(jev_calls, jev_cost_usd, priced_calls, state, detail)``.
    Stream-parses lines without retaining a list of decoded dicts.
    Malformed JSON lines and missing, non-numeric, or negative ``cost_usd_est``
    values are ignored defensively; cache hits with ``cost_usd_est == 0``
    contribute ``0.0``. Never degrades ``exit_code``.
    """
    cache_key = f"jev:{MAX_FILE_BYTES}:{path}"
    if cache is not None:
        try:
            st = path.stat()
            stat_key = (st.st_mtime_ns, st.st_size)
            cached = cache.get(cache_key)
            if cached is not None and cached[0] == stat_key:
                c_calls, c_cost, c_priced = cached[1]
                return int(c_calls), float(c_cost), int(c_priced), "ok", None
        except (FileNotFoundError, PermissionError, OSError):
            pass

    raw_lines, state, detail, stat_key = _iter_jsonl_tail_lines(
        path, tail_bytes=MAX_FILE_BYTES
    )
    if state == "missing":
        if cache is not None:
            cache.pop(cache_key, None)
        return 0, 0.0, 0, "missing", None
    if state != "ok":
        if cache is not None:
            cache.pop(cache_key, None)
        return 0, 0.0, 0, state, detail

    jev_calls = 0
    jev_cost = 0.0
    priced_calls = 0
    bad_lines = 0
    loads = json.loads
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            bad_lines += 1
            continue
        if not isinstance(rec, dict):
            bad_lines += 1
            continue
        jev_calls += 1
        val = _sanitize_cost(rec.get("cost_usd_est"))
        if val is not None and val >= 0.0:
            jev_cost += val
            priced_calls += 1

    jev_cost = round(jev_cost, 12)
    if bad_lines > 0:
        if cache is not None:
            cache.pop(cache_key, None)
        return (
            jev_calls,
            jev_cost,
            priced_calls,
            "corrupt",
            f"{bad_lines} corrupt JSONL line(s)",
        )
    if cache is not None and stat_key is not None:
        cache[cache_key] = (stat_key, (jev_calls, jev_cost, priced_calls))
    return jev_calls, jev_cost, priced_calls, "ok", None


def _sanitize_cost(value: Any) -> float | None:
    """Return a finite float cost, or None if unmeasured/invalid.

    ``None`` = unmeasured (never coerced to 0.0).
    ``0.0`` = verified free.
    Booleans, NaN, Inf, and non-numeric values are rejected as None.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval):
            return None
        return fval
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            fval = float(text)
        except ValueError:
            return None
        if not math.isfinite(fval):
            return None
        return fval
    return None


def _parse_iso_epoch(value: Any) -> float | None:
    """Parse an ISO-8601 UTC timestamp string or numeric epoch into seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        from datetime import datetime, timezone

        norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(norm)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _shift_last_activity_epoch(obj: dict[str, Any], fpath: Path) -> float | None:
    """Return best-known last-activity epoch seconds for a shift record."""
    for key in (
        "updated_utc",
        "updated_at",
        "heartbeat_utc",
        "heartbeat_at",
        "ts_utc",
        "timestamp_utc",
        "timestamp",
        "ts",
        "launch_utc",
        "created_at",
    ):
        epoch = _parse_iso_epoch(obj.get(key))
        if epoch is not None:
            return epoch
    try:
        return fpath.stat().st_mtime
    except OSError:
        return None


def _normalize_timestamp(record: dict[str, Any]) -> str | None:
    """Normalize timestamp in priority order: ts_utc -> timestamp_utc -> timestamp -> ts."""
    for key in ("ts_utc", "timestamp_utc", "timestamp", "ts"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            return str(val)
    return None


def _clean_text(text: Any) -> str:
    """Strip UUIDs, raw braces, internal IDs, jargon tokens, and newlines for Dad-mode output."""
    if text is None:
        return ""
    s = str(text).replace("\r", " ").replace("\n", " ").strip()
    s = UUID_RE.sub("", s)
    s = INTERNAL_KV_RE.sub("", s)
    s = INTERNAL_JARGON_STRIP_RE.sub("", s)
    s = BRACES_RE.sub("", s)
    s = JARGON_RE.sub("card", s)
    s = EMPTY_PARENS_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


_EVENT_SUMMARY_FIELDS = (
    "gate",
    "action",
    "effort",
    "active_gear",
    "mode",
    "jev_status",
    "source",
    "reason",
    "status",
)
_MAX_EVENT_SUMMARY_LEN = 160


def _extract_event_summary(rec: dict[str, Any]) -> str:
    """Extract explicit event summary or synthesize a compact Dad-mode-safe one."""
    existing = rec.get("summary") or rec.get("message") or rec.get("note")
    if existing:
        return str(existing)

    parts: list[str] = []
    for key in _EVENT_SUMMARY_FIELDS:
        val = rec.get(key)
        if val is None or isinstance(val, (dict, list, tuple, set)):
            continue
        if isinstance(val, bool):
            cleaned = "true" if val else "false"
        elif isinstance(val, float):
            if not math.isfinite(val):
                continue
            cleaned = _clean_text(val)
        elif isinstance(val, int):
            cleaned = _clean_text(val)
        elif isinstance(val, str):
            if not val.strip():
                continue
            cleaned = _clean_text(val)
        else:
            continue
        if cleaned:
            parts.append(f"{key}={cleaned}")

    if not parts:
        return ""
    joined = " ".join(parts)
    if len(joined) > _MAX_EVENT_SUMMARY_LEN:
        return joined[: _MAX_EVENT_SUMMARY_LEN - 3].rstrip() + "..."
    return joined


def _source_entry(
    name: str,
    path: Path,
    state: str,
    *,
    required: bool = False,
    detail: str | None = None,
    count: int | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": name,
        "path": str(path),
        "state": state,
        "required": required,
    }
    if detail:
        entry["detail"] = detail
    if count is not None:
        entry["count"] = count
    return entry


def _read_bytes_with_retry(
    path: Path,
    *,
    max_bytes: int = MAX_FILE_BYTES,
    tail_bytes: int | None = None,
    need_stat: bool = True,
) -> tuple[bytes | None, str, str | None, bool, tuple[int, int] | None]:
    """Read file bytes safely with 1 retry on Windows PermissionError.

    Returns ``(data, state, detail, truncated_head, stat_key)``.
    ``state`` is one of ``"ok"``, ``"missing"``, ``"locked"``, ``"oversized"``, ``"error"``.
    When ``need_stat=False`` and ``tail_bytes is None``, skips ``os.fstat``
    and enforces ``max_bytes`` via ``read(max_bytes + 1)``.
    """
    for attempt in range(2):
        try:
            with path.open("rb") as fh:
                if tail_bytes is None and not need_stat:
                    data = fh.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        return (
                            None,
                            "oversized",
                            f"exceeds {max_bytes} byte cap (>{max_bytes} bytes)",
                            False,
                            None,
                        )
                    return data, "ok", None, False, None
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode):
                    return None, "missing", "not a regular file", False, None
                stat_key = (st.st_mtime_ns, st.st_size)
                if tail_bytes is not None:
                    if st.st_size > tail_bytes:
                        fh.seek(st.st_size - tail_bytes)
                        return fh.read(tail_bytes), "ok", None, True, stat_key
                    return fh.read(tail_bytes), "ok", None, False, stat_key
                if st.st_size > max_bytes:
                    return (
                        None,
                        "oversized",
                        f"exceeds {max_bytes} byte cap ({st.st_size} bytes)",
                        False,
                        stat_key,
                    )
                return fh.read(max_bytes), "ok", None, False, stat_key
        except FileNotFoundError:
            return None, "missing", None, False, None
        except PermissionError as exc:
            if attempt == 0:
                time.sleep(PERMISSION_RETRY_DELAY_S)
                continue
            return None, "locked", str(exc), False, None
        except OSError as exc:
            return None, "error", str(exc), False, None
    return None, "locked", "permission denied", False, None


def _read_json_file(
    path: Path,
    *,
    cache: dict[str, tuple[tuple[int, int], Any]] | None = None,
) -> tuple[Any, str, str | None]:
    """Read and parse a JSON file, respecting size cap, retry, and optional cache."""
    cache_key = str(path)
    if cache is not None:
        try:
            st = path.stat()
            stat_key = (st.st_mtime_ns, st.st_size)
            cached = cache.get(cache_key)
            if cached is not None and cached[0] == stat_key:
                return cached[1], "ok", None
        except (FileNotFoundError, PermissionError, OSError):
            pass

    data, state, detail, _trunc, stat_key = _read_bytes_with_retry(
        path, max_bytes=MAX_FILE_BYTES, need_stat=(cache is not None)
    )
    if state != "ok" or data is None:
        if cache is not None:
            cache.pop(cache_key, None)
        return None, state, detail
    try:
        parsed = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        if cache is not None:
            cache.pop(cache_key, None)
        return None, "corrupt", str(exc)

    if cache is not None and stat_key is not None:
        cache[cache_key] = (stat_key, parsed)
    return parsed, "ok", None


def _read_jsonl_tail(
    path: Path,
    *,
    cache: dict[str, tuple[tuple[int, int], Any]] | None = None,
    tail_bytes: int = JSONL_TAIL_BYTES,
) -> tuple[list[dict[str, Any]], int, str, str | None]:
    """Read bounded tail of a JSONL file (default <= 256 KiB).

    Skips partial first line when seeking mid-file. Skips corrupt lines and
    returns ``(records, bad_lines, state, detail)``.
    """
    cache_key = f"jsonl:{tail_bytes}:{path}"
    if cache is not None:
        try:
            st = path.stat()
            stat_key = (st.st_mtime_ns, st.st_size)
            cached = cache.get(cache_key)
            if cached is not None and cached[0] == stat_key:
                recs, bad = cached[1]
                return recs, bad, "ok", None
        except (FileNotFoundError, PermissionError, OSError):
            pass

    data, state, detail, truncated_head, stat_key = _read_bytes_with_retry(
        path, tail_bytes=tail_bytes
    )
    if state != "ok" or data is None:
        if cache is not None:
            cache.pop(cache_key, None)
        return [], 0, state, detail

    if truncated_head:
        nl = data.find(b"\n")
        if nl == -1:
            return [], 0, "ok", None
        data = data[nl + 1 :]

    records: list[dict[str, Any]] = []
    bad_lines = 0
    loads = json.loads
    for raw_line in data.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            bad_lines += 1
            continue
        if isinstance(obj, dict):
            records.append(obj)
        else:
            bad_lines += 1

    if bad_lines > 0:
        if cache is not None:
            cache.pop(cache_key, None)
        return records, bad_lines, "corrupt", f"{bad_lines} corrupt JSONL line(s)"

    if cache is not None and stat_key is not None:
        cache[cache_key] = (stat_key, (records, bad_lines))
    return records, 0, "ok", None


def _read_sqlite_budget(path: Path) -> tuple[dict[str, Any], str, str | None]:
    """Open SQLite ledger strictly read-only via URI ``?mode=ro``."""
    if not path.exists():
        return {}, "missing", None
    import sqlite3

    for attempt in range(2):
        try:
            if not path.exists():
                return {}, "missing", None
            uri = f"{path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=0.5)
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                )
                tables = [row[0] for row in cur.fetchall()]
                total_cost: float | None = None
                has_measured = False
                row_count = 0

                # BudgetLedger schema: avoid double-counting window_spend vs reservations.
                ws_has_positive = False
                ws_total: float | None = None
                ws_rows = 0
                if "window_spend" in tables:
                    cur.execute("PRAGMA table_info(window_spend)")
                    ws_cols = [r[1] for r in cur.fetchall()]
                    if "spent_usd" in ws_cols:
                        cur.execute("SELECT spent_usd FROM window_spend")
                        for (val,) in cur.fetchall():
                            ws_rows += 1
                            cleaned = _sanitize_cost(val)
                            if cleaned is not None:
                                if cleaned > 0.0:
                                    ws_has_positive = True
                                    ws_total = (ws_total or 0.0) + cleaned
                                elif ws_total is None:
                                    ws_total = 0.0

                res_has_committed = False
                res_total: float | None = None
                res_rows = 0
                if not ws_has_positive and "reservations" in tables:
                    cur.execute("PRAGMA table_info(reservations)")
                    res_cols = [r[1] for r in cur.fetchall()]
                    if "actual_usd" in res_cols:
                        if "state" in res_cols:
                            cur.execute(
                                "SELECT actual_usd FROM reservations "
                                "WHERE state = 'COMMITTED' AND actual_usd IS NOT NULL"
                            )
                        else:
                            cur.execute(
                                "SELECT actual_usd FROM reservations WHERE actual_usd IS NOT NULL"
                            )
                        for (val,) in cur.fetchall():
                            res_rows += 1
                            cleaned = _sanitize_cost(val)
                            if cleaned is not None:
                                res_has_committed = True
                                res_total = (res_total or 0.0) + cleaned

                if ws_has_positive:
                    has_measured = True
                    total_cost = ws_total
                    row_count += ws_rows
                elif res_has_committed:
                    has_measured = True
                    total_cost = res_total
                    row_count += res_rows

                # Also support generic spend tables with cost_usd / actual_cost_usd / cost columns.
                ledger_tables = {"window_spend", "reservations", "scope_caps"}
                for tbl in tables:
                    if tbl in ledger_tables:
                        continue
                    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", tbl):
                        continue
                    cur.execute(f"PRAGMA table_info({tbl})")
                    cols = [r[1] for r in cur.fetchall()]
                    cost_col = next(
                        (c for c in ("cost_usd", "actual_cost_usd", "cost") if c in cols),
                        None,
                    )
                    if cost_col is not None:
                        cur.execute(f"SELECT {cost_col} FROM {tbl}")
                        for (val,) in cur.fetchall():
                            row_count += 1
                            cleaned = _sanitize_cost(val)
                            if cleaned is not None:
                                has_measured = True
                                total_cost = (total_cost or 0.0) + cleaned
                return {
                    "tables": tables,
                    "row_count": row_count,
                    "total_cost_usd": total_cost if has_measured else None,
                }, "ok", None
            finally:
                conn.close()
        except PermissionError as exc:
            if attempt == 0:
                time.sleep(PERMISSION_RETRY_DELAY_S)
                continue
            return {}, "locked", str(exc)
        except sqlite3.DatabaseError as exc:
            return {}, "corrupt", str(exc)
        except OSError as exc:
            return {}, "error", str(exc)
    return {}, "locked", "permission denied"


def _is_genuine_shift_card_filename(fname: str) -> bool:
    """Return True only for genuine shift card ``.json`` filenames (excluding staleness/lock/tmp/hidden)."""
    if not fname.endswith(".json") or fname.startswith("."):
        return False
    low = fname.lower()
    for bad in (".staleness", ".lock", ".tmp", ".bak", ".backup", "~"):
        if bad in low:
            return False
    return True


def _discover_shift_files(shifts_dir: Path) -> list[tuple[str, Path]]:
    """Discover shift JSON files using single-pass ``os.scandir`` (depth <= 1).

    Avoids ``os.walk`` overhead, redundant Windows ``stat()`` calls, and
    ``Path.relative_to`` allocations while preserving exact sort order and
    symlink safety (``follow_symlinks=False``).
    """
    try:
        if not shifts_dir.is_dir():
            return []
        top_files: list[tuple[str, str]] = []
        subdirs: list[tuple[str, str]] = []
        with os.scandir(shifts_dir) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append((entry.name, entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        name = entry.name
                        if _is_genuine_shift_card_filename(name):
                            top_files.append((name, entry.path))
                except OSError:
                    continue
    except OSError:
        return []

    discovered: list[tuple[str, Path]] = []
    if top_files:
        top_files.sort()
        for _name, fpath in top_files:
            discovered.append(("shift_card", Path(fpath)))

    if subdirs:
        subdirs.sort()
        for _dname, dpath in subdirs:
            sub_matches: list[tuple[str, str]] = []
            try:
                with os.scandir(dpath) as sit:
                    for sentry in sit:
                        sname = sentry.name
                        if not (
                            sname == "pcp_card.json"
                            or sname == "DONE.json"
                            or (
                                sname.startswith("manifest_telemetry_")
                                and sname.endswith(".json")
                            )
                        ):
                            continue
                        try:
                            if sentry.is_file(follow_symlinks=False):
                                sub_matches.append((sname, sentry.path))
                        except OSError:
                            continue
            except OSError:
                continue
            if sub_matches:
                sub_matches.sort()
                for sname, spath in sub_matches:
                    discovered.append((sname, Path(spath)))
    return discovered


def read_status(
    repo_root: str | os.PathLike[str] | None = None,
    *,
    ops_dir: str | os.PathLike[str] | None = None,
    shifts_dir: str | os.PathLike[str] | None = None,
    include_telemetry: bool = True,
    cache: dict[str, tuple[tuple[int, int], Any]] | None = None,
) -> dict[str, Any]:
    """Read Fractalpus status strictly read-only and return ``status_view.v1``."""
    t0 = time.perf_counter()

    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    explicit_ops = ops_dir is not None
    ops_path = Path(ops_dir) if explicit_ops else _resolve_ops_dir(root)
    is_linked_worktree = (not explicit_ops) and (root / ".git").is_file()
    shifts_path = Path(shifts_dir) if shifts_dir is not None else (ops_path / "shifts")

    def _ops_file(fname: str) -> Path:
        candidate = ops_path / fname
        if explicit_ops or not is_linked_worktree or candidate.exists():
            return candidate
        return _resolve_ops_dir(root, filename=fname) / fname

    source_status: list[dict[str, Any]] = []
    schema_warnings: list[str] = []
    blockers: list[dict[str, str]] = []
    lanes: list[dict[str, Any]] = []
    recent_events: list[dict[str, Any]] = []
    exit_code = 0

    # 1. .ops/MISSION.json (required)
    mission_path = _ops_file("MISSION.json")
    mission_raw, m_state, m_detail = _read_json_file(mission_path, cache=cache)
    source_status.append(
        _source_entry("MISSION.json", mission_path, m_state, required=True, detail=m_detail)
    )
    mission_data: dict[str, Any] = {
        "title": "Unknown mission",
        "state": "missing",
        "objective": "",
        "schema_version": None,
    }
    if m_state == "ok" and isinstance(mission_raw, dict):
        mission_data = {
            "title": str(mission_raw.get("title") or mission_raw.get("name") or mission_raw.get("mission") or "Active mission"),
            "state": str(mission_raw.get("state") or mission_raw.get("status") or "active"),
            "objective": str(mission_raw.get("objective") or mission_raw.get("summary") or ""),
            "schema_version": mission_raw.get("schema_version"),
        }
    else:
        exit_code = 1
        if m_state == "missing":
            blockers.append(
                {
                    "severity": "STUCK",
                    "message": "Mission file is missing",
                    "fix": "fractalpus init",
                }
            )
        elif m_state == "corrupt":
            blockers.append(
                {
                    "severity": "DEGRADED",
                    "message": "Mission file is corrupt",
                    "fix": "fractalpus doctor",
                }
            )
        elif m_state == "locked":
            blockers.append(
                {
                    "severity": "WARN",
                    "message": "Mission file is locked by another process",
                    "fix": "fractalpus status --watch",
                }
            )
        else:
            blockers.append(
                {
                    "severity": "DEGRADED",
                    "message": "Mission file could not be read",
                    "fix": "fractalpus doctor",
                }
            )

    # 2. .ops/CURRENT.md (optional)
    current_path = _ops_file("CURRENT.md")
    c_bytes, c_state, c_detail, _c_trunc, _c_key = _read_bytes_with_retry(
        current_path, max_bytes=MAX_FILE_BYTES
    )
    source_status.append(_source_entry("CURRENT.md", current_path, c_state, detail=c_detail))
    if c_state in ("locked", "oversized", "error"):
        exit_code = 1

    # 3. .ops/fractalpus.json (optional)
    cfg_path = _ops_file("fractalpus.json")
    cfg_raw, cfg_state, cfg_detail = _read_json_file(cfg_path, cache=cache)
    source_status.append(_source_entry("fractalpus.json", cfg_path, cfg_state, detail=cfg_detail))
    if cfg_state in ("corrupt", "locked", "oversized", "error"):
        exit_code = 1
    if cfg_state == "corrupt":
        blockers.append(
            {
                "severity": "DEGRADED",
                "message": "Org config file is corrupt",
                "fix": "fractalpus doctor",
            }
        )
    elif cfg_state == "locked":
        blockers.append(
            {
                "severity": "WARN",
                "message": "Org config file is locked",
                "fix": "fractalpus status",
            }
        )

    # 4. .ops/board_audit_cache.json (optional)
    board_path = _ops_file("board_audit_cache.json")
    board_raw, b_state, b_detail = _read_json_file(board_path, cache=cache)
    source_status.append(_source_entry("board_audit_cache.json", board_path, b_state, detail=b_detail))
    if b_state in ("corrupt", "locked", "oversized", "error"):
        exit_code = 1

    # 5. Shift cards / DONE.json / manifest_telemetry_*.json (+ JSONL tails, sqlite budget,
    #    jev_receipts, and smartscripts exec_receipts all overlapped in one ThreadPoolExecutor)
    db_path = ops_path / "budget_ledger.db"
    jev_path = ops_path / "jev_receipts.jsonl"
    ss_exec_path = ops_path / "smartscripts" / "exec_receipts.jsonl"

    shift_files = _discover_shift_files(shifts_path)
    if not include_telemetry:
        shift_files = [
            (k, p) for k, p in shift_files if not k.startswith("manifest_telemetry_")
        ]

    jsonl_results: list[tuple[list[dict[str, Any]], int, str, str | None]] = []
    stream_paths = [ops_path / stream_name for stream_name in JSONL_STREAMS] if include_telemetry else []

    total_files = len(shift_files) + len(stream_paths) + 3
    if total_files >= THREADPOOL_MIN_FILES:
        import concurrent.futures

        max_workers = _compute_status_reader_workers(total_files)
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                db_fut = pool.submit(_read_sqlite_budget, db_path)
                jev_fut = pool.submit(_read_jev_receipts, jev_path, cache=cache)
                ss_fut = pool.submit(_count_jsonl_receipts, ss_exec_path, cache=cache)
                jsonl_futs = [pool.submit(_read_jsonl_tail, sp, cache=cache) for sp in stream_paths]
                shift_futs = [pool.submit(_read_json_file, item[1], cache=cache) for item in shift_files]
                shift_reads = [f.result() for f in shift_futs]
                jsonl_results = [f.result() for f in jsonl_futs]
                db_result = db_fut.result()
                jev_result = jev_fut.result()
                ss_result = ss_fut.result()
            # Retry only transient descriptor-exhaustion (EMFILE/ENFILE) reads serially after pool drains.
            def _is_fd_exhaustion(detail: str | None) -> bool:
                if not detail:
                    return False
                low = detail.lower()
                return "too many open files" in low or "emfile" in low or "enfile" in low

            shift_reads = [
                _read_json_file(shift_files[idx][1], cache=cache)
                if res[1] == "error" and _is_fd_exhaustion(res[2])
                else res
                for idx, res in enumerate(shift_reads)
            ]
            jsonl_results = [
                _read_jsonl_tail(stream_paths[idx], cache=cache)
                if res[2] == "error" and _is_fd_exhaustion(res[3])
                else res
                for idx, res in enumerate(jsonl_results)
            ]
            if db_result[1] == "error" and _is_fd_exhaustion(db_result[2]):
                db_result = _read_sqlite_budget(db_path)
            if jev_result[3] == "error" and _is_fd_exhaustion(jev_result[4]):
                jev_result = _read_jev_receipts(jev_path, cache=cache)
            if ss_result[1] == "error" and _is_fd_exhaustion(ss_result[2]):
                ss_result = _count_jsonl_receipts(ss_exec_path, cache=cache)
        except RuntimeError:
            shift_reads = [_read_json_file(fpath, cache=cache) for _k, fpath in shift_files]
            jsonl_results = [_read_jsonl_tail(sp, cache=cache) for sp in stream_paths]
            db_result = _read_sqlite_budget(db_path)
            jev_result = _read_jev_receipts(jev_path, cache=cache)
            ss_result = _count_jsonl_receipts(ss_exec_path, cache=cache)
    else:
        shift_reads = [_read_json_file(fpath, cache=cache) for _k, fpath in shift_files]
        jsonl_results = [_read_jsonl_tail(sp, cache=cache) for sp in stream_paths]
        db_result = _read_sqlite_budget(db_path)
        jev_result = _read_jev_receipts(jev_path, cache=cache)
        ss_result = _count_jsonl_receipts(ss_exec_path, cache=cache)

    cost_measured_values: list[float] = []
    unmeasured_count = 0
    done_count = 0
    working_count = 0
    stuck_count = 0
    stale_count = 0
    shift_corrupt = 0
    shift_locked = 0
    now_epoch = time.time()

    # Pre-scan DONE.json records so sibling pcp_card.json / matching top-level
    # shift cards are never double-counted as still "working".
    done_dirs: set[Path] = set()
    done_cids: set[str] = set()
    for (kind, fpath), (obj, f_state, _f_detail) in zip(shift_files, shift_reads):
        if f_state != "ok" or not isinstance(obj, dict):
            continue
        if kind == "DONE.json":
            done_dirs.add(fpath.parent)
            cid = obj.get("conversation_id")
            if isinstance(cid, str) and cid.strip():
                done_cids.add(cid.strip())

    for (kind, fpath), (obj, f_state, f_detail) in zip(shift_files, shift_reads):
        if f_state != "ok" or not isinstance(obj, dict):
            if f_state == "corrupt" or (f_state == "ok" and not isinstance(obj, dict)):
                shift_corrupt += 1
                exit_code = 1
                source_status.append(
                    _source_entry(fpath.name, fpath, "corrupt", detail=f_detail or "expected JSON object")
                )
            elif f_state == "locked":
                shift_locked += 1
                exit_code = 1
                source_status.append(_source_entry(fpath.name, fpath, "locked", detail=f_detail))
            else:
                exit_code = 1
                source_status.append(_source_entry(fpath.name, fpath, f_state, detail=f_detail))
            continue

        # Skip pcp_card.json if sibling DONE.json already represents this shift
        if kind == "pcp_card.json" and fpath.parent in done_dirs:
            continue

        # Skip top-level shift card superseded by a DONE.json with the same conversation_id
        if kind == "shift_card":
            cid = obj.get("conversation_id")
            if isinstance(cid, str) and cid.strip() in done_cids:
                continue

        # Verify genuine shift-card schema for top-level shift cards (skip non-card metadata JSON)
        if kind == "shift_card" and not any(
            k in obj
            for k in ("conversation_id", "status", "state", "shift_id", "lane", "worker", "role", "level")
        ):
            continue

        # Schema drift checks
        if kind == "DONE.json" and obj.get("schema_version") == "1.0":
            schema_warnings.append(
                f"{fpath.name}: undeclared legacy schema_version '1.0'"
            )
        if "model" not in obj or not obj.get("model"):
            schema_warnings.append(f"{fpath.name}: missing model field")

        ts = _normalize_timestamp(obj)
        cost_val = _sanitize_cost(
            obj.get("cost_usd", obj.get("actual_cost_usd", obj.get("cost")))
        )
        if cost_val is not None:
            cost_measured_values.append(cost_val)
        else:
            unmeasured_count += 1

        raw_status = str(obj.get("status") or obj.get("state") or ("done" if kind == "DONE.json" else "active")).lower()
        is_retired_or_archived = bool(
            obj.get("retired_at")
            or obj.get("retired_utc")
            or obj.get("retired") is True
            or obj.get("archived_at")
            or obj.get("archived_utc")
            or obj.get("archived") is True
            or obj.get("completed_at")
            or obj.get("completed_utc")
            or obj.get("active") is False
        )
        if is_retired_or_archived or raw_status in (
            "done",
            "complete",
            "completed",
            "merged",
            "closed",
            "ok",
            "retired",
            "archived",
            "cancelled",
            "canceled",
            "superseded",
        ):
            done_count += 1
            norm_state = "DONE"
        elif raw_status in ("stuck", "blocked", "failed", "error"):
            stuck_count += 1
            norm_state = "STUCK"
        elif raw_status == "stale":
            stale_count += 1
            norm_state = "STALE"
        else:
            last_epoch = _shift_last_activity_epoch(obj, fpath)
            if (
                last_epoch is not None
                and (now_epoch - last_epoch) > DEFAULT_STALE_SHIFT_SECONDS
            ):
                stale_count += 1
                norm_state = "STALE"
            else:
                working_count += 1
                norm_state = "WORK"

        raw_lane_name = (
            obj.get("lane")
            or obj.get("worker")
            or obj.get("shift_id")
            or obj.get("slot")
            or (
                f"{obj.get('level')}-{obj.get('role')}"
                if obj.get("level") and obj.get("role")
                else obj.get("level") or obj.get("role")
            )
            or (fpath.parent.name if fpath.parent != shifts_path else fpath.stem)
        )
        lane_name = str(raw_lane_name)
        lanes.append(
            {
                "name": lane_name,
                "state": norm_state,
                "model": obj.get("model"),
                "cost_usd": cost_val,
                "timestamp": ts,
                "summary": str(obj.get("summary") or obj.get("title") or ""),
                "source": fpath.name,
            }
        )

    if shift_corrupt > 0:
        blockers.append(
            {
                "severity": "DEGRADED",
                "message": f"{shift_corrupt} shift file(s) are corrupt",
                "fix": "fractalpus doctor",
            }
        )
    if shift_locked > 0:
        blockers.append(
            {
                "severity": "WARN",
                "message": f"{shift_locked} shift file(s) are locked",
                "fix": "fractalpus status",
            }
        )

    if not shift_files:
        source_status.append(_source_entry("shifts", shifts_path, "missing", count=0))
    else:
        source_status.append(
            _source_entry("shifts", shifts_path, "ok", count=len(shift_files))
        )

    # 6. Bounded tail of JSONL telemetry streams
    if include_telemetry:
        for stream_name, stream_path, (recs, bad_lines, s_state, s_detail) in zip(
            JSONL_STREAMS, stream_paths, jsonl_results
        ):
            source_status.append(
                _source_entry(
                    stream_name,
                    stream_path,
                    s_state,
                    detail=s_detail,
                    count=len(recs) if s_state in ("ok", "corrupt") else None,
                )
            )
            if s_state in ("corrupt", "locked", "oversized", "error"):
                exit_code = 1
            if s_state == "corrupt":
                blockers.append(
                    {
                        "severity": "WARN",
                        "message": f"Skipped {bad_lines} bad line(s) in {stream_name}",
                        "fix": "fractalpus doctor",
                    }
                )
            for rec in recs[-10:]:
                c_val = _sanitize_cost(
                    rec.get("cost_usd", rec.get("actual_cost_usd", rec.get("cost")))
                )
                if c_val is not None:
                    cost_measured_values.append(c_val)
                event_name = str(
                    rec.get("event")
                    or rec.get("record_type")
                    or rec.get("event_type")
                    or rec.get("kind")
                    or rec.get("action")
                    or "event"
                )
                recent_events.append(
                    {
                        "stream": stream_name,
                        "timestamp": _normalize_timestamp(rec),
                        "event": event_name,
                        "summary": _extract_event_summary(rec),
                        "cost_usd": c_val,
                    }
                )

    # 7. SQLite budget ledger (strictly read-only ?mode=ro)
    db_info, db_state, db_detail = db_result
    source_status.append(_source_entry("budget_ledger.db", db_path, db_state, detail=db_detail))
    if db_state in ("corrupt", "locked", "error"):
        exit_code = 1
    db_cost = _sanitize_cost(db_info.get("total_cost_usd"))
    ledger_spend_usd = round(db_cost, 12) if db_cost is not None else 0.0

    # 8. Optional hosted Jev API and 3-Gear SmartScript receipts (never degrade exit_code)
    jev_calls, jev_cost_usd, jev_priced_calls, jev_state, jev_detail = jev_result
    source_status.append(
        _source_entry(
            "jev_receipts.jsonl",
            jev_path,
            jev_state,
            detail=jev_detail,
            count=jev_calls if jev_state in ("ok", "corrupt") else None,
        )
    )

    smartscript_runs, ss_state, ss_detail = ss_result
    source_status.append(
        _source_entry(
            "smartscripts/exec_receipts.jsonl",
            ss_exec_path,
            ss_state,
            detail=ss_detail,
            count=smartscript_runs if ss_state in ("ok", "corrupt") else None,
        )
    )

    # Sort recent events by timestamp descending (keep newest 20)
    recent_events.sort(key=lambda e: e.get("timestamp") or "", reverse=True)
    recent_events = recent_events[:20]

    total_lanes = len(lanes)
    other_measured_usd = sum(cost_measured_values) if cost_measured_values else 0.0
    total_cost_usd = round(ledger_spend_usd + jev_cost_usd + other_measured_usd, 12)
    has_measured_spend = (
        db_cost is not None or bool(cost_measured_values) or jev_priced_calls > 0
    )
    has_receipt_activity = jev_calls > 0 or smartscript_runs > 0
    cost_state = "measured" if (has_measured_spend or has_receipt_activity) else "unmeasured"
    total_usd: float | None = total_cost_usd if cost_state == "measured" else None
    measured_items = (
        len(cost_measured_values)
        + (1 if db_cost is not None else 0)
        + jev_priced_calls
    )

    read_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "schema_version": SCHEMA_VERSION,
        "command": COMMAND_NAME,
        "repo_root": str(root),
        "ops_dir": str(ops_path),
        "config_path": str(cfg_path) if cfg_state == "ok" else None,
        "read_ms": read_ms,
        "exit_code": exit_code,
        "mission": mission_data,
        "progress": {
            "total": total_lanes,
            "done": done_count,
            "working": working_count,
            "stuck": stuck_count,
            "stale": stale_count,
        },
        "lanes": lanes,
        "blockers": blockers,
        "recent_events": recent_events,
        "cost": {
            "state": cost_state,
            "total_usd": total_usd,
            "total_cost_usd": total_cost_usd,
            "ledger_spend_usd": ledger_spend_usd,
            "jev_cost_usd": jev_cost_usd,
            "jev_calls": jev_calls,
            "smartscript_runs": smartscript_runs,
            "measured_items": measured_items,
            "unmeasured_items": unmeasured_count,
        },
        "source_status": source_status,
        "schema_warnings": schema_warnings,
    }


def _use_ansi() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return bool(getattr(sys.stdout, "isatty", lambda: False)())


def _format_usd(amount: float) -> str:
    """Format USD spend so non-zero sub-cent costs never round down to $0.00."""
    if amount <= 0.0:
        return "$0.00"
    if amount >= 0.01:
        return f"${amount:.2f}"
    if amount >= 0.0001:
        return f"${amount:.4f}"
    formatted = f"${amount:.6f}"
    if formatted != "$0.000000":
        return formatted
    for decimals in (8, 10, 12):
        candidate = f"${amount:.{decimals}f}".rstrip("0").rstrip(".")
        if candidate not in ("$", "$0"):
            return candidate
    return f"${amount:.2e}"


def _format_cost_label(cost: dict[str, Any]) -> str:
    jev_cost = _sanitize_cost(cost.get("jev_cost_usd")) or 0.0
    jev_calls = int(cost.get("jev_calls") or 0)
    smartscript_runs = int(cost.get("smartscript_runs") or 0)

    if cost.get("state") == "unmeasured" and jev_calls == 0 and smartscript_runs == 0:
        return "no spend recorded (unmeasured)"

    total = _sanitize_cost(cost.get("total_cost_usd"))
    if total is None:
        total = _sanitize_cost(cost.get("total_usd"))

    is_est = jev_calls > 0 or jev_cost > 0.0
    est_suffix = " est." if is_est else ""

    if jev_calls > 0 or smartscript_runs > 0:
        terms: list[str] = []
        if jev_calls > 0:
            terms.append(f"{jev_calls} Jev API")
        if smartscript_runs > 0:
            terms.append(
                f"{smartscript_runs} 3-Gear SmartScript"
                if smartscript_runs == 1
                else f"{smartscript_runs} 3-Gear SmartScripts"
            )
        usd = total if total is not None else 0.0
        return f"{_format_usd(usd)}{est_suffix} ({', '.join(terms)})"

    if total is not None:
        if total == 0.0:
            return "$0.00 (verified free)"
        return f"{_format_usd(total)}{est_suffix}"
    return "no spend recorded (unmeasured)"


def format_dad(view: dict[str, Any]) -> str:
    """Format compact Dad-mode status (<= 15 lines, zero UUIDs/braces/jargon)."""
    lines: list[str] = []
    mission = view.get("mission") if isinstance(view.get("mission"), dict) else {}
    progress = view.get("progress") if isinstance(view.get("progress"), dict) else {}
    cost = view.get("cost") if isinstance(view.get("cost"), dict) else {}
    raw_blockers = view.get("blockers")
    blockers = [b for b in raw_blockers if isinstance(b, dict)] if isinstance(raw_blockers, list) else []
    raw_lanes = view.get("lanes")
    lanes = [ln for ln in raw_lanes if isinstance(ln, dict)] if isinstance(raw_lanes, list) else []

    title = _clean_text(mission.get("title") or "Fractalpus")
    m_state = _clean_text(mission.get("state") or "unknown").upper()
    total = int(progress.get("total") or 0)
    done = int(progress.get("done") or 0)
    working = int(progress.get("working") or 0)
    stuck = int(progress.get("stuck") or 0)
    stale = int(progress.get("stale") or 0)
    has_stuck_blocker = any(
        _clean_text(b.get("severity") or "").upper() == "STUCK" for b in blockers
    )
    if m_state == "MISSING":
        lines.append("[STUCK] Mission: missing | Fix: fractalpus init")
    elif stuck > 0 or has_stuck_blocker:
        lines.append(f"[STUCK] Mission: {title} ({m_state} - attention needed)")
    elif blockers:
        lines.append(f"[WARN] Mission: {title} ({m_state} - {len(blockers)} issue(s))")
    else:
        lines.append(f"[OK] Mission: {title} ({m_state})")

    cost_label = _format_cost_label(cost)
    if stale > 0:
        lines.append(
            f"[OK] Progress: {done}/{total} done, {working} working, {stale} stale, {stuck} stuck | Cost: {cost_label}"
        )
    else:
        lines.append(
            f"[OK] Progress: {done}/{total} done, {working} working, {stuck} stuck | Cost: {cost_label}"
        )

    # Show up to 5 blockers, each with an explicit runnable Fix: hint
    for blk in blockers[:5]:
        sev = _clean_text(blk.get("severity") or "WARN").upper()
        if sev not in ("WARN", "STUCK", "DEGRADED"):
            sev = "WARN"
        msg = _clean_text(blk.get("message") or "Issue detected")
        fix = _clean_text(blk.get("fix") or "fractalpus doctor")
        if m_state == "MISSING" and "Mission file is missing" in msg:
            continue
        lines.append(f"[{sev}] {msg} | Fix: {fix}")

    # Prioritize active/stuck lanes before stale/done lanes within the 15-line budget
    _state_rank = {"WORK": 0, "STUCK": 1, "DEGRADED": 1, "WARN": 2, "NEXT": 2, "STALE": 3, "DONE": 4}
    ordered_lanes = sorted(
        lanes,
        key=lambda ln: _state_rank.get(_clean_text(ln.get("state") or "WORK").upper(), 5),
    )
    remaining = max(0, 15 - len(lines) - 1)
    for lane in ordered_lanes[: min(5, remaining)]:
        l_state = _clean_text(lane.get("state") or "WORK").upper()
        if l_state not in ("OK", "DONE", "WORK", "NEXT", "WARN", "STUCK", "DEGRADED", "STALE"):
            l_state = "WORK"
        l_name = _clean_text(lane.get("name") or "") or "lane"
        l_sum = _clean_text(lane.get("summary") or "")
        if l_sum:
            lines.append(f"[{l_state}] {l_name}: {l_sum[:72]}")
        else:
            lines.append(f"[{l_state}] {l_name}")

    if len(lines) < 15:
        if m_state == "MISSING":
            lines.append("[NEXT] Run fractalpus init to start a mission, or fractalpus doctor to check setup")
        elif blockers:
            lines.append("[NEXT] Fix the blocker above, or run fractalpus status --verbose for details")
        else:
            lines.append("[NEXT] Run fractalpus status --tree for lane details")

    return "\n".join(lines[:15])


def format_tree(view: dict[str, Any]) -> str:
    """Format hierarchical tree view of mission and lanes."""
    mission = view.get("mission") or {}
    progress = view.get("progress") if isinstance(view.get("progress"), dict) else {}
    total = int(progress.get("total") or 0)
    done = int(progress.get("done") or 0)
    working = int(progress.get("working") or 0)
    stuck = int(progress.get("stuck") or 0)
    stale = int(progress.get("stale") or 0)
    prog_line = (
        f"  Progress: {done}/{total} done, {working} working, {stale} stale, {stuck} stuck"
        if stale > 0
        else f"  Progress: {done}/{total} done, {working} working, {stuck} stuck"
    )
    lines = [
        f"Mission: {mission.get('title', 'Unknown')} [{mission.get('state', 'unknown')}]",
        prog_line,
        f"  Cost: {_format_cost_label(view.get('cost') or {})}",
    ]
    lanes = view.get("lanes") or []
    if not lanes:
        lines.append("  +-- (no shift lanes found)")
        return "\n".join(lines)

    active = [ln for ln in lanes if ln.get("state") in ("WORK", "STUCK")]
    historical = [ln for ln in lanes if ln.get("state") not in ("WORK", "STUCK")]
    historical_limit = 15
    shown = active + historical[:historical_limit]
    omitted = max(0, len(historical) - historical_limit)

    for idx, lane in enumerate(shown):
        is_last = idx == len(shown) - 1 and omitted == 0
        branch = "`--" if is_last else "|--"
        cost_str = "unmeasured" if lane.get("cost_usd") is None else _format_usd(float(lane["cost_usd"]))
        l_name = _clean_text(lane.get("name") or "") or "lane"
        lines.append(
            f"  {branch} [{lane.get('state', 'WORK')}] {l_name} "
            f"(model={lane.get('model') or 'unspecified'}, cost={cost_str})"
        )
    if omitted > 0:
        lines.append(f"  `-- (... {omitted} more historical/stale/done lane(s) omitted)")
    return "\n".join(lines)


def format_swarm(view: dict[str, Any]) -> str:
    """Format compact swarm-oriented status table."""
    lines = [
        f"SWARM | read={view.get('read_ms', 0)}ms | exit={view.get('exit_code', 0)} | "
        f"cost={_format_cost_label(view.get('cost') or {})}"
    ]
    for lane in view.get("lanes") or []:
        lines.append(
            f"- {lane.get('name', 'lane')} [{lane.get('state', 'WORK')}] "
            f"src={lane.get('source', '')} ts={lane.get('timestamp') or '-'}"
        )
    for blk in view.get("blockers") or []:
        lines.append(f"! [{blk.get('severity', 'WARN')}] {blk.get('message', '')}")
    return "\n".join(lines)


def format_verbose(view: dict[str, Any]) -> str:
    """Format detailed diagnostic status including source_status and schema_warnings."""
    lines = [format_tree(view), "", "Sources:"]
    for src in view.get("source_status") or []:
        detail = f" ({src['detail']})" if src.get("detail") else ""
        cnt = f" count={src['count']}" if src.get("count") is not None else ""
        lines.append(f"  - {src['name']}: {src['state']}{cnt}{detail}")
    warnings = view.get("schema_warnings") or []
    if warnings:
        lines.append("")
        lines.append("Schema Warnings:")
        for w in warnings:
            lines.append(f"  - {w}")
    events = view.get("recent_events") or []
    if events:
        lines.append("")
        lines.append("Recent Events:")
        for ev in events[:10]:
            lines.append(
                f"  - [{ev.get('stream')}] {ev.get('timestamp') or '-'} "
                f"{ev.get('event')}: {ev.get('summary')}"
            )
    return "\n".join(lines)


def format_summary(view: dict[str, Any]) -> str:
    """Format single-block summary strictly capped at MAX_SUMMARY_BYTES (2047 UTF-8 bytes)."""
    dad = format_dad(view)
    raw = dad.encode("utf-8")
    if len(raw) <= MAX_SUMMARY_BYTES:
        return dad
    # Truncate cleanly on UTF-8 byte boundary
    truncated = raw[: MAX_SUMMARY_BYTES - 3].decode("utf-8", errors="ignore").rstrip()
    return truncated + "..."


def _flatten_clean_value(value: Any, *, depth: int = 0) -> str:
    """Render arbitrary JSON-like values cleanly without raw Python dict/list repr."""
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return _clean_text(value)
    if isinstance(value, dict):
        if not value:
            return "empty"
        if depth >= 2:
            keys = [_clean_text(k) for k in list(value.keys())[:5] if _clean_text(k)]
            return ", ".join(keys) if keys else "empty"
        parts: list[str] = []
        for k, v in list(value.items())[:6]:
            ck = _clean_text(k)
            if not ck:
                continue
            cv = _flatten_clean_value(v, depth=depth + 1)
            parts.append(f"{ck}={cv}" if cv else ck)
        return ", ".join(parts) if parts else "empty"
    if isinstance(value, (list, tuple, set)):
        if not value:
            return "empty"
        parts = [_flatten_clean_value(item, depth=depth + 1) for item in list(value)[:5]]
        parts = [p for p in parts if p]
        return ", ".join(parts) if parts else "empty"
    return _clean_text(value)


def _is_status_view_like(obj: dict[str, Any]) -> bool:
    """Return True if ``obj`` looks like a ``status_view.v1`` mapping."""
    if obj.get("schema_version") == SCHEMA_VERSION:
        return True
    if isinstance(obj.get("mission"), dict) or isinstance(obj.get("progress"), dict):
        return True
    if isinstance(obj.get("lanes"), list) or isinstance(obj.get("blockers"), list):
        return True
    return False


def format_v3_status_human(payload: dict[str, Any]) -> str:
    """Format a v3 status payload (raw view or wrapper) as clean Dad-Mode text.

    Accepts:
    - Raw ``status_view.v1`` dicts (``schema_version == "status_view.v1"`` or
      containing ``mission`` / ``progress``).
    - Wrapper dicts containing ``"status_reader"`` (a nested ``status_view.v1``).
    - Wrapper dicts containing ``"summary"`` (a nested ``status_view.v1`` dict,
      a summary string, or a dict of counts/fields).
    - Unexpected dict shapes, rendered cleanly without raw Python ``{...}`` repr.
    """
    if not isinstance(payload, dict):
        cleaned = _clean_text(payload)
        return f"[OK] {cleaned}" if cleaned else "[OK] Status: no data available"

    if not payload:
        return "[OK] Status: no data available"

    # 1. Wrapper containing a nested status_reader dict
    sr_nested = payload.get("status_reader")
    if isinstance(sr_nested, dict) and sr_nested:
        return format_v3_status_human(sr_nested)

    # 2. Raw status_view.v1 (or mission/progress-bearing dict)
    if _is_status_view_like(payload):
        view: dict[str, Any] = dict(payload)
        if not isinstance(view.get("mission"), dict):
            raw_title = view.get("mission")
            if isinstance(raw_title, str) and raw_title.strip():
                view["mission"] = {
                    "title": raw_title,
                    "state": str(payload.get("state") or payload.get("status") or "active"),
                }
        return format_dad(view)

    # 3. Wrapper containing "summary"
    if "summary" in payload:
        summary = payload.get("summary")
        if isinstance(summary, dict):
            if _is_status_view_like(summary):
                return format_dad(summary)
            progress_keys = ("total", "done", "working", "stuck")
            if any(k in summary for k in progress_keys):
                title = (
                    payload.get("title")
                    or payload.get("name")
                    or summary.get("title")
                    or "Fractalpus"
                )
                state = (
                    payload.get("state")
                    or payload.get("status")
                    or summary.get("state")
                    or summary.get("status")
                    or "active"
                )
                synth: dict[str, Any] = {
                    "mission": {"title": str(title), "state": str(state)},
                    "progress": {
                        k: int(summary.get(k) or 0)
                        for k in progress_keys
                        if not isinstance(summary.get(k), bool)
                    },
                    "cost": summary.get("cost") if isinstance(summary.get("cost"), dict) else {},
                }
                for k in progress_keys:
                    if isinstance(summary.get(k), bool):
                        synth["progress"][k] = 0
                lines = format_dad(synth).splitlines()
                extra_parts: list[str] = []
                for k, v in summary.items():
                    if k in (*progress_keys, "title", "state", "status", "cost"):
                        continue
                    ck = _clean_text(k)
                    if ck:
                        extra_parts.append(f"{ck}={_flatten_clean_value(v)}")
                if extra_parts and len(lines) < 15:
                    lines.insert(-1, f"[OK] Details: {', '.join(extra_parts[:6])}")
                return "\n".join(lines[:15])

            # Arbitrary summary fields/counts dict
            lines = []
            title = _clean_text(payload.get("title") or payload.get("name") or "")
            if title:
                lines.append(f"[OK] Mission: {title}")
            for k, v in summary.items():
                if len(lines) >= 15:
                    break
                ck = _clean_text(k)
                if not ck:
                    continue
                lines.append(f"[OK] {ck}: {_flatten_clean_value(v)}")
            if not lines:
                return "[OK] Status: no summary fields available"
            return "\n".join(lines[:15])

        if isinstance(summary, str):
            cleaned = _clean_text(summary)
            if cleaned:
                raw_state = _clean_text(payload.get("state") or payload.get("status") or "").upper()
                if raw_state in ("STUCK", "DEGRADED", "WARN"):
                    return f"[{raw_state}] {cleaned}"
                return f"[OK] {cleaned}"

    # 4. Graceful fallback for unexpected dict shapes (never raw dict repr)
    lines = []
    for k, v in payload.items():
        if len(lines) >= 15:
            break
        ck = _clean_text(k)
        if not ck:
            continue
        cv = _flatten_clean_value(v)
        lines.append(f"[OK] {ck}: {cv}" if cv else f"[OK] {ck}")
    return "\n".join(lines[:15]) if lines else "[OK] Status: no data available"


def read_fleet_status(
    repo_root: str | os.PathLike[str] | None = None,
    *,
    ops_dir: str | os.PathLike[str] | None = None,
    shifts_dir: str | os.PathLike[str] | None = None,
    stalled_after_seconds: float = 20 * 60,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Read a compact fleet snapshot (L0-L3 lanes, open PRs, leases, stalled >20m).

    Pure stdlib, read-only, zero subprocesses, zero network calls. Explicitly skips
    ``.staleness.json`` and other non-shift debris via ``_is_genuine_shift_card_filename``.
    """
    t0 = time.perf_counter()
    now = time.time() if now_epoch is None else float(now_epoch)
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    explicit_ops = ops_dir is not None
    ops_path = Path(ops_dir) if explicit_ops else _resolve_ops_dir(root)
    shifts_path = Path(shifts_dir) if shifts_dir is not None else (ops_path / "shifts")

    lanes: list[dict[str, Any]] = []
    stalled_children: list[dict[str, Any]] = []
    active_states = {"active", "working", "in_progress", "in-progress", "running", "pending", "open"}
    done_states = {"completed", "done", "closed", "archived", "retired", "cancelled", "canceled"}

    if shifts_path.is_dir():
        try:
            with os.scandir(shifts_path) as it:
                for entry in it:
                    name = entry.name
                    if not _is_genuine_shift_card_filename(name):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    fpath = Path(entry.path)
                    obj, state, _detail = _read_json_file(fpath)
                    if state != "ok" or not isinstance(obj, dict):
                        continue
                    raw_status = str(obj.get("status") or obj.get("state") or "active").strip().lower()
                    if raw_status in done_states:
                        continue
                    level = str(obj.get("level") or "").strip().upper()
                    if level not in {"L0", "L1", "L2", "L3"}:
                        level = "L?"
                    slot = str(obj.get("slot") or obj.get("name") or fpath.stem).strip()
                    last_epoch = _shift_last_activity_epoch(obj, fpath)
                    silent_s = max(0.0, now - last_epoch) if last_epoch is not None else 0.0
                    is_stalled = (
                        raw_status in active_states or raw_status == "stuck"
                    ) and silent_s > stalled_after_seconds
                    lane_rec = {
                        "level": level,
                        "slot": slot,
                        "role": str(obj.get("role") or "").strip(),
                        "status": raw_status,
                        "silent_minutes": round(silent_s / 60.0, 1),
                        "stalled": is_stalled,
                    }
                    lanes.append(lane_rec)
                    if is_stalled:
                        stalled_children.append(lane_rec)
        except OSError:
            pass

    level_order = {"L0": 0, "L1": 1, "L2": 2, "L3": 3, "L?": 4}
    lanes.sort(key=lambda item: (level_order.get(item["level"], 9), item["slot"]))
    stalled_children.sort(key=lambda item: (-item["silent_minutes"], item["slot"]))

    open_prs: list[dict[str, Any]] = []
    for pr_fname in ("open_prs.json", "prs.json"):
        pr_path = ops_path / pr_fname
        if not pr_path.is_file():
            continue
        raw_prs, state, _detail = _read_json_file(pr_path)
        if state != "ok":
            continue
        items = raw_prs if isinstance(raw_prs, list) else (
            raw_prs.get("prs") or raw_prs.get("open_prs") or []
            if isinstance(raw_prs, dict)
            else []
        )
        for item in items:
            if isinstance(item, dict):
                open_prs.append(
                    {
                        "number": item.get("number") or item.get("pr"),
                        "title": _clean_text(item.get("title") or ""),
                        "status": str(item.get("status") or item.get("state") or "open").strip(),
                    }
                )
        break

    leases: list[dict[str, Any]] = []
    for lease_fname in ("leases.json", "file_leases.json"):
        lease_path = ops_path / lease_fname
        if not lease_path.is_file():
            continue
        raw_leases, state, _detail = _read_json_file(lease_path)
        if state != "ok":
            continue
        if isinstance(raw_leases, dict):
            entries = raw_leases.get("leases")
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, dict):
                        leases.append(
                            {
                                "owner": str(item.get("owner") or item.get("slot") or "unknown").strip(),
                                "path": str(item.get("path") or item.get("glob") or "").strip(),
                            }
                        )
            else:
                for path_key, owner_val in raw_leases.items():
                    if path_key == "schema_version":
                        continue
                    leases.append(
                        {
                            "owner": str(owner_val if not isinstance(owner_val, dict) else owner_val.get("owner") or "unknown").strip(),
                            "path": str(path_key).strip(),
                        }
                    )
        elif isinstance(raw_leases, list):
            for item in raw_leases:
                if isinstance(item, dict):
                    leases.append(
                        {
                            "owner": str(item.get("owner") or item.get("slot") or "unknown").strip(),
                            "path": str(item.get("path") or item.get("glob") or "").strip(),
                        }
                    )
        break

    read_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "schema_version": "fleet_status.v1",
        "read_ms": read_ms,
        "lanes": lanes,
        "open_prs": open_prs,
        "leases": leases,
        "stalled_children": stalled_children,
    }


def format_fleet(fleet_view: dict[str, Any]) -> str:
    """Format a compact fleet status cockpit table."""
    lanes = fleet_view.get("lanes") or []
    open_prs = fleet_view.get("open_prs") or []
    leases = fleet_view.get("leases") or []
    stalled = fleet_view.get("stalled_children") or []
    read_ms = fleet_view.get("read_ms", 0)

    lines = [
        (
            f"FLEET | read={read_ms}ms | lanes={len(lanes)} | "
            f"prs={len(open_prs)} | leases={len(leases)} | stalled={len(stalled)}"
        )
    ]

    if lanes:
        lines.append("LANES:")
        for ln in lanes:
            flag = " [STALLED >20m]" if ln.get("stalled") else ""
            role = f" role={ln['role']}" if ln.get("role") else ""
            lines.append(
                f"  {ln.get('level', 'L?')} | {ln.get('slot', 'lane')} | "
                f"{ln.get('status', 'active')}{role} | silent={ln.get('silent_minutes', 0)}m{flag}"
            )
    else:
        lines.append("LANES: (none active)")

    if open_prs:
        lines.append("OPEN PRS:")
        for pr in open_prs[:20]:
            num = pr.get("number")
            label = f"#{num}" if num is not None else "PR"
            lines.append(f"  {label} [{pr.get('status', 'open')}] {pr.get('title', '')}".rstrip())

    if leases:
        lines.append("LEASES:")
        for ls in leases[:20]:
            lines.append(f"  {ls.get('owner', 'unknown')} -> {ls.get('path', '')}")

    if stalled:
        lines.append("STALLED (>20m):")
        for st in stalled[:20]:
            lines.append(
                f"  ! {st.get('level', 'L?')} {st.get('slot', 'lane')} "
                f"silent={st.get('silent_minutes', 0)}m"
            )

    return "\n".join(lines)


def _build_parser() -> Any:
    import argparse

    parser = argparse.ArgumentParser(
        prog="fractalpus status",
        description="Read-only Fractalpus status reader (status_view.v1).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tree", action="store_true", help="Show hierarchical lane tree.")
    mode.add_argument("--swarm", action="store_true", help="Show compact swarm summary.")
    mode.add_argument("--fleet", action="store_true", help="Show compact fleet cockpit table (L0-L3, PRs, leases, stalled >20m).")
    mode.add_argument("--verbose", action="store_true", help="Show source health and schema warnings.")
    mode.add_argument("--json", action="store_true", dest="as_json", help="Emit status_view.v1 JSON.")
    mode.add_argument("--summary", action="store_true", help="Emit <=2047-byte summary.")
    parser.add_argument("--watch", action="store_true", help="Poll status until interrupted (TTY only).")
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help=f"Watch refresh interval in seconds (default {DEFAULT_INTERVAL_SECONDS}, min {MIN_INTERVAL_SECONDS}).",
    )
    parser.add_argument("--repo", default=None, help="Repository root path (default: cwd).")
    parser.add_argument("--shifts-dir", default=None, help="Override shifts directory path.")
    return parser


def _render(view: dict[str, Any], args: Any) -> str:
    if args.as_json:
        return json.dumps(view, indent=2, sort_keys=False)
    if args.tree:
        return format_tree(view)
    if args.swarm:
        return format_swarm(view)
    if args.verbose:
        return format_verbose(view)
    if args.summary:
        return format_summary(view)
    return format_dad(view)


def _try_dispatch_native_status(
    repo_root: str | os.PathLike[str] | None,
    *,
    shifts_dir: str | os.PathLike[str] | None = None,
    cache: dict[str, tuple[tuple[int, int], Any]] | None = None,
) -> dict[str, Any]:
    """Attempt native status dispatch in CLI mode with silent fail-open Python fallback."""
    def _py_fallback() -> dict[str, Any]:
        return read_status(repo_root, shifts_dir=shifts_dir, cache=cache)

    if os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD") == "1":
        return _py_fallback()

    resolved_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    native_args: list[str] = ["--repo", str(resolved_root)]
    if shifts_dir is not None:
        native_args.extend(["--shifts-dir", str(shifts_dir)])
    native_args.append("--json")

    try:
        from fractalpus.native_cutover.manager import NativeCutoverManager

        manager = NativeCutoverManager(resolved_root)
        result = manager.dispatch_hot_path(
            "status",
            native_args,
            fallback_fn=_py_fallback,
        )
        payload = getattr(result, "value", None)
        if isinstance(payload, dict) and payload.get("schema_version") == SCHEMA_VERSION:
            return payload
    except Exception:
        pass

    return _py_fallback()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    interval = float(args.interval)
    if not math.isfinite(interval) or interval < MIN_INTERVAL_SECONDS:
        interval = MIN_INTERVAL_SECONDS

    cache: dict[str, tuple[tuple[int, int], Any]] = {}
    is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())

    if args.fleet:
        fleet_view = read_fleet_status(args.repo, shifts_dir=args.shifts_dir)
        print(format_fleet(fleet_view))
        return 0

    if args.watch and is_tty:
        try:
            while True:
                view = read_status(
                    args.repo,
                    shifts_dir=args.shifts_dir,
                    cache=cache,
                )
                print(_render(view, args), flush=True)
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0

    # Use the same reader as 'status --json'. Native status lacks worktree
    # inheritance and can count historical cards as active lanes.
    reader = read_status if args.tree else _try_dispatch_native_status
    view = reader(
        args.repo,
        shifts_dir=args.shifts_dir,
        cache=cache,
    )
    print(_render(view, args))
    # Like JSON, a successful tree display reports source health separately
    # from command success (e.g. a new repository with no mission yet).
    if args.tree:
        if view.get("exit_code"):
            print("Warning: incomplete status sources; see status --verbose", file=sys.stderr)
        return 0
    return int(view.get("exit_code", 0))


if __name__ == "__main__":
    raise SystemExit(main())
