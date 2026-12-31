"""Autonomic disk-hygiene reaper for stale Fractalpus scratch directories."""

from __future__ import annotations

import errno
import fnmatch
import json
import os
import stat
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

DEFAULT_SCRATCH_PATTERNS: tuple[str, ...] = (
    "pytest-*",
    "pytest-of-*",
    "blood-db-*",
    "blood_db_*",
    "board-tests-*",
)
DEFAULT_STALE_AGE_SEC: float = 6.0 * 3600.0
DEFAULT_SWEEP_INTERVAL_SEC: float = 600.0

_WIN_FILE_ATTRIBUTE_REPARSE_POINT: int = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_LOCKED_ERRNOS: frozenset[int] = frozenset({errno.EACCES, errno.EPERM, errno.EBUSY})
_LOCKED_WINERRORS: frozenset[int] = frozenset({5, 32, 33})


def _is_reparse_or_symlink(path: Path, st: os.stat_result | None = None) -> bool:
    """Return True if ``path`` is a symlink or Windows NTFS reparse point/junction."""
    try:
        info = st if st is not None else os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    file_attrs = int(getattr(info, "st_file_attributes", 0) or 0)
    return bool(file_attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT)


def _is_locked_os_error(exc: BaseException) -> bool:
    """Return True if ``exc`` represents a locked/busy/permission-denied filesystem entry."""
    if isinstance(exc, PermissionError):
        return True
    winerr = getattr(exc, "winerror", None)
    if isinstance(winerr, int) and winerr in _LOCKED_WINERRORS:
        return True
    err = getattr(exc, "errno", None)
    return isinstance(err, int) and err in _LOCKED_ERRNOS


def _norm_key(path: Path) -> str:
    """Normalize a path to a canonical case-folded realpath key for deduplication."""
    raw = str(path)
    try:
        resolved = os.path.realpath(raw)
    except OSError:
        resolved = os.path.abspath(raw)
    return os.path.normcase(os.path.normpath(resolved))


def _paths_overlap(a: Path, b: Path) -> bool:
    """Return True if two paths are equal or one is an ancestor of the other."""
    ka = _norm_key(a)
    kb = _norm_key(b)
    if ka == kb:
        return True
    try:
        common = os.path.commonpath([ka, kb])
    except ValueError:
        return False
    return common in (ka, kb)


def _matches_scratch_pattern(name: str, patterns: Sequence[str]) -> bool:
    """Return True if ``name`` matches any allowed Fractalpus scratch glob pattern."""
    lowered = name.lower()
    return any(fnmatch.fnmatchcase(lowered, pat.lower()) for pat in patterns)


def _resolve_ops_tmp_candidates(repo_root: Path) -> list[Path]:
    """Dynamically resolve ``<ops>/tmp`` candidates without hardcoded paths."""
    candidates: list[Path] = []
    try:
        from scripts.config_loader import resolve_ops_root

        ops_root = resolve_ops_root(repo_root)
        candidates.append(Path(ops_root) / "tmp")
    except (ImportError, OSError, ValueError):
        candidates.append(repo_root / ".ops" / "tmp")
    else:
        candidates.append(repo_root / ".ops" / "tmp")
    candidates.append(repo_root.parent / f"{repo_root.name}-ops" / "tmp")
    return candidates


def _iter_config_paths(repo_root: Path | None) -> list[Path]:
    """Return candidate Fractalpus config files in precedence order."""
    paths: list[Path] = []
    if repo_root is None:
        return paths
    try:
        from scripts.config_loader import resolve_ops_root

        ops_root = Path(resolve_ops_root(repo_root))
        paths.append(ops_root / "fractalpus.json")
    except (ImportError, OSError, ValueError):
        paths.append(repo_root / ".ops" / "fractalpus.json")
    else:
        paths.append(repo_root / ".ops" / "fractalpus.json")
    paths.append(repo_root / "fractalpus.config.json")
    return paths


def _parse_positive_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed < 0.0:
        return None
    return parsed


def resolve_stale_age_sec(
    repo_root: str | Path | None = None,
    *,
    max_age_sec: float | None = None,
) -> float:
    """Resolve the stale scratch directory age threshold in seconds."""
    if max_age_sec is not None:
        parsed = _parse_positive_float(max_age_sec)
        if parsed is not None:
            return parsed

    env_sec = _parse_positive_float(os.environ.get("FRACTALPUS_DISK_HYGIENE_MAX_AGE_SEC"))
    if env_sec is not None:
        return env_sec

    env_hours = _parse_positive_float(os.environ.get("FRACTALPUS_DISK_HYGIENE_MAX_AGE_HOURS"))
    if env_hours is not None:
        return env_hours * 3600.0

    root_path = Path(repo_root).expanduser() if repo_root is not None else None
    seen: set[str] = set()
    for cfg_path in _iter_config_paths(root_path):
        key = _norm_key(cfg_path)
        if key in seen:
            continue
        seen.add(key)
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        autopilot_cfg = data.get("autopilot")
        if not isinstance(autopilot_cfg, dict):
            continue
        hygiene_cfg = autopilot_cfg.get("disk_hygiene")
        if not isinstance(hygiene_cfg, dict):
            continue
        cfg_sec = _parse_positive_float(hygiene_cfg.get("max_age_sec"))
        if cfg_sec is not None:
            return cfg_sec
        cfg_hours = _parse_positive_float(hygiene_cfg.get("max_age_hours"))
        if cfg_hours is not None:
            return cfg_hours * 3600.0

    return DEFAULT_STALE_AGE_SEC


def resolve_scratch_roots(
    repo_root: str | Path | None = None,
    *,
    scan_roots: Sequence[str | Path] | None = None,
) -> list[Path]:
    """Resolve and deduplicate candidate scratch root directories."""
    raw_roots: list[Path] = []
    if scan_roots is not None:
        raw_roots.extend(Path(r).expanduser() for r in scan_roots if str(r).strip())
    else:
        raw_roots.append(Path(tempfile.gettempdir()))
        if repo_root is not None:
            raw_roots.extend(_resolve_ops_tmp_candidates(Path(repo_root).expanduser()))

    deduped: list[Path] = []
    seen: set[str] = set()
    for root in raw_roots:
        try:
            st = os.lstat(root)
        except OSError:
            continue
        if _is_reparse_or_symlink(root, st) or not stat.S_ISDIR(st.st_mode):
            continue
        key = _norm_key(root)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(root)
    return deduped


def _contains_git_marker(path: Path) -> bool:
    """Return True if ``path`` directly contains a ``.git`` file or directory."""
    try:
        os.lstat(path / ".git")
    except OSError:
        return False
    return True


def _is_protected_path(
    candidate: Path,
    protected_paths: Sequence[Path],
) -> bool:
    """Return True if ``candidate`` contains ``.git`` or overlaps any protected path."""
    if _contains_git_marker(candidate):
        return True
    return any(_paths_overlap(candidate, prot) for prot in protected_paths)


def _measure_tree_bytes(path: Path) -> tuple[int, int]:
    """Recursively measure regular file bytes without following symlinks/junctions."""
    total_bytes = 0
    symlink_skips = 0
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    entry_path = Path(entry.path)
                    try:
                        st = os.lstat(entry_path)
                    except OSError:
                        continue
                    if _is_reparse_or_symlink(entry_path, st):
                        symlink_skips += 1
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry_path)
                    elif stat.S_ISREG(st.st_mode):
                        total_bytes += int(st.st_size)
        except OSError:
            continue
    return total_bytes, symlink_skips


def _safe_remove_tree(path: Path, *, stats: dict[str, Any]) -> bool:
    """Recursively delete ``path`` using ``os.scandir`` without crossing symlinks/junctions.

    Returns True if ``path`` itself was completely removed, False if any entry was skipped.
    """
    has_skipped = False
    try:
        with os.scandir(path) as it:
            entries = list(it)
    except OSError as exc:
        if _is_locked_os_error(exc):
            stats["skipped_locked"] += 1
        else:
            stats["errors"].append(f"scandir:{path}:{exc}")
        return False

    for entry in entries:
        entry_path = Path(entry.path)
        try:
            st = os.lstat(entry_path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if _is_locked_os_error(exc):
                stats["skipped_locked"] += 1
            else:
                stats["errors"].append(f"lstat:{entry_path}:{exc}")
            has_skipped = True
            continue

        if _is_reparse_or_symlink(entry_path, st):
            stats["skipped_symlink"] += 1
            has_skipped = True
            continue

        if stat.S_ISDIR(st.st_mode):
            removed_child = _safe_remove_tree(entry_path, stats=stats)
            if not removed_child:
                has_skipped = True
            continue

        try:
            os.unlink(entry_path)
            stats["bytes_reclaimed"] += int(st.st_size)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if _is_locked_os_error(exc):
                stats["skipped_locked"] += 1
            else:
                stats["errors"].append(f"unlink:{entry_path}:{exc}")
            has_skipped = True

    if has_skipped:
        return False

    try:
        os.rmdir(path)
    except FileNotFoundError:
        return True
    except OSError as exc:
        if _is_locked_os_error(exc):
            stats["skipped_locked"] += 1
        else:
            stats["errors"].append(f"rmdir:{path}:{exc}")
        return False
    return True


def reap_stale_scratch_dirs(
    *,
    repo_root: str | Path | None = None,
    scan_roots: Sequence[str | Path] | None = None,
    active_worktrees: Sequence[str | Path] | None = None,
    patterns: Sequence[str] = DEFAULT_SCRATCH_PATTERNS,
    max_age_sec: float | None = None,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Reap stale Fractalpus scratch directories with strict fail-closed safety rails."""
    now = float(now_ts) if now_ts is not None else time.time()
    repo_path = Path(repo_root).expanduser() if repo_root is not None else None
    effective_max_age = resolve_stale_age_sec(repo_path, max_age_sec=max_age_sec)
    roots = resolve_scratch_roots(repo_path, scan_roots=scan_roots)

    protected_paths: list[Path] = []
    if repo_path is not None:
        protected_paths.append(repo_path)
    for wt in active_worktrees or ():
        if wt is not None and str(wt).strip():
            protected_paths.append(Path(wt).expanduser())

    stats: dict[str, Any] = {
        "bytes_reclaimed": 0,
        "skipped_locked": 0,
        "skipped_symlink": 0,
        "errors": [],
    }
    scanned = 0
    reaped = 0
    reaped_paths: list[str] = []
    skipped_fresh = 0
    skipped_protected = 0

    for root in roots:
        try:
            with os.scandir(root) as it:
                entries = list(it)
        except OSError as exc:
            stats["errors"].append(f"root_scandir:{root}:{exc}")
            continue

        for entry in entries:
            if not _matches_scratch_pattern(entry.name, patterns):
                continue
            entry_path = Path(entry.path)
            try:
                st = os.lstat(entry_path)
            except OSError as exc:
                if _is_locked_os_error(exc):
                    stats["skipped_locked"] += 1
                else:
                    stats["errors"].append(f"lstat:{entry_path}:{exc}")
                continue

            if _is_reparse_or_symlink(entry_path, st):
                stats["skipped_symlink"] += 1
                continue

            # Strictly never delete regular files.
            if not stat.S_ISDIR(st.st_mode):
                continue

            scanned += 1
            age_sec = max(0.0, now - float(st.st_mtime))
            if age_sec <= effective_max_age:
                skipped_fresh += 1
                continue

            if _is_protected_path(entry_path, protected_paths):
                skipped_protected += 1
                continue

            if dry_run:
                dir_bytes, link_skips = _measure_tree_bytes(entry_path)
                stats["bytes_reclaimed"] += dir_bytes
                stats["skipped_symlink"] += link_skips
                reaped += 1
                reaped_paths.append(str(entry_path))
                continue

            before_bytes = int(stats["bytes_reclaimed"])
            removed = _safe_remove_tree(entry_path, stats=stats)
            if removed or int(stats["bytes_reclaimed"]) > before_bytes:
                reaped += 1
                reaped_paths.append(str(entry_path))

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "max_age_sec": effective_max_age,
        "roots_scanned": [str(r) for r in roots],
        "scanned": scanned,
        "reaped": reaped,
        "reaped_paths": reaped_paths,
        "bytes_reclaimed": int(stats["bytes_reclaimed"]),
        "skipped_fresh": skipped_fresh,
        "skipped_locked": int(stats["skipped_locked"]),
        "skipped_protected": skipped_protected,
        "skipped_symlink": int(stats["skipped_symlink"]),
        "errors": list(stats["errors"]),
    }
