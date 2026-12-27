"""Cross-platform local fixed volume discovery, spillover selection, and pool path builder.

Pure Python 3.10+ standard library implementation with zero hardcoded machine
paths and zero invented concurrency/slot caps.
"""

from __future__ import annotations

import ctypes
import math
import os
import re
import shutil
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_SPILLOVER_HEADROOM_GB = 25.0
SPILLOVER_HEADROOM_ENV = "FRACTALPUS_WORKTREE_SPILLOVER_GB"
POOL_ROOT_OVERRIDE_ENV = "FRACTALPUS_WORKTREE_POOL_ROOT"

_DRIVE_FIXED = 3
_BYTES_PER_GB = float(1024 ** 3)

_LINUX_EXCLUDED_FSTYPES = frozenset(
    {
        "proc",
        "sysfs",
        "devtmpfs",
        "devpts",
        "cgroup",
        "cgroup2",
        "squashfs",
        "overlay",
        "autofs",
        "nfs",
        "nfs4",
        "cifs",
        "smb3",
        "fuse.sshfs",
        "tracefs",
        "securityfs",
        "pstore",
        "mqueue",
        "hugetlbfs",
        "debugfs",
        "efivarfs",
        "bpf",
        "ramfs",
        "tmpfs",
    }
)

_WINDOWS_DRIVE_RE = re.compile(r"^[a-zA-Z]:[\\/]")

__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_SPILLOVER_HEADROOM_GB",
    "SPILLOVER_HEADROOM_ENV",
    "POOL_ROOT_OVERRIDE_ENV",
    "VolumeInfo",
    "discover_local_volumes",
    "select_best_volume",
    "build_pool_paths",
]


def _emit_volume_pool_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit default-ON DecisionContractV1 + DecisionEffectV1 telemetry (fail-open)."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.infra.volume_pool"
    consumer_id = "fractalpus.bus.worktree_pool"
    activation_mechanism = "fractalpus.bus.worktree_pool:resolve_worktree_pool_plan"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"infra:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=None,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class VolumeInfo:
    """Metadata and free-space snapshot for a single local volume."""

    root: str
    writable_base: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    free_gb: float
    device_id: str
    filesystem: str = "unknown"
    is_local_fixed: bool = True
    is_writable: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of all fields."""
        return {
            "root": self.root,
            "writable_base": self.writable_base,
            "total_bytes": self.total_bytes,
            "used_bytes": self.used_bytes,
            "free_bytes": self.free_bytes,
            "free_gb": self.free_gb,
            "device_id": self.device_id,
            "filesystem": self.filesystem,
            "is_local_fixed": self.is_local_fixed,
            "is_writable": self.is_writable,
        }


def _is_windows_platform(platform_name: str | None) -> bool:
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    return plat.startswith("win")


def _extract_usage(usage: Any) -> tuple[int, int, int]:
    if hasattr(usage, "total") and hasattr(usage, "used") and hasattr(usage, "free"):
        return int(usage.total), int(usage.used), int(usage.free)
    total, used, free = usage
    return int(total), int(used), int(free)


def _bytes_to_gb(num_bytes: int) -> float:
    return round(num_bytes / _BYTES_PER_GB, 3)


def _checked_path(value: str | Path) -> str:
    """Reject drive-relative input before normalization can turn C:pool into C:/pool."""
    cleaned = str(value).strip()
    windows_path = PureWindowsPath(cleaned)
    if windows_path.drive and not windows_path.is_absolute():
        raise ValueError(f"drive-relative path is unsafe for pool placement: {cleaned!r}")
    return cleaned


def _normalize_root(path_str: str, is_windows: bool) -> str:
    cleaned = _checked_path(path_str)
    if is_windows or _WINDOWS_DRIVE_RE.match(cleaned):
        p = cleaned.replace("/", "\\")
        if _WINDOWS_DRIVE_RE.match(p):
            return p[:2].upper() + "\\" + p[2:].strip("\\")
        return p.rstrip("\\") or p
    if cleaned == "/":
        return "/"
    return cleaned.rstrip("/") or "/"


def _match_key(path_str: str, is_windows: bool) -> str:
    norm = _normalize_root(path_str, is_windows)
    return norm.lower() if is_windows else norm


def _path_is_under(target: str, root: str, is_windows: bool) -> bool:
    target_key = _match_key(target, is_windows)
    root_key = _match_key(root, is_windows)
    if target_key == root_key:
        return True
    sep = "\\" if is_windows else "/"
    if root_key.endswith(sep):
        return target_key.startswith(root_key)
    return target_key.startswith(root_key + sep)


def _find_best_matching_volume(
    path: str | Path | None,
    volumes: Sequence[VolumeInfo],
    *,
    is_windows: bool,
) -> VolumeInfo | None:
    if path is None:
        return None
    target_str = str(path).strip()
    if not target_str:
        return None
    best: VolumeInfo | None = None
    best_len = -1
    for vol in volumes:
        if _path_is_under(target_str, vol.root, is_windows):
            key_len = len(_match_key(vol.root, is_windows))
            if key_len > best_len:
                best = vol
                best_len = key_len
    return best


def _unescape_mount_path(raw: str) -> str:
    return (
        raw.replace(r"\040", " ")
        .replace(r"\011", "\t")
        .replace(r"\012", "\n")
        .replace(r"\134", "\\")
    )


def _probe_dir_writable(path: str | Path) -> bool:
    candidate = Path(path)
    check_dir = candidate
    while not check_dir.exists():
        parent = check_dir.parent
        if parent == check_dir:
            return False
        check_dir = parent
    if not check_dir.is_dir():
        return False
    probe_path = check_dir / f".fractalpus-probe-{os.getpid()}-{uuid.uuid4().hex}"
    fd: int | None = None
    try:
        # Use a single os.open(O_CREAT|O_EXCL) instead of tempfile.mkstemp because
        # Python's mkstemp loops TMP_MAX times on Windows when os.access(dir, W_OK)
        # returns True for an NTFS read-only root like C:\.
        fd = os.open(str(probe_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        return True
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(str(probe_path))
            except OSError:
                pass


def _user_cache_candidates(env: Mapping[str, str], is_windows: bool) -> list[str]:
    candidates: list[str] = []
    if is_windows:
        local_app_data = env.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            candidates.append(str(PureWindowsPath(local_app_data) / "fractalpus"))
        try:
            home_local = Path.home() / "AppData" / "Local" / "fractalpus"
            candidates.append(str(home_local))
        except RuntimeError:
            pass
    else:
        xdg_cache = env.get("XDG_CACHE_HOME", "").strip()
        if xdg_cache:
            candidates.append(str(PurePosixPath(xdg_cache) / "fractalpus"))
        try:
            candidates.append(str(Path.home() / ".cache" / "fractalpus"))
        except RuntimeError:
            pass
    return candidates


def _resolve_writable_base(
    root: str,
    env: Mapping[str, str],
    *,
    is_windows: bool,
    probe_writable: bool,
) -> tuple[str | None, bool]:
    if not probe_writable:
        return root, True
    if _probe_dir_writable(root):
        return root, True
    for candidate in _user_cache_candidates(env, is_windows):
        if _path_is_under(candidate, root, is_windows) and _probe_dir_writable(candidate):
            return candidate, True
    return None, False


def _get_device_id(root: str, is_windows: bool) -> str:
    try:
        return str(os.stat(root).st_dev)
    except OSError:
        return _match_key(root, is_windows)


def _discover_windows_candidates() -> list[tuple[str, str]]:
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return []
    try:
        kernel32 = windll.kernel32
        bitmask = int(kernel32.GetLogicalDrives())
    except (AttributeError, OSError):
        return []

    roots: list[tuple[str, str]] = []
    for idx in range(26):
        if bitmask & (1 << idx):
            drive_root = f"{chr(ord('A') + idx)}:\\"
            try:
                drive_type = int(kernel32.GetDriveTypeW(drive_root))
            except (AttributeError, OSError):
                continue
            if drive_type == _DRIVE_FIXED:
                roots.append((drive_root, "ntfs"))
    return roots


def _discover_linux_candidates() -> list[tuple[str, str]]:
    mounts_path = Path("/proc/mounts")
    try:
        text = mounts_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    roots: list[tuple[str, str]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        _device, raw_mount, fstype, options = parts[0], parts[1], parts[2], parts[3]
        if fstype.lower() in _LINUX_EXCLUDED_FSTYPES:
            continue
        opt_tokens = {opt.strip().lower() for opt in options.split(",")}
        if "ro" in opt_tokens:
            continue
        mount_point = _unescape_mount_path(raw_mount)
        roots.append((mount_point, fstype))
    return roots


def _discover_darwin_candidates() -> list[tuple[str, str]]:
    roots: list[tuple[str, str]] = [("/", "apfs")]
    volumes_dir = Path("/Volumes")
    try:
        entries = sorted(volumes_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return roots

    for entry in entries:
        try:
            if entry.is_dir() and os.path.ismount(entry):
                roots.append((str(entry), "apfs"))
        except OSError:
            continue
    return roots


def discover_local_volumes(
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    disk_usage_fn: Callable[[str | Path], Any] | None = None,
    extra_roots: Sequence[str | Path] | None = None,
    probe_writable: bool = True,
) -> list[VolumeInfo]:
    """Discover local fixed writable volumes sorted by ``free_bytes`` descending."""
    effective_env = env if env is not None else os.environ
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    is_windows = plat.startswith("win")
    usage_fn = disk_usage_fn if disk_usage_fn is not None else shutil.disk_usage

    candidates: list[tuple[str, str]]
    if is_windows:
        candidates = _discover_windows_candidates()
    elif plat.startswith("linux"):
        candidates = _discover_linux_candidates()
    elif plat.startswith("darwin"):
        candidates = _discover_darwin_candidates()
    else:
        candidates = []

    if extra_roots:
        for extra in extra_roots:
            extra_str = str(extra).strip()
            if extra_str:
                candidates.append((extra_str, "unknown"))

    seen_roots: set[str] = set()
    seen_devices: set[str] = set()
    discovered: list[VolumeInfo] = []

    for raw_root, fstype in candidates:
        norm_root = _normalize_root(raw_root, is_windows)
        root_key = _match_key(norm_root, is_windows)
        if root_key in seen_roots:
            continue

        device_id = _get_device_id(norm_root, is_windows)
        if device_id in seen_devices:
            continue

        try:
            usage = usage_fn(norm_root)
            total_bytes, used_bytes, free_bytes = _extract_usage(usage)
        except OSError:
            continue

        writable_base, is_writable = _resolve_writable_base(
            norm_root,
            effective_env,
            is_windows=is_windows,
            probe_writable=probe_writable,
        )
        if probe_writable and not is_writable:
            continue

        seen_roots.add(root_key)
        seen_devices.add(device_id)
        discovered.append(
            VolumeInfo(
                root=norm_root,
                writable_base=writable_base if writable_base is not None else norm_root,
                total_bytes=total_bytes,
                used_bytes=used_bytes,
                free_bytes=free_bytes,
                free_gb=_bytes_to_gb(free_bytes),
                device_id=device_id,
                filesystem=fstype,
                is_local_fixed=True,
                is_writable=is_writable,
            )
        )

    discovered.sort(key=lambda vol: vol.free_bytes, reverse=True)
    _emit_volume_pool_decision_effect(
        action="discover_local_volumes",
        before=f"platform:{plat}",
        after=f"discovered:{len(discovered)}",
        receipt_id=f"volumes:{plat}:{len(discovered)}",
        effective=bool(discovered),
        detail={"platform": plat, "volume_count": len(discovered)},
    )
    return discovered


def _resolve_headroom_gb(headroom_gb: float | None, env: Mapping[str, str]) -> float:
    if headroom_gb is not None:
        return float(headroom_gb)
    raw = env.get(SPILLOVER_HEADROOM_ENV, "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            return DEFAULT_SPILLOVER_HEADROOM_GB
        if math.isfinite(parsed) and parsed > 0:
            return parsed
    return DEFAULT_SPILLOVER_HEADROOM_GB


def select_best_volume(
    repo_root: str | Path,
    *,
    default_pool_root: str | Path | None = None,
    headroom_gb: float | None = None,
    volumes: Sequence[VolumeInfo] | None = None,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Select the best local fixed writable volume for worktree/cache placement."""
    effective_env = env if env is not None else os.environ
    is_windows = _is_windows_platform(platform_name)
    effective_headroom_gb = _resolve_headroom_gb(headroom_gb, effective_env)
    override_raw = _checked_path(effective_env.get(POOL_ROOT_OVERRIDE_ENV, ""))
    repo_root = _checked_path(repo_root)
    if default_pool_root is not None:
        default_pool_root = _checked_path(default_pool_root)

    vol_list = (
        list(volumes)
        if volumes is not None
        else discover_local_volumes(platform_name=platform_name, env=effective_env)
    )
    for vol in vol_list:
        _checked_path(vol.root)
        _checked_path(vol.writable_base)
    sorted_vols = sorted(vol_list, key=lambda v: v.free_bytes, reverse=True)
    vol_dicts = [v.to_dict() for v in sorted_vols]

    repo_vol = _find_best_matching_volume(repo_root, sorted_vols, is_windows=is_windows)
    repo_volume_str = repo_vol.root if repo_vol is not None else ""
    repo_free_gb = repo_vol.free_gb if repo_vol is not None else None

    result: dict[str, Any]
    if override_raw:
        override_vol = _find_best_matching_volume(override_raw, sorted_vols, is_windows=is_windows)
        spilled_over = bool(
            repo_vol is not None
            and override_vol is not None
            and _match_key(override_vol.root, is_windows) != _match_key(repo_vol.root, is_windows)
        )
        result = {
            "schema_version": SCHEMA_VERSION,
            "selected_volume": override_vol.root if override_vol is not None else override_raw,
            "selected_writable_base": override_raw,
            "selected_free_gb": override_vol.free_gb if override_vol is not None else None,
            "repo_volume": repo_volume_str,
            "repo_free_gb": repo_free_gb,
            "headroom_gb": effective_headroom_gb,
            "spilled_over": spilled_over,
            "reason": "env_override",
            "source": "env_override",
            "volumes": vol_dicts,
        }
    else:
        candidates = [v for v in sorted_vols if v.is_local_fixed and v.is_writable]
        if not candidates:
            fallback_base = str(default_pool_root if default_pool_root is not None else repo_root)
            result = {
                "schema_version": SCHEMA_VERSION,
                "selected_volume": repo_volume_str or fallback_base,
                "selected_writable_base": fallback_base,
                "selected_free_gb": repo_free_gb,
                "repo_volume": repo_volume_str,
                "repo_free_gb": repo_free_gb,
                "headroom_gb": effective_headroom_gb,
                "spilled_over": False,
                "reason": "no_volumes_discovered",
                "source": "primary",
                "volumes": vol_dicts,
            }
        else:
            primary_vol = _find_best_matching_volume(default_pool_root, candidates, is_windows=is_windows)
            if primary_vol is None:
                primary_vol = _find_best_matching_volume(repo_root, candidates, is_windows=is_windows)

            best_vol = candidates[0]
            if primary_vol is None:
                result = {
                    "schema_version": SCHEMA_VERSION,
                    "selected_volume": best_vol.root,
                    "selected_writable_base": best_vol.writable_base,
                    "selected_free_gb": best_vol.free_gb,
                    "repo_volume": repo_volume_str,
                    "repo_free_gb": repo_free_gb,
                    "headroom_gb": effective_headroom_gb,
                    "spilled_over": False,
                    "reason": "primary_unknown_fallback",
                    "source": "auto_spillover",
                    "volumes": vol_dicts,
                }
            elif primary_vol.free_gb < effective_headroom_gb:
                if (
                    best_vol.free_gb > primary_vol.free_gb
                    and _match_key(best_vol.root, is_windows) != _match_key(primary_vol.root, is_windows)
                ):
                    result = {
                        "schema_version": SCHEMA_VERSION,
                        "selected_volume": best_vol.root,
                        "selected_writable_base": best_vol.writable_base,
                        "selected_free_gb": best_vol.free_gb,
                        "repo_volume": repo_volume_str,
                        "repo_free_gb": repo_free_gb,
                        "headroom_gb": effective_headroom_gb,
                        "spilled_over": True,
                        "reason": "headroom_spillover",
                        "source": "auto_spillover",
                        "volumes": vol_dicts,
                    }
                else:
                    result = {
                        "schema_version": SCHEMA_VERSION,
                        "selected_volume": primary_vol.root,
                        "selected_writable_base": primary_vol.writable_base,
                        "selected_free_gb": primary_vol.free_gb,
                        "repo_volume": repo_volume_str,
                        "repo_free_gb": repo_free_gb,
                        "headroom_gb": effective_headroom_gb,
                        "spilled_over": False,
                        "reason": "primary_low_no_alternative",
                        "source": "primary",
                        "volumes": vol_dicts,
                    }
            else:
                result = {
                    "schema_version": SCHEMA_VERSION,
                    "selected_volume": primary_vol.root,
                    "selected_writable_base": primary_vol.writable_base,
                    "selected_free_gb": primary_vol.free_gb,
                    "repo_volume": repo_volume_str,
                    "repo_free_gb": repo_free_gb,
                    "headroom_gb": effective_headroom_gb,
                    "spilled_over": False,
                    "reason": "primary_healthy",
                    "source": "primary",
                    "volumes": vol_dicts,
                }

    _emit_volume_pool_decision_effect(
        action="select_best_volume",
        before=f"repo_vol:{repo_volume_str or 'unknown'}",
        after=f"selected:{result['selected_volume']}:{result['reason']}",
        receipt_id=f"select_volume:{result['reason']}:{result['spilled_over']}",
        effective=(
            result["reason"] != "no_volumes_discovered"
            and bool(result["selected_volume"])
        ),
        detail={
            "reason": result["reason"],
            "source": result["source"],
            "spilled_over": bool(result["spilled_over"]),
            "headroom_gb": effective_headroom_gb,
        },
    )
    return result


def _sanitize_slug(raw: str, *, fallback: str) -> str:
    cleaned = raw.replace("\\", "-").replace("/", "-")
    cleaned = cleaned.replace("..", "-")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", cleaned)
    cleaned = re.sub(r"-+", "-", cleaned).strip(".-_")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned


def _join_pool_path(base: str, *parts: str, is_windows_style: bool) -> str:
    if is_windows_style:
        return str(PureWindowsPath(base, *parts))
    return str(PurePosixPath(base, *parts))


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _bash_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def build_pool_paths(
    repo_root: str | Path,
    *,
    selected_base: str | Path,
    worker_id: str = "default",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compute portable repo-slugged worktree and isolated cache paths under ``selected_base``."""
    effective_env = env if env is not None else os.environ
    base_str = _checked_path(selected_base)
    is_windows_style = bool(_WINDOWS_DRIVE_RE.match(base_str)) or ("\\" in base_str and "/" not in base_str)

    repo_str = _checked_path(repo_root)
    repo_name = (
        PureWindowsPath(repo_str).name
        if _WINDOWS_DRIVE_RE.match(repo_str) or ("\\" in repo_str and "/" not in repo_str)
        else Path(repo_str).name
    )
    repo_slug = _sanitize_slug(repo_name, fallback="repo").lower()
    safe_worker_id = _sanitize_slug(str(worker_id), fallback="default")

    worktree_root = _join_pool_path(
        base_str, f"{repo_slug}-worktrees", is_windows_style=is_windows_style
    )
    worktree_path = _join_pool_path(
        worktree_root, safe_worker_id, is_windows_style=is_windows_style
    )

    cargo_override = _checked_path(effective_env.get("CARGO_TARGET_DIR", ""))
    shared_cargo_target_dir = (
        cargo_override
        if cargo_override
        else _join_pool_path(
            base_str, "fractalpus-cache", "cargo-target", is_windows_style=is_windows_style
        )
    )

    blood_override = _checked_path(effective_env.get("BLOOD_CACHE_DIR", ""))
    blood_cache_dir = (
        blood_override
        if blood_override
        else _join_pool_path(
            base_str, "fractalpus-cache", "blood", is_windows_style=is_windows_style
        )
    )

    blood_is_win = (
        bool(_WINDOWS_DRIVE_RE.match(blood_cache_dir))
        or ("\\" in blood_cache_dir and "/" not in blood_cache_dir)
    )
    blood_db_path = _join_pool_path(
        blood_cache_dir, "workers", safe_worker_id, "blood.db", is_windows_style=blood_is_win
    )

    env_vars = {
        "CARGO_TARGET_DIR": shared_cargo_target_dir,
        "BLOOD_CACHE_DIR": blood_cache_dir,
        "FRACTALPUS_BLOOD_DB": blood_db_path,
        "FRACTALPUS_BLOOD_DB_ROOT": _join_pool_path(
            blood_cache_dir, "workers", safe_worker_id, is_windows_style=blood_is_win
        ),
        "FRACTALPUS_WORKTREE_ROOT": worktree_root,
    }

    powershell_export = "\n".join(
        f"$env:{key} = {_ps_quote(val)}" for key, val in env_vars.items()
    )
    bash_export = "\n".join(
        f"export {key}={_bash_quote(val)}" for key, val in env_vars.items()
    )

    _emit_volume_pool_decision_effect(
        action="build_pool_paths",
        before=f"base:{base_str}",
        after=f"pool:{worktree_path}",
        receipt_id=f"pool_paths:{repo_slug}:{safe_worker_id}",
        effective=True,
        detail={"repo_slug": repo_slug, "worker_id": safe_worker_id},
    )
    return {
        "worktree_root": worktree_root,
        "worktree_path": worktree_path,
        "shared_cargo_target_dir": shared_cargo_target_dir,
        "blood_cache_dir": blood_cache_dir,
        "blood_db_path": blood_db_path,
        "env_vars": env_vars,
        "shell_exports": {
            "powershell": powershell_export,
            "bash": bash_export,
        },
    }
