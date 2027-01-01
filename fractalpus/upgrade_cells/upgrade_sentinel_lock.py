"""Atomic upgrade-in-progress sentinel lock for self-upgrades.

Creates and cleans up ``<ops_dir>/.upgrade_in_progress.lock`` atomically via a
sibling temporary file and ``os.replace`` so concurrent processes can detect a
live ``pip install --force-reinstall`` window and suppress transient
``ModuleNotFoundError`` noise in ``degraded_organs.jsonl``.

All read paths fail open (return ``False``) on missing directories, missing
files, corrupt JSON, invalid timestamps, or expired TTLs so a crashed upgrade
can never permanently silence error logging.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import tempfile
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

LOCK_FILENAME = ".upgrade_in_progress.lock"
DEFAULT_TTL_SECONDS = 120.0


def _lock_path(ops_dir: pathlib.Path | str) -> pathlib.Path:
    return pathlib.Path(ops_dir) / LOCK_FILENAME


def _parse_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _atomic_write_json(target: pathlib.Path, payload: dict[str, object]) -> None:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def upgrade_in_progress_lock(
    ops_dir: pathlib.Path | str | None,
    *,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    pid: int | None = None,
) -> Iterator[pathlib.Path | None]:
    """Hold an atomic sentinel lock at ``<ops_dir>/.upgrade_in_progress.lock``.

    When ``ops_dir`` is ``None`` or cannot be resolved, yields ``None`` without
    creating any stray directory. Always removes the lock file in ``finally``.
    """
    if ops_dir is None:
        yield None
        return

    ops_path = pathlib.Path(ops_dir)
    if not ops_path.is_dir():
        yield None
        return

    ttl = float(ttl_seconds)
    owner_pid = int(pid) if pid is not None else os.getpid()
    started = datetime.now(timezone.utc)
    expires = started + timedelta(seconds=ttl)
    payload: dict[str, object] = {
        "pid": owner_pid,
        "started_utc": started.isoformat(),
        "expires_utc": expires.isoformat(),
        "ttl_seconds": ttl,
    }
    lock_file = _lock_path(ops_path)
    _atomic_write_json(lock_file, payload)
    try:
        yield lock_file
    finally:
        with contextlib.suppress(FileNotFoundError, OSError):
            lock_file.unlink()


def refresh_upgrade_lock(
    ops_dir: pathlib.Path | str | None,
    *,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    pid: int | None = None,
) -> pathlib.Path | None:
    """Atomically extend ``expires_utc`` on the upgrade sentinel lock.

    Returns ``None`` when ``ops_dir`` is ``None`` or does not exist as a
    directory. Preserves ``started_utc`` if a valid existing lock file is
    present; otherwise starts a fresh timestamp.
    """
    if ops_dir is None:
        return None
    ops_path = pathlib.Path(ops_dir)
    if not ops_path.is_dir():
        return None

    lock_file = _lock_path(ops_path)
    started_iso: str | None = None
    if lock_file.is_file():
        try:
            existing = json.loads(lock_file.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                raw_started = existing.get("started_utc")
                if isinstance(raw_started, str) and _parse_utc(raw_started) is not None:
                    started_iso = raw_started
        except (OSError, ValueError, TypeError):
            started_iso = None

    now = datetime.now(timezone.utc)
    ttl = float(ttl_seconds)
    owner_pid = int(pid) if pid is not None else os.getpid()
    expires = now + timedelta(seconds=ttl)
    payload: dict[str, object] = {
        "pid": owner_pid,
        "started_utc": started_iso if started_iso is not None else now.isoformat(),
        "refreshed_utc": now.isoformat(),
        "expires_utc": expires.isoformat(),
        "ttl_seconds": ttl,
    }
    _atomic_write_json(lock_file, payload)
    return lock_file


def is_upgrade_in_progress(
    ops_dir: pathlib.Path | str | None,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Return ``True`` only when a valid, unexpired upgrade sentinel lock exists.

    Fails open (returns ``False``) on missing ``ops_dir``, missing lock file,
    unreadable/corrupt JSON, missing/invalid ``expires_utc``, or expired TTL.
    """
    if ops_dir is None:
        return False
    try:
        ops_path = pathlib.Path(ops_dir)
        if not ops_path.is_dir():
            return False
        lock_file = _lock_path(ops_path)
        if not lock_file.is_file():
            return False
        raw = lock_file.read_text(encoding="utf-8")
        payload = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return False

    if not isinstance(payload, dict):
        return False

    expires_dt = _parse_utc(payload.get("expires_utc"))
    if expires_dt is None:
        return False

    current = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    else:
        current = current.astimezone(timezone.utc)

    return current <= expires_dt


def run_multi_python_upgrade_with_heal(
    ops_dir: pathlib.Path | str | None,
    python_executables: object,
    upgrade_fn: object,
    *,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    auto_resolve: bool = True,
    parity_verifier: object | None = None,
    degraded_path: pathlib.Path | str | None = None,
    healed_path: pathlib.Path | str | None = None,
    pid: int | None = None,
) -> object:
    """Run a multi-Python upgrade under the sentinel lock and heal transient rows.

    Delegates to ``multi_python_upgrade_lock_healer.run_multi_python_upgrade_with_lock``
    so callers importing ``upgrade_sentinel_lock`` stay wired without import cycles.
    """
    from fractalpus.upgrade_cells.multi_python_upgrade_lock_healer import (
        run_multi_python_upgrade_with_lock,
    )

    return run_multi_python_upgrade_with_lock(
        ops_dir,
        python_executables,  # type: ignore[arg-type]
        upgrade_fn,  # type: ignore[arg-type]
        ttl_seconds=ttl_seconds,
        auto_resolve=auto_resolve,
        parity_verifier=parity_verifier,  # type: ignore[arg-type]
        degraded_path=degraded_path,
        healed_path=healed_path,
        pid=pid,
    )


def auto_resolve_upgrade_degraded_organs(
    *,
    ops_dir: pathlib.Path | str | None = None,
    degraded_path: pathlib.Path | str | None = None,
    healed_path: pathlib.Path | str | None = None,
    python_executables: object | None = None,
    target_organs: object | None = None,
    parity_verifier: object | None = None,
    timeout: float = 30.0,
) -> object:
    """Resolve transient upgrade-window ``degraded_organs.jsonl`` rows after parity.

    Delegates to ``multi_python_upgrade_lock_healer.auto_resolve_degraded_organs``.
    """
    from fractalpus.upgrade_cells.multi_python_upgrade_lock_healer import (
        auto_resolve_degraded_organs,
    )

    return auto_resolve_degraded_organs(
        ops_dir=ops_dir,
        degraded_path=degraded_path,
        healed_path=healed_path,
        python_executables=python_executables,  # type: ignore[arg-type]
        target_organs=target_organs,  # type: ignore[arg-type]
        parity_verifier=parity_verifier,  # type: ignore[arg-type]
        timeout=timeout,
    )
