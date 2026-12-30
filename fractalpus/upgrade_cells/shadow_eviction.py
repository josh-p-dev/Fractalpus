"""Resilient shadow plugin directory eviction with bounded retries and retry queue."""
from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any

from fractalpus.plugin_recovery import (
    backup_path,
    is_link,
    is_shadow_plugin_entry,
    plugin_state_dir,
)

SHADOW_RETRY_FILENAME: str = "shadow_eviction_retry.json"
_RETRY_QUEUE_SCHEMA_VERSION: str = "1.0"
_TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32, 33})
_MISSING_PATH_WINERRORS: frozenset[int] = frozenset({2, 3})
_TRANSIENT_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EACCES,
        errno.EPERM,
        errno.EBUSY,
        errno.ETXTBSY,
    }
)


def plugin_backups_dir(plugins_dir: Path | None = None) -> Path:
    """Return the out-of-``plugins/`` backup/staging directory to avoid Antigravity ``WinError 32`` locks."""
    if plugins_dir is not None:
        return plugin_state_dir(Path(plugins_dir)) / "backups"
    return Path.home() / ".gemini" / "config" / ".fractalpus-plugin-state" / "backups"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_missing_path_error(exc: BaseException) -> bool:
    """Return True for FileNotFoundError or OSError with WinError 2/3 or ENOENT."""
    if isinstance(exc, FileNotFoundError):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in _MISSING_PATH_WINERRORS:
            return True
        if getattr(exc, "errno", None) == errno.ENOENT:
            return True
    return False


def is_transient_lock_error(exc: BaseException) -> bool:
    """Return True for transient permission/sharing-lock errors eligible for retry."""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in _TRANSIENT_WINERRORS:
            return True
        if getattr(exc, "errno", None) in _TRANSIENT_ERRNOS:
            return True
    return False


def _default_move(src: Path, dest: Path) -> None:
    """Move ``src`` to ``dest`` preferring atomic replace, then rename, then shutil.move.

    Transient lock errors are re-raised immediately so callers retry cleanly
    instead of falling through to ``shutil.move``'s copytree+rmtree fallback,
    which can leave a partial copy behind on a locked Windows directory.
    """
    try:
        os.replace(src, dest)
    except OSError as exc:
        if is_transient_lock_error(exc):
            raise
        try:
            src.rename(dest)
        except OSError as exc2:
            if is_transient_lock_error(exc2):
                raise
            shutil.move(str(src), str(dest))


def _unique_quarantine_dest(quarantine_dir: Path, entry_name: str) -> Path:
    dest = quarantine_dir / entry_name
    if not dest.exists() and not is_link(dest):
        return dest
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = quarantine_dir / f"{entry_name}.{stamp}"
    counter = 1
    while candidate.exists() or is_link(candidate):
        candidate = quarantine_dir / f"{entry_name}.{stamp}.{counter}"
        counter += 1
    return candidate


def _write_json_atomic(
    path: Path,
    payload: dict[str, Any],
    *,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    attempts = max(1, int(max_attempts))
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        last_exc: BaseException | None = None
        for attempt in range(1, attempts + 1):
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                return
            except OSError as exc:
                if not is_transient_lock_error(exc) or attempt >= attempts:
                    raise
                last_exc = exc
                if retry_delay_s > 0:
                    time.sleep(retry_delay_s)
        if last_exc is not None:
            raise last_exc
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def evict_shadow_plugin_dirs_resilient(
    plugins_dir: Path,
    *,
    dry_run: bool = False,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
    retry_queue_path: Path | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
) -> dict[str, Any]:
    """Evict shadow/staging/duplicate plugin entries with bounded lock retries.

    Leaves ``plugins_dir / 'fractalpus'``, its resolved link target (if any), and
    unrelated plugins untouched. Migrates a legacy ``.fractalpus.prev_known_good``
    directory into ``backup_path(live)`` when no canonical backup exists yet;
    otherwise moves entries into ``plugin_state_dir(plugins_dir) / 'quarantine'``.

    When ``dry_run=True``, inspects shadow plugin directories and reports them
    in ``planned`` without mutating disk, creating directories, or writing the
    retry queue.

    Missing-path errors (``FileNotFoundError``, ``WinError 3`` / ``ENOENT``)
    during eviction are treated as clean no-ops and recorded in
    ``skipped_missing``.

    Transient lock errors (such as Windows ``PermissionError`` ``[WinError 32]``)
    are retried up to ``max_attempts`` times and, if still locked, recorded in a
    JSON retry queue instead of crashing the caller. Non-transient exceptions
    propagate immediately.
    """
    plugins_path = Path(plugins_dir)
    queue_path = (
        Path(retry_queue_path).expanduser()
        if retry_queue_path is not None
        else (plugin_state_dir(plugins_path) / SHADOW_RETRY_FILENAME)
    )
    evicted: list[dict[str, str]] = []
    planned: list[dict[str, str]] = []
    skipped_missing: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []

    if not plugins_path.is_dir():
        return {
            "ok": True,
            "degraded": False,
            "dry_run": bool(dry_run),
            "evicted": evicted,
            "planned": planned,
            "skipped_missing": skipped_missing,
            "deferred": deferred,
            "retry_queue_path": str(queue_path),
        }

    attempts = max(1, int(max_attempts))
    mover = move_fn if move_fn is not None else _default_move
    quarantine_dir = plugin_state_dir(plugins_path) / "quarantine"
    live = plugins_path / "fractalpus"
    live_resolved: Path | None = None
    if live.exists() or is_link(live):
        try:
            live_resolved = live.resolve()
        except OSError:
            live_resolved = None

    try:
        entries = sorted(plugins_path.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        err_msg = str(exc) or type(exc).__name__
        deferred.append(
            {
                "name": plugins_path.name,
                "source": str(plugins_path),
                "destination": "",
                "reason": "failed to enumerate plugins_dir",
                "error": err_msg,
                "winerror": getattr(exc, "winerror", None),
                "attempts": 1,
                "queued_utc": _utc_now_iso(),
            }
        )
        return {
            "ok": False,
            "degraded": True,
            "dry_run": bool(dry_run),
            "evicted": evicted,
            "planned": planned,
            "skipped_missing": skipped_missing,
            "deferred": deferred,
            "error": err_msg,
            "retry_queue_path": str(queue_path),
        }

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

        dest: Path
        effective_reason = reason
        if (
            entry.name.lower() == ".fractalpus.prev_known_good"
            and entry.is_dir()
            and not is_link(entry)
        ):
            canon_backup = backup_path(live)
            if not canon_backup.exists() and not is_link(canon_backup):
                if not dry_run:
                    canon_backup.parent.mkdir(parents=True, exist_ok=True)
                dest = canon_backup
                effective_reason = "migrated legacy prev_known_good out of plugins_dir"
            else:
                if not dry_run:
                    quarantine_dir.mkdir(parents=True, exist_ok=True)
                dest = _unique_quarantine_dest(quarantine_dir, entry.name)
        else:
            if not dry_run:
                quarantine_dir.mkdir(parents=True, exist_ok=True)
            dest = _unique_quarantine_dest(quarantine_dir, entry.name)

        if dry_run:
            planned.append(
                {
                    "name": entry.name,
                    "source": str(entry),
                    "destination": str(dest),
                    "reason": effective_reason,
                }
            )
            continue

        last_exc: BaseException | None = None
        moved = False
        already_missing = False
        source_still_exists = False
        for attempt in range(1, attempts + 1):
            try:
                mover(entry, dest)
                moved = True
                break
            except Exception as exc:
                if is_missing_path_error(exc):
                    if not entry.exists() and not is_link(entry):
                        already_missing = True
                        break
                    last_exc = exc
                    source_still_exists = True
                    break
                if not is_transient_lock_error(exc):
                    raise
                last_exc = exc
                if attempt < attempts and retry_delay_s > 0:
                    time.sleep(retry_delay_s)

        if already_missing:
            skipped_missing.append(
                {
                    "name": entry.name,
                    "source": str(entry),
                    "destination": str(dest),
                    "reason": effective_reason,
                    "already_missing": True,
                }
            )
        elif moved:
            evicted.append(
                {
                    "name": entry.name,
                    "source": str(entry),
                    "destination": str(dest),
                    "reason": effective_reason,
                }
            )
        else:
            assert last_exc is not None
            entry_deferred: dict[str, Any] = {
                "name": entry.name,
                "source": str(entry),
                "destination": str(dest),
                "reason": effective_reason,
                "error": str(last_exc) or type(last_exc).__name__,
                "winerror": getattr(last_exc, "winerror", None),
                "attempts": attempts,
                "queued_utc": _utc_now_iso(),
            }
            if source_still_exists:
                entry_deferred["source_still_exists"] = True
            deferred.append(entry_deferred)

    if not dry_run and (deferred or queue_path.exists()):
        payload: dict[str, Any] = {
            "schema_version": _RETRY_QUEUE_SCHEMA_VERSION,
            "plugins_dir": str(plugins_path),
            "updated_utc": _utc_now_iso(),
            "deferred": deferred,
        }
        try:
            _write_json_atomic(queue_path, payload, max_attempts=attempts, retry_delay_s=retry_delay_s)
        except OSError as exc:
            err_msg = str(exc) or type(exc).__name__
            return {
                "ok": False,
                "degraded": True,
                "dry_run": bool(dry_run),
                "evicted": evicted,
                "planned": planned,
                "skipped_missing": skipped_missing,
                "deferred": deferred,
                "error": err_msg,
                "retry_queue_path": str(queue_path),
            }

    has_source_still_exists = any(item.get("source_still_exists") for item in deferred)
    return {
        "ok": not has_source_still_exists,
        "degraded": bool(deferred),
        "dry_run": bool(dry_run),
        "evicted": evicted,
        "planned": planned,
        "skipped_missing": skipped_missing,
        "deferred": deferred,
        "retry_queue_path": str(queue_path),
    }


@contextlib.contextmanager
def resilient_shadow_eviction_context(
    plugins_dir: Path | None = None,
) -> Iterator[dict[str, Any]]:
    """Temporarily route legacy ``evict_shadow_plugin_dirs`` calls through the resilient evictor."""
    import fractalpus.local_self_upgrade as _lsu
    import fractalpus.plugin_recovery as _pr

    orig_pr = _pr.evict_shadow_plugin_dirs
    orig_lsu = _lsu.evict_shadow_plugin_dirs
    state: dict[str, Any] = {"calls": [], "deferred": []}

    def _resilient_evict(target_dir: Path | str | None = None) -> list[dict[str, str]]:
        resolved_target = target_dir if target_dir is not None else plugins_dir
        if resolved_target is None:
            return []
        res = evict_shadow_plugin_dirs_resilient(Path(resolved_target))
        state["calls"].append(res)
        if res.get("deferred"):
            state["deferred"].extend(res["deferred"])
        if not res.get("ok", True):
            raise RuntimeError(str(res.get("error") or "shadow_eviction_failed"))
        return list(res.get("evicted") or [])

    _pr.evict_shadow_plugin_dirs = _resilient_evict
    _lsu.evict_shadow_plugin_dirs = _resilient_evict
    try:
        yield state
    finally:
        _pr.evict_shadow_plugin_dirs = orig_pr
        _lsu.evict_shadow_plugin_dirs = orig_lsu
