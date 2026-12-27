"""Shared directory transactions for plugin upgrade and the hook watchdog."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import stat
import time

PLUGIN_STATE_DIR_NAME = ".fractalpus-plugin-state"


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


def plugin_state_dir(plugins_dir: Path) -> Path:
    """Return the sibling state directory outside ``plugins_dir`` (same filesystem).

    Canonicalizes ``plugins_dir`` so junction/symlink aliases share one lock, and
    scopes non-default sibling plugin directory names so separate installations
    under the same parent never collide on one backup slot.
    """
    resolved = plugins_dir.resolve()
    base = resolved.parent / PLUGIN_STATE_DIR_NAME
    if resolved.name.lower() == "plugins":
        return base
    return base / resolved.name


def _state_dir_for_live(live: Path) -> Path:
    return plugin_state_dir(live.parent)


def legacy_backup_path(live: Path) -> Path:
    """Legacy in-plugins-dir backup path (kept only for backward-compatible rollback migration)."""
    return live.with_name(f".{live.name}.prev_known_good")


def backup_path(live: Path) -> Path:
    """Return the recovery backup slot outside ``plugins_dir``."""
    name = "prev_known_good" if live.name.lower() == "fractalpus" else f"{live.name}.prev_known_good"
    return _state_dir_for_live(live) / name


def staging_path(live: Path, token: str | None = None) -> Path:
    """Return a unique staging directory path outside ``plugins_dir``."""
    state_dir = _state_dir_for_live(live)
    state_dir.mkdir(parents=True, exist_ok=True)
    tok = token or os.urandom(8).hex()
    prefix = "staging" if live.name.lower() == "fractalpus" else f"{live.name}.staging"
    return state_dir / f"{prefix}-{tok}"


def _migrate_legacy_backup_if_needed(live: Path) -> Path:
    """If the new backup slot does not exist yet but a legacy one does, migrate it out of plugins_dir."""
    target = backup_path(live)
    if target.exists() or is_link(target):
        return target
    legacy = legacy_backup_path(live)
    if legacy.exists() and legacy.is_dir() and not is_link(legacy):
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            legacy.rename(target)
        except OSError:
            shutil.move(str(legacy), str(target))
    return target


@contextmanager
def plugin_lock(live: Path) -> Iterator[None]:
    """Nonblocking process lock, released by the OS even after a process crash."""
    # Keep a stable inode outside plugins_dir so Antigravity never scans it.
    state_dir = _state_dir_for_live(live)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_name = "activation.lock" if live.name.lower() == "fractalpus" else f"{live.name}.activation.lock"
    with (state_dir / lock_name).open("a+b") as lock:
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
    qdir = _state_dir_for_live(live) / "quarantine"
    qdir.mkdir(parents=True, exist_ok=True)
    return qdir / f"{live.name}.quarantined.{time.time_ns()}"


def _claims_fractalpus_manifest(entry: Path) -> bool:
    """Return True if ``entry`` contains a plugin.json declaring ``name == 'fractalpus'``."""
    for rel in (("plugin.json",), (".claude-plugin", "plugin.json"), (".codex-plugin", "plugin.json")):
        manifest = entry.joinpath(*rel)
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict) and str(data.get("name") or "").strip().lower() == "fractalpus":
            return True
    return False


def is_shadow_plugin_entry(entry: Path) -> tuple[bool, str]:
    """Return ``(is_shadow, reason)`` for a sibling entry inside ``plugins_dir``."""
    lower = entry.name.lower()
    if lower == "fractalpus":
        return False, ""
    if lower.startswith("..fractalpus") or lower.startswith(".fractalpus"):
        return True, "dot-prefixed fractalpus state/staging entry inside plugins_dir shadows live plugin"
    if (lower.startswith(".") and "staging" in lower) or ("fractalpus" in lower and "staging" in lower):
        return True, "staging directory inside plugins_dir can shadow live plugin"
    if (entry.is_dir() or is_link(entry)) and _claims_fractalpus_manifest(entry):
        return True, "duplicate sibling directory declares plugin.json name 'fractalpus'"
    return False, ""


def evict_shadow_plugin_dirs(plugins_dir: Path) -> list[dict[str, str]]:
    """Move any shadow/staging/duplicate-fractalpus entries out of ``plugins_dir`` into quarantine.

    Leaves ``plugins_dir / 'fractalpus'``, its resolved link target (if any), and unrelated
    plugins untouched. Migrates a legacy ``.fractalpus.prev_known_good`` into the canonical
    backup slot if no backup exists there yet.
    """
    if not plugins_dir.is_dir():
        return []
    quarantine_dir = plugin_state_dir(plugins_dir) / "quarantine"
    live = plugins_dir / "fractalpus"
    live_resolved: Path | None = None
    if live.exists() or is_link(live):
        try:
            live_resolved = live.resolve()
        except OSError:
            live_resolved = None

    evicted: list[dict[str, str]] = []
    try:
        entries = sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return evicted

    for entry in entries:
        is_shadow, reason = is_shadow_plugin_entry(entry)
        if not is_shadow:
            continue
        if live_resolved is not None:
            try:
                if entry.resolve() == live_resolved:
                    continue
            except OSError:
                pass
        # Preserve a valid legacy backup by migrating it to the canonical backup slot if empty.
        if entry.name.lower() == ".fractalpus.prev_known_good" and entry.is_dir() and not is_link(entry):
            canon_backup = backup_path(live)
            if not canon_backup.exists() and not is_link(canon_backup):
                canon_backup.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.replace(entry, canon_backup)
                except OSError:
                    try:
                        entry.rename(canon_backup)
                    except OSError:
                        shutil.move(str(entry), str(canon_backup))
                evicted.append(
                    {
                        "name": entry.name,
                        "source": str(entry),
                        "destination": str(canon_backup),
                        "reason": "migrated legacy prev_known_good out of plugins_dir",
                    }
                )
                continue
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        dest = quarantine_dir / entry.name
        if dest.exists() or is_link(dest):
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            dest = quarantine_dir / f"{entry.name}.{stamp}"
            counter = 1
            while dest.exists() or is_link(dest):
                dest = quarantine_dir / f"{entry.name}.{stamp}.{counter}"
                counter += 1
        try:
            os.replace(entry, dest)
        except OSError:
            try:
                entry.rename(dest)
            except OSError:
                shutil.move(str(entry), str(dest))
        evicted.append(
            {
                "name": entry.name,
                "source": str(entry),
                "destination": str(dest),
                "reason": reason,
            }
        )
    return evicted


def _promote(candidate: Path, live: Path, displaced: Path | None) -> None:
    """Use same-volume atomic renames only. Never merge two plugin trees."""
    if displaced is not None:
        displaced.parent.mkdir(parents=True, exist_ok=True)
        live.rename(displaced)
    try:
        candidate.rename(live)
    except BaseException:
        if displaced is not None:
            displaced.rename(live)
        raise


def quarantine_and_restore(live: Path, backup: Path) -> Path:
    """Caller holds plugin_lock and has just verified the backup."""
    allowed_backups = {backup_path(live), legacy_backup_path(live)}
    if is_link(live) or is_link(backup) or backup not in allowed_backups:
        raise OSError("refusing rollback outside the two plugin copy slots")
    quarantine = _quarantine_path(live)
    _promote(backup, live, quarantine)
    return quarantine


def activate_staged_plugin(staged: Path, live: Path, verify: Callable[[Path], bool]) -> None:
    """Activate a preflighted sibling under plugin_lock, undoing failed verification."""
    state_dir = _state_dir_for_live(live)
    state_dir.mkdir(parents=True, exist_ok=True)
    backup = _migrate_legacy_backup_if_needed(live)
    if is_link(live) or is_link(backup) or (backup.exists() and not backup.is_dir()):
        raise OSError("refusing to rotate a linked or invalid plugin copy slot")
    displaced = retired = rollback = None
    if live.exists():
        # An upgrade may be repairing an already bricked installation. Never
        # sacrifice a good backup to make that copy the new recovery target.
        if verify(live):
            displaced = rollback = backup
            if backup.exists():
                retired = state_dir / f"backup-{time.time_ns()}"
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
