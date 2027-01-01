"""Doctor cell: upgrade lock staleness and pip debris checks.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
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
    r"^(?:"
    r"~+ractalpus-.*\.(?:dist-info|egg-info)"
    r"|~-fractalpus-.*\.(?:dist-info|egg-info)"
    r"|~[~%\-=+#@!0-9].+"
    r"|~[^/\\]+\.(?:dist-info|egg-info)"
    r")$",
    re.IGNORECASE,
)
_SKIP_WALK_DIRS = frozenset({"__pycache__", ".git"})
_LEADING_PID_RE = re.compile(r"^(\d+)(?:$|:|\s)")


def _is_pip_debris_dirname(name: str) -> bool:
    """Return True if directory name matches pip uninstall temp debris."""
    return len(name) >= 2 and name.startswith("~") and _DEBRIS_RE.match(name) is not None


def _norm_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _scan_pip_debris_dirs(sp_dirs: list[Path]) -> list[Path]:
    """Scan top-level site-packages and recursively inside fractalpus/ for ~* debris dirs."""
    debris: list[Path] = []
    seen: set[str] = set()

    def _record(path: Path) -> None:
        key = _norm_key(path)
        if key not in seen:
            seen.add(key)
            debris.append(path)

    for sp_dir in sp_dirs:
        try:
            with os.scandir(sp_dir) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if _is_pip_debris_dirname(entry.name):
                        _record(Path(entry.path))
        except OSError:
            continue

        pkg_dir = sp_dir / "fractalpus"
        try:
            if not pkg_dir.is_dir() or pkg_dir.is_symlink():
                continue
            for root, dirnames, _filenames in os.walk(pkg_dir, topdown=True, followlinks=False):
                kept: list[str] = []
                for dname in dirnames:
                    if dname in _SKIP_WALK_DIRS:
                        continue
                    dpath = Path(root) / dname
                    try:
                        if dpath.is_symlink():
                            continue
                    except OSError:
                        continue
                    if _is_pip_debris_dirname(dname):
                        _record(dpath)
                        continue
                    kept.append(dname)
                dirnames[:] = kept
        except OSError:
            continue

    return debris


def _scan_double_lock_debris(ops_dir: Path) -> list[Path]:
    """Scan an .ops directory recursively for double .lock.lock debris files."""
    if not ops_dir.is_dir():
        return []
    found: list[Path] = []
    seen: set[str] = set()
    try:
        for root, dirnames, filenames in os.walk(ops_dir, topdown=True, followlinks=False):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_WALK_DIRS]
            for fname in filenames:
                if not fname.lower().endswith(".lock.lock"):
                    continue
                fpath = Path(root) / fname
                key = _norm_key(fpath)
                if key in seen:
                    continue
                try:
                    if fpath.is_file() and not fpath.is_symlink():
                        seen.add(key)
                        found.append(fpath)
                except OSError:
                    continue
    except OSError:
        return found
    return found


def _read_lock_holder_pid(path: Path) -> int | None:
    """Best-effort parse of a holder PID from JSON ``{"pid": int}`` or ``<pid>[:...]`` lock content."""
    try:
        raw = path.read_bytes()[:4096]
    except OSError:
        return None
    if not raw or b"\x00" in raw:
        return None
    text = raw.decode("utf-8", errors="ignore").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            pid = data.get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                return pid
    match = _LEADING_PID_RE.match(text)
    if match:
        pid = int(match.group(1))
        if pid > 0:
            return pid
    return None


def _unlink_resilient(
    path: Path,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
) -> str:
    """Remove a debris file with bounded retry on transient locks."""
    attempts = max(1, max_attempts)
    for attempt in range(attempts):
        try:
            path.unlink()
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
    site_packages_dirs = _resolve_attr("_site_packages_dirs", _site_packages_dirs)
    debris = _scan_pip_debris_dirs(list(site_packages_dirs(ctx.get("plugins_dir"))))
    lock_debris = _scan_double_lock_debris(repo_root / ".ops")

    if not debris and not lock_debris:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom="No pip debris directories or double .lock.lock files found.",
        )

    removed: list[str] = []
    remaining: list[str] = []
    lock_removed: list[str] = []
    lock_remaining: list[str] = []
    lock_active_skipped: list[str] = []
    errors: dict[str, str] = {}
    pid_alive = _resolve_attr("_is_pid_alive", _is_pid_alive)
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
        for lentry in lock_debris:
            holder_pid = _read_lock_holder_pid(lentry)
            if holder_pid is not None and pid_alive(holder_pid):
                lock_active_skipped.append(str(lentry))
                continue
            try:
                result = _unlink_resilient(lentry)
                if result.startswith("error:"):
                    lock_remaining.append(str(lentry))
                    errors[str(lentry)] = result
                else:
                    lock_removed.append(str(lentry))
            except OSError as exc:
                lock_remaining.append(str(lentry))
                errors[str(lentry)] = str(exc)
        if not remaining and not lock_remaining and not lock_active_skipped:
            ev_fixed: dict[str, Any] = {"removed": removed}
            parts: list[str] = []
            if removed:
                parts.append(f"{len(removed)} pip debris directorie(s)")
            if lock_removed:
                ev_fixed["double_lock_removed"] = lock_removed
                parts.append(f"{len(lock_removed)} double .lock.lock file(s)")
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=f"Removed {' and '.join(parts)}.",
                root_cause="Interrupted pip install/upgrade or double-extension lock bug left temp debris.",
                evidence=ev_fixed,
            )
    else:
        remaining = [str(p) for p in debris]
        lock_remaining = [str(p) for p in lock_debris]

    ev: dict[str, Any] = {"debris": remaining, "removed": removed}
    if lock_remaining or lock_removed:
        ev["double_lock_debris"] = lock_remaining
        ev["double_lock_removed"] = lock_removed
    if lock_active_skipped:
        ev["double_lock_active_skipped"] = lock_active_skipped
    if errors:
        ev["errors"] = errors
    warn_parts: list[str] = []
    if remaining:
        warn_parts.append(f"{len(remaining)} pip debris directorie(s)")
    if lock_remaining:
        warn_parts.append(f"{len(lock_remaining)} double .lock.lock file(s)")
    if lock_active_skipped:
        warn_parts.append(f"{len(lock_active_skipped)} active double .lock.lock file(s) skipped")
    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=bool(remaining or lock_remaining),
        symptom=f"Found {' and '.join(warn_parts)}.",
        root_cause="Interrupted pip install/upgrade or double-extension lock bug left temp debris.",
        evidence=ev,
        remediation="fractalpus doctor --fix --check lock.pip_debris",
    )


CELL_CHECKS = {
    "lock.upgrade_stale": _check_lock_upgrade_stale,
    "lock.pip_debris": _check_lock_pip_debris,
}
