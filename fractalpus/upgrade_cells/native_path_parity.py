"""Sync stale ``fractalpus-native`` copies earlier on ``PATH`` with canonical binary."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_replace_with_retry
from fractalpus.upgrade_cells.native_bin_parity import sha256_file

__all__ = [
    "default_native_binary_names",
    "sync_native_binary_path_parity",
]


def default_native_binary_names() -> tuple[str, ...]:
    """Return platform-appropriate candidate names for ``fractalpus-native``."""
    if os.name == "nt":
        return ("fractalpus-native.exe", "fractalpus-native")
    return ("fractalpus-native",)


def _is_dir_writable(directory: Path) -> bool:
    """Safely probe whether ``directory`` accepts creating and removing a temp file."""
    try:
        if not directory.is_dir():
            return False
        with tempfile.NamedTemporaryFile(
            dir=directory,
            prefix=".fp_probe_",
            delete=True,
        ):
            pass
    except OSError:
        return False
    return True


def _cleanup_old_binaries(directory: Path, binary_name: str) -> None:
    """Best-effort removal of stale ``<binary_name>.old.*`` rename-aside files."""
    if not directory.is_dir():
        return
    for stale in directory.glob(f"{binary_name}.old.*"):
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            continue


def _replace_binary_atomic(src: Path, dest: Path) -> str:
    """Atomically replace ``dest`` with ``src`` using Windows rename-aside fallback.

    Returns ``"atomic_replace"`` or ``"rename_aside"``.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_old_binaries(dest.parent, dest.name)
    stage = dest.parent / f".{dest.name}.stage.{os.getpid()}"
    try:
        shutil.copy2(src, stage)
        try:
            mode = stage.stat().st_mode
            stage.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass
        try:
            atomic_replace_with_retry(stage, dest)
            return "atomic_replace"
        except OSError as exc:
            is_lock = isinstance(exc, PermissionError) or getattr(
                exc, "winerror", None
            ) in (5, 32)
            if not is_lock or not dest.exists():
                raise
            backup = dest.with_name(f"{dest.name}.old.{os.getpid()}")
            counter = 1
            while backup.exists():
                backup = dest.with_name(f"{dest.name}.old.{os.getpid()}.{counter}")
                counter += 1
            atomic_replace_with_retry(dest, backup)
            atomic_replace_with_retry(stage, dest)
            with contextlib.suppress(OSError):
                backup.unlink(missing_ok=True)
            return "rename_aside"
    finally:
        if stage.exists():
            with contextlib.suppress(OSError):
                stage.unlink(missing_ok=True)


def _is_same_file(a: Path, b: Path) -> bool:
    """Return True when ``a`` and ``b`` refer to the same file on disk."""
    try:
        if os.path.samefile(a, b):
            return True
    except OSError:
        pass
    norm_a = os.path.normcase(os.path.normpath(os.path.abspath(str(a))))
    norm_b = os.path.normcase(os.path.normpath(os.path.abspath(str(b))))
    return norm_a == norm_b


def _iter_unique_path_dirs(path_env: str) -> list[Path]:
    """Split ``path_env`` into ordered, deduplicated directory ``Path`` entries."""
    dirs: list[Path] = []
    seen: set[str] = set()
    for raw in path_env.split(os.pathsep):
        cleaned = raw.strip().strip('"')
        if not cleaned:
            continue
        norm = os.path.normcase(os.path.normpath(cleaned))
        if norm in seen:
            continue
        seen.add(norm)
        dirs.append(Path(cleaned))
    return dirs


def sync_native_binary_path_parity(
    canonical_binary: Path | str,
    *,
    path_env: str | None = None,
    binary_names: Sequence[str] | None = None,
    dry_run: bool = False,
    writable_check_fn: Callable[[Path], bool] | None = None,
) -> dict[str, Any]:
    """Ensure ``fractalpus-native`` copies on ``PATH`` match ``canonical_binary``."""
    canonical = Path(canonical_binary).expanduser()
    empty_receipt: dict[str, Any] = {
        "ok": False,
        "canonical_binary": str(canonical),
        "canonical_sha256": "",
        "canonical_size_bytes": 0,
        "synced": [],
        "skipped_unwritable": [],
        "already_current": [],
        "errors": [],
        "resolved_first_on_path": None,
        "resolved_first_after_sync": None,
        "resolved_first_matches_canonical": False,
        "scanned_path_entries": 0,
        "dry_run": bool(dry_run),
    }

    try:
        if not canonical.exists():
            empty_receipt["errors"].append(
                f"canonical binary does not exist: {canonical}"
            )
            return empty_receipt
        if not canonical.is_file():
            empty_receipt["errors"].append(
                f"canonical binary is not a regular file: {canonical}"
            )
            return empty_receipt
        canonical_size = canonical.stat().st_size
        if canonical_size <= 0:
            empty_receipt["errors"].append(f"canonical binary is empty: {canonical}")
            return empty_receipt
        canonical_sha256 = sha256_file(canonical)
    except OSError as exc:
        empty_receipt["errors"].append(f"{type(exc).__name__}: {exc}")
        return empty_receipt

    raw_path = os.environ.get("PATH", "") if path_env is None else str(path_env)
    path_dirs = _iter_unique_path_dirs(raw_path)
    names = (
        tuple(binary_names)
        if binary_names is not None
        else default_native_binary_names()
    )
    check_writable = (
        writable_check_fn if writable_check_fn is not None else _is_dir_writable
    )

    synced: list[dict[str, Any]] = []
    skipped_unwritable: list[dict[str, Any]] = []
    already_current: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    resolved_first_on_path: str | None = None
    seen_candidates: set[str] = set()

    for directory in path_dirs:
        if not directory.is_dir():
            continue
        for name in names:
            cand = directory / name
            try:
                if not cand.is_file():
                    continue
            except OSError:
                continue

            norm_cand = os.path.normcase(os.path.normpath(os.path.abspath(str(cand))))
            if norm_cand in seen_candidates:
                continue
            seen_candidates.add(norm_cand)

            if resolved_first_on_path is None:
                resolved_first_on_path = str(cand)

            if _is_same_file(cand, canonical):
                continue

            try:
                cand_size = cand.stat().st_size
                cand_sha = sha256_file(cand)
            except OSError as exc:
                errors.append(
                    {
                        "path": str(cand),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue

            if cand_sha == canonical_sha256 and cand_size == canonical_size:
                already_current.append(
                    {
                        "path": str(cand),
                        "sha256": cand_sha,
                        "size_bytes": cand_size,
                    }
                )
                continue

            if not check_writable(cand.parent):
                skipped_unwritable.append(
                    {
                        "path": str(cand),
                        "sha256": cand_sha,
                        "size_bytes": cand_size,
                        "reason": "directory_not_writable",
                    }
                )
                continue

            if dry_run:
                synced.append(
                    {
                        "path": str(cand),
                        "previous_sha256": cand_sha,
                        "sha256": canonical_sha256,
                        "size_bytes": canonical_size,
                        "dry_run": True,
                    }
                )
                continue

            try:
                method = _replace_binary_atomic(canonical, cand)
                new_sha = sha256_file(cand)
                new_size = cand.stat().st_size
                if new_sha != canonical_sha256:
                    errors.append(
                        {
                            "path": str(cand),
                            "error": (
                                f"SHA-256 mismatch after sync: "
                                f"expected {canonical_sha256}, got {new_sha}"
                            ),
                        }
                    )
                    continue
                synced.append(
                    {
                        "path": str(cand),
                        "previous_sha256": cand_sha,
                        "sha256": new_sha,
                        "size_bytes": new_size,
                        "method": method,
                        "dry_run": False,
                    }
                )
            except PermissionError as exc:
                skipped_unwritable.append(
                    {
                        "path": str(cand),
                        "sha256": cand_sha,
                        "size_bytes": cand_size,
                        "reason": "directory_not_writable",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
            except OSError as exc:
                errors.append(
                    {
                        "path": str(cand),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

    resolved_first_after_sync: str | None = resolved_first_on_path
    if resolved_first_on_path is None:
        resolved_first_matches_canonical = True
    else:
        try:
            first_sha = sha256_file(resolved_first_on_path)
            resolved_first_matches_canonical = first_sha == canonical_sha256
        except OSError:
            resolved_first_matches_canonical = False

    return {
        "ok": not errors,
        "canonical_binary": str(canonical),
        "canonical_sha256": canonical_sha256,
        "canonical_size_bytes": canonical_size,
        "synced": synced,
        "skipped_unwritable": skipped_unwritable,
        "already_current": already_current,
        "errors": errors,
        "resolved_first_on_path": resolved_first_on_path,
        "resolved_first_after_sync": resolved_first_after_sync,
        "resolved_first_matches_canonical": resolved_first_matches_canonical,
        "scanned_path_entries": len(path_dirs),
        "dry_run": bool(dry_run),
    }
