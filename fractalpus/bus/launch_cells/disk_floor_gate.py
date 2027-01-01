"""Live OS free-disk backpressure safety floor gate for pre-launch checks."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

DEFAULT_DISK_FLOOR_GB: float = 15.0
_BYTES_PER_GIB: float = float(1024**3)
_TRUTHY_ENV: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def _parse_non_negative_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed < 0.0:
        return None
    return parsed


def _iter_config_paths(repo_root: Path | None) -> list[Path]:
    paths: list[Path] = []
    if repo_root is None:
        return paths
    try:
        from fractalpus.config_loader import resolve_ops_root

        ops_root = Path(resolve_ops_root(repo_root))
        paths.append(ops_root / "fractalpus.json")
    except (ImportError, OSError, ValueError):
        paths.append(repo_root / ".ops" / "fractalpus.json")
    else:
        paths.append(repo_root / ".ops" / "fractalpus.json")
    paths.append(repo_root / "fractalpus.config.json")
    return paths


def resolve_disk_floor_gb(
    repo_root: str | Path | None = None,
    *,
    floor_gb: float | None = None,
) -> float:
    """Resolve the minimum free-disk safety floor in GB.

    Precedence:
      1. Explicit ``floor_gb`` argument
      2. ``FRACTALPUS_DISK_FLOOR_GB`` env var
      3. Repo/ops config (``disk_floor_gb``, ``safety_rails.min_free_disk_gb``,
         ``disk_guard.min_free_disk_gb``, ``disk_guard.block_gb``)
      4. ``DEFAULT_DISK_FLOOR_GB`` (15.0 GB)
    """
    if floor_gb is not None:
        parsed = _parse_non_negative_float(floor_gb)
        if parsed is not None:
            return parsed

    env_val = _parse_non_negative_float(os.environ.get("FRACTALPUS_DISK_FLOOR_GB"))
    if env_val is not None:
        return env_val

    root_path = Path(repo_root).expanduser() if repo_root is not None else None
    seen: set[str] = set()
    for cfg_path in _iter_config_paths(root_path):
        norm = os.path.normcase(os.path.normpath(os.path.abspath(str(cfg_path))))
        if norm in seen:
            continue
        seen.add(norm)
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        top_val = _parse_non_negative_float(data.get("disk_floor_gb"))
        if top_val is not None:
            return top_val
        safety_rails = data.get("safety_rails")
        if isinstance(safety_rails, dict):
            sr_val = _parse_non_negative_float(safety_rails.get("min_free_disk_gb"))
            if sr_val is not None:
                return sr_val
        disk_guard = data.get("disk_guard")
        if isinstance(disk_guard, dict):
            for key in ("min_free_disk_gb", "block_gb"):
                dg_val = _parse_non_negative_float(disk_guard.get(key))
                if dg_val is not None:
                    return dg_val

    return DEFAULT_DISK_FLOOR_GB


def _nearest_existing_ancestor(path: Path) -> Path | None:
    """Walk up from ``path`` to the nearest existing ancestor directory, or None."""
    current = path
    while True:
        try:
            if current.exists():
                return current
        except OSError:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _drive_key(path: Path) -> str:
    """Return a stable volume/filesystem deduplication key for an existing path."""
    raw = os.path.abspath(str(path))
    drive, _ = os.path.splitdrive(raw)
    if drive:
        return drive.upper()
    try:
        return f"dev:{os.stat(path).st_dev}"
    except OSError:
        return os.path.normcase(path.anchor or raw)


def _display_drive(path: Path) -> str:
    raw = os.path.abspath(str(path))
    drive, _ = os.path.splitdrive(raw)
    if drive:
        return f"{drive.upper()}\\"
    return str(path)


def enforce_disk_floor_gate(
    *,
    repo_root: str | Path | None = None,
    extra_paths: Sequence[str | Path | None] = (),
    floor_gb: float | None = None,
    ignore_disk_guard: bool = False,
    disk_usage_fn: Callable[[str | Path], Any] | None = None,
    temp_dir: str | Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify repo drive and system/temp drive meet the live OS free-disk floor."""
    eff_repo = Path(repo_root).expanduser() if repo_root is not None and str(repo_root).strip() else Path.cwd()
    eff_temp = Path(temp_dir).expanduser() if temp_dir is not None and str(temp_dir).strip() else Path(tempfile.gettempdir())
    eff_floor = resolve_disk_floor_gb(eff_repo, floor_gb=floor_gb)
    usage_fn = disk_usage_fn or shutil.disk_usage

    targets: list[tuple[str, Path, bool]] = [
        ("repo", eff_repo, True),
        ("temp", eff_temp, True),
    ]
    for raw in extra_paths:
        if raw is None:
            continue
        s = str(raw).strip()
        if s:
            targets.append(("path", Path(s).expanduser(), False))

    drives_by_key: dict[str, dict[str, Any]] = {}
    for label, raw_path, always_check in targets:
        ancestor = _nearest_existing_ancestor(raw_path)
        if ancestor is None:
            if not always_check:
                continue
            key = os.path.normcase(str(raw_path))
            entry = drives_by_key.get(key)
            if entry is None:
                drives_by_key[key] = {
                    "key": key,
                    "drive": _display_drive(raw_path),
                    "checked_path": str(raw_path),
                    "labels": [label],
                    "free_gb": None,
                    "error": "path_not_accessible",
                }
            elif label not in entry["labels"]:
                entry["labels"].append(label)
            continue

        key = _drive_key(ancestor)
        existing = drives_by_key.get(key)
        if existing is not None:
            if label not in existing["labels"]:
                existing["labels"].append(label)
            continue

        try:
            usage = usage_fn(ancestor)
            free_bytes = float(usage.free)
            total_bytes = float(usage.total)
            free_gb = round(free_bytes / _BYTES_PER_GIB, 2)
            total_gb = round(total_bytes / _BYTES_PER_GIB, 2)
            drives_by_key[key] = {
                "key": key,
                "drive": _display_drive(ancestor),
                "checked_path": str(ancestor),
                "labels": [label],
                "free_gb": free_gb,
                "total_gb": total_gb,
            }
        except OSError as exc:
            drives_by_key[key] = {
                "key": key,
                "drive": _display_drive(ancestor),
                "checked_path": str(ancestor),
                "labels": [label],
                "free_gb": None,
                "error": str(exc),
            }

    drives = list(drives_by_key.values())
    low_drives = [
        d for d in drives if d.get("free_gb") is not None and float(d["free_gb"]) < eff_floor
    ]
    disabled_env = (
        os.environ.get("FRACTALPUS_DISABLE_DISK_GUARD", "").strip().lower() in _TRUTHY_ENV
    )
    bypass = bool(ignore_disk_guard or disabled_env)

    first_drive = low_drives[0] if low_drives else (drives[0] if drives else None)
    checked_path = first_drive["checked_path"] if first_drive else str(eff_repo)
    free_gb = first_drive.get("free_gb") if first_drive else None

    if not low_drives:
        return (
            True,
            {
                "ok": True,
                "status": "ok",
                "floor_gb": eff_floor,
                "block_gb": eff_floor,
                "free_gb": free_gb,
                "checked_path": checked_path,
                "drives": drives,
                "low_drives": [],
                "alert": "",
            },
        )

    parts = [
        f"{d['drive']} ({'/'.join(d['labels'])}): {float(d['free_gb']):.2f} GB free"
        for d in low_drives
    ]
    alert = (
        f"LOW DISK SPACE BLOCK: {'; '.join(parts)} is below the required "
        f"{eff_floor:.2f} GB safety floor. "
        "Reap stale scratch dirs in %TEMP% and <ops>/tmp, or prune merged git worktrees "
        "(git worktree prune) before launching new lanes."
    )
    report: dict[str, Any] = {
        "ok": bypass,
        "status": "warn" if bypass else "block",
        "ignored": bypass,
        "floor_gb": eff_floor,
        "block_gb": eff_floor,
        "free_gb": free_gb,
        "checked_path": checked_path,
        "drives": drives,
        "low_drives": low_drives,
        "alert": alert,
    }
    if bypass:
        suffix = (
            " (ignored via FRACTALPUS_DISABLE_DISK_GUARD=1)"
            if disabled_env and not ignore_disk_guard
            else " (ignored via --ignore-disk-guard)"
        )
        print(f"[disk-floor-gate] WARNING: {alert}{suffix}", file=sys.stderr, flush=True)
        return (True, report)

    print(
        json.dumps(
            {
                "error": "disk_space_below_safety_floor",
                "alert": alert,
                "disk_floor_gate": report,
            }
        ),
        file=sys.stderr,
        flush=True,
    )
    return (False, report)
