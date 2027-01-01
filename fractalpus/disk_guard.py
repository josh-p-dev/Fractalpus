"""Disk-space guard, shared Cargo target resolver, and fail-closed ops reaper.

Pure Python 3.10+ stdlib module with zero import side effects and cross-OS
support (Windows, Linux, macOS).
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import shutil
import stat
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_WARN_GB",
    "DEFAULT_BLOCK_GB",
    "DEFAULT_CODE_GRAPH_MAX_MB",
    "DISABLE_DISK_GUARD_ENV",
    "PROTECTED_WAVE_NAMES",
    "DEFAULT_MIN_AGE_HOURS",
    "DEFAULT_MAX_TOOL_SPOOLS",
    "DEFAULT_MAX_ARCHIVED_SHIFTS",
    "DEFAULT_PODCASTS_TTL_HOURS",
    "DEFAULT_PODCASTS_MAX_MB",
    "check_disk_space",
    "resolve_shared_cargo_target_dir",
    "get_shared_cargo_target_dir",
    "consolidate_ops_cache",
    "reap_ops_bloat",
    "audit_and_reap_ops",
    "main",
]

SCHEMA_VERSION = "1.0"
DEFAULT_WARN_GB = 15.0
DEFAULT_BLOCK_GB = 5.0
DEFAULT_CODE_GRAPH_MAX_MB = 128.0
DISABLE_DISK_GUARD_ENV = "FRACTALPUS_DISABLE_DISK_GUARD"
PROTECTED_WAVE_NAMES = frozenset({"v3_foom"})
DEFAULT_MIN_AGE_HOURS = 24.0
DEFAULT_MAX_TOOL_SPOOLS = 200
DEFAULT_MAX_ARCHIVED_SHIFTS = 200
DEFAULT_PODCASTS_TTL_HOURS = 168.0
DEFAULT_PODCASTS_MAX_MB = 256.0

_PROTECTED_TELEMETRY_NAMES = frozenset(
    {"degraded_organs.jsonl", "octopus_ledger", "telemetry"}
)
_PROTECTED_CONSENT_NAMES = frozenset(
    {"consent", ".consent", "consent.json", "consent_state.json"}
)

_WARN_GB_ENV = "FRACTALPUS_DISK_WARN_GB"
_BLOCK_GB_ENV = "FRACTALPUS_DISK_BLOCK_GB"
_CODE_GRAPH_MAX_MB_ENV = "FRACTALPUS_CODE_GRAPH_MAX_MB"
_BYTES_PER_MB = 1024**2
_BYTES_PER_GB = 1024**3
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_LIVE_OPS_NAMES = frozenset({".ops", "shifts", "bus", "briefs"})
_TERMINAL_SHIFT_STATUSES = frozenset(
    {"retired", "completed", "archived", "failed", "cancelled", "done"}
)
_SHIFT_PATH_FIELDS = (
    "workspace_root",
    "worktree_path",
    "output_dir",
    "brief_file",
    "done_sentinel",
    "child_manifest",
    "handoff_file",
)
_SHIFT_LIST_FIELDS = (
    "entries",
    "children",
    "workers",
    "worktrees",
    "lanes",
    "shifts",
)
_LEGACY_WAVE_RE = re.compile(r"^(?:wave.*|w[0-9].*|canary_.*)$", re.IGNORECASE)
_SUB_WAVE_RE = re.compile(r"^wave(\d+)([a-z0-9_-]*)$", re.IGNORECASE)
_ACTIVE_WAVE_PHASE_RE = re.compile(r"^(wave\d+)", re.IGNORECASE)

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _is_windows_platform(platform_name: str | None) -> bool:
    if platform_name is None:
        return os.name == "nt"
    return str(platform_name).strip().lower() in {"nt", "win32", "windows"}


def _safe_home_str(*, is_win: bool, env_map: Mapping[str, str]) -> str:
    try:
        return str(Path.home())
    except (OSError, RuntimeError):
        pass
    if is_win:
        userprofile = str(env_map.get("USERPROFILE", "")).strip()
        if userprofile:
            return userprofile
        homedrive = str(env_map.get("HOMEDRIVE", "")).strip()
        homepath = str(env_map.get("HOMEPATH", "")).strip()
        if homedrive or homepath:
            return f"{homedrive}{homepath}"
        return "C:\\"
    home_env = str(env_map.get("HOME", "")).strip()
    return home_env if home_env else "/"


def _nearest_existing_dir(path: Path) -> Path:
    candidate = path.expanduser()
    try:
        candidate = candidate.resolve(strict=False)
    except OSError:
        pass
    current = candidate
    while True:
        try:
            if current.exists():
                if current.is_file():
                    return current.parent if current.parent != current else current
                return current
        except OSError:
            pass
        parent = current.parent
        if parent == current:
            return current
        current = parent


def _probe_disk_usage(path: Path) -> tuple[Path, os.stat_result | Any]:
    checked = _nearest_existing_dir(path)
    while True:
        try:
            return checked, shutil.disk_usage(checked)
        except OSError:
            parent = checked.parent
            if parent == checked:
                raise
            checked = parent


def _probe_free_gb(path: Path) -> float | None:
    try:
        _, usage = _probe_disk_usage(path)
        return round(int(usage.free) / _BYTES_PER_GB, 2)
    except OSError:
        return None


def _parse_threshold(
    explicit: float | int | str | None,
    env_map: Mapping[str, str],
    env_key: str,
    default: float,
) -> float:
    if explicit is not None:
        try:
            val = float(explicit)
            if math.isfinite(val) and val >= 0.0:
                return val
        except (TypeError, ValueError):
            pass
    raw = env_map.get(env_key)
    if raw is not None and str(raw).strip() != "":
        try:
            val = float(str(raw).strip())
            if math.isfinite(val) and val >= 0.0:
                return val
        except (TypeError, ValueError):
            pass
    return float(default)


def resolve_shared_cargo_target_dir(
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve the recommended shared Cargo target directory across OSes."""
    env_map = os.environ if env is None else env
    is_win = _is_windows_platform(platform_name)

    explicit_target = str(env_map.get("CARGO_TARGET_DIR", "")).strip()
    if explicit_target:
        path_str = explicit_target
        source = "env"
    elif is_win:
        local_appdata = str(env_map.get("LOCALAPPDATA", "")).strip()
        if local_appdata:
            path_str = str(PureWindowsPath(local_appdata) / "fractalpus-cargo-target")
        else:
            home_str = str(home) if home is not None else _safe_home_str(is_win=True, env_map=env_map)
            path_str = str(
                PureWindowsPath(home_str) / "AppData" / "Local" / "fractalpus-cargo-target"
            )
        source = "windows_localappdata"
    else:
        xdg_cache = str(env_map.get("XDG_CACHE_HOME", "")).strip()
        if xdg_cache:
            path_str = str(PurePosixPath(xdg_cache) / "fractalpus-cargo-target")
            source = "xdg_cache_home"
        else:
            home_str = str(home) if home is not None else _safe_home_str(is_win=False, env_map=env_map)
            path_str = str(PurePosixPath(home_str) / ".cache" / "fractalpus-cargo-target")
            source = "posix_cache"

    on_host_os = is_win == (os.name == "nt")
    if on_host_os:
        probe_path = Path(path_str)
        try:
            exists = probe_path.exists()
        except OSError:
            exists = False
        free_gb = _probe_free_gb(probe_path)
    else:
        exists = False
        free_gb = None

    return {
        "schema_version": SCHEMA_VERSION,
        "path": path_str,
        "source": source,
        "env_var": "CARGO_TARGET_DIR",
        "exists": exists,
        "free_gb": free_gb,
        "shell_exports": {
            "powershell": f'$env:CARGO_TARGET_DIR = "{path_str}"',
            "bash": f'export CARGO_TARGET_DIR="{path_str}"',
        },
    }


def get_shared_cargo_target_dir(
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
) -> Path:
    """Return the resolved shared Cargo target directory as a Path."""
    resolved = resolve_shared_cargo_target_dir(
        env=env, platform_name=platform_name, home=home
    )
    return Path(resolved["path"])


def check_disk_space(
    path: str | Path,
    *,
    warn_gb: float | None = None,
    block_gb: float | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check free disk space at *path* (or nearest existing parent)."""
    env_map = os.environ if env is None else env
    effective_warn_gb = _parse_threshold(warn_gb, env_map, _WARN_GB_ENV, DEFAULT_WARN_GB)
    effective_block_gb = _parse_threshold(block_gb, env_map, _BLOCK_GB_ENV, DEFAULT_BLOCK_GB)

    target_path = Path(path)
    recommended = resolve_shared_cargo_target_dir(env=env_map)
    ops_hint = str(target_path)
    remediation = [
        f'Set CARGO_TARGET_DIR (PowerShell): {recommended["shell_exports"]["powershell"]}',
        f'Set CARGO_TARGET_DIR (bash): {recommended["shell_exports"]["bash"]}',
        f"python -B -m fractalpus.disk_guard reap --ops-root {ops_hint}",
        "python -B -m fractalpus.worktree_ops",
    ]
    try:
        checked_dir, usage = _probe_disk_usage(target_path)
    except OSError as exc:
        warning = (
            f"Disk space probe failed ({type(exc).__name__}: {exc}) at {target_path}; "
            "failing closed."
        )
        logger.warning("%s", warning)
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "block",
            "ok": False,
            "blocked": True,
            "bypassed": False,
            "probe_error": f"{type(exc).__name__}: {exc}",
            "warning": warning,
            "path": str(target_path),
            "checked_path": str(target_path),
            "free_bytes": None,
            "total_bytes": None,
            "used_bytes": None,
            "free_gb": None,
            "warn_gb": effective_warn_gb,
            "block_gb": effective_block_gb,
            "recommended_cargo_target_dir": recommended,
            "remediation": remediation,
            "timestamp_utc": _utc_now_iso(),
        }

    total_bytes = int(usage.total)
    used_bytes = int(usage.used)
    free_bytes = int(usage.free)
    free_gb = round(free_bytes / _BYTES_PER_GB, 2)

    bypass_requested = str(env_map.get(DISABLE_DISK_GUARD_ENV, "")).strip() == "1"
    warning: str | None = None
    blocked = False
    bypassed = False

    if free_gb < effective_block_gb:
        if bypass_requested:
            status = "warn"
            ok = True
            blocked = False
            bypassed = True
            warning = (
                f"Disk space critically low ({free_gb:.2f} GB free < "
                f"{effective_block_gb:.2f} GB block threshold) at {checked_dir}; "
                f"block bypassed via {DISABLE_DISK_GUARD_ENV}=1."
            )
            logger.warning("%s", warning)
        else:
            status = "block"
            ok = False
            blocked = True
            bypassed = False
            warning = (
                f"Disk space critically low ({free_gb:.2f} GB free < "
                f"{effective_block_gb:.2f} GB block threshold) at {checked_dir}."
            )
    elif free_gb < effective_warn_gb:
        status = "warn"
        ok = True
        warning = (
            f"Disk space low ({free_gb:.2f} GB free < "
            f"{effective_warn_gb:.2f} GB warn threshold) at {checked_dir}."
        )
    else:
        status = "ok"
        ok = True

    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "ok": ok,
        "blocked": blocked,
        "bypassed": bypassed,
        "warning": warning,
        "path": str(target_path),
        "checked_path": str(checked_dir),
        "free_bytes": free_bytes,
        "total_bytes": total_bytes,
        "used_bytes": used_bytes,
        "free_gb": free_gb,
        "warn_gb": effective_warn_gb,
        "block_gb": effective_block_gb,
        "recommended_cargo_target_dir": recommended,
        "remediation": remediation,
        "timestamp_utc": _utc_now_iso(),
    }


def _is_link_or_reparse(path: Path) -> bool:
    try:
        if os.path.islink(path):
            return True
    except OSError:
        return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if isinstance(attrs, int) and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
        return True
    return False


def _normalize_path_key(path: Path | str, *, base_dir: Path | None = None) -> str:
    p = Path(path).expanduser()
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    try:
        resolved = p.resolve(strict=False)
    except OSError:
        resolved = p
    norm = os.path.normpath(str(resolved))
    if os.name == "nt":
        norm = os.path.normcase(norm)
    return norm


def _paths_overlap(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        common = os.path.commonpath([a, b])
    except ValueError:
        return False
    return common == a or common == b


def _is_legacy_wave_name(name: str) -> bool:
    if name.lower() == "waves":
        return False
    return bool(_LEGACY_WAVE_RE.match(name))


def _parse_subwave_key(name: str) -> tuple[int, str] | None:
    match = _SUB_WAVE_RE.match(name)
    if match is None:
        return None
    return (int(match.group(1)), name.lower())


def _read_active_subwave_prefix(
    ops_path: Path,
    repo_path: Path | None,
) -> str | None:
    """Best-effort read of `active_wave.phase` from MISSION.json -> e.g. 'wave7'."""
    candidates: list[Path] = []
    if repo_path is not None:
        candidates.append(repo_path / ".ops" / "MISSION.json")
    candidates.append(ops_path / "MISSION.json")
    if ops_path.name.lower() != ".ops":
        candidates.append(ops_path.parent / ".ops" / "MISSION.json")

    for mission_path in candidates:
        if _is_link_or_reparse(mission_path) or not mission_path.is_file():
            continue
        try:
            payload = json.loads(mission_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, Mapping):
            continue
        active_wave = payload.get("active_wave")
        if not isinstance(active_wave, Mapping):
            continue
        phase = active_wave.get("phase")
        if not isinstance(phase, str) or not phase.strip():
            continue
        match = _ACTIVE_WAVE_PHASE_RE.match(phase.strip())
        if match is not None:
            return match.group(1).lower()
    return None


def _is_entry_active(
    node: Mapping[str, Any],
    *,
    inherited_active: bool | None = None,
) -> bool:
    if node.get("active") is True:
        return True
    if node.get("retired") is True:
        return False
    status_raw = node.get("status")
    if isinstance(status_raw, str) and status_raw.strip():
        return status_raw.strip().lower() not in _TERMINAL_SHIFT_STATUSES
    if node.get("active") is False:
        return False
    if inherited_active is not None:
        return inherited_active
    # Fail-closed when status is absent.
    return True


def _collect_shift_refs_from_node(
    node: Any,
    *,
    base_dir: Path | None,
    inherited_active: bool | None,
    active_refs: set[str],
    visited_manifests: set[str],
    scan_errors: list[dict[str, str]],
) -> None:
    if isinstance(node, list):
        for item in node:
            _collect_shift_refs_from_node(
                item,
                base_dir=base_dir,
                inherited_active=inherited_active,
                active_refs=active_refs,
                visited_manifests=visited_manifests,
                scan_errors=scan_errors,
            )
        return
    if not isinstance(node, Mapping):
        return

    node_active = _is_entry_active(node, inherited_active=inherited_active)

    for field in _SHIFT_PATH_FIELDS:
        raw = node.get(field)
        if not isinstance(raw, str) or not raw.strip():
            continue
        ref_str = raw.strip()
        ref_norm = _normalize_path_key(ref_str, base_dir=base_dir)
        if node_active:
            active_refs.add(ref_norm)
        if field == "child_manifest":
            manifest_path = Path(ref_str).expanduser()
            if not manifest_path.is_absolute() and base_dir is not None:
                manifest_path = base_dir / manifest_path
            manifest_key = _normalize_path_key(manifest_path)
            if manifest_key not in visited_manifests:
                visited_manifests.add(manifest_key)
                if _is_link_or_reparse(manifest_path):
                    if node_active:
                        scan_errors.append(
                            {
                                "path": str(manifest_path),
                                "error": "child_manifest is a symlink or reparse point",
                            }
                        )
                    continue
                if manifest_path.is_file():
                    try:
                        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                        if node_active:
                            scan_errors.append(
                                {
                                    "path": str(manifest_path),
                                    "error": f"{type(exc).__name__}: {exc}",
                                }
                            )
                    else:
                        _collect_shift_refs_from_node(
                            payload,
                            base_dir=base_dir,
                            inherited_active=node_active,
                            active_refs=active_refs,
                            visited_manifests=visited_manifests,
                            scan_errors=scan_errors,
                        )

    for list_field in _SHIFT_LIST_FIELDS:
        nested = node.get(list_field)
        if isinstance(nested, list):
            for item in nested:
                _collect_shift_refs_from_node(
                    item,
                    base_dir=base_dir,
                    inherited_active=node_active,
                    active_refs=active_refs,
                    visited_manifests=visited_manifests,
                    scan_errors=scan_errors,
                )
        elif isinstance(nested, Mapping):
            _collect_shift_refs_from_node(
                nested,
                base_dir=base_dir,
                inherited_active=node_active,
                active_refs=active_refs,
                visited_manifests=visited_manifests,
                scan_errors=scan_errors,
            )


def _scan_shifts_dirs(
    dirs: Sequence[Path],
    *,
    base_dir: Path | None,
) -> tuple[set[str], list[dict[str, str]]]:
    active_refs: set[str] = set()
    scan_errors: list[dict[str, str]] = []
    visited_manifests: set[str] = set()
    seen_dirs: set[str] = set()

    for shift_dir in dirs:
        key = _normalize_path_key(shift_dir)
        if key in seen_dirs:
            continue
        seen_dirs.add(key)

        if not shift_dir.exists() and not _is_link_or_reparse(shift_dir):
            continue
        if _is_link_or_reparse(shift_dir):
            scan_errors.append(
                {
                    "path": str(shift_dir),
                    "error": "shifts_dir is a symlink or reparse point",
                }
            )
            continue
        if not shift_dir.is_dir():
            continue

        try:
            entries = sorted(os.scandir(shift_dir), key=lambda e: e.name)
        except OSError as exc:
            scan_errors.append(
                {"path": str(shift_dir), "error": f"{type(exc).__name__}: {exc}"}
            )
            continue

        for entry in entries:
            if not entry.name.lower().endswith(".json"):
                continue
            entry_path = Path(entry.path)
            if _is_link_or_reparse(entry_path):
                scan_errors.append(
                    {
                        "path": str(entry_path),
                        "error": "shift card is a symlink or reparse point",
                    }
                )
                continue
            try:
                is_file = entry.is_file(follow_symlinks=False)
            except OSError as exc:
                scan_errors.append(
                    {"path": str(entry_path), "error": f"{type(exc).__name__}: {exc}"}
                )
                continue
            if not is_file:
                continue
            try:
                payload = json.loads(entry_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                scan_errors.append(
                    {"path": str(entry_path), "error": f"{type(exc).__name__}: {exc}"}
                )
                continue
            if not isinstance(payload, (dict, list)):
                scan_errors.append(
                    {
                        "path": str(entry_path),
                        "error": f"expected JSON object or list, got {type(payload).__name__}",
                    }
                )
                continue
            visited_manifests.add(_normalize_path_key(entry_path))
            _collect_shift_refs_from_node(
                payload,
                base_dir=base_dir,
                inherited_active=None,
                active_refs=active_refs,
                visited_manifests=visited_manifests,
                scan_errors=scan_errors,
            )

    return active_refs, scan_errors


def _inspect_tree(path: Path) -> tuple[int, float]:
    """Return (total_size_bytes, newest_mtime_epoch) without following symlinks."""
    total_size = 0
    newest_mtime = 0.0
    try:
        st = os.lstat(path)
        newest_mtime = max(newest_mtime, float(st.st_mtime))
        if stat.S_ISREG(st.st_mode):
            return int(st.st_size), newest_mtime
        if not stat.S_ISDIR(st.st_mode) or _is_link_or_reparse(path):
            return 0, newest_mtime
    except OSError:
        return 0, newest_mtime

    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    newest_mtime = max(newest_mtime, float(est.st_mtime))
                    if stat.S_ISLNK(est.st_mode):
                        continue
                    attrs = getattr(est, "st_file_attributes", 0)
                    if isinstance(attrs, int) and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
                        continue
                    if stat.S_ISDIR(est.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(est.st_mode):
                        total_size += int(est.st_size)
        except OSError:
            continue
    return total_size, newest_mtime


def _clear_readonly_and_retry(func: Any, path: str, exc: BaseException) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        raise exc
    func(path)


def _safe_rmtree(path: Path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly_and_retry)
    else:
        def _onerror(func: Any, p: str, exc_info: Any) -> None:
            _clear_readonly_and_retry(func, p, exc_info[1])

        shutil.rmtree(path, onerror=_onerror)


def _discover_candidates(
    ops_path: Path,
    *,
    include_backups: bool,
    include_runs: bool,
    worktree_root: Path | None,
    protected_lower: frozenset[str] | set[str] = frozenset(),
) -> tuple[list[tuple[Path, str, Path | None]], dict[str, str]]:
    found: list[tuple[Path, str, Path | None]] = []
    latest_subwaves: dict[str, str] = {}

    waves_dir = ops_path / "waves"
    if waves_dir.exists() and not _is_link_or_reparse(waves_dir) and waves_dir.is_dir():
        try:
            for entry in sorted(os.scandir(waves_dir), key=lambda e: e.name):
                entry_path = Path(entry.path)
                if _is_link_or_reparse(entry_path):
                    found.append((entry_path, "wave_dir", None))
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if not is_dir:
                    continue

                if entry.name.lower() in protected_lower:
                    subwave_entries: list[tuple[tuple[int, str], Path]] = []
                    try:
                        for sub in sorted(os.scandir(entry_path), key=lambda e: e.name):
                            sub_path = Path(sub.path)
                            sub_key = _parse_subwave_key(sub.name)
                            if sub_key is None:
                                continue
                            if _is_link_or_reparse(sub_path):
                                found.append((sub_path, "sub_wave_dir", None))
                                continue
                            try:
                                if sub.is_dir(follow_symlinks=False):
                                    subwave_entries.append((sub_key, sub_path))
                            except OSError:
                                continue
                    except OSError:
                        subwave_entries = []

                    if subwave_entries:
                        latest_key, latest_path = max(subwave_entries, key=lambda item: item[0])
                        latest_norm = _normalize_path_key(latest_path)
                        latest_subwaves[latest_norm] = f"wave{latest_key[0]}"
                        for _, sub_path in subwave_entries:
                            found.append((sub_path, "sub_wave_dir", None))
                        continue

                found.append((entry_path, "wave_dir", None))
        except OSError:
            pass

    if ops_path.exists() and not _is_link_or_reparse(ops_path) and ops_path.is_dir():
        try:
            for entry in sorted(os.scandir(ops_path), key=lambda e: e.name):
                if not _is_legacy_wave_name(entry.name):
                    continue
                entry_path = Path(entry.path)
                if _is_link_or_reparse(entry_path):
                    found.append((entry_path, "legacy_wave_dir", None))
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        found.append((entry_path, "legacy_wave_dir", None))
                except OSError:
                    continue
        except OSError:
            pass

    if include_backups:
        backups_dir = ops_path / "backups"
        if backups_dir.exists() and not _is_link_or_reparse(backups_dir) and backups_dir.is_dir():
            try:
                for entry in sorted(os.scandir(backups_dir), key=lambda e: e.name):
                    found.append((Path(entry.path), "backup_entry", None))
            except OSError:
                pass

    if include_runs:
        runs_dir = ops_path / "runs"
        if runs_dir.exists() and not _is_link_or_reparse(runs_dir) and runs_dir.is_dir():
            try:
                for entry in sorted(os.scandir(runs_dir), key=lambda e: e.name):
                    found.append((Path(entry.path), "run_entry", None))
            except OSError:
                pass

    if worktree_root is not None:
        wt_root = Path(worktree_root)
        if wt_root.exists() and not _is_link_or_reparse(wt_root) and wt_root.is_dir():
            try:
                wt_entries = sorted(os.scandir(wt_root), key=lambda e: e.name)
            except OSError:
                wt_entries = []
            for wt_entry in wt_entries:
                wt_path = Path(wt_entry.path)
                if _is_link_or_reparse(wt_path):
                    target_candidate = wt_path / "target"
                    found.append((target_candidate, "cargo_target", wt_path))
                    continue
                try:
                    if not wt_entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                direct_target = wt_path / "target"
                if direct_target.exists() or _is_link_or_reparse(direct_target):
                    if _is_link_or_reparse(direct_target) or direct_target.is_dir():
                        found.append((direct_target, "cargo_target", wt_path))
                crates_dir = wt_path / "crates"
                if crates_dir.exists() and not _is_link_or_reparse(crates_dir) and crates_dir.is_dir():
                    try:
                        crate_entries = sorted(os.scandir(crates_dir), key=lambda e: e.name)
                    except OSError:
                        crate_entries = []
                    for crate_entry in crate_entries:
                        crate_path = Path(crate_entry.path)
                        if _is_link_or_reparse(crate_path):
                            found.append((crate_path / "target", "cargo_target", wt_path))
                            continue
                        try:
                            if not crate_entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        crate_target = crate_path / "target"
                        if crate_target.exists() or _is_link_or_reparse(crate_target):
                            if _is_link_or_reparse(crate_target) or crate_target.is_dir():
                                found.append((crate_target, "cargo_target", wt_path))

    found.sort(key=lambda item: (item[1], str(item[0])))
    return found, latest_subwaves


def _is_live_operational(cand_path: Path, ops_path: Path) -> bool:
    if cand_path.name.lower() in _LIVE_OPS_NAMES:
        return True
    try:
        rel = cand_path.relative_to(ops_path)
    except ValueError:
        return False
    if rel.parts and rel.parts[0].lower() in _LIVE_OPS_NAMES:
        return True
    return False


def _parse_code_graph_max_bytes(
    explicit_mb: float | int | str | None,
    env_map: Mapping[str, str],
) -> int:
    if explicit_mb is not None:
        try:
            val = float(explicit_mb)
            if math.isfinite(val) and val > 0.0:
                return max(1, int(val * _BYTES_PER_MB))
        except (TypeError, ValueError):
            pass
    raw = env_map.get(_CODE_GRAPH_MAX_MB_ENV)
    if raw is not None and str(raw).strip() != "":
        try:
            val = float(str(raw).strip())
            if math.isfinite(val) and val > 0.0:
                return max(1, int(val * _BYTES_PER_MB))
        except ValueError:
            pass
    return int(DEFAULT_CODE_GRAPH_MAX_MB * _BYTES_PER_MB)


def _audit_and_reap_code_graph(
    ops_path: Path,
    *,
    apply: bool,
    now_ts: float,
    min_age: float,
    min_age_seconds: float,
    max_code_graph_bytes: int,
    disk_status: str,
    protect_lower: set[str],
    candidates: list[dict[str, Any]],
    protected: list[dict[str, Any]],
    deleted: list[dict[str, Any]],
    errors: list[dict[str, Any]],
) -> None:
    """Audit (and optionally reap) oversized or stale-under-pressure code_graph.db + sidecars."""
    cache_dir = ops_path / "cache"
    if not cache_dir.exists() and not _is_link_or_reparse(cache_dir):
        return
    if _is_link_or_reparse(cache_dir):
        protected.append(
            {
                "path": str(cache_dir / "code_graph.db"),
                "kind": "code_graph_db",
                "reason_code": "reparse_or_symlink",
                "reason": "Cache directory is a symlink or reparse point.",
                "size_bytes": 0,
            }
        )
        return
    if not cache_dir.is_dir():
        return

    members: list[tuple[Path, str]] = []
    for suffix, kind in (
        ("", "code_graph_db"),
        ("-wal", "code_graph_sidecar"),
        ("-shm", "code_graph_sidecar"),
    ):
        cand = cache_dir / f"code_graph.db{suffix}"
        if cand.exists() or _is_link_or_reparse(cand):
            members.append((cand, kind))
    if not members:
        return

    if "code_graph" in protect_lower or "code_graph.db" in protect_lower:
        for cand, kind in members:
            size_bytes = 0 if _is_link_or_reparse(cand) else _inspect_tree(cand)[0]
            protected.append(
                {
                    "path": str(cand),
                    "kind": kind,
                    "reason_code": "protected_name",
                    "reason": "Matches protected name: code_graph.db.",
                    "size_bytes": size_bytes,
                }
            )
        return

    non_link_members: list[tuple[Path, str, int, float]] = []
    total_size = 0
    newest_mtime = 0.0
    for cand, kind in members:
        if _is_link_or_reparse(cand):
            protected.append(
                {
                    "path": str(cand),
                    "kind": kind,
                    "reason_code": "reparse_or_symlink",
                    "reason": "Candidate is a symlink or reparse point.",
                    "size_bytes": 0,
                }
            )
            continue
        try:
            st = os.lstat(cand)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        size_bytes = int(st.st_size)
        mtime = float(st.st_mtime)
        total_size += size_bytes
        newest_mtime = max(newest_mtime, mtime)
        non_link_members.append((cand, kind, size_bytes, mtime))

    if not non_link_members:
        return

    age_seconds = max(0.0, now_ts - newest_mtime)
    oversized = total_size > max_code_graph_bytes
    under_pressure = disk_status in {"warn", "block"}
    stale_under_pressure = under_pressure and age_seconds >= min_age_seconds

    if not oversized and not stale_under_pressure:
        reason_code = "too_recent" if under_pressure else "code_graph_within_bounds"
        reason = (
            f"Under disk pressure ({disk_status}) but newest mtime is "
            f"{age_seconds / 3600.0:.2f}h old (< min_age_hours={min_age:.2f}h)."
            if under_pressure
            else (
                f"Within size cap ({total_size} <= {max_code_graph_bytes} bytes) "
                f"and disk status is {disk_status}."
            )
        )
        for cand, kind, size_bytes, _ in non_link_members:
            protected.append(
                {
                    "path": str(cand),
                    "kind": kind,
                    "reason_code": reason_code,
                    "reason": reason,
                    "size_bytes": size_bytes,
                }
            )
        return

    trigger_reason = (
        "oversized_code_graph" if oversized else "stale_code_graph_disk_pressure"
    )
    main_db_failed = False
    for cand, kind, size_bytes, _ in non_link_members:
        entry: dict[str, Any] = {
            "path": str(cand),
            "kind": kind,
            "reason_code": trigger_reason,
            "size_bytes": size_bytes,
            "size_gb": round(size_bytes / _BYTES_PER_GB, 4),
            "age_hours": round(age_seconds / 3600.0, 2),
        }
        candidates.append(entry)
        if not apply:
            continue
        if kind == "code_graph_sidecar" and main_db_failed:
            errors.append(
                {
                    "path": str(cand),
                    "kind": kind,
                    "error": "Skipped sidecar deletion because main code_graph.db could not be unlinked.",
                }
            )
            continue
        try:
            if _is_link_or_reparse(cand):
                raise OSError("refusing to delete symlink or reparse point")
            cand.unlink()
        except OSError as exc:
            if kind == "code_graph_db":
                main_db_failed = True
            errors.append(
                {
                    "path": str(cand),
                    "kind": kind,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        else:
            deleted.append(entry)


def _is_protected_ops_bloat_path(path: Path, ops_path: Path) -> str | None:
    """Return a protection reason string if *path* must never be pruned by ops bloat GC."""
    name_lower = path.name.lower()
    if name_lower in _PROTECTED_TELEMETRY_NAMES:
        return f"protected_telemetry:{name_lower}"
    if name_lower in _PROTECTED_CONSENT_NAMES:
        return f"protected_consent:{name_lower}"
    try:
        rel_parts = tuple(part.lower() for part in path.relative_to(ops_path).parts)
    except ValueError:
        rel_parts = ()
    for part in rel_parts:
        if part in _PROTECTED_TELEMETRY_NAMES:
            return f"protected_telemetry:{part}"
        if part in _PROTECTED_CONSENT_NAMES:
            return f"protected_consent:{part}"
    if rel_parts and rel_parts[0] == "shifts":
        if len(rel_parts) == 2 and rel_parts[1] not in {"archive", "archived"}:
            return "protected_active_shift_card"
        if len(rel_parts) >= 2 and rel_parts[1] == "active":
            return "protected_active_shift_card"
    return None


def _delete_ops_entry(path: Path) -> None:
    """Delete a file or directory without following symlinks or reparse points."""
    if _is_link_or_reparse(path):
        raise OSError("refusing to delete symlink or reparse point")
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode):
        _safe_rmtree(path)
    else:
        path.unlink()


def consolidate_ops_cache(
    ops_root: str | Path,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """Consolidate legacy ``<ops_root>/.cache`` into ``<ops_root>/cache``.

    Refuses to traverse or delete symlinks/reparse points and never overwrites
    newer destination files.
    """
    ops_path = Path(ops_root)
    src_root = ops_path / ".cache"
    dst_root = ops_path / "cache"
    moved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    removed_empty_dir = False

    if not src_root.exists() and not _is_link_or_reparse(src_root):
        return {
            "ok": True,
            "moved": moved,
            "removed_empty_dir": removed_empty_dir,
            "skipped": skipped,
            "errors": errors,
        }

    if _is_link_or_reparse(src_root):
        msg = "Source .cache is a symlink or reparse point; refusing to consolidate."
        skipped.append({"path": str(src_root), "reason": "reparse_or_symlink"})
        errors.append({"path": str(src_root), "kind": "ops_cache_consolidation", "error": msg})
        return {
            "ok": False,
            "moved": moved,
            "removed_empty_dir": removed_empty_dir,
            "skipped": skipped,
            "errors": errors,
        }

    if not src_root.is_dir():
        msg = "Source .cache is not a directory; refusing to consolidate."
        skipped.append({"path": str(src_root), "reason": "not_a_directory"})
        errors.append({"path": str(src_root), "kind": "ops_cache_consolidation", "error": msg})
        return {
            "ok": False,
            "moved": moved,
            "removed_empty_dir": removed_empty_dir,
            "skipped": skipped,
            "errors": errors,
        }

    if _is_link_or_reparse(dst_root):
        msg = "Destination cache is a symlink or reparse point; refusing to consolidate."
        skipped.append({"path": str(dst_root), "reason": "reparse_or_symlink"})
        errors.append({"path": str(dst_root), "kind": "ops_cache_consolidation", "error": msg})
        return {
            "ok": False,
            "moved": moved,
            "removed_empty_dir": removed_empty_dir,
            "skipped": skipped,
            "errors": errors,
        }

    for current_root, dirnames, filenames in os.walk(src_root, topdown=True, followlinks=False):
        current_path = Path(current_root)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            dpath = current_path / dname
            if _is_link_or_reparse(dpath):
                skipped.append({"path": str(dpath), "reason": "reparse_or_symlink"})
                errors.append(
                    {
                        "path": str(dpath),
                        "kind": "ops_cache_consolidation",
                        "error": "Refusing to descend into symlink or reparse directory.",
                    }
                )
            else:
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            src_file = current_path / fname
            if _is_link_or_reparse(src_file):
                skipped.append({"path": str(src_file), "reason": "reparse_or_symlink"})
                continue
            rel = src_file.relative_to(src_root)
            dst_file = dst_root / rel
            if _is_link_or_reparse(dst_file):
                skipped.append({"path": str(src_file), "reason": "dest_reparse_or_symlink"})
                errors.append(
                    {
                        "path": str(dst_file),
                        "kind": "ops_cache_consolidation",
                        "error": "Destination is a symlink or reparse point.",
                    }
                )
                continue
            try:
                src_st = os.lstat(src_file)
            except OSError as exc:
                errors.append(
                    {
                        "path": str(src_file),
                        "kind": "ops_cache_consolidation",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue

            if dst_file.exists():
                try:
                    dst_st = os.lstat(dst_file)
                except OSError as exc:
                    errors.append(
                        {
                            "path": str(dst_file),
                            "kind": "ops_cache_consolidation",
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    continue
                if dst_st.st_mtime >= src_st.st_mtime:
                    skip_entry: dict[str, Any] = {
                        "src": str(src_file),
                        "dst": str(dst_file),
                        "reason": "dest_newer_or_equal",
                        "removed_stale_source": False,
                    }
                    if apply:
                        try:
                            src_file.unlink()
                            skip_entry["removed_stale_source"] = True
                        except OSError as exc:
                            errors.append(
                                {
                                    "path": str(src_file),
                                    "kind": "ops_cache_consolidation",
                                    "error": f"{type(exc).__name__}: {exc}",
                                }
                            )
                    skipped.append(skip_entry)
                    continue

            move_entry = {
                "src": str(src_file),
                "dst": str(dst_file),
                "size_bytes": int(src_st.st_size),
            }
            if apply:
                try:
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src_file), str(dst_file))
                except OSError as exc:
                    errors.append(
                        {
                            "path": str(src_file),
                            "kind": "ops_cache_consolidation",
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    continue
            moved.append(move_entry)

    if apply:
        for current_root, _, _ in os.walk(src_root, topdown=False, followlinks=False):
            current_path = Path(current_root)
            try:
                if not any(os.scandir(current_path)):
                    current_path.rmdir()
                    if current_path == src_root:
                        removed_empty_dir = True
            except OSError:
                continue

    return {
        "ok": len(errors) == 0,
        "moved": moved,
        "removed_empty_dir": removed_empty_dir,
        "skipped": skipped,
        "errors": errors,
    }


def reap_ops_bloat(
    ops_root: str | Path,
    *,
    apply: bool = False,
    max_tool_spools: int = DEFAULT_MAX_TOOL_SPOOLS,
    max_archived_shifts: int = DEFAULT_MAX_ARCHIVED_SHIFTS,
    podcasts_ttl_hours: float = DEFAULT_PODCASTS_TTL_HOURS,
    podcasts_max_mb: float = DEFAULT_PODCASTS_MAX_MB,
    active_session_start_epoch: float | None = None,
    min_stale_binary_age_seconds: float = 0.0,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Prune bounded operational bloat under *ops_root*.

    Dry-run by default (``apply=False`` performs zero deletions).
    """
    ops_path = Path(ops_root)
    now_ts = time.time() if now_epoch is None else float(now_epoch)
    candidates: list[dict[str, Any]] = []
    protected: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    spools_trimmed: list[dict[str, Any]] = []
    archived_shifts_trimmed: list[dict[str, Any]] = []
    podcasts_trimmed: list[dict[str, Any]] = []
    stale_binaries_removed: list[dict[str, Any]] = []

    cache_consolidation = consolidate_ops_cache(ops_path, apply=apply)
    errors.extend(cache_consolidation["errors"])

    def _record_candidate(
        entry_path: Path,
        kind: str,
        reason_code: str,
        size_bytes: int,
        mtime: float,
        bucket: list[dict[str, Any]],
    ) -> None:
        item: dict[str, Any] = {
            "path": str(entry_path),
            "kind": kind,
            "reason_code": reason_code,
            "size_bytes": size_bytes,
            "age_hours": round(max(0.0, now_ts - mtime) / 3600.0, 2),
        }
        candidates.append(item)
        bucket.append(item)
        if apply:
            try:
                _delete_ops_entry(entry_path)
            except OSError as exc:
                errors.append(
                    {
                        "path": str(entry_path),
                        "kind": kind,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
            else:
                deleted.append(item)

    def _trim_bounded_dir(
        target_dir: Path,
        keep_count: int,
        kind: str,
        reason_code: str,
        bucket: list[dict[str, Any]],
    ) -> None:
        if not target_dir.exists() and not _is_link_or_reparse(target_dir):
            return
        if _is_link_or_reparse(target_dir):
            protected.append(
                {
                    "path": str(target_dir),
                    "kind": kind,
                    "reason_code": "reparse_or_symlink",
                    "reason": "Directory is a symlink or reparse point.",
                    "size_bytes": 0,
                }
            )
            return
        if not target_dir.is_dir():
            return
        items: list[tuple[Path, int, float]] = []
        try:
            with os.scandir(target_dir) as it:
                for entry in it:
                    ep = Path(entry.path)
                    if _is_link_or_reparse(ep):
                        protected.append(
                            {
                                "path": str(ep),
                                "kind": kind,
                                "reason_code": "reparse_or_symlink",
                                "reason": "Entry is a symlink or reparse point.",
                                "size_bytes": 0,
                            }
                        )
                        continue
                    protect_reason = _is_protected_ops_bloat_path(ep, ops_path)
                    if protect_reason is not None:
                        protected.append(
                            {
                                "path": str(ep),
                                "kind": kind,
                                "reason_code": protect_reason,
                                "reason": f"Protected ops path ({protect_reason}).",
                                "size_bytes": 0,
                            }
                        )
                        continue
                    size_bytes, newest_mtime = _inspect_tree(ep)
                    items.append((ep, size_bytes, newest_mtime))
        except OSError as exc:
            errors.append(
                {
                    "path": str(target_dir),
                    "kind": kind,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            return
        items.sort(key=lambda t: (-t[2], t[0].name))
        limit = max(0, int(keep_count))
        for ep, size_bytes, newest_mtime in items[limit:]:
            _record_candidate(ep, kind, reason_code, size_bytes, newest_mtime, bucket)

    # 1. Bounded retention on <ops_root>/tool_spools.
    _trim_bounded_dir(
        ops_path / "tool_spools",
        max_tool_spools,
        "tool_spool",
        "tool_spools_retention",
        spools_trimmed,
    )

    # 2. Bounded retention on <ops_root>/shifts/archive and shifts/archived.
    for archive_name in ("archive", "archived"):
        _trim_bounded_dir(
            ops_path / "shifts" / archive_name,
            max_archived_shifts,
            "archived_shift",
            "archived_shifts_retention",
            archived_shifts_trimmed,
        )

    # 3. TTL and size-cap retention on <ops_root>/podcasts.
    podcasts_dir = ops_path / "podcasts"
    if podcasts_dir.exists() or _is_link_or_reparse(podcasts_dir):
        if _is_link_or_reparse(podcasts_dir):
            protected.append(
                {
                    "path": str(podcasts_dir),
                    "kind": "podcast",
                    "reason_code": "reparse_or_symlink",
                    "reason": "Podcasts directory is a symlink or reparse point.",
                    "size_bytes": 0,
                }
            )
        elif podcasts_dir.is_dir():
            podcast_items: list[tuple[Path, int, float]] = []
            try:
                with os.scandir(podcasts_dir) as it:
                    for entry in it:
                        ep = Path(entry.path)
                        if _is_link_or_reparse(ep):
                            protected.append(
                                {
                                    "path": str(ep),
                                    "kind": "podcast",
                                    "reason_code": "reparse_or_symlink",
                                    "reason": "Entry is a symlink or reparse point.",
                                    "size_bytes": 0,
                                }
                            )
                            continue
                        protect_reason = _is_protected_ops_bloat_path(ep, ops_path)
                        if protect_reason is not None:
                            protected.append(
                                {
                                    "path": str(ep),
                                    "kind": "podcast",
                                    "reason_code": protect_reason,
                                    "reason": f"Protected ops path ({protect_reason}).",
                                    "size_bytes": 0,
                                }
                            )
                            continue
                        size_bytes, newest_mtime = _inspect_tree(ep)
                        podcast_items.append((ep, size_bytes, newest_mtime))
            except OSError as exc:
                errors.append(
                    {
                        "path": str(podcasts_dir),
                        "kind": "podcast",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
            else:
                ttl_seconds = max(0.0, float(podcasts_ttl_hours)) * 3600.0
                max_bytes = max(0.0, float(podcasts_max_mb)) * _BYTES_PER_MB
                survivors: list[tuple[Path, int, float]] = []
                for ep, size_bytes, newest_mtime in sorted(
                    podcast_items, key=lambda t: (-t[2], t[0].name)
                ):
                    if (now_ts - newest_mtime) > ttl_seconds:
                        _record_candidate(
                            ep,
                            "podcast",
                            "podcast_ttl_expired",
                            size_bytes,
                            newest_mtime,
                            podcasts_trimmed,
                        )
                    else:
                        survivors.append((ep, size_bytes, newest_mtime))
                running_bytes = 0
                for ep, size_bytes, newest_mtime in survivors:
                    if running_bytes + size_bytes > max_bytes:
                        _record_candidate(
                            ep,
                            "podcast",
                            "podcast_size_exceeded",
                            size_bytes,
                            newest_mtime,
                            podcasts_trimmed,
                        )
                    else:
                        running_bytes += size_bytes

    # 4. Remove stale `.stale.*` files under <ops_root>.
    if ops_path.exists() and not _is_link_or_reparse(ops_path) and ops_path.is_dir():
        min_stale_age = max(0.0, float(min_stale_binary_age_seconds))
        for current_root, dirnames, filenames in os.walk(ops_path, topdown=True, followlinks=False):
            current_path = Path(current_root)
            dirnames[:] = [
                d for d in sorted(dirnames) if not _is_link_or_reparse(current_path / d)
            ]
            for fname in sorted(filenames):
                if ".stale." not in fname.lower():
                    continue
                fpath = current_path / fname
                if _is_link_or_reparse(fpath):
                    protected.append(
                        {
                            "path": str(fpath),
                            "kind": "stale_binary",
                            "reason_code": "reparse_or_symlink",
                            "reason": "File is a symlink or reparse point.",
                            "size_bytes": 0,
                        }
                    )
                    continue
                protect_reason = _is_protected_ops_bloat_path(fpath, ops_path)
                if protect_reason is not None:
                    protected.append(
                        {
                            "path": str(fpath),
                            "kind": "stale_binary",
                            "reason_code": protect_reason,
                            "reason": f"Protected ops path ({protect_reason}).",
                            "size_bytes": 0,
                        }
                    )
                    continue
                try:
                    st = os.lstat(fpath)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                mtime = float(st.st_mtime)
                is_stale = (
                    mtime < float(active_session_start_epoch)
                    if active_session_start_epoch is not None
                    else (now_ts - mtime) > min_stale_age
                )
                if not is_stale:
                    protected.append(
                        {
                            "path": str(fpath),
                            "kind": "stale_binary",
                            "reason_code": "newer_than_session_start",
                            "reason": "File is not older than the stale binary cutoff.",
                            "size_bytes": int(st.st_size),
                        }
                    )
                    continue
                _record_candidate(
                    fpath,
                    "stale_binary",
                    "stale_binary_cleanup",
                    int(st.st_size),
                    mtime,
                    stale_binaries_removed,
                )

    return {
        "ok": len(errors) == 0,
        "dry_run": not apply,
        "cache_consolidation": cache_consolidation,
        "spools_trimmed": spools_trimmed,
        "archived_shifts_trimmed": archived_shifts_trimmed,
        "podcasts_trimmed": podcasts_trimmed,
        "stale_binaries_removed": stale_binaries_removed,
        "candidates": candidates,
        "protected": protected,
        "deleted": deleted,
        "errors": errors,
    }


def audit_and_reap_ops(
    ops_root: str | Path,
    *,
    apply: bool = False,
    min_age_hours: float = DEFAULT_MIN_AGE_HOURS,
    protect_names: Iterable[str] = (),
    shifts_dirs: Sequence[str | Path] | None = None,
    include_backups: bool = False,
    include_runs: bool = False,
    worktree_root: str | Path | None = None,
    repo_root: str | Path | None = None,
    now_epoch: float | None = None,
    code_graph_max_mb: float | None = None,
    env: Mapping[str, str] | None = None,
    max_tool_spools: int = DEFAULT_MAX_TOOL_SPOOLS,
    max_archived_shifts: int = DEFAULT_MAX_ARCHIVED_SHIFTS,
    podcasts_ttl_hours: float = DEFAULT_PODCASTS_TTL_HOURS,
    podcasts_max_mb: float = DEFAULT_PODCASTS_MAX_MB,
    active_session_start_epoch: float | None = None,
    min_stale_binary_age_seconds: float = 0.0,
) -> dict[str, Any]:
    """Audit (and optionally reap) stale operational artifacts under *ops_root*.

    Dry-run by default (`apply=False` performs zero deletions).
    """
    env_map = os.environ if env is None else env
    ops_path = Path(ops_root)
    repo_path = Path(repo_root) if repo_root is not None else None
    wt_root_path = Path(worktree_root) if worktree_root is not None else None
    now_ts = time.time() if now_epoch is None else float(now_epoch)
    min_age = float(min_age_hours)
    min_age_seconds = max(0.0, min_age) * 3600.0
    max_code_graph_bytes = _parse_code_graph_max_bytes(code_graph_max_mb, env_map)

    disk_before = check_disk_space(ops_path, env=env_map)

    scan_dirs: list[Path] = [ops_path / "shifts"]
    if repo_path is not None:
        scan_dirs.append(repo_path / ".ops" / "shifts")
    if shifts_dirs is not None:
        for extra in shifts_dirs:
            scan_dirs.append(Path(extra))

    base_dir = repo_path if repo_path is not None else ops_path.parent
    active_refs, shift_scan_errors = _scan_shifts_dirs(scan_dirs, base_dir=base_dir)

    protected_lower = {name.lower() for name in PROTECTED_WAVE_NAMES}
    for name in protect_names:
        cleaned = str(name).strip().lower()
        if cleaned:
            protected_lower.add(cleaned)

    active_subwave_prefix = _read_active_subwave_prefix(ops_path, repo_path)

    raw_candidates, latest_subwaves = _discover_candidates(
        ops_path,
        include_backups=include_backups,
        include_runs=include_runs,
        worktree_root=wt_root_path,
        protected_lower=protected_lower,
    )

    candidates: list[dict[str, Any]] = []
    protected: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = [
        {"path": err["path"], "kind": "shift_card_scan", "error": err["error"]}
        for err in shift_scan_errors
    ]

    for cand_path, kind, parent_wt in raw_candidates:
        # 1. Symlinks and Windows reparse points / junctions (never follow or delete).
        if _is_link_or_reparse(cand_path) or (
            parent_wt is not None and _is_link_or_reparse(parent_wt)
        ):
            protected.append(
                {
                    "path": str(cand_path),
                    "kind": kind,
                    "reason_code": "reparse_or_symlink",
                    "reason": "Candidate or parent worktree is a symlink or reparse point.",
                    "size_bytes": 0,
                }
            )
            continue

        # 2. Protected wave/user names (sub-wave scoped for protected containers).
        cand_norm = _normalize_path_key(cand_path)
        if kind == "sub_wave_dir":
            cand_name_lower = cand_path.name.lower()
            if cand_name_lower in protected_lower:
                size_bytes, _ = _inspect_tree(cand_path)
                protected.append(
                    {
                        "path": str(cand_path),
                        "kind": kind,
                        "reason_code": "protected_name",
                        "reason": f"Matches protected name: {cand_name_lower}.",
                        "size_bytes": size_bytes,
                    }
                )
                continue
            sub_key = _parse_subwave_key(cand_path.name)
            sub_prefix = f"wave{sub_key[0]}" if sub_key is not None else ""
            if active_subwave_prefix and sub_prefix == active_subwave_prefix:
                size_bytes, _ = _inspect_tree(cand_path)
                protected.append(
                    {
                        "path": str(cand_path),
                        "kind": kind,
                        "reason_code": "active_subwave",
                        "reason": f"Matches active_wave.phase ({active_subwave_prefix}).",
                        "size_bytes": size_bytes,
                    }
                )
                continue
            if cand_norm in latest_subwaves:
                size_bytes, _ = _inspect_tree(cand_path)
                protected.append(
                    {
                        "path": str(cand_path),
                        "kind": kind,
                        "reason_code": "latest_subwave",
                        "reason": f"Preserving latest numbered sub-wave ({latest_subwaves[cand_norm]}).",
                        "size_bytes": size_bytes,
                    }
                )
                continue
        else:
            path_parts_lower = {part.lower() for part in cand_path.parts}
            matched_protected = sorted(protected_lower & path_parts_lower)
            if matched_protected:
                size_bytes, _ = _inspect_tree(cand_path)
                protected.append(
                    {
                        "path": str(cand_path),
                        "kind": kind,
                        "reason_code": "protected_name",
                        "reason": f"Matches protected name: {', '.join(matched_protected)}.",
                        "size_bytes": size_bytes,
                    }
                )
                continue

        # 3. Live operational dirs/files.
        if _is_live_operational(cand_path, ops_path):
            size_bytes, _ = _inspect_tree(cand_path)
            protected.append(
                {
                    "path": str(cand_path),
                    "kind": kind,
                    "reason_code": "live_operational_dir",
                    "reason": "Matches a live operational directory or protected ops path.",
                    "size_bytes": size_bytes,
                }
            )
            continue

        # 4. Active (non-terminal) shift-card references (bidirectional containment).
        parent_wt_norm = _normalize_path_key(parent_wt) if parent_wt is not None else ""
        ref_match = next(
            (
                ref
                for ref in active_refs
                if _paths_overlap(cand_norm, ref)
                or (parent_wt_norm and _paths_overlap(parent_wt_norm, ref))
            ),
            None,
        )
        if ref_match is not None:
            size_bytes, _ = _inspect_tree(cand_path)
            protected.append(
                {
                    "path": str(cand_path),
                    "kind": kind,
                    "reason_code": "active_shift_ref",
                    "reason": f"Referenced by an active shift card ({ref_match}).",
                    "size_bytes": size_bytes,
                }
            )
            continue

        # 5. Corrupt/unreadable shift card fail-closed guard.
        if shift_scan_errors:
            size_bytes, _ = _inspect_tree(cand_path)
            protected.append(
                {
                    "path": str(cand_path),
                    "kind": kind,
                    "reason_code": "corrupt_shift_card",
                    "reason": "One or more shift card files could not be parsed; failing closed.",
                    "size_bytes": size_bytes,
                }
            )
            continue

        # 6. Minimum age check across candidate and all nested entries (no symlink follow).
        size_bytes, newest_mtime = _inspect_tree(cand_path)
        age_seconds = now_ts - newest_mtime
        if age_seconds < min_age_seconds:
            protected.append(
                {
                    "path": str(cand_path),
                    "kind": kind,
                    "reason_code": "too_recent",
                    "reason": (
                        f"Newest mtime is {max(0.0, age_seconds) / 3600.0:.2f}h old "
                        f"(< min_age_hours={min_age:.2f}h)."
                    ),
                    "size_bytes": size_bytes,
                }
            )
            continue

        entry: dict[str, Any] = {
            "path": str(cand_path),
            "kind": kind,
            "size_bytes": size_bytes,
            "size_gb": round(size_bytes / _BYTES_PER_GB, 4),
            "age_hours": round(max(0.0, age_seconds) / 3600.0, 2),
        }
        candidates.append(entry)

        if apply:
            try:
                if _is_link_or_reparse(cand_path):
                    raise OSError("refusing to delete symlink or reparse point")
                st = os.lstat(cand_path)
                if stat.S_ISDIR(st.st_mode):
                    _safe_rmtree(cand_path)
                else:
                    cand_path.unlink()
            except OSError as exc:
                errors.append(
                    {
                        "path": str(cand_path),
                        "kind": kind,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
            else:
                deleted.append(entry)

    _audit_and_reap_code_graph(
        ops_path,
        apply=apply,
        now_ts=now_ts,
        min_age=min_age,
        min_age_seconds=min_age_seconds,
        max_code_graph_bytes=max_code_graph_bytes,
        disk_status=str(disk_before.get("status", "ok")),
        protect_lower=protected_lower,
        candidates=candidates,
        protected=protected,
        deleted=deleted,
        errors=errors,
    )

    ops_bloat = reap_ops_bloat(
        ops_path,
        apply=apply,
        max_tool_spools=max_tool_spools,
        max_archived_shifts=max_archived_shifts,
        podcasts_ttl_hours=podcasts_ttl_hours,
        podcasts_max_mb=podcasts_max_mb,
        active_session_start_epoch=active_session_start_epoch,
        min_stale_binary_age_seconds=min_stale_binary_age_seconds,
        now_epoch=now_ts,
    )

    candidates.sort(key=lambda item: item["path"])
    protected.sort(key=lambda item: item["path"])
    deleted.sort(key=lambda item: item["path"])

    reclaimable_bytes = sum(int(item["size_bytes"]) for item in candidates)
    reclaimed_bytes = sum(int(item["size_bytes"]) for item in deleted)
    disk_after = check_disk_space(ops_path, env=env_map)

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": len(errors) == 0 and bool(ops_bloat["ok"]),
        "dry_run": not apply,
        "ops_root": str(ops_path),
        "min_age_hours": min_age,
        "candidates": candidates,
        "protected": protected,
        "deleted": deleted,
        "errors": errors,
        "ops_bloat": ops_bloat,
        "reclaimable_bytes": reclaimable_bytes,
        "reclaimable_gb": round(reclaimable_bytes / _BYTES_PER_GB, 4),
        "reclaimed_bytes": reclaimed_bytes,
        "reclaimed_gb": round(reclaimed_bytes / _BYTES_PER_GB, 4),
        "disk_before": disk_before,
        "disk_after": disk_after,
        "timestamp_utc": _utc_now_iso(),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.disk_guard",
        description="Fractalpus disk-space guard, shared Cargo target resolver, and ops reaper.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser("check", help="Check free disk space.")
    check_p.add_argument("--path", default=".", help="Path to inspect (default: current dir).")
    check_p.add_argument("--warn-gb", type=float, default=None, help="Warning threshold in GB.")
    check_p.add_argument("--block-gb", type=float, default=None, help="Block threshold in GB.")
    check_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    cargo_p = sub.add_parser("cargo-target", help="Resolve shared Cargo target directory.")
    cargo_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    reap_p = sub.add_parser("reap", help="Audit or reap stale ops artifacts (dry-run by default).")
    reap_p.add_argument("--ops-root", required=True, help="Path to .ops root directory.")
    reap_p.add_argument("--worktree-root", default=None, help="Optional worktree root for stale Cargo target/ dirs.")
    reap_p.add_argument("--repo-root", default=None, help="Optional repo root for scanning <repo>/.ops/shifts.")
    reap_p.add_argument(
        "--shifts-dir",
        action="extend",
        nargs="+",
        default=None,
        help="Additional shifts directory(ies) to scan for active refs.",
    )
    reap_p.add_argument(
        "--min-age-hours",
        type=float,
        default=DEFAULT_MIN_AGE_HOURS,
        help=f"Minimum age in hours before reaping (default: {DEFAULT_MIN_AGE_HOURS}).",
    )
    reap_p.add_argument(
        "--code-graph-max-mb",
        type=float,
        default=None,
        help=(
            "Maximum allowed size (MiB) for <ops_root>/cache/code_graph.db + sidecars "
            f"(default: {DEFAULT_CODE_GRAPH_MAX_MB} or {_CODE_GRAPH_MAX_MB_ENV})."
        ),
    )
    reap_p.add_argument(
        "--protect",
        action="extend",
        nargs="+",
        default=None,
        help="Additional directory/wave name(s) to protect.",
    )
    reap_p.add_argument("--include-backups", action="store_true", help="Include <ops_root>/backups/*.")
    reap_p.add_argument("--include-runs", action="store_true", help="Include <ops_root>/runs/*.")
    reap_p.add_argument("--apply", action="store_true", help="Delete eligible candidates (otherwise dry-run).")
    reap_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for fractalpus.disk_guard."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "check":
        result = check_disk_space(
            args.path,
            warn_gb=args.warn_gb,
            block_gb=args.block_gb,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            free_gb = result["free_gb"]
            free_str = "unknown" if free_gb is None else f"{free_gb:.2f}GB"
            print(
                f"disk_guard check: status={result['status']} "
                f"free={free_str} "
                f"(warn={result['warn_gb']:.2f}GB block={result['block_gb']:.2f}GB) "
                f"path={result['checked_path']}"
            )
            if result["warning"]:
                print(f"warning: {result['warning']}")
            if result["blocked"]:
                for line in result["remediation"]:
                    print(f"  remediate: {line}")
        return 2 if result["blocked"] else 0

    if args.command == "cargo-target":
        result = resolve_shared_cargo_target_dir()
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"CARGO_TARGET_DIR={result['path']} (source={result['source']}, exists={result['exists']})")
            print(f"  powershell: {result['shell_exports']['powershell']}")
            print(f"  bash:       {result['shell_exports']['bash']}")
        return 0

    if args.command == "reap":
        result = audit_and_reap_ops(
            args.ops_root,
            apply=bool(args.apply),
            min_age_hours=args.min_age_hours,
            protect_names=args.protect or (),
            shifts_dirs=args.shifts_dir,
            include_backups=bool(args.include_backups),
            include_runs=bool(args.include_runs),
            worktree_root=args.worktree_root,
            repo_root=args.repo_root,
            code_graph_max_mb=args.code_graph_max_mb,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            mode = "DRY-RUN" if result["dry_run"] else "APPLY"
            print(
                f"disk_guard reap [{mode}]: ok={result['ok']} "
                f"candidates={len(result['candidates'])} "
                f"protected={len(result['protected'])} "
                f"deleted={len(result['deleted'])} "
                f"errors={len(result['errors'])} "
                f"reclaimable={result['reclaimable_gb']:.4f}GB "
                f"reclaimed={result['reclaimed_gb']:.4f}GB"
            )
        return 0 if result["ok"] else 1

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
