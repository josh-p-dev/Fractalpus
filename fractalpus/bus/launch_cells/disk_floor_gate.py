"""Live OS free-disk backpressure safety floor gate for pre-launch checks."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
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


def resolve_high_headroom_temp_dir(
    repo_root: str | Path | None = None,
    *,
    floor_gb: float | None = None,
    env: Mapping[str, str] | None = None,
    disk_usage_fn: Callable[[str | Path], Any] | None = None,
    fallback_temp_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Select a high-headroom temp/cache spill directory with zero hardcoded drive letters.

    Precedence:
      1. ``FRACTALPUS_TEMP_DIR`` / ``FRACTALPUS_CACHE_SPILL_DIR`` env vars
      2. Repo/ops config keys (``temp_spill_dir``, ``temp_dir``,
         ``safety_rails.temp_spill_dir``, ``disk_guard.temp_spill_dir``)
      3. Dynamic local fixed volume selection via ``fractalpus.infra.volume_pool``
      4. ``fallback_temp_dir`` or ``tempfile.gettempdir()``
    """
    eff_env = os.environ if env is None else env
    eff_fallback = (
        Path(fallback_temp_dir).expanduser()
        if fallback_temp_dir is not None and str(fallback_temp_dir).strip()
        else Path(tempfile.gettempdir())
    )
    eff_floor = resolve_disk_floor_gb(repo_root, floor_gb=floor_gb)
    usage_fn = disk_usage_fn or shutil.disk_usage

    def _free_gb_of(path: Path) -> float | None:
        anc = _nearest_existing_ancestor(path)
        if anc is None:
            return None
        try:
            return round(float(usage_fn(anc).free) / _BYTES_PER_GIB, 2)
        except OSError:
            return None

    for key in ("FRACTALPUS_TEMP_DIR", "FRACTALPUS_CACHE_SPILL_DIR"):
        raw = str(eff_env.get(key) or "").strip()
        if raw:
            cand = Path(raw).expanduser()
            return {
                "temp_dir": str(cand),
                "spill_used": True,
                "spill_target": str(cand),
                "source": f"env:{key}",
                "free_gb": _free_gb_of(cand),
            }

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
        for val in (
            data.get("temp_spill_dir"),
            data.get("temp_dir"),
            data.get("safety_rails", {}).get("temp_spill_dir")
            if isinstance(data.get("safety_rails"), dict)
            else None,
            data.get("disk_guard", {}).get("temp_spill_dir")
            if isinstance(data.get("disk_guard"), dict)
            else None,
        ):
            raw = str(val or "").strip()
            if raw:
                cand = Path(raw).expanduser()
                return {
                    "temp_dir": str(cand),
                    "spill_used": True,
                    "spill_target": str(cand),
                    "source": f"config:{cfg_path.name}",
                    "free_gb": _free_gb_of(cand),
                }

    try:
        from fractalpus.infra.volume_pool import select_best_volume

        sel = select_best_volume(
            str(root_path or Path.cwd()),
            headroom_gb=eff_floor,
            env=eff_env,
        )
        base = str(sel.get("selected_writable_base") or "").strip()
        if base:
            cand = Path(base) / "tmp"
            spilled = bool(sel.get("spilled_over"))
            return {
                "temp_dir": str(cand),
                "spill_used": spilled,
                "spill_target": str(cand) if spilled else "",
                "source": f"volume_pool:{sel.get('selected_volume', '')}",
                "free_gb": sel.get("selected_free_gb"),
            }
    except (ImportError, OSError, ValueError, RuntimeError):
        pass

    return {
        "temp_dir": str(eff_fallback),
        "spill_used": False,
        "spill_target": "",
        "source": "default_tempdir",
        "free_gb": _free_gb_of(eff_fallback),
    }


def enforce_disk_floor_gate(
    *,
    repo_root: str | Path | None = None,
    extra_paths: Sequence[str | Path | None] = (),
    floor_gb: float | None = None,
    ignore_disk_guard: bool = False,
    disk_usage_fn: Callable[[str | Path], Any] | None = None,
    temp_dir: str | Path | None = None,
    auto_reclaim_stale_temp: bool = True,
    stale_temp_min_age_hours: float = 2.0,
    no_worktree_pool: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Verify repo drive (and temp drive unless ``no_worktree_pool`` is set) meets the free-disk floor."""
    eff_repo = Path(repo_root).expanduser() if repo_root is not None and str(repo_root).strip() else Path.cwd()
    eff_temp = Path(temp_dir).expanduser() if temp_dir is not None and str(temp_dir).strip() else Path(tempfile.gettempdir())
    eff_floor = resolve_disk_floor_gb(eff_repo, floor_gb=floor_gb)
    usage_fn = disk_usage_fn or shutil.disk_usage
    eff_no_pool = bool(
        no_worktree_pool
        or os.environ.get("FRACTALPUS_NO_WORKTREE_POOL", "").strip().lower() in _TRUTHY_ENV
    )

    targets: list[tuple[str, Path, bool]] = [("repo", eff_repo, True)]
    if not eff_no_pool:
        targets.append(("temp", eff_temp, True))
    for raw in extra_paths:
        if raw is None:
            continue
        s = str(raw).strip()
        if s:
            targets.append(("path", Path(s).expanduser(), False))

    def _sample_drives() -> list[dict[str, Any]]:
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
                free_gb_val = round(free_bytes / _BYTES_PER_GIB, 2)
                total_gb_val = round(total_bytes / _BYTES_PER_GIB, 2)
                drives_by_key[key] = {
                    "key": key,
                    "drive": _display_drive(ancestor),
                    "checked_path": str(ancestor),
                    "labels": [label],
                    "free_gb": free_gb_val,
                    "total_gb": total_gb_val,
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
        return list(drives_by_key.values())

    drives = _sample_drives()
    low_drives = [
        d for d in drives if d.get("free_gb") is not None and float(d["free_gb"]) < eff_floor
    ]
    disabled_env = (
        os.environ.get("FRACTALPUS_DISABLE_DISK_GUARD", "").strip().lower() in _TRUTHY_ENV
    )
    bypass = bool(ignore_disk_guard or disabled_env)

    reclaimed_bytes = 0
    reclaimed_count = 0
    gc_retried = False
    spill_target = ""

    if low_drives and not bypass and auto_reclaim_stale_temp:
        gc_retried = True
        try:
            from fractalpus.scale_ops.worktree_disk_floor_gc import (
                reclaim_stale_temp_dirs,
            )

            gc_res = reclaim_stale_temp_dirs(
                eff_temp,
                min_age_hours=stale_temp_min_age_hours,
            )
            reclaimed_bytes = int(gc_res.get("reclaimed_bytes") or 0)
            reclaimed_count = int(gc_res.get("reclaimed_count") or 0)
        except (ImportError, OSError, ValueError):
            pass

        spill_info = resolve_high_headroom_temp_dir(
            eff_repo,
            floor_gb=eff_floor,
            disk_usage_fn=usage_fn,
            fallback_temp_dir=eff_temp,
        )
        spill_target = str(spill_info.get("spill_target") or "")

        drives = _sample_drives()
        low_drives = [
            d for d in drives if d.get("free_gb") is not None and float(d["free_gb"]) < eff_floor
        ]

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
                "reclaimed_bytes": reclaimed_bytes,
                "reclaimed_count": reclaimed_count,
                "gc_retried": gc_retried,
                "spill_target": spill_target,
                "no_worktree_pool": eff_no_pool,
                "temp_check_skipped": eff_no_pool,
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
        "reclaimed_bytes": reclaimed_bytes,
        "reclaimed_count": reclaimed_count,
        "gc_retried": gc_retried,
        "spill_target": spill_target,
        "no_worktree_pool": eff_no_pool,
        "temp_check_skipped": eff_no_pool,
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
