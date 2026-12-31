"""Crash-safe transactional storage and NUL-byte corruption scanner/healer."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt

SHADOW_SUFFIX = ".prev_known_good"
_VALID_CHECKPOINT_MODES = frozenset({"PASSIVE", "FULL", "RESTART", "TRUNCATE"})


def _validate_target_path(path: str | Path, *, label: str = "path") -> Path:
    """Validate and normalize a target file/directory path, failing closed on empty/NUL inputs."""
    if not isinstance(path, (str, Path)):
        raise TypeError(f"Invalid {label}: expected str or Path, got {type(path).__name__}")
    raw = str(path)
    if not raw or not raw.strip():
        raise ValueError(f"Invalid {label}: path must not be empty or whitespace")
    if "\x00" in raw:
        raise ValueError(f"Invalid {label}: path must not contain NUL bytes")
    return Path(raw)


def get_shadow_path(path: str | Path) -> Path:
    """Return the known-good shadow path for a given file path."""
    p = _validate_target_path(path, label="shadow target path")
    return p.with_name(p.name + SHADOW_SUFFIX)


def flush_file_durable(file_obj: Any) -> None:
    """Flush Python buffers, OS page cache, and Windows file buffers."""
    file_obj.flush()
    fd = file_obj.fileno()
    os.fsync(fd)
    if os.name == "nt":
        try:
            handle = msvcrt.get_osfhandle(fd)
            ctypes.windll.kernel32.FlushFileBuffers(handle)
        except (OSError, AttributeError, ValueError):
            pass


def flush_dir_durable(dir_path: Path) -> None:
    """Best-effort directory fsync on POSIX; graceful no-op on Windows."""
    if os.name == "nt":
        return
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def is_nul_corrupted(path: str | Path) -> tuple[bool, str]:
    """Detect zero-filled or embedded-NUL corruption in a file."""
    if not isinstance(path, (str, Path)):
        return (False, "ok")
    raw = str(path)
    if not raw or not raw.strip() or "\x00" in raw:
        return (False, "ok")
    p = Path(raw)
    if not p.is_file():
        return (False, "ok")
    try:
        data = p.read_bytes()
    except OSError:
        return (False, "ok")
    if not data:
        return (False, "ok")
    if not data.strip(b"\x00"):
        return (True, "zero_filled")
    if b"\x00" in data:
        return (True, "embedded_nul")
    return (False, "ok")


def _serialize_payload(path: Path, payload: Any) -> bytes:
    """Serialize supported payload types into raw bytes."""
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode("utf-8")
    if isinstance(payload, list) and path.suffix.lower() == ".jsonl":
        if not payload:
            return b""
        lines = [json.dumps(item, ensure_ascii=False) for item in payload]
        return ("\n".join(lines) + "\n").encode("utf-8")
    if isinstance(payload, (dict, list)):
        return (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    raise TypeError(f"Unsupported payload type for atomic_write_durable: {type(payload).__name__}")


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    """Durably write bytes to target via temp-file + fsync + atomic replace."""
    if not target.name or target.name in {".", ".."}:
        raise ValueError(f"Invalid atomic write target path: {str(target)!r}")
    if target.is_dir():
        raise IsADirectoryError(f"Atomic write target is a directory: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(data)
            flush_file_durable(tmp_file)
        os.replace(str(tmp_path), str(target))
        tmp_path = None
        flush_dir_durable(target.parent)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_durable(
    path: str | Path,
    payload: Any,
    *,
    backup_prev: bool = True,
) -> dict[str, Any]:
    """Atomically and durably write payload to path, maintaining a known-good shadow."""
    p = _validate_target_path(path, label="atomic write path")
    data = _serialize_payload(p, payload)
    shadow = get_shadow_path(p)
    shadow_updated = False

    if backup_prev and p.is_file():
        corrupted, _ = is_nul_corrupted(p)
        if not corrupted:
            try:
                existing = p.read_bytes()
            except OSError:
                existing = b""
            if existing:
                _write_bytes_atomic(shadow, existing)
                shadow_updated = True

    _write_bytes_atomic(p, data)

    if backup_prev and not shadow.exists():
        _write_bytes_atomic(shadow, data)
        shadow_updated = True

    return {
        "path": str(p),
        "bytes_written": len(data),
        "shadow_path": str(shadow) if backup_prev else None,
        "shadow_updated": shadow_updated,
        "durable_sync": True,
    }


def configure_sqlite_durable(conn: sqlite3.Connection) -> dict[str, Any]:
    """Configure SQLite connection for crash-safe WAL durability."""
    jm_row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    journal_mode = str(jm_row[0]) if jm_row else "unknown"
    conn.execute("PRAGMA synchronous=FULL")
    sync_row = conn.execute("PRAGMA synchronous").fetchone()
    synchronous = sync_row[0] if sync_row else "FULL"

    fullfsync = False
    try:
        conn.execute("PRAGMA fullfsync=ON")
        ff_row = conn.execute("PRAGMA fullfsync").fetchone()
        fullfsync = bool(ff_row[0]) if ff_row is not None else True
    except sqlite3.OperationalError:
        fullfsync = False

    return {
        "journal_mode": journal_mode,
        "synchronous": synchronous,
        "fullfsync": fullfsync,
    }


def checkpoint_sqlite_wal(
    conn: sqlite3.Connection,
    mode: str = "TRUNCATE",
) -> dict[str, Any]:
    """Run a validated SQLite WAL checkpoint and return frame counts."""
    if not isinstance(mode, str) or not mode.strip():
        raise ValueError(
            f"Invalid WAL checkpoint mode {mode!r}; expected one of {sorted(_VALID_CHECKPOINT_MODES)}"
        )
    normalized = mode.strip().upper()
    if normalized not in _VALID_CHECKPOINT_MODES:
        raise ValueError(
            f"Invalid WAL checkpoint mode {mode!r}; expected one of {sorted(_VALID_CHECKPOINT_MODES)}"
        )
    row = conn.execute(f"PRAGMA wal_checkpoint({normalized})").fetchone()
    if row is None:
        return {"mode": normalized, "busy": 0, "log_frames": 0, "checkpointed_frames": 0}
    return {
        "mode": normalized,
        "busy": int(row[0]),
        "log_frames": int(row[1]),
        "checkpointed_frames": int(row[2]),
    }


def _git_show_head(root: Path, rel_posix: str) -> bytes | None:
    """Return non-empty, non-NUL bytes from git HEAD:<rel_posix>, or None."""
    try:
        proc = subprocess.run(
            ["git", "show", f"HEAD:{rel_posix}"],
            cwd=str(root),
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    if b"\x00" in proc.stdout:
        return None
    return proc.stdout


def _collect_scan_targets(root: Path) -> list[Path]:
    """Collect .ops/ files (excluding quarantine and shadows) and shift state files."""
    seen: set[Path] = set()
    targets: list[Path] = []

    ops_dir = root / ".ops"
    if ops_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(ops_dir):
            # Prune quarantine directory
            dirnames[:] = [d for d in dirnames if d != "quarantine"]
            for fname in filenames:
                if fname.endswith(SHADOW_SUFFIX):
                    continue
                fpath = Path(dirpath) / fname
                resolved = fpath.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    targets.append(fpath)

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in {".git", "quarantine"}]
        for fname in filenames:
            if fname == ".fractalpus_shift_state.json":
                fpath = Path(dirpath) / fname
                resolved = fpath.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    targets.append(fpath)

    targets.sort(key=lambda p: p.as_posix())
    return targets


def scan_nul_corruptions(root_dir: str | Path) -> dict[str, Any]:
    """Scan .ops/ and shift state files under root_dir for NUL-byte corruptions."""
    root = Path(root_dir).resolve()
    targets = _collect_scan_targets(root)
    findings: list[dict[str, Any]] = []

    for fpath in targets:
        corrupted, reason = is_nul_corrupted(fpath)
        if not corrupted:
            continue

        rel_posix = fpath.resolve().relative_to(root).as_posix()
        shadow = get_shadow_path(fpath)
        has_shadow = False
        if shadow.is_file():
            try:
                if shadow.stat().st_size > 0 and not is_nul_corrupted(shadow)[0]:
                    has_shadow = True
            except OSError:
                has_shadow = False

        in_git_head = _git_show_head(root, rel_posix) is not None

        if has_shadow:
            recommended_action = "restore_shadow"
        elif in_git_head:
            recommended_action = "restore_git"
        else:
            recommended_action = "quarantine"

        findings.append(
            {
                "path": str(fpath),
                "relpath": rel_posix,
                "reason": reason,
                "size_bytes": fpath.stat().st_size,
                "has_shadow": has_shadow,
                "shadow_path": str(shadow) if has_shadow else None,
                "in_git_head": in_git_head,
                "recommended_action": recommended_action,
            }
        )

    return {
        "root_dir": str(root),
        "scanned_files": len(targets),
        "corrupted_count": len(findings),
        "findings": findings,
    }


def repair_nul_corruptions(
    root_dir: str | Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Heal NUL-corrupted files via shadow restore, git HEAD restore, or quarantine."""
    root = Path(root_dir).resolve()
    scan = scan_nul_corruptions(root)

    restored_from_shadow = 0
    restored_from_git = 0
    quarantined = 0
    actions: list[dict[str, Any]] = []
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    for finding in scan["findings"]:
        target = Path(finding["path"])
        rel_posix = finding["relpath"]
        rec = finding["recommended_action"]

        if rec == "restore_shadow":
            shadow_path = Path(finding["shadow_path"])
            if not dry_run:
                shadow_bytes = shadow_path.read_bytes()
                atomic_write_durable(target, shadow_bytes, backup_prev=False)
            restored_from_shadow += 1
            actions.append(
                {
                    "path": str(target),
                    "relpath": rel_posix,
                    "action": "restore_shadow",
                    "dry_run": dry_run,
                    "source": str(shadow_path),
                }
            )
        elif rec == "restore_git":
            if not dry_run:
                git_bytes = _git_show_head(root, rel_posix)
                if git_bytes is not None:
                    atomic_write_durable(target, git_bytes, backup_prev=False)
            restored_from_git += 1
            actions.append(
                {
                    "path": str(target),
                    "relpath": rel_posix,
                    "action": "restore_git",
                    "dry_run": dry_run,
                    "source": f"HEAD:{rel_posix}",
                }
            )
        else:
            safe_rel = rel_posix.replace("/", "__").replace("\\", "__").replace(":", "_")
            quarantine_dir = root / ".ops" / "quarantine"
            dest = quarantine_dir / f"{timestamp}_{safe_rel}"
            if not dry_run:
                quarantine_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(dest))
                flush_dir_durable(quarantine_dir)
                flush_dir_durable(target.parent)
            quarantined += 1
            actions.append(
                {
                    "path": str(target),
                    "relpath": rel_posix,
                    "action": "quarantine",
                    "dry_run": dry_run,
                    "quarantine_path": str(dest),
                }
            )

    return {
        "root_dir": str(root),
        "dry_run": dry_run,
        "scanned_files": scan["scanned_files"],
        "corrupted_count": scan["corrupted_count"],
        "restored_from_shadow": restored_from_shadow,
        "restored_from_git": restored_from_git,
        "quarantined": quarantined,
        "actions": actions,
    }


__all__ = [
    "SHADOW_SUFFIX",
    "atomic_write_durable",
    "checkpoint_sqlite_wal",
    "configure_sqlite_durable",
    "flush_dir_durable",
    "flush_file_durable",
    "get_shadow_path",
    "is_nul_corrupted",
    "repair_nul_corruptions",
    "scan_nul_corruptions",
]
