"""Shared directory transactions for plugin upgrade and the hook watchdog."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import stat
import time


def is_link(path: Path) -> bool:
    """Include NTFS junctions even on Python versions before Path.is_junction."""
    if path.is_symlink():
        return True
    if os.name == "nt":
        try:
            return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except FileNotFoundError:
            pass
    return False


def backup_path(live: Path) -> Path:
    return live.with_name(f".{live.name}.prev_known_good")


@contextmanager
def plugin_lock(live: Path) -> Iterator[None]:
    """Nonblocking process lock, released by the OS even after a process crash."""
    # Keep a stable inode. Unlinking after unlock can split concurrent lockers.
    with live.with_name(f".{live.name}.activation.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise OSError(f"plugin activation lock unavailable for {live}, retry later") from exc
        yield


def _quarantine_path(live: Path) -> Path:
    return live.with_name(f".{live.name}.quarantined.{time.time_ns()}")


def _promote(candidate: Path, live: Path, displaced: Path | None) -> None:
    """Use same-volume atomic renames only. Never merge two plugin trees."""
    if displaced is not None:
        live.rename(displaced)
    try:
        candidate.rename(live)
    except BaseException:
        if displaced is not None:
            displaced.rename(live)
        raise


def quarantine_and_restore(live: Path, backup: Path) -> Path:
    """Caller holds plugin_lock and has just verified the backup."""
    if is_link(live) or is_link(backup) or backup != backup_path(live):
        raise OSError("refusing rollback outside the two plugin copy slots")
    quarantine = _quarantine_path(live)
    _promote(backup, live, quarantine)
    return quarantine


def activate_staged_plugin(staged: Path, live: Path, verify: Callable[[Path], bool]) -> None:
    """Activate a preflighted sibling under plugin_lock, undoing failed verification."""
    backup = backup_path(live)
    if is_link(live) or is_link(backup) or (backup.exists() and not backup.is_dir()):
        raise OSError("refusing to rotate a linked or invalid plugin copy slot")
    displaced = retired = rollback = None
    if live.exists():
        # An upgrade may be repairing an already bricked installation. Never
        # sacrifice a good backup to make that copy the new recovery target.
        if verify(live):
            displaced = rollback = backup
            if backup.exists():
                retired = live.with_name(f".{live.name}.backup-{time.time_ns()}")
                backup.rename(retired)
        else:
            displaced = _quarantine_path(live)
            rollback = backup if backup.exists() and verify(backup) else displaced
    try:
        _promote(staged, live, displaced)
        try:
            if not verify(live):
                raise OSError("post-swap hook canary failed")
        except BaseException:
            if rollback is None:
                live.rename(staged)
            else:
                _promote(rollback, live, staged)
            raise
    except BaseException:
        if retired is not None and not backup.exists():
            retired.rename(backup)
        raise
    if retired is not None:
        shutil.rmtree(retired, ignore_errors=True)
