"""Pure-stdlib sleep consolidation: shift compaction, watch pruning, and telemetry receipts.

Zero third-party dependencies. Fail-closed safety:
- Active/unretired shift cards and non-shift registry files are never compacted.
- Archives are written atomically via temp file + fsync + os.replace and read-back
  verified (member count and SHA-256 of every member) before unlinking any source file.
- Telemetry aggregation opens SQLite strictly read-only (`mode=ro`) and never writes.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fractalpus.consolidation.compaction_budget_calibrator import (
    CalibratedCompactionBudget,
    GrowthTelemetrySample,
    calibrate_compaction_budget,
)
from fractalpus.consolidation.override_ledger import (
    active_overrides,
    compute_ledger_digest,
    render_active_overrides_block,
    strip_revoked_override_holds,
)
from fractalpus.memory_rollup import compact_scope, rollup_status

SCHEMA_VERSION = "1.0"

_ACTIVE_STATUSES: frozenset[str] = frozenset(
    {"active", "running", "in_progress", "pending", "open"}
)
_TERMINAL_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "completed", "done"}
)
_TERMINAL_WATCH_STATUSES: frozenset[str] = frozenset(
    {"completed", "done", "expired", "cancelled", "retired"}
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_STILL_ACTIVE = 259


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    candidate = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        if len(raw) >= 10:
            try:
                return datetime.strptime(raw[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                return None
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _derive_date_partition(data: dict[str, Any] | None, fallback_mtime: float | None) -> str:
    """Return YYYY-MM-DD UTC from retired_utc -> updated_utc -> created_utc -> mtime UTC."""
    if isinstance(data, dict):
        for key in ("retired_utc", "updated_utc", "created_utc"):
            dt = _parse_utc_timestamp(data.get(key))
            if dt is not None:
                return dt.strftime("%Y-%m-%d")
    if fallback_mtime is not None:
        return datetime.fromtimestamp(fallback_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _parse_decimal(value: Any) -> Decimal:
    """Safely parse a numeric/TEXT decimal value into a finite Decimal (0 on invalid)."""
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return Decimal(0)
    if not dec.is_finite():
        return Decimal(0)
    return dec


def _parse_explicit_pid(value: Any) -> int | None:
    """Parse an explicit numeric PID (int not bool, or numeric string). None otherwise."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text, 10)
        except ValueError:
            return None
    return None


_ATOMIC_REPLACE_BACKOFF_S: tuple[float, ...] = (0.01, 0.02, 0.04, 0.08, 0.16)
_ORPHAN_LOCKS_SAMPLE_CAP = 50


def _unique_tmp_path(target: Path) -> Path:
    """Build a collision-free same-directory temporary file path."""
    return target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"


def _replace_with_retry(src: Path, dst: Path) -> None:
    """Replace dst with src using bounded exponential backoff for transient OS locks."""
    for attempt in range(len(_ATOMIC_REPLACE_BACKOFF_S) + 1):
        try:
            os.replace(src, dst)
            return
        except (PermissionError, OSError):
            if attempt >= len(_ATOMIC_REPLACE_BACKOFF_S):
                raise
            time.sleep(_ATOMIC_REPLACE_BACKOFF_S[attempt])


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON via same-directory temp file, flush, fsync, os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _unique_tmp_path(target)
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def is_pid_alive(pid: int) -> bool:
    """Check whether a process ID is currently alive (cross-platform, no os.kill on Windows)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False

    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            exit_code = wintypes.DWORD(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok and exit_code.value == _STILL_ACTIVE)
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False
    return True


def classify_shift_card(path: Path | str) -> tuple[bool, str, dict[str, Any]]:
    """Fail-closed classifier for whether a JSON file is a compactable retired shift card."""
    file_path = Path(path)
    file_bytes = 0
    mtime: float | None = None
    try:
        stat = file_path.stat()
        file_bytes = int(stat.st_size)
        mtime = float(stat.st_mtime)
    except OSError:
        pass

    metadata: dict[str, Any] = {
        "filename": file_path.name,
        "path": str(file_path),
        "conversation_id": None,
        "slot": None,
        "status": None,
        "retired": None,
        "archived": None,
        "retired_utc": None,
        "updated_utc": None,
        "created_utc": None,
        "bytes": file_bytes,
        "is_shift_card": False,
        "date_partition": _derive_date_partition(None, mtime),
    }

    if not file_path.is_file() or file_path.suffix.lower() != ".json":
        return False, "read_error", metadata

    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False, "read_error", metadata

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return False, "invalid_json", metadata

    if not isinstance(data, dict):
        return False, "non_dict_json", metadata

    metadata["slot"] = data.get("slot")
    metadata["status"] = data.get("status")
    metadata["retired"] = data.get("retired")
    metadata["archived"] = data.get("archived")
    metadata["retired_utc"] = data.get("retired_utc")
    metadata["updated_utc"] = data.get("updated_utc")
    metadata["created_utc"] = data.get("created_utc")
    metadata["date_partition"] = _derive_date_partition(data, mtime)

    cid = data.get("conversation_id")
    if not isinstance(cid, str) or cid.strip() == "":
        return False, "non_shift_missing_conversation_id", metadata

    metadata["conversation_id"] = cid.strip()
    metadata["is_shift_card"] = True

    status_norm = str(data.get("status") or "").strip().lower()
    if status_norm in _ACTIVE_STATUSES:
        return False, "active_or_unretired", metadata

    if data.get("retired") is True:
        return True, "retired_flag", metadata
    if data.get("archived") is True:
        return True, "archived_flag", metadata
    if status_norm in _TERMINAL_SHIFT_STATUSES:
        return True, f"terminal_status:{status_norm}", metadata
    retired_utc = data.get("retired_utc")
    if isinstance(retired_utc, str) and retired_utc.strip() != "":
        return True, "retired_utc_present", metadata

    return False, "active_or_unretired", metadata


def _select_archive_target(archive_dir: Path, date_partition: str, used: set[Path]) -> Path:
    """Choose a non-clobbering shifts_<YYYY-MM-DD>[_NNN].tar.gz path in archive_dir."""
    base = archive_dir / f"shifts_{date_partition}.tar.gz"
    if not base.exists() and base not in used:
        return base
    seq = 1
    while True:
        candidate = archive_dir / f"shifts_{date_partition}_{seq:03d}.tar.gz"
        if not candidate.exists() and candidate not in used:
            return candidate
        seq += 1


def _verify_tar_gz_members(
    tar_path: Path,
    expected: dict[str, tuple[bytes, str, dict[str, Any]]],
) -> None:
    """Read back archive from disk and verify exact member count and SHA-256 of every member."""
    seen: set[str] = set()
    regular_count = 0
    try:
        with tarfile.open(tar_path, mode="r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                regular_count += 1
                name = member.name
                if name in seen:
                    raise RuntimeError(f"Duplicate archive member '{name}' in {tar_path}")
                if name not in expected:
                    raise RuntimeError(f"Unexpected archive member '{name}' in {tar_path}")
                extracted_file = tf.extractfile(member)
                if extracted_file is None:
                    raise RuntimeError(f"Cannot extract member '{name}' from {tar_path}")
                extracted_bytes = extracted_file.read()
                orig_bytes, orig_sha, _meta = expected[name]
                actual_sha = hashlib.sha256(extracted_bytes).hexdigest()
                if len(extracted_bytes) != len(orig_bytes) or actual_sha != orig_sha:
                    raise RuntimeError(
                        f"Integrity mismatch for '{name}' in {tar_path}: "
                        f"expected sha256={orig_sha} ({len(orig_bytes)}B), "
                        f"got sha256={actual_sha} ({len(extracted_bytes)}B)"
                    )
                seen.add(name)
    except RuntimeError:
        raise
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise RuntimeError(f"Archive read-back verification failed for {tar_path}: {exc}") from exc

    if regular_count != len(expected) or len(seen) != len(expected):
        raise RuntimeError(
            f"Archive member count mismatch in {tar_path}: "
            f"expected {len(expected)}, verified {len(seen)} (regular={regular_count})"
        )


def compact_retired_shifts(
    shifts_dir: Path | str,
    *,
    archive_dir: Path | str | None = None,
    dry_run: bool = True,
    lock_grace_seconds: float = 3600.0,
) -> dict[str, Any]:
    """Scan immediate *.json files in shifts_dir and safely archive retired shift cards."""
    shifts_path = Path(shifts_dir)
    archive_path = Path(archive_dir) if archive_dir is not None else shifts_path / "archive"

    if not shifts_path.exists() or not shifts_path.is_dir():
        return {
            "exists": False,
            "shifts_dir": str(shifts_path),
            "archive_dir": str(archive_path),
            "dry_run": dry_run,
            "total_files_scanned": 0,
            "eligible_retired_count": 0,
            "active_preserved_count": 0,
            "non_shift_preserved_count": 0,
            "date_partitions": {},
            "bytes_reclaimable": 0,
            "archives_planned": [],
            "subdirs_count": 0,
            "lock_files_scanned": 0,
            "orphan_lock_files_count": 0,
            "orphan_locks_planned": [],
            "orphan_locks_removed": 0,
            "orphan_locks_skipped_busy": 0,
        }

    archive_resolved = archive_path.resolve()
    candidates: list[Path] = []
    lock_files: list[Path] = []
    subdirs_count = 0
    for entry in sorted(shifts_path.iterdir()):
        if entry.is_dir():
            if entry.resolve() != archive_resolved:
                subdirs_count += 1
        elif entry.is_file():
            if entry.suffix.lower() == ".json":
                candidates.append(entry)
            elif entry.name.lower().endswith(".lock"):
                lock_files.append(entry)

    partitions: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    retired_target_names: set[str] = set()
    active_preserved_count = 0
    non_shift_preserved_count = 0
    bytes_reclaimable = 0

    for entry in candidates:
        compactable, _reason, meta = classify_shift_card(entry)
        if compactable:
            part = str(meta["date_partition"])
            partitions.setdefault(part, []).append((entry, meta))
            retired_target_names.add(entry.name)
            bytes_reclaimable += int(meta["bytes"])
        elif meta["is_shift_card"]:
            active_preserved_count += 1
        else:
            non_shift_preserved_count += 1

    now_ts = time.time()
    eligible_orphan_locks: list[tuple[Path, str, bool]] = []
    for lock_entry in lock_files:
        target_name = lock_entry.name[:-5]
        if not target_name:
            continue
        if target_name in retired_target_names:
            eligible_orphan_locks.append((lock_entry, target_name, True))
            continue
        target_path = shifts_path / target_name
        if not target_path.exists():
            try:
                lock_mtime = float(lock_entry.stat().st_mtime)
            except OSError:
                continue
            if now_ts - lock_mtime >= float(lock_grace_seconds):
                eligible_orphan_locks.append((lock_entry, target_name, False))

    sorted_parts = sorted(partitions.keys())
    date_partitions = {part: len(partitions[part]) for part in sorted_parts}
    eligible_retired_count = sum(date_partitions.values())

    used_targets: set[Path] = set()
    planned_pairs: list[tuple[str, Path, list[tuple[Path, dict[str, Any]]]]] = []
    archives_planned: list[dict[str, Any]] = []
    for part in sorted_parts:
        items = partitions[part]
        target = _select_archive_target(archive_path, part, used_targets)
        used_targets.add(target)
        part_bytes = sum(int(meta["bytes"]) for _p, meta in items)
        planned_pairs.append((part, target, items))
        archives_planned.append(
            {
                "date_partition": part,
                "archive_path": str(target),
                "member_count": len(items),
                "bytes": part_bytes,
            }
        )

    result: dict[str, Any] = {
        "exists": True,
        "shifts_dir": str(shifts_path),
        "archive_dir": str(archive_path),
        "dry_run": dry_run,
        "total_files_scanned": len(candidates),
        "eligible_retired_count": eligible_retired_count,
        "active_preserved_count": active_preserved_count,
        "non_shift_preserved_count": non_shift_preserved_count,
        "date_partitions": date_partitions,
        "bytes_reclaimable": bytes_reclaimable,
        "archives_planned": archives_planned,
        "subdirs_count": subdirs_count,
        "lock_files_scanned": len(lock_files),
        "orphan_lock_files_count": len(eligible_orphan_locks),
        "orphan_locks_planned": [
            entry.name for entry, _tname, _is_ret in eligible_orphan_locks[:_ORPHAN_LOCKS_SAMPLE_CAP]
        ],
        "orphan_locks_removed": 0,
        "orphan_locks_skipped_busy": 0,
    }

    if dry_run:
        return result

    archive_path.mkdir(parents=True, exist_ok=True)
    index_path = archive_path / "archive_index.jsonl"
    archived_count = 0
    unlinked_count = 0
    bytes_reclaimed = 0
    archives_written: list[dict[str, Any]] = []
    actually_unlinked_names: set[str] = set()

    for part, target, items in planned_pairs:
        expected: dict[str, tuple[bytes, str, dict[str, Any]]] = {}
        member_order: list[tuple[Path, str, bytes, str, float, dict[str, Any]]] = []
        for src_path, meta in items:
            raw_bytes = src_path.read_bytes()
            sha = hashlib.sha256(raw_bytes).hexdigest()
            try:
                mtime = float(src_path.stat().st_mtime)
            except OSError:
                mtime = datetime.now(timezone.utc).timestamp()
            name = src_path.name
            expected[name] = (raw_bytes, sha, meta)
            member_order.append((src_path, name, raw_bytes, sha, mtime, meta))

        tmp_path = _unique_tmp_path(target)
        try:
            with open(tmp_path, "wb") as raw_fh:
                with tarfile.open(fileobj=raw_fh, mode="w:gz") as tf:
                    for _src, name, raw_bytes, _sha, mtime, _meta in member_order:
                        info = tarfile.TarInfo(name=name)
                        info.size = len(raw_bytes)
                        info.mtime = int(mtime)
                        info.mode = 0o644
                        tf.addfile(info, io.BytesIO(raw_bytes))
                raw_fh.flush()
                os.fsync(raw_fh.fileno())
            _replace_with_retry(tmp_path, target)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

        # Mandatory read-back verification before any index append or source unlink.
        _verify_tar_gz_members(target, expected)

        compacted_utc = _utc_now_iso()
        index_lines: list[str] = []
        for _src, name, raw_bytes, sha, _mtime, meta in member_order:
            entry_obj = {
                "conversation_id": meta["conversation_id"],
                "filename": name,
                "sha256": sha,
                "bytes": len(raw_bytes),
                "archive_path": str(target),
                "date_partition": part,
                "retired_utc": meta.get("retired_utc"),
                "compacted_utc": compacted_utc,
            }
            index_lines.append(json.dumps(entry_obj, separators=(",", ":")))

        with open(index_path, "a", encoding="utf-8") as idx_fh:
            idx_fh.writelines(line + "\n" for line in index_lines)
            idx_fh.flush()
            os.fsync(idx_fh.fileno())

        part_bytes = 0
        for src_path, name, raw_bytes, _sha, _mtime, _meta in member_order:
            src_path.unlink()
            actually_unlinked_names.add(name)
            unlinked_count += 1
            part_bytes += len(raw_bytes)

        archived_count += len(member_order)
        bytes_reclaimed += part_bytes
        archives_written.append(
            {
                "date_partition": part,
                "archive_path": str(target),
                "member_count": len(member_order),
                "bytes": part_bytes,
                "archive_size_bytes": int(target.stat().st_size),
            }
        )

    orphan_locks_removed = 0
    orphan_locks_skipped_busy = 0
    for lock_entry, target_name, is_retired_card_lock in eligible_orphan_locks:
        if is_retired_card_lock and target_name not in actually_unlinked_names:
            continue
        try:
            lock_entry.unlink()
            orphan_locks_removed += 1
        except (PermissionError, OSError):
            orphan_locks_skipped_busy += 1

    result.update(
        {
            "archived_count": archived_count,
            "unlinked_count": unlinked_count,
            "bytes_reclaimed": bytes_reclaimed,
            "archives_written": archives_written,
            "archive_index_path": str(index_path),
            "verified_integrity": True,
            "orphan_locks_removed": orphan_locks_removed,
            "orphan_locks_skipped_busy": orphan_locks_skipped_busy,
        }
    )
    return result


def prune_bus_watches(
    ops_dir: Path | str,
    *,
    shifts_dir: Path | str | None = None,
    dry_run: bool = True,
    ttl_hours: float = 12.0,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Prune stale/terminal/dead-PID entries from <ops_dir>/bus_watches.json."""
    ops_path = Path(ops_dir)
    watches_path = ops_path / "bus_watches.json"
    alive_fn = pid_alive_fn if pid_alive_fn is not None else is_pid_alive
    shifts_path = Path(shifts_dir) if shifts_dir is not None else None

    if not watches_path.is_file():
        return {
            "watches_path": str(watches_path),
            "exists": False,
            "dry_run": dry_run,
            "total_watches_scanned": 0,
            "pruned_count": 0,
            "kept_count": 0,
            "pruned_by_reason": {},
            "pruned_watch_ids": [],
            "kept_watch_ids": [],
            "rewritten": False,
        }

    try:
        raw_text = watches_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {
            "watches_path": str(watches_path),
            "exists": True,
            "dry_run": dry_run,
            "total_watches_scanned": 0,
            "pruned_count": 0,
            "kept_count": 0,
            "pruned_by_reason": {},
            "pruned_watch_ids": [],
            "kept_watch_ids": [],
            "rewritten": False,
            "error": "read_error",
        }

    if not raw_text.strip():
        return {
            "watches_path": str(watches_path),
            "exists": True,
            "dry_run": dry_run,
            "total_watches_scanned": 0,
            "pruned_count": 0,
            "kept_count": 0,
            "pruned_by_reason": {},
            "pruned_watch_ids": [],
            "kept_watch_ids": [],
            "rewritten": False,
        }

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return {
            "watches_path": str(watches_path),
            "exists": True,
            "dry_run": dry_run,
            "total_watches_scanned": 0,
            "pruned_count": 0,
            "kept_count": 0,
            "pruned_by_reason": {},
            "pruned_watch_ids": [],
            "kept_watch_ids": [],
            "rewritten": False,
            "error": "invalid_json",
        }

    if not isinstance(data, dict) or not isinstance(data.get("watches"), dict):
        return {
            "watches_path": str(watches_path),
            "exists": True,
            "dry_run": dry_run,
            "total_watches_scanned": 0,
            "pruned_count": 0,
            "kept_count": 0,
            "pruned_by_reason": {},
            "pruned_watch_ids": [],
            "kept_watch_ids": [],
            "rewritten": False,
        }

    watches: dict[str, Any] = data["watches"]
    now = datetime.now(timezone.utc)
    ttl_seconds = float(ttl_hours) * 3600.0

    pruned_by_reason: dict[str, int] = {}
    pruned_watch_ids: list[str] = []
    kept_watch_ids: list[str] = []
    kept_watches: dict[str, Any] = {}

    for watch_id, watch in watches.items():
        reason: str | None = None
        if isinstance(watch, dict):
            status_norm = str(watch.get("status") or "").strip().lower()
            explicit_pid = _parse_explicit_pid(watch.get("pid"))
            parent_cid = watch.get("parent_cid")

            if status_norm in _TERMINAL_WATCH_STATUSES:
                reason = "completed_or_terminal_status"
            elif explicit_pid is not None and not alive_fn(explicit_pid):
                reason = "dead_pid"
            elif (
                isinstance(parent_cid, str)
                and parent_cid.strip() != ""
                and shifts_path is not None
                and Path(parent_cid.strip()).name == parent_cid.strip()
            ):
                shift_card = shifts_path / f"{parent_cid.strip()}.json"
                if shift_card.is_file():
                    compactable, _card_reason, _card_meta = classify_shift_card(shift_card)
                    if compactable:
                        reason = "retired_parent_shift"

            if reason is None and explicit_pid is None:
                manifest_path = watch.get("manifest_path")
                if (
                    isinstance(manifest_path, str)
                    and manifest_path.strip() != ""
                    and not Path(manifest_path.strip()).exists()
                ):
                    reason = "missing_manifest_no_live_pid"
                if reason is None:
                    ts = _parse_utc_timestamp(watch.get("updated_utc")) or _parse_utc_timestamp(
                        watch.get("created_utc")
                    )
                    if ts is not None and (now - ts).total_seconds() > ttl_seconds:
                        reason = "ttl_expired_no_live_pid"

        if reason is not None:
            pruned_watch_ids.append(str(watch_id))
            pruned_by_reason[reason] = pruned_by_reason.get(reason, 0) + 1
        else:
            kept_watch_ids.append(str(watch_id))
            kept_watches[watch_id] = watch

    rewritten = False
    if not dry_run and pruned_watch_ids:
        updated_payload = dict(data)
        updated_payload["watches"] = kept_watches
        _atomic_write_json(watches_path, updated_payload)
        rewritten = True

    return {
        "watches_path": str(watches_path),
        "exists": True,
        "dry_run": dry_run,
        "total_watches_scanned": len(watches),
        "pruned_count": len(pruned_watch_ids),
        "kept_count": len(kept_watch_ids),
        "pruned_by_reason": pruned_by_reason,
        "pruned_watch_ids": pruned_watch_ids,
        "kept_watch_ids": kept_watch_ids,
        "rewritten": rewritten,
    }


def _read_budget_ledger(db_path: Path) -> tuple[dict[str, Any], bool]:
    """Read budget_ledger.db strictly in SQLite read-only mode."""
    receipt: dict[str, Any] = {
        "path": str(db_path),
        "exists": db_path.is_file(),
        "reservations": {
            "total": 0,
            "by_state": {},
            "total_estimated_usd": 0.0,
            "total_actual_usd": 0.0,
        },
        "window_spend": {
            "row_count": 0,
            "total_spent_usd": 0.0,
            "rows": [],
        },
        "scope_caps": {
            "row_count": 0,
        },
    }
    if not db_path.is_file():
        return receipt, False

    has_records = False
    wal_path = db_path.with_name(f"{db_path.name}-wal")
    shm_path = db_path.with_name(f"{db_path.name}-shm")
    conn: sqlite3.Connection | None = None
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        has_active_wal = False
        try:
            has_active_wal = wal_path.is_file() and wal_path.stat().st_size > 0
        except OSError:
            has_active_wal = False

        if has_active_wal:
            temp_dir = tempfile.TemporaryDirectory(prefix="fractalpus_ro_db_")
            temp_root = Path(temp_dir.name)
            temp_db = temp_root / db_path.name
            shutil.copy2(db_path, temp_db)
            shutil.copy2(wal_path, temp_root / wal_path.name)
            if shm_path.is_file():
                shutil.copy2(shm_path, temp_root / shm_path.name)
            uri = f"file:{temp_db.resolve().as_posix()}?mode=ro"
        else:
            uri = f"file:{db_path.resolve().as_posix()}?mode=ro&immutable=1"

        conn = sqlite3.connect(uri, uri=True)
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        if "reservations" in tables:
            by_state: dict[str, int] = {}
            est_total = Decimal(0)
            act_total = Decimal(0)
            res_count = 0
            for state, est_raw, act_raw in conn.execute(
                "SELECT state, estimated_usd, actual_usd FROM reservations"
            ):
                res_count += 1
                state_key = str(state or "UNKNOWN")
                by_state[state_key] = by_state.get(state_key, 0) + 1
                est_total += _parse_decimal(est_raw)
                act_total += _parse_decimal(act_raw)
            receipt["reservations"] = {
                "total": res_count,
                "by_state": by_state,
                "total_estimated_usd": round(float(est_total), 8),
                "total_actual_usd": round(float(act_total), 8),
            }
            if res_count > 0:
                has_records = True

        if "window_spend" in tables:
            spent_total = Decimal(0)
            rows: list[dict[str, Any]] = []
            for scope_key, window_id, spent_raw in conn.execute(
                "SELECT scope_key, window_id, spent_usd FROM window_spend"
            ):
                spent_dec = _parse_decimal(spent_raw)
                spent_total += spent_dec
                rows.append(
                    {
                        "scope_key": str(scope_key),
                        "window_id": str(window_id),
                        "spent_usd": round(float(spent_dec), 8),
                    }
                )
            receipt["window_spend"] = {
                "row_count": len(rows),
                "total_spent_usd": round(float(spent_total), 8),
                "rows": rows,
            }
            if rows:
                has_records = True

        if "scope_caps" in tables:
            row = conn.execute("SELECT COUNT(*) FROM scope_caps").fetchone()
            cap_count = int(row[0]) if row else 0
            receipt["scope_caps"] = {"row_count": cap_count}
            if cap_count > 0:
                has_records = True
    except (sqlite3.Error, OSError) as exc:
        receipt["error"] = str(exc)
    finally:
        if conn is not None:
            conn.close()
        if temp_dir is not None:
            try:
                temp_dir.cleanup()
            except OSError:
                pass

    return receipt, has_records


def _read_jev_receipts(path: Path) -> tuple[dict[str, Any], bool]:
    """Stream jev_receipts.jsonl line-by-line and compute measured aggregates."""
    receipt: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "total_calls": 0,
        "cache_hits": 0,
        "cache_hit_rate": None,
        "total_cost_usd_est": 0.0,
        "error_count": 0,
        "fallback_count": 0,
        "by_caller_scope": {},
        "malformed_lines": 0,
    }
    if not path.is_file():
        return receipt, False

    total_calls = 0
    cache_hits = 0
    cost_total = Decimal(0)
    error_count = 0
    fallback_count = 0
    by_caller_scope: dict[str, int] = {}
    malformed_lines = 0

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except json.JSONDecodeError:
                    malformed_lines += 1
                    continue
                if not isinstance(row, dict):
                    malformed_lines += 1
                    continue

                total_calls += 1
                if row.get("cache_hit") is True:
                    cache_hits += 1
                cost_total += _parse_decimal(row.get("cost_usd_est"))
                status_val = str(row.get("status") or "").strip().lower()
                if row.get("error_code") or status_val == "error":
                    error_count += 1
                if row.get("fallback_reason"):
                    fallback_count += 1
                scope = str(row.get("caller_scope") or "unknown")
                by_caller_scope[scope] = by_caller_scope.get(scope, 0) + 1
    except OSError as exc:
        receipt["error"] = str(exc)

    receipt.update(
        {
            "total_calls": total_calls,
            "cache_hits": cache_hits,
            "cache_hit_rate": round(cache_hits / total_calls, 6) if total_calls > 0 else None,
            "total_cost_usd_est": round(float(cost_total), 8),
            "error_count": error_count,
            "fallback_count": fallback_count,
            "by_caller_scope": by_caller_scope,
            "malformed_lines": malformed_lines,
        }
    )
    return receipt, total_calls > 0


def _read_smartscript_exec_receipts(path: Path) -> tuple[dict[str, Any], bool]:
    """Stream smartscripts/exec_receipts.jsonl line-by-line and compute measured aggregates."""
    receipt: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "total_executions": 0,
        "live_hits": 0,
        "dry_run_count": 0,
        "fallback_count": 0,
        "baseline_tokens_saved_total": 0,
        "mean_latency_ms": None,
        "malformed_lines": 0,
    }
    if not path.is_file():
        return receipt, False

    total_executions = 0
    live_hits = 0
    dry_run_count = 0
    fallback_count = 0
    tokens_saved_total = 0
    latency_sum = 0.0
    latency_count = 0
    malformed_lines = 0

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except json.JSONDecodeError:
                    malformed_lines += 1
                    continue
                if not isinstance(row, dict):
                    malformed_lines += 1
                    continue

                total_executions += 1
                exec_mode = str(row.get("execution_mode") or "").strip().lower()
                hit_or_miss = str(row.get("hit_or_miss") or "").strip().lower()

                if exec_mode == "dry_run" or hit_or_miss == "dry_run":
                    dry_run_count += 1
                elif hit_or_miss == "hit":
                    live_hits += 1

                if row.get("fallback_to_system2") is True or bool(row.get("fallback_reason")):
                    fallback_count += 1

                saved = row.get("baseline_tokens_saved")
                if isinstance(saved, (int, float)) and not isinstance(saved, bool):
                    tokens_saved_total += int(saved)

                latency = row.get("latency_ms")
                if isinstance(latency, (int, float)) and not isinstance(latency, bool):
                    latency_sum += float(latency)
                    latency_count += 1
    except OSError as exc:
        receipt["error"] = str(exc)

    receipt.update(
        {
            "total_executions": total_executions,
            "live_hits": live_hits,
            "dry_run_count": dry_run_count,
            "fallback_count": fallback_count,
            "baseline_tokens_saved_total": tokens_saved_total,
            "mean_latency_ms": (
                round(latency_sum / latency_count, 4) if latency_count > 0 else None
            ),
            "malformed_lines": malformed_lines,
        }
    )
    return receipt, total_executions > 0


def compute_cost_efficiency_receipt(ops_dir: Path | str) -> dict[str, Any]:
    """Compute a strictly read-only telemetry & cost efficiency receipt from ops_dir."""
    ops_path = Path(ops_dir)
    budget_ledger, budget_has_records = _read_budget_ledger(ops_path / "budget_ledger.db")
    jev_receipts, jev_has_records = _read_jev_receipts(ops_path / "jev_receipts.jsonl")
    smartscripts, ss_has_records = _read_smartscript_exec_receipts(
        ops_path / "smartscripts" / "exec_receipts.jsonl"
    )

    any_exists = bool(
        budget_ledger["exists"] or jev_receipts["exists"] or smartscripts["exists"]
    )
    any_records = bool(budget_has_records or jev_has_records or ss_has_records)
    if any_records:
        evidence_class = "measured_live_telemetry"
    elif any_exists:
        evidence_class = "telemetry_files_empty"
    else:
        evidence_class = "no_telemetry_files"

    return {
        "ops_dir": str(ops_path),
        "evidence_class": evidence_class,
        "budget_ledger": budget_ledger,
        "jev_receipts": jev_receipts,
        "smartscripts_exec_receipts": smartscripts,
    }


def _sanitize_memory_scope_id(raw_scope: str) -> str:
    """Normalize a scope id to match ``memory_rollup``'s ``[A-Za-z0-9._-]+`` contract."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw_scope or ""))
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip("._-")
    return cleaned or "default"


def inject_overrides_into_handoff(
    handoff_text: str,
    *,
    ops_dir: Path | str,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Strip revoked/expired override holds and pin active overrides above narrative prose."""
    cleaned_text, stripped_count = strip_revoked_override_holds(
        handoff_text,
        ops_dir=ops_dir,
        now_utc=now_utc,
    )
    active = active_overrides(ops_dir=ops_dir, now_utc=now_utc)
    digest = compute_ledger_digest(active)
    pinned_block = render_active_overrides_block(ops_dir=ops_dir, now_utc=now_utc)
    if pinned_block:
        combined = f"{pinned_block}\n\n{cleaned_text}" if cleaned_text.strip() else f"{pinned_block}\n"
    else:
        combined = cleaned_text
    return {
        "handoff_text": combined,
        "active_overrides": active,
        "override_ledger_digest": digest,
        "pinned_overrides_block": pinned_block,
        "stripped_override_holds_count": stripped_count,
    }


def evaluate_shift_compaction_budget(
    samples: Sequence[GrowthTelemetrySample | Mapping[str, Any]],
    *,
    window_tokens: int,
    ewma_alpha: float = 0.35,
    base_watermark_ratio: float = 0.85,
    min_watermark_ratio: float = 0.35,
    base_safety_margin_ratio: float = 0.08,
    lookahead_turns: float = 3.0,
    now_utc: datetime | str | None = None,
) -> CalibratedCompactionBudget:
    parsed_now = _parse_utc_timestamp(now_utc) if isinstance(now_utc, str) else now_utc
    return calibrate_compaction_budget(
        samples,
        window_tokens=window_tokens,
        ewma_alpha=ewma_alpha,
        base_watermark_ratio=base_watermark_ratio,
        min_watermark_ratio=min_watermark_ratio,
        base_safety_margin_ratio=base_safety_margin_ratio,
        lookahead_turns=lookahead_turns,
        now_utc=parsed_now,
    )


def run_shift_compaction(
    ops_dir: Path | str,
    shifts_dir: Path | str,
    *,
    archive_dir: Path | str | None = None,
    dry_run: bool = True,
    ttl_hours: float = 12.0,
    pid_alive_fn: Callable[[int], bool] | None = None,
    handoff_text: str | None = None,
    now_utc: datetime | str | None = None,
    telemetry_samples: Sequence[GrowthTelemetrySample | Mapping[str, Any]] | None = None,
    context_window_tokens: int | None = None,
) -> dict[str, Any]:
    """Run shift compaction, bus-watch pruning, memory rollup check, and telemetry aggregation."""
    ops_path = Path(ops_dir)
    memory_rollup_base = ops_path / "memory_rollups"
    memory_scope_id = _sanitize_memory_scope_id(ops_path.parent.name or "default")
    scope_digest = hashlib.sha256(memory_scope_id.encode("utf-8")).hexdigest()[:8]
    episodes_path = memory_rollup_base / f"{memory_scope_id}__{scope_digest}" / "episodes.jsonl"
    memory_rollup_info: dict[str, Any]
    try:
        status_before = rollup_status(memory_scope_id, base_dir=memory_rollup_base)
        has_episodes = episodes_path.is_file() and episodes_path.stat().st_size > 0
        if not dry_run and (has_episodes or status_before.get("exists")):
            compacted = compact_scope(memory_scope_id, base_dir=memory_rollup_base)
            memory_rollup_info = {
                "status": "compacted",
                "scope_id": memory_scope_id,
                "before": status_before,
                "compaction": compacted,
            }
        else:
            memory_rollup_info = {
                "status": "dry_run" if dry_run else "no_episodes",
                "scope_id": memory_scope_id,
                "before": status_before,
                "compaction": None,
            }
    except Exception as exc:  # noqa: BLE001
        memory_rollup_info = {
            "status": "error",
            "scope_id": memory_scope_id,
            "error": f"{type(exc).__name__}: {exc}",
        }

    active_ovrs = active_overrides(ops_dir=ops_path, now_utc=now_utc)
    ovr_digest = compute_ledger_digest(active_ovrs)
    pinned_block = render_active_overrides_block(ops_dir=ops_path, now_utc=now_utc)
    stripped_count = 0
    processed_handoff: str | None = None
    if handoff_text is not None:
        injected = inject_overrides_into_handoff(
            handoff_text,
            ops_dir=ops_path,
            now_utc=now_utc,
        )
        processed_handoff = injected["handoff_text"]
        stripped_count = injected["stripped_override_holds_count"]

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "dry_run": dry_run,
        "shift_compaction": compact_retired_shifts(
            shifts_dir,
            archive_dir=archive_dir,
            dry_run=dry_run,
        ),
        "watch_pruning": prune_bus_watches(
            ops_dir,
            shifts_dir=shifts_dir,
            dry_run=dry_run,
            ttl_hours=ttl_hours,
            pid_alive_fn=pid_alive_fn,
        ),
        "cost_efficiency": compute_cost_efficiency_receipt(ops_dir),
        "memory_rollup": memory_rollup_info,
        "active_overrides": active_ovrs,
        "override_ledger_digest": ovr_digest,
        "pinned_overrides_block": pinned_block,
        "stripped_override_holds_count": stripped_count,
    }
    if processed_handoff is not None:
        report["handoff_text"] = processed_handoff
    if context_window_tokens is not None:
        compaction_budget = evaluate_shift_compaction_budget(
            telemetry_samples if telemetry_samples is not None else (),
            window_tokens=context_window_tokens,
            now_utc=now_utc,
        )
        report["compaction_budget"] = compaction_budget.to_dict()
    return report


def _resolve_default_shifts_dir(ops_dir: Path) -> Path:
    """Resolve paths.shifts_dir from <ops_dir>/fractalpus.json if present, else <ops_dir>/shifts."""
    cfg_path = ops_dir / "fractalpus.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            cfg = None
        if isinstance(cfg, dict):
            paths = cfg.get("paths")
            if isinstance(paths, dict):
                configured = paths.get("shifts_dir")
                if isinstance(configured, str) and configured.strip() != "":
                    return Path(configured.strip())
    return ops_dir / "shifts"


def _format_text_report(report: dict[str, Any]) -> str:
    sc = report["shift_compaction"]
    wp = report["watch_pruning"]
    ce = report["cost_efficiency"]
    mode = "DRY-RUN" if report["dry_run"] else "APPLY"
    lines = [
        f"shift_compactor ({mode}) schema={report['schema_version']} at {report['generated_utc']}",
        (
            f"  shifts: scanned={sc['total_files_scanned']} "
            f"eligible_retired={sc['eligible_retired_count']} "
            f"active_preserved={sc['active_preserved_count']} "
            f"non_shift_preserved={sc['non_shift_preserved_count']} "
            f"bytes_reclaimable={sc['bytes_reclaimable']} "
            f"partitions={len(sc['date_partitions'])}"
        ),
        (
            f"  watches: scanned={wp['total_watches_scanned']} "
            f"pruned={wp['pruned_count']} kept={wp['kept_count']} "
            f"rewritten={wp['rewritten']}"
        ),
        (
            f"  telemetry ({ce['evidence_class']}): "
            f"reservations={ce['budget_ledger']['reservations']['total']} "
            f"jev_calls={ce['jev_receipts']['total_calls']} "
            f"jev_cache_hits={ce['jev_receipts']['cache_hits']} "
            f"smartscripts_exec={ce['smartscripts_exec_receipts']['total_executions']}"
        ),
    ]
    cb = report.get("compaction_budget")
    if isinstance(cb, dict):
        lines.append(
            f"  compaction_budget ({cb.get('calibration_mode')}): "
            f"tokens={cb.get('current_tokens')}/{cb.get('window_tokens')} "
            f"watermark={cb.get('trigger_watermark_tokens')} "
            f"({cb.get('trigger_watermark_ratio')}) "
            f"should_compact={cb.get('should_compact')}"
        )
    body = "\n".join(lines)
    pinned_block = report.get("pinned_overrides_block") or ""
    if pinned_block:
        return f"{pinned_block}\n\n{body}"
    return body


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for sleep consolidation shift compaction."""
    parser = argparse.ArgumentParser(
        description="Compact retired shift cards, prune stale bus watches, and report telemetry."
    )
    parser.add_argument("--ops-dir", default=".ops", help="Path to .ops directory (default: .ops).")
    parser.add_argument(
        "--shifts-dir",
        default=None,
        help="Path to shifts directory (defaults to paths.shifts_dir in fractalpus.json or <ops-dir>/shifts).",
    )
    parser.add_argument(
        "--archive-dir",
        default=None,
        help="Path to archive directory (defaults to <shifts-dir>/archive).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Plan changes without writing to disk (default).",
    )
    mode_group.add_argument(
        "--apply",
        dest="dry_run",
        action="store_false",
        help="Apply compaction and watch pruning atomically.",
    )
    parser.set_defaults(dry_run=True)
    parser.add_argument(
        "--watch-ttl-hours",
        type=float,
        default=12.0,
        help="TTL in hours for watches without an explicit PID (default: 12.0).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")

    args = parser.parse_args(argv)
    ops_dir = Path(args.ops_dir)
    shifts_dir = Path(args.shifts_dir) if args.shifts_dir else _resolve_default_shifts_dir(ops_dir)
    archive_dir = Path(args.archive_dir) if args.archive_dir else None

    report = run_shift_compaction(
        ops_dir,
        shifts_dir,
        archive_dir=archive_dir,
        dry_run=bool(args.dry_run),
        ttl_hours=float(args.watch_ttl_hours),
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_text_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
