"""Doctor cell: upgrade lock staleness and pip debris checks.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any

from ._common import (
    DEFAULT_STALE_TTL_SECONDS,
    DEFAULT_UPGRADE_LOCK_NAME,
    _is_pid_alive,
    _make_check,
    _read_json,
    _resolve_attr,
    _site_packages_dirs,
)

_DEBRIS_RE = re.compile(
    r"^(?:~+ractalpus-.*\.dist-info|~-fractalpus-.*\.(?:dist-info|egg-info))$",
    re.IGNORECASE,
)


def _is_missing_path_error(exc: OSError) -> bool:
    return (
        isinstance(exc, FileNotFoundError)
        or getattr(exc, "winerror", None) == 3
        or exc.errno == errno.ENOENT
    )


def _is_transient_lock_error(exc: OSError) -> bool:
    return (
        isinstance(exc, PermissionError)
        or getattr(exc, "winerror", None) in (5, 32, 33)
        or exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY)
    )


def _rmtree_resilient(
    path: Path,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
) -> str:
    """Remove a directory tree with bounded retry on transient locks."""
    attempts = max(1, max_attempts)
    for attempt in range(attempts):
        try:
            shutil.rmtree(path)
            return "removed"
        except OSError as exc:
            if _is_missing_path_error(exc):
                if not path.exists() and not path.is_symlink():
                    return "already_missing"
                return f"error: {exc}"
            if _is_transient_lock_error(exc) and attempt + 1 < attempts:
                time.sleep(retry_delay_s)
                continue
            raise
    return "removed"


def _check_lock_upgrade_stale(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "lock.upgrade_stale"
    lock_path = Path(
        os.environ.get("FRACTALPUS_UPGRADE_LOCK")
        or (Path(tempfile.gettempdir()) / DEFAULT_UPGRADE_LOCK_NAME)
    )
    if not lock_path.exists():
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom="No upgrade lock present.",
            evidence={"lock_path": str(lock_path)},
        )

    now = time.time()
    data, err = _read_json(lock_path)
    meta = data if isinstance(data, dict) else {}
    pid = meta.get("pid") if isinstance(meta.get("pid"), int) and not isinstance(meta.get("pid"), bool) else None
    started_at = meta.get("started_at")
    if isinstance(started_at, (int, float)) and not isinstance(started_at, bool):
        age = max(0.0, now - float(started_at))
    else:
        try:
            age = max(0.0, now - lock_path.stat().st_mtime)
        except OSError:
            age = 0.0

    stale = False
    reason = ""
    pid_alive = _resolve_attr("_is_pid_alive", _is_pid_alive)
    if pid is not None and pid != os.getpid() and not pid_alive(pid):
        stale = True
        reason = f"holder pid {pid} is not running"
    elif age >= DEFAULT_STALE_TTL_SECONDS:
        stale = True
        reason = f"lock age {age:.1f}s >= {DEFAULT_STALE_TTL_SECONDS:.0f}s"

    ev = {"lock_path": str(lock_path), "pid": pid, "age_seconds": round(age, 1), "stale": stale, "parse_error": err}
    if not stale:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=f"Active upgrade lock held by live PID {pid}.",
            root_cause="Another fractalpus upgrade is running.",
            evidence=ev,
            remediation="Wait for the active upgrade to finish before retrying.",
        )

    if ctx["apply_fix"]:
        try:
            lock_path.unlink()
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=f"Removed stale upgrade lock ({reason}).",
                root_cause=reason,
                evidence=ev,
                remediation="",
            )
        except OSError as exc:
            ev["unlink_error"] = str(exc)

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=f"Stale upgrade lock detected ({reason}).",
        root_cause=reason,
        evidence=ev,
        remediation="fractalpus doctor --fix --check lock.upgrade_stale",
    )


def _check_lock_pip_debris(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "lock.pip_debris"
    debris: list[Path] = []
    site_packages_dirs = _resolve_attr("_site_packages_dirs", _site_packages_dirs)
    for sp_dir in site_packages_dirs(ctx.get("plugins_dir")):
        try:
            with os.scandir(sp_dir) as it:
                for entry in it:
                    if _DEBRIS_RE.match(entry.name) and entry.is_dir(follow_symlinks=False):
                        debris.append(Path(entry.path))
        except OSError:
            continue

    if not debris:
        return _make_check(cid, severity="WARN", status="ok", symptom="No pip debris directories found.")

    removed: list[str] = []
    remaining: list[str] = []
    errors: dict[str, str] = {}
    if ctx["apply_fix"]:
        for entry in debris:
            try:
                result = _rmtree_resilient(entry)
                if result.startswith("error:"):
                    remaining.append(str(entry))
                    errors[str(entry)] = result
                else:
                    removed.append(str(entry))
            except OSError as exc:
                remaining.append(str(entry))
                errors[str(entry)] = str(exc)
        if not remaining:
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=f"Removed {len(removed)} pip debris directorie(s).",
                root_cause="Interrupted pip install/upgrade left temp dist-info directories.",
                evidence={"removed": removed},
            )
    else:
        remaining = [str(p) for p in debris]

    ev: dict[str, Any] = {"debris": remaining, "removed": removed}
    if errors:
        ev["errors"] = errors
    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=f"Found {len(remaining)} pip debris directorie(s).",
        root_cause="Interrupted pip install/upgrade left temp dist-info directories.",
        evidence=ev,
        remediation="fractalpus doctor --fix --check lock.pip_debris",
    )


CELL_CHECKS = {
    "lock.upgrade_stale": _check_lock_upgrade_stale,
    "lock.pip_debris": _check_lock_pip_debris,
}
