"""Shared directory transactions for plugin upgrade and the hook watchdog."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import shutil
import stat
import sys
import threading
import time

PLUGIN_STATE_DIR_NAME = ".fractalpus-plugin-state"
RUNTIME_STATE_DIRS: frozenset[str] = frozenset({".ops"})


def _strip_runtime_state_dirs(slot_dir: Path) -> None:
    """Remove canary-created runtime state dirs (e.g. ``.ops``) from a staged slot."""
    for name in RUNTIME_STATE_DIRS:
        candidate = slot_dir / name
        if candidate.exists() and not is_link(candidate):
            shutil.rmtree(candidate, ignore_errors=True)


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


_RETRYABLE_WINDOWS_REPLACE_ERRORS = frozenset({5, 32})


def _is_retryable_windows_replace_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in _RETRYABLE_WINDOWS_REPLACE_ERRORS
    return isinstance(exc, PermissionError)


def _default_holder_caller() -> str:
    """Infer a concise caller label for lock-holder diagnostics."""
    try:
        frame = sys._getframe(3)
        mod = frame.f_globals.get("__name__", "?")
        fn = frame.f_code.co_name
        return f"{mod}:{fn}"
    except (AttributeError, ValueError):
        return threading.current_thread().name


def _write_meta_atomic(meta_path: Path, payload: str) -> None:
    """Write lock metadata atomically with bounded Windows WinError 5/32 retry."""
    tmp_meta = meta_path.with_name(
        f"{meta_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        tmp_meta.write_text(payload, encoding="utf-8")
        for attempt in range(8):
            try:
                os.replace(tmp_meta, meta_path)
                return
            except OSError as exc:
                if not _is_retryable_windows_replace_error(exc) or attempt >= 7:
                    raise
                time.sleep(min(0.2, 0.01 * (2**attempt) * (0.5 + random.random())))
    except OSError:
        try:
            tmp_meta.unlink(missing_ok=True)
        except OSError:
            pass


def _format_lock_holder(meta_path: Path) -> str:
    """Return a concise diagnostic string describing the current lock holder."""
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            pid = data.get("pid", "unknown")
            acquired = data.get("acquired_utc", "unknown")
            thread_id = data.get("thread_id")
            holder_caller = data.get("holder_caller")
            parts = [f"pid={pid}"]
            if thread_id is not None:
                parts.append(f"thread_id={thread_id}")
            if holder_caller:
                parts.append(f"holder_caller={holder_caller}")
            parts.append(f"acquired_utc={acquired}")
            return ", ".join(parts)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return "unknown"


@contextmanager
def plugin_lock(
    live: Path,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.1,
    holder_caller: str | None = None,
) -> Iterator[None]:
    """Bounded-wait process lock, non-inheritable and released by the OS on crash."""
    # Keep a stable inode outside plugins_dir so Antigravity never scans it.
    state_dir = _state_dir_for_live(live)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_name = "activation.lock" if live.name.lower() == "fractalpus" else f"{live.name}.activation.lock"
    lock_path = state_dir / lock_name
    # Store holder metadata in a sibling sidecar so Windows mandatory byte-range
    # locking on byte 0 never blocks contention readers with PermissionError.
    meta_path = state_dir / f"{lock_name}.meta"
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    sleep_step = max(0.005, float(poll_interval_s))
    resolved_caller = str(holder_caller).strip() if holder_caller else _default_holder_caller()
    acquired = False

    with lock_path.open("a+b") as lock:
        fd = lock.fileno()
        try:
            os.set_inheritable(fd, False)
        except OSError:
            pass
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    holder = _format_lock_holder(meta_path)
                    raise OSError(
                        f"plugin activation lock unavailable for {live} "
                        f"(held by {holder}), retry later"
                    ) from exc
                time.sleep(min(sleep_step, remaining))

        try:
            meta_payload = json.dumps(
                {
                    "pid": os.getpid(),
                    "thread_id": threading.get_ident(),
                    "holder_caller": resolved_caller,
                    "acquired_utc": datetime.now(timezone.utc).isoformat(),
                }
            )
            _write_meta_atomic(meta_path, meta_payload)
            yield
        finally:
            if acquired:
                try:
                    meta_path.unlink(missing_ok=True)
                except OSError:
                    pass
                try:
                    if os.name == "nt":
                        import msvcrt

                        lock.seek(0)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock, fcntl.LOCK_UN)
                except OSError:
                    pass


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
    # Never carry canary-created runtime state (e.g. staged/.ops) into the live plugin slot.
    _strip_runtime_state_dirs(staged)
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
