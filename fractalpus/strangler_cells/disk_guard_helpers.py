"""Cohesive pure & filesystem helper cells extracted from ``disk_guard.py``.

HS-3 #9361 strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.disk_guard`` at module
  load time. Pure Python 3.10+ stdlib only.
- Uses ``datetime.timezone.utc`` for Python 3.10+ compatibility.
- Zero ``INVENTED_CAP`` constants.
- Never follows or deletes symlinks / Windows reparse points.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_CODE_GRAPH_MAX_MB = 128.0
_CODE_GRAPH_MAX_MB_ENV = "FRACTALPUS_CODE_GRAPH_MAX_MB"
_BYTES_PER_MB = 1024**2
_BYTES_PER_GB = 1024**3
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_PROTECTED_TELEMETRY_NAMES = frozenset(
    {"degraded_organs.jsonl", "octopus_ledger", "telemetry"}
)
_PROTECTED_CONSENT_NAMES = frozenset(
    {"consent", ".consent", "consent.json", "consent_state.json"}
)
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

__all__ = [
    "DEFAULT_CODE_GRAPH_MAX_MB",
    "_ACTIVE_WAVE_PHASE_RE",
    "_BYTES_PER_GB",
    "_BYTES_PER_MB",
    "_CODE_GRAPH_MAX_MB_ENV",
    "_FILE_ATTRIBUTE_REPARSE_POINT",
    "_LEGACY_WAVE_RE",
    "_LIVE_OPS_NAMES",
    "_PROTECTED_CONSENT_NAMES",
    "_PROTECTED_TELEMETRY_NAMES",
    "_SHIFT_LIST_FIELDS",
    "_SHIFT_PATH_FIELDS",
    "_SUB_WAVE_RE",
    "_TERMINAL_SHIFT_STATUSES",
    "_clear_readonly_and_retry",
    "_collect_shift_refs_from_node",
    "_delete_ops_entry",
    "_discover_candidates",
    "_inspect_tree",
    "_is_entry_active",
    "_is_legacy_wave_name",
    "_is_link_or_reparse",
    "_is_live_operational",
    "_is_protected_ops_bloat_path",
    "_is_windows_platform",
    "_nearest_existing_dir",
    "_normalize_path_key",
    "_parse_code_graph_max_bytes",
    "_parse_subwave_key",
    "_parse_threshold",
    "_paths_overlap",
    "_read_active_subwave_prefix",
    "_safe_home_str",
    "_safe_rmtree",
    "_scan_shifts_dirs",
    "_utc_now_iso",
]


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


def _parse_threshold(
    explicit: float | str | None,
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
    return bool(isinstance(attrs, int) and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT))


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
                if (direct_target.exists() or _is_link_or_reparse(direct_target)) and (
                    _is_link_or_reparse(direct_target) or direct_target.is_dir()
                ):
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
                        if (crate_target.exists() or _is_link_or_reparse(crate_target)) and (
                            _is_link_or_reparse(crate_target) or crate_target.is_dir()
                        ):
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
    return bool(rel.parts and rel.parts[0].lower() in _LIVE_OPS_NAMES)


def _parse_code_graph_max_bytes(
    explicit_mb: float | str | None,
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
