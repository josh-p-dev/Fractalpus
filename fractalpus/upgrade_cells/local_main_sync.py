"""Local ``main`` full-sync orchestration for MG15 live-release activation.

Coordinates resilient shadow-plugin eviction, local-main self-upgrade execution,
multi-interpreter wheel synchronization, ``~/.local/bin`` native binary staging,
out-of-CWD Python ``site-packages`` probing, and dual activation receipt writes.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import inspect
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_replace_with_retry, atomic_write_json
from fractalpus.local_self_upgrade import (
    _RECEIPT_REL_PATH,
    _WHEEL_INSTALL_META_FILENAME,
    _native_binary_name,
    _read_cached_wheel_info,
    _read_repo_version,
    _read_tail_lines,
    _resolve_installed_fractalpus_version,
    _run_git,
    build_wheel_once,
    discover_local_python_interpreters,
    install_wheel_across_interpreters,
    is_fractalpus_source_checkout,
    run_local_self_upgrade_cli,
    user_global_upgrade_lock,
)
from fractalpus.upgrade_cells.activation_receipt import (
    PLUGIN_RECEIPT_NAME,
    build_activation_receipt,
    compute_file_sha256,
    normalize_stage_timings,
    probe_all_local_pythons,
    probe_python_site_packages_version,
    read_plugin_json_version,
    write_activation_receipts,
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    atomic_copy_file as _atomic_copy_file,
)
from fractalpus.upgrade_cells.cross_os_shim_cell import (
    atomic_write_bytes as _atomic_write_bytes,
)
from fractalpus.upgrade_cells.native_path_parity import (
    sync_native_binary_path_parity,
)
from fractalpus.upgrade_cells.shadow_eviction import (
    evict_shadow_plugin_dirs_resilient,
    resilient_shadow_eviction_context,
)

_LOGGER = logging.getLogger(__name__)

PLUGIN_COPY_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        ".worktrees",
        "worktrees",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "__pycache__",
        "build",
        "dist",
        "target",
        "node_modules",
        ".venv",
        "venv",
    }
)

_DEP_LOCK_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
    "uv.lock",
    "poetry.lock",
)
_PLUGIN_STATE_DIR_NAME: str = ".fractalpus-plugin-state"
_DEP_HASH_CACHE_FILENAME: str = "dependency_lock_hash.txt"
_REPEATED_STAGING_PREFIX_RE = re.compile(r"^(?:staging-)+", re.IGNORECASE)


def is_excluded_plugin_relpath(
    rel_path: Path | str,
    *,
    excluded_dirs: frozenset[str] = PLUGIN_COPY_EXCLUDED_DIRS,
) -> bool:
    """Return True if any path segment in ``rel_path`` is in ``excluded_dirs``."""
    parts = Path(rel_path).parts
    return any(part in excluded_dirs for part in parts)


def plugin_copy_ignore(directory: str, names: list[str]) -> set[str]:
    """``shutil.copytree`` ignore callback excluding dev/build/worktree/tilde dirs."""
    _ = directory
    return {
        name for name in names if name in PLUGIN_COPY_EXCLUDED_DIRS or name.startswith("~")
    }


def resolve_clean_staging_dir(
    plugins_dir: Path | str,
    *,
    prefix: str = "staging",
    pid: int | None = None,
    nonce: str | None = None,
) -> Path:
    """Resolve a non-nested plugin staging dir under ``.fractalpus-plugin-state``.

    Deduplicates any trailing ``.fractalpus-plugin-state`` segments on ``plugins_dir``
    and collapses repeated ``staging-`` prefixes in ``prefix``.
    """
    base = Path(plugins_dir).expanduser()
    parts = list(base.parts)
    while parts and parts[-1] == _PLUGIN_STATE_DIR_NAME:
        parts.pop()
    clean_plugins_dir = Path(*parts) if parts else base

    raw_prefix = str(prefix or "staging").strip()
    if raw_prefix:
        if _REPEATED_STAGING_PREFIX_RE.match(raw_prefix):
            remainder = _REPEATED_STAGING_PREFIX_RE.sub("", raw_prefix).strip("-")
            clean_prefix = f"staging-{remainder}" if remainder else "staging"
        else:
            clean_prefix = raw_prefix.rstrip("-") or "staging"
    else:
        clean_prefix = "staging"

    resolved_pid = os.getpid() if pid is None else int(pid)
    resolved_nonce = uuid.uuid4().hex[:8] if nonce is None else str(nonce).strip()
    return (
        clean_plugins_dir
        / _PLUGIN_STATE_DIR_NAME
        / f"{clean_prefix}-{resolved_pid}-{resolved_nonce}"
    )


def _dependency_lock_cache_path(repo_root: Path, cache_dir: Path | None = None) -> Path:
    base = Path(cache_dir).expanduser() if cache_dir is not None else (repo_root / ".ops" / "upgrade_cache")
    return base / _DEP_HASH_CACHE_FILENAME


def compute_dependency_lock_hash(repo_root: Path | str) -> str:
    """Compute SHA-256 across dependency manifest/lock files present in ``repo_root``."""
    root = Path(repo_root).expanduser()
    hasher = hashlib.sha256()
    for rel_name in _DEP_LOCK_FILES:
        target = root / rel_name
        if not target.is_file():
            continue
        hasher.update(rel_name.encode("utf-8"))
        hasher.update(b"\x00")
        try:
            with target.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    hasher.update(chunk)
        except OSError:
            continue
        hasher.update(b"\x00")
    return hasher.hexdigest().lower()


def should_use_no_deps_wheel_install(
    repo_root: Path | str,
    *,
    cache_dir: Path | None = None,
    force_deps: bool = False,
) -> tuple[bool, str]:
    """Return ``(use_no_deps, current_dep_hash)`` based on cached dependency lock hash."""
    root = Path(repo_root).expanduser()
    current_hash = compute_dependency_lock_hash(root)
    if force_deps:
        return (False, current_hash)
    cache_path = _dependency_lock_cache_path(root, cache_dir=cache_dir)
    if not cache_path.is_file():
        return (False, current_hash)
    try:
        cached_hash = cache_path.read_text(encoding="utf-8-sig").strip().lower()
    except OSError:
        return (False, current_hash)
    return (bool(cached_hash) and cached_hash == current_hash, current_hash)


def record_dependency_lock_hash(
    repo_root: Path | str,
    dep_hash: str,
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Persist ``dep_hash`` to the dependency lock hash cache and return the path."""
    root = Path(repo_root).expanduser()
    cache_path = _dependency_lock_cache_path(root, cache_dir=cache_dir)
    _atomic_write_bytes(cache_path, (str(dep_hash or "").strip().lower() + "\n").encode("utf-8"))
    return cache_path


def _install_file_incremental(
    src_file: Path,
    dest_file: Path,
    *,
    use_hardlinks: bool = True,
) -> tuple[bool, bool]:
    """Install ``src_file`` to ``dest_file`` atomically.

    Returns ``(updated, hardlinked)``.
    """
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_file.parent / f".{dest_file.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    hardlinked = False
    try:
        if use_hardlinks:
            try:
                os.link(src_file, tmp_path)
                hardlinked = True
            except OSError:
                _atomic_copy_file(src_file, tmp_path)
        else:
            _atomic_copy_file(src_file, tmp_path)
        atomic_replace_with_retry(tmp_path, dest_file)
        return (True, hardlinked)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def prune_stale_skill_dirs(
    source_root: Path | str,
    dest_root: Path | str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prune stale skill directories in ``dest_root/skills`` not present in ``source_root/skills``."""
    source_skills_dir = Path(source_root).expanduser().resolve() / "skills"
    dest_skills_dir = Path(dest_root).expanduser().resolve() / "skills"

    if not source_skills_dir.exists() or not source_skills_dir.is_dir():
        return {
            "ok": True,
            "pruned_skill_dirs": [],
            "kept_skill_dirs": [],
            "dry_run": bool(dry_run),
            "warnings": [],
            "skipped": "source_skills_missing",
            "source_skills_dir": str(source_skills_dir),
            "dest_skills_dir": str(dest_skills_dir),
        }

    if not dest_skills_dir.exists() or not dest_skills_dir.is_dir():
        return {
            "ok": True,
            "pruned_skill_dirs": [],
            "kept_skill_dirs": [],
            "dry_run": bool(dry_run),
            "warnings": [],
            "skipped": "dest_skills_missing",
            "source_skills_dir": str(source_skills_dir),
            "dest_skills_dir": str(dest_skills_dir),
        }

    canonical_names = {
        entry.name for entry in source_skills_dir.iterdir() if entry.is_dir()
    }
    pruned_skill_dirs: list[str] = []
    kept_skill_dirs: list[str] = []
    warnings: list[Any] = []
    ok = True

    for entry in dest_skills_dir.iterdir():
        is_junction_fn = getattr(entry, "is_junction", None)
        is_junction = bool(callable(is_junction_fn) and is_junction_fn())
        if entry.is_symlink() or is_junction:
            if entry.name in canonical_names:
                kept_skill_dirs.append(entry.name)
                continue
            if dry_run:
                pruned_skill_dirs.append(entry.name)
            else:
                try:
                    if is_junction:
                        entry.rmdir()
                    else:
                        entry.unlink(missing_ok=True)
                    pruned_skill_dirs.append(entry.name)
                except OSError as exc:
                    ok = False
                    warnings.append(
                        {
                            "path": str(entry),
                            "error": f"{type(exc).__name__}: {exc}",
                            "winerror": getattr(exc, "winerror", None),
                            "errno": getattr(exc, "errno", None),
                        }
                    )
            continue

        if not entry.is_dir():
            continue

        if entry.name in canonical_names:
            kept_skill_dirs.append(entry.name)
            continue

        if dry_run:
            pruned_skill_dirs.append(entry.name)
        else:
            res = resilient_rmtree(entry)
            if res.get("ok"):
                pruned_skill_dirs.append(entry.name)
            else:
                ok = False
                warnings.append(res.get("warning"))

    return {
        "ok": ok,
        "pruned_skill_dirs": sorted(pruned_skill_dirs),
        "kept_skill_dirs": sorted(kept_skill_dirs),
        "dry_run": bool(dry_run),
        "warnings": warnings,
        "source_skills_dir": str(source_skills_dir),
        "dest_skills_dir": str(dest_skills_dir),
    }


def _is_symlink_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a symlink, junction, or Windows reparse point."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junc_fn = getattr(path, "is_junction", None)
    if callable(is_junc_fn):
        try:
            if is_junc_fn():
                return True
        except OSError:
            return True
    if os.name == "nt":
        try:
            st = os.lstat(path)
            if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return True
        except OSError:
            return True
    return False


def _is_staging_or_excluded_dir(name: str, excluded_dirs: frozenset[str]) -> bool:
    return name in excluded_dirs or name.startswith("~") or name.lower().startswith("staging-")


def sync_plugin_tree_incremental(
    source_dir: Path | str,
    dest_dir: Path | str,
    *,
    excluded_dirs: frozenset[str] = PLUGIN_COPY_EXCLUDED_DIRS,
    use_hardlinks: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Incrementally sync ``source_dir`` into ``dest_dir``, pruning excluded/stale entries."""
    started = time.perf_counter()
    src_root = Path(source_dir).expanduser().resolve()
    dst_root = Path(dest_dir).expanduser().resolve()

    unchanged_count = 0
    updated_count = 0
    hardlinked_count = 0
    pruned_count = 0
    excluded_dirs_skipped: list[str] = []
    seen_rel_files: set[str] = set()
    visited_src_dirs: set[tuple[int, int]] = set()

    if not dry_run:
        dst_root.mkdir(parents=True, exist_ok=True)

    for dirpath, dirnames, filenames in os.walk(src_root, topdown=True, followlinks=False):
        dir_p = Path(dirpath)
        try:
            dir_stat = os.lstat(dir_p)
            if dir_stat.st_ino:
                dir_key = (int(dir_stat.st_dev), int(dir_stat.st_ino))
                if dir_key in visited_src_dirs:
                    dirnames[:] = []
                    continue
                visited_src_dirs.add(dir_key)
        except OSError:
            dirnames[:] = []
            continue
        rel_dir = dir_p.relative_to(src_root)
        kept_dirs: list[str] = []
        for dname in dirnames:
            if _is_staging_or_excluded_dir(dname, excluded_dirs) or _is_symlink_or_junction(dir_p / dname):
                excluded_rel = (rel_dir / dname).as_posix() if str(rel_dir) != "." else dname
                excluded_dirs_skipped.append(excluded_rel)
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            if fname.startswith("~"):
                continue
            src_file = dir_p / fname
            rel_file = src_file.relative_to(src_root)
            if is_excluded_plugin_relpath(rel_file, excluded_dirs=excluded_dirs):
                continue
            rel_posix = rel_file.as_posix()
            seen_rel_files.add(rel_posix)
            dst_file = dst_root / rel_file

            try:
                src_stat = src_file.stat()
            except OSError:
                continue

            if dst_file.is_file():
                try:
                    dst_stat = dst_file.stat()
                except OSError:
                    dst_stat = None
                if dst_stat is not None and dst_stat.st_size == src_stat.st_size:
                    if dst_stat.st_mtime_ns == src_stat.st_mtime_ns:
                        unchanged_count += 1
                        continue
                    src_sha = compute_file_sha256(src_file)
                    dst_sha = compute_file_sha256(dst_file)
                    if src_sha and src_sha == dst_sha:
                        unchanged_count += 1
                        continue

            if dry_run:
                updated_count += 1
                continue

            did_update, did_hardlink = _install_file_incremental(
                src_file,
                dst_file,
                use_hardlinks=use_hardlinks,
            )
            if did_update:
                updated_count += 1
            if did_hardlink:
                hardlinked_count += 1

    skill_prune = prune_stale_skill_dirs(src_root, dst_root, dry_run=dry_run)
    pruned_count += len(skill_prune["pruned_skill_dirs"])

    if dst_root.is_dir():
        dirs_to_check: list[Path] = []
        visited_dst_dirs: set[tuple[int, int]] = set()
        for dirpath, dirnames, filenames in os.walk(dst_root, topdown=True, followlinks=False):
            dir_p = Path(dirpath)
            try:
                dir_stat = os.lstat(dir_p)
                if dir_stat.st_ino:
                    dir_key = (int(dir_stat.st_dev), int(dir_stat.st_ino))
                    if dir_key in visited_dst_dirs:
                        dirnames[:] = []
                        continue
                    visited_dst_dirs.add(dir_key)
            except OSError:
                dirnames[:] = []
                continue
            dirnames[:] = [
                d
                for d in dirnames
                if not _is_staging_or_excluded_dir(d, excluded_dirs)
                and not _is_symlink_or_junction(dir_p / d)
            ]
            rel_dir = dir_p.relative_to(dst_root)
            if is_excluded_plugin_relpath(rel_dir, excluded_dirs=excluded_dirs):
                dirnames[:] = []
                continue
            if dir_p != dst_root:
                dirs_to_check.append(dir_p)
            for fname in filenames:
                if fname == PLUGIN_RECEIPT_NAME and str(rel_dir) == ".":
                    continue
                dst_file = dir_p / fname
                rel_posix = dst_file.relative_to(dst_root).as_posix()
                if rel_posix not in seen_rel_files:
                    pruned_count += 1
                    if not dry_run:
                        try:
                            dst_file.unlink(missing_ok=True)
                        except OSError:
                            pass
        for dir_p in sorted(dirs_to_check, key=lambda p: len(p.parts), reverse=True):
            try:
                is_junc_fn = getattr(dir_p, "is_junction", None)
                if dir_p.is_symlink() or (callable(is_junc_fn) and is_junc_fn()):
                    continue
                if not any(dir_p.iterdir()):
                    pruned_count += 1
                    if not dry_run:
                        dir_p.rmdir()
            except OSError:
                pass

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "ok": True,
        "source": str(src_root),
        "destination": str(dst_root),
        "unchanged_count": unchanged_count,
        "updated_count": updated_count,
        "hardlinked_count": hardlinked_count,
        "pruned_count": pruned_count,
        "pruned_skill_dirs": skill_prune["pruned_skill_dirs"],
        "skill_prune": skill_prune,
        "excluded_dirs_skipped": sorted(excluded_dirs_skipped),
        "elapsed_ms": elapsed_ms,
    }


def run_fast_post_upgrade_canary(
    *,
    repo_root: Path,
    plugins_dir: Path,
    python_exe: str | None = None,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Run a single consolidated out-of-CWD Python probe plus plugin manifest check."""
    _ = repo_root
    started = time.perf_counter()
    exe = str(python_exe).strip() if python_exe else sys.executable
    probe = probe_python_site_packages_version(exe, timeout=timeout_s)
    plugin_json_version = read_plugin_json_version(Path(plugins_dir) / "fractalpus")
    canary_ms = round((time.perf_counter() - started) * 1000.0, 2)
    ok = bool(probe.get("ok"))
    error = str(probe.get("error") or "").strip()
    return {
        "ok": ok,
        "version": str(probe.get("version") or "").strip(),
        "plugin_json_version": plugin_json_version,
        "canary_ms": canary_ms,
        "subprocess_count": 1,
        "error": "" if ok else error,
    }


def _is_retryable_rmtree_error(exc: OSError) -> bool:
    """Return True when ``exc`` is a transient Windows/POSIX file-lock or permission error."""
    if isinstance(exc, PermissionError):
        return True
    if getattr(exc, "winerror", None) in (5, 32):
        return True
    return getattr(exc, "errno", None) in (errno.EACCES, errno.EBUSY)


def _chmod_and_retry(func: Callable[..., Any], target_path: str) -> None:
    """Clear read-only attributes on ``target_path`` and retry ``func``."""
    try:
        os.chmod(target_path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    func(target_path)


def _call_rmtree(rmtree_fn: Callable[..., Any], target: Path) -> None:
    """Invoke ``rmtree_fn`` with ``onexc``/``onerror`` read-only handling when supported."""
    kwargs: dict[str, Any] = {}
    try:
        params = inspect.signature(rmtree_fn).parameters
    except (TypeError, ValueError):
        params = {}
    if "onexc" in params:
        kwargs["onexc"] = lambda func, p, _exc: _chmod_and_retry(func, p)
    elif "onerror" in params:
        kwargs["onerror"] = lambda func, p, _exc_info: _chmod_and_retry(func, p)
    rmtree_fn(target, **kwargs)


def resilient_rmtree(
    path: Path | str,
    *,
    max_attempts: int = 5,
    base_delay_s: float = 0.1,
    sleep_fn: Callable[[float], Any] = time.sleep,
    rmtree_fn: Callable[..., Any] = shutil.rmtree,
) -> dict[str, Any]:
    """Remove a directory tree with read-only handling and bounded exponential backoff.

    Never raises on ``OSError``; returns a structured result dict and logs a warning
    if the directory cannot be removed.
    """
    target = Path(path)
    total_attempts = max(1, int(max_attempts))
    last_exc: OSError | None = None
    attempts_made = 0

    for attempt in range(total_attempts):
        attempts_made = attempt + 1
        if not target.exists():
            return {
                "ok": True,
                "path": str(path),
                "attempts": attempts_made,
                "warning": None,
            }
        try:
            _call_rmtree(rmtree_fn, target)
            return {
                "ok": True,
                "path": str(path),
                "attempts": attempts_made,
                "warning": None,
            }
        except FileNotFoundError:
            return {
                "ok": True,
                "path": str(path),
                "attempts": attempts_made,
                "warning": None,
            }
        except OSError as exc:
            last_exc = exc
            if _is_retryable_rmtree_error(exc) and attempt < total_attempts - 1:
                sleep_fn(base_delay_s * (2**attempt))
                continue
            break

    warning: dict[str, Any] = {
        "path": str(path),
        "attempts": attempts_made,
        "error": f"{type(last_exc).__name__}: {last_exc}" if last_exc is not None else "unknown error",
        "winerror": getattr(last_exc, "winerror", None),
        "errno": getattr(last_exc, "errno", None),
    }
    _LOGGER.warning(
        "resilient_rmtree failed after %d attempt(s) for %s (winerror=%s, errno=%s): %s",
        attempts_made,
        warning["path"],
        warning["winerror"],
        warning["errno"],
        warning["error"],
    )
    return {
        "ok": False,
        "path": str(path),
        "attempts": attempts_made,
        "warning": warning,
    }


@contextlib.contextmanager
def resilient_temp_dir(
    *,
    prefix: str = "fractalpus-mg15-whl-",
    max_attempts: int = 5,
    base_delay_s: float = 0.1,
    sleep_fn: Callable[[float], Any] = time.sleep,
    rmtree_fn: Callable[..., Any] = shutil.rmtree,
    on_cleanup_warning: Callable[[dict[str, Any]], Any] | None = None,
) -> Iterator[str]:
    """Create a temporary directory and clean it up resiliently without raising on failure."""
    temp_dir = tempfile.mkdtemp(prefix=prefix)
    try:
        yield temp_dir
    finally:
        cleanup_res = resilient_rmtree(
            temp_dir,
            max_attempts=max_attempts,
            base_delay_s=base_delay_s,
            sleep_fn=sleep_fn,
            rmtree_fn=rmtree_fn,
        )
        if not cleanup_res["ok"] and on_cleanup_warning is not None:
            on_cleanup_warning(cleanup_res["warning"])


def sync_ops_lockfile(
    repo_root: Path | str,
    *,
    installed_version: str,
    commit_sha: str = "",
) -> dict[str, Any]:
    """Update ``.ops/fractalpus.lock.json`` when present so doctor parity stays green."""
    root = Path(repo_root).expanduser().resolve()
    lock_path = root / ".ops" / "fractalpus.lock.json"
    if not lock_path.is_file():
        return {
            "ok": True,
            "updated": False,
            "reason": "lockfile_not_present",
            "path": str(lock_path),
        }
    norm_ver = str(installed_version or "").strip().lstrip("vV")
    if not norm_ver or norm_ver == "0.0.0":
        fallback = _resolve_installed_fractalpus_version()
        if fallback and fallback != "0.0.0":
            norm_ver = fallback
    if not norm_ver or norm_ver == "0.0.0":
        return {
            "ok": False,
            "updated": False,
            "reason": "empty_or_unknown_installed_version",
            "path": str(lock_path),
        }
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        raw = {}
    data: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    prev_ver = str(data.get("installed_version") or "").strip().lstrip("v")
    if prev_ver and prev_ver != norm_ver:
        data["previous_version"] = prev_ver
    data.setdefault("schema_version", "1.0")
    data["installed_version"] = norm_ver
    for legacy_key in ("version", "plugin_version", "fractalpus_version"):
        if legacy_key in data:
            data[legacy_key] = norm_ver
    data["ref"] = f"v{norm_ver}"
    if commit_sha:
        data["commit_sha"] = str(commit_sha).strip()
    data["updated_utc"] = (
        datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    try:
        atomic_write_json(lock_path, data, indent=2, sort_keys=False)
    except OSError as exc:
        return {
            "ok": False,
            "updated": False,
            "path": str(lock_path),
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "ok": True,
        "updated": True,
        "path": str(lock_path),
        "installed_version": norm_ver,
        "commit_sha": str(data.get("commit_sha") or ""),
    }


def default_user_local_bin_native_path(*, home_dir: Path | None = None) -> Path:
    """Return ``~/.local/bin/fractalpus-native(.exe)`` (or under ``home_dir``)."""
    base = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    return base / ".local" / "bin" / bin_name


def _cleanup_stale_old_binaries(directory: Path, binary_name: str) -> list[str]:
    """Best-effort removal of stale ``<binary_name>.old.*`` rename-aside files."""
    removed: list[str] = []
    if not directory.is_dir():
        return removed
    pattern = f"{binary_name}.old.*"
    for stale in directory.glob(pattern):
        try:
            stale.unlink(missing_ok=True)
            removed.append(str(stale))
        except OSError:
            continue
    return removed


def replace_binary_with_rename_aside(
    src: Path,
    dest: Path,
    *,
    make_executable: bool = True,
) -> dict[str, Any]:
    """Replace ``dest`` with ``src``, using Windows rename-aside on ``WinError 5``/``32``.

    Sequence on Windows when direct replace is blocked by active hook traffic:
    ``target -> target.old.<pid>``, ``stage -> target``, plus best-effort cleanup
    of stale ``*.old.*`` files.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    cleaned = _cleanup_stale_old_binaries(dest.parent, dest.name)
    stage = dest.parent / f"{dest.name}.stage.{os.getpid()}"
    backup_aside: Path | None = None
    try:
        _atomic_copy_file(src, stage, make_executable=make_executable)
        try:
            atomic_replace_with_retry(stage, dest)
            return {
                "ok": True,
                "method": "atomic_replace",
                "backup_aside": "",
                "cleaned_stale": cleaned,
            }
        except OSError as exc:
            is_lock = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
            if not is_lock or not dest.exists():
                raise
            candidate = dest.with_name(f"{dest.name}.old.{os.getpid()}")
            counter = 1
            while candidate.exists():
                candidate = dest.with_name(f"{dest.name}.old.{os.getpid()}.{counter}")
                counter += 1
            atomic_replace_with_retry(dest, candidate)
            backup_aside = candidate
            atomic_replace_with_retry(stage, dest)
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass
            return {
                "ok": True,
                "method": "rename_aside",
                "backup_aside": str(candidate),
                "cleaned_stale": cleaned,
            }
    finally:
        if stage.exists():
            try:
                stage.unlink(missing_ok=True)
            except OSError:
                pass
    return {
        "ok": False,
        "method": "failed",
        "backup_aside": str(backup_aside or ""),
        "cleaned_stale": cleaned,
    }


def sync_windows_native_sha256sums(
    sums_path: Path,
    sha256: str,
    *,
    binary_name: str = "fractalpus-native.exe",
) -> bool:
    """Write/refresh ``SHA256SUMS.txt`` with Windows alias entries kept in sync.

    On Windows (or for ``.exe`` binaries), writes both
    ``<sha256>  fractalpus-native.exe`` and
    ``<sha256>  fractalpus-native-windows-x86_64.exe``.
    """
    digest = str(sha256 or "").strip().lower()
    if not digest:
        return False
    sums_path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[str] = []
    if sums_path.is_file():
        existing_lines = sums_path.read_text(encoding="utf-8", errors="replace").splitlines()

    is_windows_bin = os.name == "nt" or binary_name.lower().endswith(".exe")
    if is_windows_bin:
        desired_names = [binary_name]
        if binary_name.lower() == "fractalpus-native.exe":
            desired_names.append("fractalpus-native-windows-x86_64.exe")
        elif binary_name.lower() == "fractalpus-native-windows-x86_64.exe":
            desired_names.insert(0, "fractalpus-native.exe")
    else:
        desired_names = [binary_name]

    updated_lines: list[str] = []
    seen_names: set[str] = set()
    desired_lower = {name.lower() for name in desired_names}
    for line in existing_lines:
        stripped = line.lstrip()
        parts = line.split()
        entry_name = parts[1].lstrip("*") if (not stripped.startswith("#") and len(parts) >= 2) else ""
        if entry_name and (
            entry_name.lower() in desired_lower
            or (not is_windows_bin and entry_name.startswith("fractalpus-native"))
        ):
            canonical = next((n for n in desired_names if n.lower() == entry_name.lower()), desired_names[0])
            if canonical.lower() not in seen_names:
                updated_lines.append(f"{digest}  {canonical}")
                seen_names.add(canonical.lower())
            continue
        updated_lines.append(line)
    for name in desired_names:
        if name.lower() not in seen_names:
            updated_lines.append(f"{digest}  {name}")
            seen_names.add(name.lower())
    _atomic_write_bytes(sums_path, ("\n".join(updated_lines) + "\n").encode("utf-8"))
    try:
        from fractalpus.native_cutover.manifest import (
            UNIFIED_BINARY_TARGET,
            atomic_cocommit_slot_manifests,
            resolve_host_platform,
        )

        platform_name = "windows-x86_64" if is_windows_bin else resolve_host_platform()
        atomic_cocommit_slot_manifests(
            sums_path.parent,
            target=UNIFIED_BINARY_TARGET,
            platform_name=platform_name,
            sha256=digest,
            include_prefixed_sums=True,
            include_main_sums=True,
            binary_path=sums_path.parent / binary_name,
        )
    except (OSError, ValueError, RuntimeError):
        # Keep backward-compatible SHA256SUMS.txt update even if manifest co-commit fails.
        pass
    return True


def sync_native_binary_to_local_bin(
    source_binary: Path | str | None,
    *,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Atomically copy ``source_binary`` into ``~/.local/bin`` and update ``SHA256SUMS.txt``.

    Never raises; returns ``ok=False`` with a descriptive ``error`` on missing,
    empty, non-file, or failed copies.
    """
    dest = default_user_local_bin_native_path(home_dir=home_dir)
    raw = str(source_binary or "").strip() if source_binary is not None else ""
    if not raw:
        return {
            "ok": False,
            "source": "",
            "destination": str(dest),
            "sha256": "",
            "error": "source binary path is empty",
        }

    src = Path(raw).expanduser()
    try:
        if not src.exists():
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": "",
                "error": f"source binary does not exist: {src}",
            }
        if not src.is_file():
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": "",
                "error": f"source binary is not a regular file: {src}",
            }
        if src.stat().st_size == 0:
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": "",
                "error": f"source binary is empty: {src}",
            }

        sha = compute_file_sha256(src)
        if not sha:
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": "",
                "error": f"failed to compute SHA-256 for source binary: {src}",
            }

        same_file = False
        try:
            same_file = dest.is_file() and src.resolve() == dest.resolve()
        except OSError:
            same_file = False

        if not same_file:
            replace_binary_with_rename_aside(src, dest, make_executable=True)

        dest_sha = compute_file_sha256(dest)
        if dest_sha != sha:
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": dest_sha,
                "error": f"SHA-256 mismatch after copy: expected {sha}, got {dest_sha or 'empty'}",
            }

        sums_path = dest.parent / "SHA256SUMS.txt"
        sync_windows_native_sha256sums(sums_path, sha, binary_name=dest.name)
        try:
            path_parity = sync_native_binary_path_parity(dest)
        except Exception as exc:  # noqa: BLE001
            path_parity = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        return {
            "ok": True,
            "source": str(src),
            "destination": str(dest),
            "sha256": sha,
            "error": "",
            "path_parity": path_parity,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "source": str(src),
            "destination": str(dest),
            "sha256": "",
            "error": f"{type(exc).__name__}: {exc}",
        }


def find_fresh_native_binary(repo_root: Path) -> Path | None:
    """Return the freshest existing ``fractalpus-native(.exe)`` candidate, or ``None``."""
    root = Path(repo_root).expanduser()
    bin_name = _native_binary_name()
    candidates: list[Path] = [
        root / ".ops" / "native" / bin_name,
        root / "fractalpus-native" / "cli" / "target" / "release" / bin_name,
        root / "fractalpus-native" / "target" / "release" / bin_name,
    ]
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            candidates.append(Path(local_app) / "fractalpus" / "bin" / bin_name)
    candidates.append(default_user_local_bin_native_path())

    freshest_path: Path | None = None
    freshest_mtime_ns = -1
    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            mtime_ns = cand.stat().st_mtime_ns
        except OSError:
            continue
        if mtime_ns > freshest_mtime_ns:
            freshest_mtime_ns = mtime_ns
            freshest_path = cand
    return freshest_path


def _commit_shas_match(a: str, b: str) -> bool:
    """Return True when two non-empty hex commit SHAs match (exact or prefix)."""
    left = str(a or "").strip().lower()
    right = str(b or "").strip().lower()
    if not left or not right:
        return False
    return left == right or left.startswith(right) or right.startswith(left)


def _read_interpreter_wheel_commit_sha(probe_res: dict[str, Any]) -> str:
    """Extract the installed wheel commit SHA from a probe result or sidecar metadata."""
    if not isinstance(probe_res, dict):
        return ""
    direct = str(
        probe_res.get("commit_sha") or probe_res.get("installed_commit_sha") or ""
    ).strip()
    if direct:
        return direct
    raw_loc = str(probe_res.get("package_location") or "").strip()
    if not raw_loc:
        return ""
    loc_path = Path(raw_loc)
    meta_dir = loc_path if loc_path.is_dir() else loc_path.parent
    meta_path = meta_dir / _WHEEL_INSTALL_META_FILENAME
    if not meta_path.is_file():
        return ""
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("commit_sha") or "").strip()


def _evaluate_site_packages_freshness(
    python_site_packages: dict[str, dict[str, Any]],
    *,
    norm_target: str,
    target_sha: str,
    repo_dirty: bool = False,
    require_commit_sha: bool = True,
) -> tuple[list[str], dict[str, str]]:
    """Return ``(stale_interpreters, stale_reasons)`` for probed site-packages."""
    stale_interpreters: list[str] = []
    stale_reasons: dict[str, str] = {}
    norm_expected = str(norm_target or "").strip().lstrip("v")
    expected_sha = str(target_sha or "").strip()

    for interp, res in python_site_packages.items():
        probe = res if isinstance(res, dict) else {}
        reason = ""
        if not probe.get("ok"):
            err = str(probe.get("error") or "probe_failed").strip()
            reason = f"probe_not_ok: {err}"
        elif probe.get("is_site_packages") is False:
            loc = str(probe.get("package_location") or "").strip()
            reason = f"not_site_packages ({loc})" if loc else "not_site_packages"
        else:
            installed_ver = str(probe.get("version") or "").strip().lstrip("v")
            if norm_expected and installed_ver != norm_expected:
                reason = (
                    f"version_mismatch (installed={installed_ver or 'none'}, "
                    f"expected={norm_expected})"
                )
            elif repo_dirty:
                reason = "repo_dirty"
            elif expected_sha and require_commit_sha:
                installed_sha = _read_interpreter_wheel_commit_sha(probe)
                if not _commit_shas_match(installed_sha, expected_sha):
                    reason = (
                        f"commit_sha_mismatch (installed={installed_sha or 'none'}, "
                        f"expected={expected_sha})"
                    )
        if reason:
            stale_interpreters.append(interp)
            stale_reasons[interp] = reason

    return (stale_interpreters, stale_reasons)


def _read_latest_recycled_mcp_pids(repo_root: Path) -> list[int]:
    """Read ``mcp_recycled_pids`` from the latest valid host upgrade receipt row."""
    receipt_file = repo_root / _RECEIPT_REL_PATH
    if not receipt_file.is_file():
        return []
    lines = _read_tail_lines(receipt_file)
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        raw_pids = row.get("mcp_recycled_pids")
        if not isinstance(raw_pids, list):
            return []
        pids: list[int] = []
        for item in raw_pids:
            if isinstance(item, bool):
                continue
            try:
                pids.append(int(item))
            except (TypeError, ValueError):
                continue
        return pids
    return []


def run_local_main_with_full_sync(
    args: argparse.Namespace,
    *,
    upgrade_runner: Callable[[argparse.Namespace], int] | None = None,
    repo_root: Path | None = None,
    plugins_dir: Path | None = None,
    home_dir: Path | None = None,
    python_prober: Callable[[str | Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run resilient shadow eviction, local-main upgrade, full sync, and receipt writes."""
    dry_run = bool(getattr(args, "dry_run", False))
    _global_lock_stack = contextlib.ExitStack()
    if not dry_run:
        _global_lock_stack.enter_context(user_global_upgrade_lock())
    try:
        return _run_local_main_with_full_sync_inner(
            args,
            upgrade_runner=upgrade_runner,
            repo_root=repo_root,
            plugins_dir=plugins_dir,
            home_dir=home_dir,
            python_prober=python_prober,
        )
    finally:
        _global_lock_stack.close()


def _run_local_main_with_full_sync_inner(
    args: argparse.Namespace,
    *,
    upgrade_runner: Callable[[argparse.Namespace], int] | None = None,
    repo_root: Path | None = None,
    plugins_dir: Path | None = None,
    home_dir: Path | None = None,
    python_prober: Callable[[str | Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Inner implementation of ``run_local_main_with_full_sync`` under the global upgrade lock."""
    raw_repo = (
        repo_root
        if repo_root is not None
        else (getattr(args, "repo_root", None) or getattr(args, "repo", None))
    )
    root = Path(raw_repo).expanduser().resolve() if raw_repo else Path.cwd().resolve()

    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()
    raw_plugins = plugins_dir if plugins_dir is not None else getattr(args, "plugins_dir", None)
    p_dir = (
        Path(raw_plugins).expanduser().resolve()
        if raw_plugins
        else (home / ".gemini" / "config" / "plugins")
    )
    runner_args = argparse.Namespace(**vars(args))
    runner_args.plugins_dir = str(p_dir)
    dry_run = bool(getattr(args, "dry_run", False))

    total_start = time.perf_counter()

    def _ms_since(start: float) -> float:
        return max(0.0, round((time.perf_counter() - start) * 1000.0, 2))

    stage_timings_raw: dict[str, float] = {
        "download_ms": 0.0,
        "wheel_install_ms": 0.0,
        "plugin_sync_ms": 0.0,
        "canary_ms": 0.0,
    }
    stage_timings_ms: dict[str, float] = {
        "shadow_eviction_ms": 0.0,
        "plugin_sync_ms": 0.0,
        "skill_prune_ms": 0.0,
        "git_metadata_ms": 0.0,
        "python_probe_ms": 0.0,
        "wheel_install_ms": 0.0,
        "native_sync_ms": 0.0,
        "canary_ms": 0.0,
        "receipt_write_ms": 0.0,
        "lockfile_sync_ms": 0.0,
        "total_ms": 0.0,
    }

    # Parse fast-skip flags early so Steps 3/4/6 can short-circuit immediately.
    force_deps = bool(getattr(args, "force_deps", False))
    skip_wheel = bool(getattr(args, "skip_wheel", False))
    skip_native = bool(getattr(args, "skip_native", False))

    # Step 1: Resilient shadow-plugin eviction (no mutation during dry-run).
    shadow_start = time.perf_counter()
    if dry_run:
        shadow_eviction: dict[str, Any] = {
            "ok": True,
            "degraded": False,
            "evicted": [],
            "deferred": [],
            "skipped": "dry_run",
        }
    else:
        shadow_eviction = evict_shadow_plugin_dirs_resilient(p_dir)
        if not shadow_eviction.get("ok", True):
            err_msg = str(shadow_eviction.get("error") or "shadow eviction failed")
            return {
                "ok": False,
                "rc": 1,
                "exit_code": 1,
                "shadow_eviction": shadow_eviction,
                "failed_steps": [f"shadow_eviction: {err_msg}"],
                "error": err_msg,
                "receipt_paths": {},
            }
    stage_timings_ms["shadow_eviction_ms"] = _ms_since(shadow_start)

    # Step 2: Execute local-main upgrade runner under resilient shadow eviction.
    runner = upgrade_runner or run_local_self_upgrade_cli
    capture_json = bool(getattr(args, "json", False))
    upgrade_result: dict[str, Any] | None = None
    upgrade_output: str | None = None
    upgrade_ok = True
    plugin_sync_start = time.perf_counter()
    with resilient_shadow_eviction_context(p_dir) as evict_ctx:
        try:
            if capture_json:
                stdout_buf = io.StringIO()
                with contextlib.redirect_stdout(stdout_buf):
                    rc = int(runner(runner_args))
                captured = stdout_buf.getvalue().strip()
                if captured:
                    try:
                        parsed = json.loads(captured)
                    except (json.JSONDecodeError, ValueError):
                        upgrade_output = captured
                    else:
                        if isinstance(parsed, dict):
                            upgrade_result = parsed
                            upgrade_ok = bool(parsed.get("ok", True))
                        else:
                            upgrade_output = captured
            else:
                rc = int(runner(runner_args))
        except RuntimeError as exc:
            failed_call = next(
                (
                    c
                    for c in (evict_ctx.get("calls") or [])
                    if isinstance(c, dict) and not c.get("ok", True)
                ),
                None,
            )
            if failed_call is not None:
                err_msg = str(exc) or "shadow_eviction_failed"
                return {
                    "ok": False,
                    "rc": 1,
                    "exit_code": 1,
                    "shadow_eviction": failed_call,
                    "failed_steps": [f"shadow_eviction: {err_msg}"],
                    "error": err_msg,
                    "receipt_paths": {},
                }
            raise

    plugin_sync_elapsed = _ms_since(plugin_sync_start)
    stage_timings_raw["plugin_sync_ms"] = plugin_sync_elapsed
    stage_timings_ms["plugin_sync_ms"] = plugin_sync_elapsed

    if rc != 0:
        upgrade_ok = False

    upgrade_deferred = isinstance(upgrade_result, dict) and bool(
        upgrade_result.get("deferred")
    )
    deferred_reason = (
        str(upgrade_result.get("reason") or "active_shifts_running")
        if upgrade_deferred
        else ""
    )

    skill_prune_start = time.perf_counter()
    if rc == 0 and upgrade_ok and not upgrade_deferred:
        skill_prune = prune_stale_skill_dirs(root, p_dir / "fractalpus", dry_run=dry_run)
    else:
        skill_prune_skip = (
            "deferred_active_shifts"
            if upgrade_deferred
            else "upgrade_failed"
        )
        skill_prune = {
            "ok": True,
            "pruned_skill_dirs": [],
            "kept_skill_dirs": [],
            "dry_run": bool(dry_run),
            "warnings": [],
            "skipped": skill_prune_skip,
        }
    stage_timings_ms["skill_prune_ms"] = _ms_since(skill_prune_start)

    extra_calls = evict_ctx.get("calls") or []
    for call_res in extra_calls:
        if isinstance(call_res, dict) and not call_res.get("ok", True):
            shadow_eviction["ok"] = False
            shadow_eviction["degraded"] = True
            if not shadow_eviction.get("error"):
                shadow_eviction["error"] = str(
                    call_res.get("error") or "shadow eviction failed"
                )

    extra_deferred = evict_ctx.get("deferred") or []
    if extra_deferred:
        existing_deferred = list(shadow_eviction.get("deferred") or [])
        existing_keys = {
            (
                str(item.get("source") or ""),
                str(item.get("name") or ""),
                str(item.get("reason") or ""),
            )
            for item in existing_deferred
            if isinstance(item, dict)
        }
        for item in extra_deferred:
            key = (
                (
                    str(item.get("source") or ""),
                    str(item.get("name") or ""),
                    str(item.get("reason") or ""),
                )
                if isinstance(item, dict)
                else (str(item), "", "")
            )
            if key not in existing_keys:
                existing_deferred.append(item)
                existing_keys.add(key)
        shadow_eviction["deferred"] = existing_deferred
        shadow_eviction["degraded"] = True

    # Step 3: Resolve target version, HEAD commit SHA, and dirty status.
    def _run_git_bounded(*git_args: str, timeout: float = 10.0) -> Any:
        try:
            return _run_git(root, *git_args, timeout=timeout, retries=0)
        except TypeError:
            try:
                return _run_git(root, *git_args, timeout=timeout)
            except TypeError:
                return _run_git(root, *git_args)

    git_meta_start = time.perf_counter()
    target_version = _read_repo_version(root)
    target_sha = ""
    try:
        sha_proc = _run_git_bounded("rev-parse", "HEAD", timeout=10.0)
        if sha_proc.returncode == 0:
            target_sha = (sha_proc.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        target_sha = ""
    is_source_checkout = is_fractalpus_source_checkout(root)
    repo_dirty = False
    if target_sha and is_source_checkout:
        try:
            status_proc = _run_git_bounded("status", "--porcelain", timeout=10.0)
            if status_proc.returncode == 0 and bool((status_proc.stdout or "").strip()):
                repo_dirty = True
        except (OSError, subprocess.TimeoutExpired):
            repo_dirty = False
    stage_timings_ms["git_metadata_ms"] = _ms_since(git_meta_start)

    # Step 4: Probe all local Pythons strictly out-of-CWD (skipped when skip_wheel=True and no custom prober).
    canary_start = time.perf_counter()
    if skip_wheel and python_prober is None:
        python_site_packages: dict[str, dict[str, Any]] = {}
        python_probe_ms = 0.0
    else:
        python_site_packages = probe_all_local_pythons(repo_root=root, prober=python_prober)
        python_probe_ms = _ms_since(canary_start)
    stage_timings_raw["canary_ms"] = python_probe_ms
    stage_timings_ms["python_probe_ms"] = python_probe_ms
    stage_timings_ms["canary_ms"] = python_probe_ms

    # Step 5: Ensure wheel is installed across all missing/stale discovered Pythons (real runs only).
    norm_target = target_version.lstrip("v")
    use_no_deps, dep_lock_hash = should_use_no_deps_wheel_install(root, force_deps=force_deps)
    wheel_sync: dict[str, Any] = {
        "attempted": False,
        "ok": True,
        "stale_interpreters": [],
        "results": [],
        "error": "",
        "no_deps_fast_path": use_no_deps,
        "dependency_lock_hash": dep_lock_hash,
    }
    if skip_wheel:
        wheel_sync["skipped"] = "skip_wheel"
        if python_prober is None:
            wheel_sync["python_probe_skipped"] = "skip_wheel"
    elif rc == 0 and not dry_run and not upgrade_deferred and python_prober is None:
        if not python_site_packages:
            discovered = discover_local_python_interpreters(repo_root=root)
            stale_interpreters = list(discovered)
            stale_reasons = {interp: "not_probed" for interp in stale_interpreters}
        else:
            stale_interpreters, stale_reasons = _evaluate_site_packages_freshness(
                python_site_packages,
                norm_target=norm_target,
                target_sha=target_sha,
                repo_dirty=repo_dirty,
                require_commit_sha=bool(target_sha),
            )
        wheel_sync["stale_interpreters"] = stale_interpreters
        wheel_sync["stale_reasons"] = stale_reasons
        if stale_interpreters:
            wheel_sync["attempted"] = True
            wheel_install_start = time.perf_counter()
            try:
                cached_wheel = None
                if target_sha and not repo_dirty:
                    cache_kwargs: dict[str, Any] = {
                        "merge_commit_sha": target_sha,
                        "version": target_version,
                    }
                    try:
                        if "dirty" in inspect.signature(_read_cached_wheel_info).parameters:
                            cache_kwargs["dirty"] = repo_dirty
                    except (TypeError, ValueError):
                        pass
                    cached_wheel = _read_cached_wheel_info(root, **cache_kwargs)
                install_kwargs: dict[str, Any] = {"expected_version": target_version}
                try:
                    install_params = inspect.signature(
                        install_wheel_across_interpreters
                    ).parameters
                    if "no_deps" in install_params:
                        install_kwargs["no_deps"] = use_no_deps
                    if "expected_commit_sha" in install_params:
                        install_kwargs["expected_commit_sha"] = target_sha
                except (TypeError, ValueError):
                    pass
                if cached_wheel is not None:
                    install_results = install_wheel_across_interpreters(
                        cached_wheel["wheel_path"],
                        stale_interpreters,
                        **install_kwargs,
                    )
                    wheel_info = cached_wheel
                else:
                    all_interpreters = discover_local_python_interpreters(repo_root=root)
                    build_exe = all_interpreters[0] if all_interpreters else stale_interpreters[0]

                    def _record_cleanup_warning(warning: dict[str, Any]) -> None:
                        wheel_sync["cleanup_warning"] = warning

                    with resilient_temp_dir(
                        prefix="fractalpus-mg15-whl-",
                        on_cleanup_warning=_record_cleanup_warning,
                    ) as wheel_dir:
                        wheel_info = build_wheel_once(root, wheel_dir, python_exe=build_exe)
                        install_results = install_wheel_across_interpreters(
                            wheel_info["wheel_path"],
                            stale_interpreters,
                            **install_kwargs,
                        )
                wheel_sync["results"] = install_results
                wheel_sync["ok"] = all(bool(r.get("ok")) for r in install_results)
                if wheel_sync["ok"] and dep_lock_hash:
                    try:
                        record_dependency_lock_hash(root, dep_lock_hash)
                    except OSError:
                        pass
                if not wheel_sync["ok"]:
                    failed_parts: list[str] = []
                    for item in install_results:
                        if isinstance(item, dict) and not item.get("ok"):
                            interp = str(
                                item.get("python") or item.get("interpreter") or "python"
                            ).strip()
                            err = str(
                                item.get("error")
                                or item.get("stderr")
                                or item.get("reason")
                                or "install failed"
                            ).strip()
                            failed_parts.append(f"{interp}: {err}")
                    wheel_sync["error"] = "; ".join(failed_parts) or "wheel install failed"
                wheel_sync["wheel_name"] = wheel_info.get("wheel_name", "")
                wheel_sync["wheel_sha256"] = wheel_info.get("wheel_sha256", "")
                canary_start = time.perf_counter()
                python_site_packages = probe_all_local_pythons(repo_root=root, prober=None)
                stage_timings_raw["canary_ms"] = round(
                    stage_timings_raw["canary_ms"] + (time.perf_counter() - canary_start) * 1000.0,
                    2,
                )
            except Exception as exc:  # noqa: BLE001
                wheel_sync["ok"] = False
                wheel_sync["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                wheel_elapsed = _ms_since(wheel_install_start)
                stage_timings_raw["wheel_install_ms"] = wheel_elapsed
                stage_timings_ms["wheel_install_ms"] = wheel_elapsed
        # Fail-closed post-install verification.
        if wheel_sync["ok"]:
            if not python_site_packages:
                wheel_sync["ok"] = False
                wheel_sync["error"] = (
                    "post-install verification failed: no local Python interpreters probed"
                )
            else:
                post_stale, post_reasons = _evaluate_site_packages_freshness(
                    python_site_packages,
                    norm_target=norm_target,
                    target_sha=target_sha,
                    repo_dirty=False,
                    require_commit_sha=bool(target_sha),
                )
                if post_stale:
                    wheel_sync["ok"] = False
                    wheel_sync["post_stale_interpreters"] = post_stale
                    wheel_sync["post_stale_reasons"] = post_reasons
                    wheel_sync["error"] = "post-install verification failed: " + "; ".join(
                        f"{interp}: {post_reasons[interp]}" for interp in post_stale
                    )
    elif dry_run:
        wheel_sync["skipped"] = "dry_run"
    elif upgrade_deferred:
        wheel_sync["skipped"] = "deferred_active_shifts"
    elif rc != 0:
        wheel_sync["skipped"] = "upgrade_failed"
    elif python_prober is not None:
        wheel_sync["skipped"] = "custom_prober"
        has_commit_signal = any(
            isinstance(res, dict)
            and any(
                res.get(k) for k in ("package_location", "commit_sha", "installed_commit_sha")
            )
            for res in python_site_packages.values()
        )
        prober_stale, prober_reasons = _evaluate_site_packages_freshness(
            python_site_packages,
            norm_target=norm_target,
            target_sha=target_sha,
            repo_dirty=False,
            require_commit_sha=bool(target_sha and has_commit_signal),
        )
        wheel_sync["stale_interpreters"] = prober_stale
        wheel_sync["stale_reasons"] = prober_reasons
        if prober_stale:
            wheel_sync["ok"] = False
            wheel_sync["error"] = "stale site-packages detected: " + "; ".join(
                f"{interp}: {prober_reasons[interp]}" for interp in prober_stale
            )

    # Step 6: Sync freshest native binary to ~/.local/bin (or record skipped/not-found honestly).
    native_sync_start = time.perf_counter()
    dest_native = default_user_local_bin_native_path(home_dir=home)
    if skip_native:
        native_sync = {
            "ok": True,
            "source": "",
            "destination": str(dest_native),
            "sha256": "",
            "skipped": "skip_native",
            "error": "",
        }
    else:
        fresh_bin = find_fresh_native_binary(root)
        if (
            rc == 0
            and not dry_run
            and not upgrade_deferred
            and fresh_bin is not None
        ):
            native_sync = sync_native_binary_to_local_bin(fresh_bin, home_dir=home)
        elif dry_run or upgrade_deferred:
            skip_reason = "dry_run" if dry_run else "deferred_active_shifts"
            native_sync = {
                "ok": True,
                "source": str(fresh_bin) if fresh_bin is not None else "",
                "destination": str(dest_native),
                "sha256": compute_file_sha256(fresh_bin) if fresh_bin is not None else "",
                "skipped": skip_reason,
                "error": "",
            }
        elif fresh_bin is None:
            native_sync = {
                "ok": False,
                "source": "",
                "destination": str(dest_native),
                "sha256": "",
                "skipped": "not_found",
                "error": "no fresh native binary found",
            }
        else:
            native_sync = {
                "ok": True,
                "source": str(fresh_bin),
                "destination": str(dest_native),
                "sha256": compute_file_sha256(fresh_bin),
                "skipped": "upgrade_failed",
                "error": "",
            }
    stage_timings_ms["native_sync_ms"] = _ms_since(native_sync_start)

    # Step 7: Gather metadata and evaluate strict sync outcomes.
    wheel_ok = bool(wheel_sync.get("ok", True))
    native_skipped = native_sync.get("skipped") in (
        "dry_run",
        "skip_native",
        "deferred_active_shifts",
    )
    native_ok = bool(native_sync.get("ok", False)) or native_skipped
    if (native_sync.get("ok") and not native_sync.get("skipped")) or native_skipped:
        native_sha = str(native_sync.get("sha256") or "")
    else:
        native_sha = ""

    shadow_ok = bool(shadow_eviction.get("ok", True))
    overall_ok = (rc == 0) and upgrade_ok and wheel_ok and native_ok and shadow_ok

    plugin_json_version = read_plugin_json_version(p_dir / "fractalpus")
    recycled_mcp_pids = _read_latest_recycled_mcp_pids(root)

    # Step 8: Build and (only on live full success) persist both activation receipts.
    stage_timings_raw["total_ms"] = round((time.perf_counter() - total_start) * 1000.0, 2)
    stage_timings = normalize_stage_timings(stage_timings_raw)
    receipt = build_activation_receipt(
        activated_version=plugin_json_version if upgrade_deferred else target_version,
        activated_commit_sha="" if upgrade_deferred else target_sha,
        python_site_packages=python_site_packages,
        plugin_json_version=plugin_json_version,
        native_binary_sha256=native_sha,
        recycled_mcp_pids=recycled_mcp_pids,
        source="local_main",
        stage_timings=stage_timings,
    )
    if upgrade_deferred:
        receipt["deferred"] = True
        receipt["activated"] = False
        receipt["target_version"] = target_version
    receipt_paths: dict[str, Any] = {}
    write_errors: Any = None
    lockfile_sync: dict[str, Any] = {"ok": True, "updated": False, "reason": "skipped"}
    if not dry_run and overall_ok and not upgrade_deferred:
        receipt_write_start = time.perf_counter()
        receipt_paths = write_activation_receipts(receipt, repo_root=root, plugins_dir=p_dir)
        stage_timings_ms["receipt_write_ms"] = _ms_since(receipt_write_start)
        if receipt_paths.get("write_errors"):
            write_errors = receipt_paths["write_errors"]
            overall_ok = False
        lockfile_start = time.perf_counter()
        lockfile_sync = sync_ops_lockfile(
            root,
            installed_version=target_version,
            commit_sha=target_sha,
        )
        stage_timings_ms["lockfile_sync_ms"] = _ms_since(lockfile_start)
    elif upgrade_deferred:
        lockfile_sync = {
            "ok": True,
            "updated": False,
            "reason": "deferred_active_shifts",
        }

    stage_timings_ms["canary_ms"] = stage_timings["canary_ms"]
    stage_timings_ms["total_ms"] = _ms_since(total_start)

    failed_steps: list[str] = []
    if rc != 0:
        up_err = ""
        if isinstance(upgrade_result, dict):
            up_err = str(upgrade_result.get("error") or upgrade_result.get("reason") or "").strip()
        failed_steps.append(
            f"upgrade_result: {up_err} (exit_code={rc})" if up_err else f"upgrade_result: exit_code={rc}"
        )
    elif not upgrade_ok:
        up_err = ""
        if isinstance(upgrade_result, dict):
            up_err = str(upgrade_result.get("error") or upgrade_result.get("reason") or "").strip()
        failed_steps.append(f"upgrade_result: {up_err or 'ok=False'}")
    if not shadow_ok:
        sh_err = str(shadow_eviction.get("error") or "shadow eviction failed").strip()
        failed_steps.append(f"shadow_eviction: {sh_err}")
    if not wheel_ok:
        wh_err = str(wheel_sync.get("error") or "").strip()
        if not wh_err:
            wh_parts: list[str] = []
            for item in wheel_sync.get("results") or []:
                if isinstance(item, dict) and not item.get("ok"):
                    interp = str(item.get("python") or item.get("interpreter") or "python").strip()
                    err = str(
                        item.get("error")
                        or item.get("stderr")
                        or item.get("reason")
                        or "install failed"
                    ).strip()
                    wh_parts.append(f"{interp}: {err}")
            wh_err = "; ".join(wh_parts) or "wheel sync failed"
        failed_steps.append(f"wheel_sync: {wh_err}")
    if not native_ok:
        nat_err = str(
            native_sync.get("error") or native_sync.get("skipped") or "native sync failed"
        ).strip()
        failed_steps.append(f"native_sync: {nat_err}")
    if write_errors:
        if isinstance(write_errors, dict):
            we_err = ", ".join(f"{k}: {v}" for k, v in write_errors.items())
        elif isinstance(write_errors, list):
            we_err = ", ".join(str(x) for x in write_errors)
        else:
            we_err = str(write_errors)
        failed_steps.append(f"write_errors: {we_err}")

    rc_out = 0 if overall_ok else (rc if rc != 0 else 1)
    result: dict[str, Any] = {
        "ok": overall_ok,
        "rc": rc_out,
        "exit_code": rc_out,
        "failed_steps": failed_steps,
        "shadow_eviction": shadow_eviction,
        "skill_prune": skill_prune,
        "pruned_skill_dirs": skill_prune["pruned_skill_dirs"],
        "wheel_sync": wheel_sync,
        "native_sync": native_sync,
        "lockfile_sync": lockfile_sync,
        "python_site_packages": python_site_packages,
        "stage_timings": stage_timings,
        "stage_timings_ms": stage_timings_ms,
        "download_ms": stage_timings["download_ms"],
        "wheel_install_ms": stage_timings["wheel_install_ms"],
        "plugin_sync_ms": stage_timings["plugin_sync_ms"],
        "canary_ms": stage_timings["canary_ms"],
        "total_ms": stage_timings["total_ms"],
        "receipt": receipt,
        "receipt_paths": receipt_paths,
    }
    if upgrade_deferred:
        result["deferred"] = True
        result["deferred_reason"] = deferred_reason
        result["hint"] = (
            "plugin swap deferred due to active shifts; re-run with --force to swap live"
        )
    if not overall_ok:
        result["error"] = "; ".join(failed_steps) or "local_main sync failed"
    if upgrade_result is not None:
        result["upgrade_result"] = upgrade_result
    if upgrade_output is not None:
        result["upgrade_output"] = upgrade_output
    if write_errors is not None:
        result["write_errors"] = write_errors
    return result
