"""Cohesive timestamp, text, I/O, and shift-discovery helper cells extracted from ``status_reader.py``.

HW-3 #9385 (Epic #9380) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.status_reader`` at module load time.
- Pure Python 3.10+ stdlib (``python -I`` safe, zero subprocesses, zero network calls, zero disk writes).
- Uses ``datetime.timezone.utc`` only (never ``from datetime import UTC``).
- Zero ``INVENTED_CAP`` constants.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "BRACES_RE",
    "EMPTY_PARENS_RE",
    "INTERNAL_JARGON_STRIP_RE",
    "INTERNAL_KV_RE",
    "JARGON_RE",
    "JSONL_TAIL_BYTES",
    "MAX_FILE_BYTES",
    "PERMISSION_RETRY_DELAY_S",
    "UUID_RE",
    "_EVENT_SUMMARY_FIELDS",
    "_MAX_EVENT_SUMMARY_LEN",
    "_clean_text",
    "_discover_shift_files",
    "_extract_event_summary",
    "_is_genuine_shift_card_filename",
    "_normalize_timestamp",
    "_parse_iso_epoch",
    "_read_bytes_with_retry",
    "_read_json_file",
    "_read_jsonl_tail",
    "_read_sqlite_budget",
    "_sanitize_cost",
    "_shift_last_activity_epoch",
    "_source_entry",
]

MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB
JSONL_TAIL_BYTES = 256 * 1024  # 256 KiB
PERMISSION_RETRY_DELAY_S = 0.025  # 25ms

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
