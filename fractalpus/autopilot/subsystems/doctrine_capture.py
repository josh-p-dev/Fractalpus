"""Drop-in autopilot subsystem for bounded, incremental doctrine capture.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.

Design invariants (Issue #4799, Epic #4797):
- Never calls ``.read_text()`` or unbounded ``.read()`` on log/transcript files.
- Opens files in binary mode (``"rb"``), seeks to a persisted byte offset, and
  reads strictly bounded chunks (64 KiB default) under both byte
  (``max_bytes_per_tick``, default 2 MiB) and wall-clock
  (``time_budget_ms``, default 400 ms) caps.
- Persists per-file byte offsets, file size, ``mtime_ns``, and inode atomically
  via ``tempfile`` + ``os.replace``.
- Detects truncation (``st_size < saved_offset``) and inode rotation
  (``st_ino != saved_inode`` when both are non-zero), resetting the offset to
  ``0`` and recording ``truncated_or_rotated: True``.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SUBSYSTEM_NAME = "doctrine_capture"
DEFAULT_CADENCE_SEC = 3600.0
DEFAULT_TIMEOUT_SEC = 120.0

DEFAULT_CURSOR_RELPATH = Path(".ops") / "intent_archaeology" / "doctrine_capture_byte_cursors.json"
DEFAULT_CHUNK_BYTES = 64 * 1024  # 64 KiB
DEFAULT_MAX_BYTES_PER_TICK = 2 * 1024 * 1024  # 2 MiB
DEFAULT_TIME_BUDGET_MS = 400.0  # strictly < 500 ms
DEFAULT_LOG_EXTENSIONS: tuple[str, ...] = (".log", ".jsonl", ".ndjson", ".txt")
DEFAULT_LOG_DIRS: tuple[Path, ...] = (
    Path(".ops") / "logs",
    Path(".ops") / "transcripts",
)
CURSOR_SCHEMA_VERSION = 1


def _utc_iso(ts: float | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string ending in ``Z``."""
    dt = (
        datetime.now(timezone.utc)
        if ts is None
        else datetime.fromtimestamp(ts, tz=timezone.utc)
    )
    return dt.isoformat().replace("+00:00", "Z")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write JSON payload atomically using a sibling temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_byte_cursors(cursor_path: Path) -> dict[str, dict[str, Any]]:
    """Load persisted per-file byte cursor state, failing open to an empty map."""
    if not cursor_path.is_file():
        return {}
    try:
        raw = json.loads(cursor_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(raw, Mapping):
        return {}
    files = raw.get("files")
    if not isinstance(files, Mapping):
        return {}
    cursors: dict[str, dict[str, Any]] = {}
    for key, entry in files.items():
        if isinstance(key, str) and isinstance(entry, Mapping):
            try:
                offset = max(0, int(entry.get("offset", 0)))
                size = max(0, int(entry.get("size", 0)))
                mtime_ns = int(entry.get("mtime_ns", 0))
                inode = int(entry.get("inode", 0))
            except (TypeError, ValueError):
                continue
            cursors[key] = {
                "offset": offset,
                "size": size,
                "mtime_ns": mtime_ns,
                "inode": inode,
                "updated_at_utc": str(entry.get("updated_at_utc", "")),
            }
    return cursors


def save_byte_cursors(
    cursor_path: Path,
    cursors: Mapping[str, Mapping[str, Any]],
) -> None:
    """Atomically persist per-file byte cursor state to ``cursor_path``."""
    payload: dict[str, Any] = {
        "version": CURSOR_SCHEMA_VERSION,
        "updated_at_utc": _utc_iso(),
        "files": {str(k): dict(v) for k, v in sorted(cursors.items())},
    }
    _atomic_write_json(cursor_path, payload)


class BoundedIncrementalLogScanner:
    """Memory- and time-bounded incremental binary log scanner with cursoring.

    Each call to :meth:`scan_files` seeks to each file's persisted byte offset,
    reads at most ``chunk_bytes`` at a time in binary mode, stops as soon as
    ``max_bytes_per_tick`` or ``time_budget_ms`` is reached, and persists the
    updated cursors atomically.
    """

    def __init__(
        self,
        *,
        cursor_path: Path | str,
        max_bytes_per_tick: int = DEFAULT_MAX_BYTES_PER_TICK,
        time_budget_ms: float = DEFAULT_TIME_BUDGET_MS,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES,
    ) -> None:
        self.cursor_path = Path(cursor_path)
        self.max_bytes_per_tick = max(1, int(max_bytes_per_tick))
        self.time_budget_ms = max(1.0, float(time_budget_ms))
        self.chunk_bytes = max(1, min(int(chunk_bytes), self.max_bytes_per_tick))

    @staticmethod
    def _cursor_key(path: Path) -> str:
        try:
            return str(path.resolve())
        except OSError:
            return str(path)

    def scan_files(
        self,
        paths: Iterable[Path | str],
        *,
        dry_run: bool = False,
        on_chunk: Callable[[Path, bytes], None] | None = None,
    ) -> dict[str, Any]:
        """Scan ``paths`` incrementally from persisted byte offsets.

        Returns a structured telemetry receipt describing bytes read, files
        scanned, truncation/rotation resets, budget exhaustion, and elapsed ms.
        """
        t0 = time.monotonic()
        deadline = t0 + (self.time_budget_ms / 1000.0)
        cursors = load_byte_cursors(self.cursor_path)

        bytes_read_total = 0
        lines_scanned_total = 0
        files_scanned = 0
        files_reset = 0
        budget_hit = False
        file_results: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        for raw_path in paths:
            if time.monotonic() >= deadline or bytes_read_total >= self.max_bytes_per_tick:
                budget_hit = True
                break

            path = Path(raw_path)
            if not path.is_file():
                continue

            key = self._cursor_key(path)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            try:
                st = path.stat()
            except OSError:
                continue

            prev = cursors.get(key)
            saved_offset = int(prev["offset"]) if prev else 0
            saved_inode = int(prev["inode"]) if prev else 0
            current_inode = int(getattr(st, "st_ino", 0) or 0)
            current_size = int(st.st_size)
            current_mtime_ns = int(getattr(st, "st_mtime_ns", 0) or 0)

            truncated_or_rotated = False
            if prev is not None and (
                current_size < saved_offset
                or (current_inode != 0 and saved_inode != 0 and current_inode != saved_inode)
            ):
                start_offset = 0
                truncated_or_rotated = True
                files_reset += 1
            else:
                start_offset = saved_offset

            if start_offset >= current_size and not truncated_or_rotated:
                # Nothing new appended since last cursor; record metadata cleanly.
                cursors[key] = {
                    "offset": start_offset,
                    "size": current_size,
                    "mtime_ns": current_mtime_ns,
                    "inode": current_inode,
                    "updated_at_utc": _utc_iso(),
                }
                file_results.append(
                    {
                        "path": str(path),
                        "start_offset": start_offset,
                        "end_offset": start_offset,
                        "size": current_size,
                        "bytes_read": 0,
                        "lines_scanned": 0,
                        "truncated_or_rotated": False,
                        "eof_reached": True,
                    }
                )
                continue

            file_bytes_read = 0
            file_lines_scanned = 0
            end_offset = start_offset
            eof_reached = False
            last_newline_offset: int | None = None

            try:
                with path.open("rb") as fh:
                    fh.seek(start_offset)
                    while True:
                        if time.monotonic() >= deadline:
                            budget_hit = True
                            break
                        remaining_budget = self.max_bytes_per_tick - bytes_read_total
                        if remaining_budget <= 0:
                            budget_hit = True
                            break
                        to_read = min(self.chunk_bytes, remaining_budget)
                        chunk = fh.read(to_read)
                        if not chunk:
                            eof_reached = True
                            break

                        chunk_len = len(chunk)
                        bytes_read_total += chunk_len
                        file_bytes_read += chunk_len
                        file_lines_scanned += chunk.count(b"\n")
                        nl_pos = chunk.rfind(b"\n")
                        if nl_pos != -1:
                            last_newline_offset = end_offset + nl_pos + 1
                        end_offset += chunk_len

                        if on_chunk is not None:
                            on_chunk(path, chunk)

                        if end_offset >= current_size:
                            eof_reached = True
                            break
            except OSError:
                continue

            # Align committed offset to the last complete newline when stopping
            # mid-file so partial trailing lines are re-read intact next tick.
            # If no newline was seen at all (single line exceeding budget/chunk),
            # commit end_offset to guarantee forward progress.
            if not eof_reached and last_newline_offset is not None and last_newline_offset > start_offset:
                committed_offset = last_newline_offset
            else:
                committed_offset = end_offset

            lines_scanned_total += file_lines_scanned
            files_scanned += 1

            cursors[key] = {
                "offset": committed_offset,
                "size": current_size,
                "mtime_ns": current_mtime_ns,
                "inode": current_inode,
                "updated_at_utc": _utc_iso(),
            }
            file_results.append(
                {
                    "path": str(path),
                    "start_offset": start_offset,
                    "end_offset": committed_offset,
                    "size": current_size,
                    "bytes_read": file_bytes_read,
                    "lines_scanned": file_lines_scanned,
                    "truncated_or_rotated": truncated_or_rotated,
                    "eof_reached": eof_reached,
                }
            )

        if not dry_run:
            save_byte_cursors(self.cursor_path, cursors)

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if budget_hit:
            status = "budget_exhausted"
        elif files_scanned == 0 and bytes_read_total == 0:
            status = "idle"
        else:
            status = "ok"

        return {
            "status": status,
            "subsystem": SUBSYSTEM_NAME,
            "bytes_read": bytes_read_total,
            "lines_scanned": lines_scanned_total,
            "files_scanned": files_scanned,
            "files_reset": files_reset,
            "budget_hit": budget_hit,
            "elapsed_ms": round(elapsed_ms, 3),
            "cursor_path": str(self.cursor_path),
            "max_bytes_per_tick": self.max_bytes_per_tick,
            "time_budget_ms": self.time_budget_ms,
            "file_results": file_results,
            "timestamp_utc": _utc_iso(),
            "dry_run": dry_run,
        }


def _resolve_target_paths(repo_path: Path, config: Mapping[str, Any] | None) -> list[Path]:
    """Resolve candidate log/transcript files from ``config`` or safe defaults."""
    resolved: list[Path] = []
    cfg = config if isinstance(config, Mapping) else {}
    raw_extensions = cfg.get("log_extensions")
    if isinstance(raw_extensions, (list, tuple, set)):
        extensions = tuple(str(ext).lower() for ext in raw_extensions)
    else:
        extensions = DEFAULT_LOG_EXTENSIONS

    has_explicit_paths = "log_paths" in cfg and cfg.get("log_paths") is not None
    has_explicit_dirs = "log_dirs" in cfg and cfg.get("log_dirs") is not None

    if has_explicit_paths:
        raw_paths = cfg.get("log_paths")
        if isinstance(raw_paths, (str, Path)):
            raw_paths = [raw_paths]
        if isinstance(raw_paths, Iterable):
            for item in raw_paths:
                p = Path(item)
                if not p.is_absolute():
                    p = repo_path / p
                resolved.append(p)

    if has_explicit_dirs:
        raw_dirs = cfg.get("log_dirs")
        if isinstance(raw_dirs, (str, Path)):
            raw_dirs = [raw_dirs]
        if isinstance(raw_dirs, Iterable):
            for item in raw_dirs:
                d = Path(item)
                if not d.is_absolute():
                    d = repo_path / d
                if not d.is_dir():
                    continue
                try:
                    for child in sorted(d.iterdir()):
                        if child.is_file() and child.suffix.lower() in extensions:
                            resolved.append(child)
                except OSError:
                    continue

    if not has_explicit_paths and not has_explicit_dirs:
        for rel_dir in DEFAULT_LOG_DIRS:
            d = repo_path / rel_dir
            if not d.is_dir():
                continue
            try:
                for child in sorted(d.iterdir()):
                    if child.is_file() and child.suffix.lower() in extensions:
                        resolved.append(child)
            except OSError:
                continue

    return resolved


def run_doctrine_capture_tick(
    repo_root: Path | str,
    config: Mapping[str, Any] | None = None,
    *,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Execute one bounded, incremental doctrine capture autopilot tick."""
    repo_path = Path(repo_root)
    cfg = config if isinstance(config, Mapping) else {}

    if dry_run is not None:
        effective_dry_run = bool(dry_run)
    else:
        effective_dry_run = bool(cfg.get("dry_run", False))

    raw_cursor = cfg.get("cursor_path")
    if raw_cursor:
        cursor_path = Path(raw_cursor)
        if not cursor_path.is_absolute():
            cursor_path = repo_path / cursor_path
    else:
        cursor_path = repo_path / DEFAULT_CURSOR_RELPATH

    max_bytes_per_tick = int(cfg.get("max_bytes_per_tick", DEFAULT_MAX_BYTES_PER_TICK))
    time_budget_ms = float(cfg.get("time_budget_ms", DEFAULT_TIME_BUDGET_MS))
    chunk_bytes = int(cfg.get("chunk_bytes", DEFAULT_CHUNK_BYTES))

    try:
        scanner = BoundedIncrementalLogScanner(
            cursor_path=cursor_path,
            max_bytes_per_tick=max_bytes_per_tick,
            time_budget_ms=time_budget_ms,
            chunk_bytes=chunk_bytes,
        )
        target_paths = _resolve_target_paths(repo_path, cfg)
        receipt = scanner.scan_files(target_paths, dry_run=effective_dry_run)

        if bool(cfg.get("delegate_full_capture", False)) and not receipt.get("budget_hit"):
            sources = str(cfg.get("sources") or "auto")
            try:
                from fractalpus.doctrine.capture import run_doctrine_capture

                result = run_doctrine_capture(
                    repo_path,
                    sources=sources,
                    dry_run=effective_dry_run,
                )
                if isinstance(result, Mapping):
                    receipt["delegated_capture"] = dict(result)
                else:
                    to_dict = getattr(result, "to_dict", None)
                    if callable(to_dict):
                        converted = to_dict()
                        receipt["delegated_capture"] = (
                            dict(converted)
                            if isinstance(converted, Mapping)
                            else {"result": converted}
                        )
                    else:
                        receipt["delegated_capture"] = {"status": "ok", "result": str(result)}
            except Exception as exc:  # noqa: BLE001
                receipt["delegated_capture"] = {
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }

        return receipt
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "subsystem": SUBSYSTEM_NAME,
            "timestamp_utc": _utc_iso(),
            "dry_run": effective_dry_run,
        }


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": SUBSYSTEM_NAME,
    "cadence_sec": DEFAULT_CADENCE_SEC,
    "timeout_sec": DEFAULT_TIMEOUT_SEC,
    "run": run_doctrine_capture_tick,
}

__all__ = [
    "CURSOR_SCHEMA_VERSION",
    "DEFAULT_CADENCE_SEC",
    "DEFAULT_CHUNK_BYTES",
    "DEFAULT_CURSOR_RELPATH",
    "DEFAULT_LOG_DIRS",
    "DEFAULT_LOG_EXTENSIONS",
    "DEFAULT_MAX_BYTES_PER_TICK",
    "DEFAULT_TIMEOUT_SEC",
    "DEFAULT_TIME_BUDGET_MS",
    "SUBSYSTEM_NAME",
    "SUBSYSTEM_SPEC",
    "BoundedIncrementalLogScanner",
    "load_byte_cursors",
    "run_doctrine_capture_tick",
    "save_byte_cursors",
]
