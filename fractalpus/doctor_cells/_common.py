"""Shared primitives, constants, and monkeypatch-safe resolution for doctor cells.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies,
zero network calls by default).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import site
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - direct-script / python -I -S fallback
    import importlib.util as _importlib_util

    _subproc_utils_path = Path(__file__).resolve().parent.parent / "subprocess_utils.py"
    _loaded_silent_kwargs: Any = None
    if _subproc_utils_path.is_file():
        _subproc_spec = _importlib_util.spec_from_file_location(
            "_fractalpus_subprocess_utils_standalone", _subproc_utils_path
        )
        if _subproc_spec is not None and _subproc_spec.loader is not None:
            _subproc_mod = _importlib_util.module_from_spec(_subproc_spec)
            _subproc_spec.loader.exec_module(_subproc_mod)
            _loaded_silent_kwargs = getattr(
                _subproc_mod, "windows_silent_subprocess_kwargs", None
            )

    def windows_silent_subprocess_kwargs(
        creationflags: int = 0,
        *,
        platform: str | None = None,
    ) -> dict[str, Any]:
        if callable(_loaded_silent_kwargs):
            return _loaded_silent_kwargs(creationflags, platform=platform)
        target_platform = platform if platform is not None else sys.platform
        if target_platform == "win32":
            detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
            new_console = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))
            no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            flags = (int(creationflags) & ~(detached | new_console)) | no_window
            kwargs: dict[str, Any] = {"creationflags": flags}
            if hasattr(subprocess, "STARTUPINFO"):
                si = subprocess.STARTUPINFO()
                si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
                si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
                kwargs["startupinfo"] = si
            return kwargs
        return {"creationflags": int(creationflags)} if creationflags else {}


SCHEMA_VERSION = "1.0"
COMMAND_NAME = "fractalpus doctor"
DEFAULT_UPGRADE_LOCK_NAME = "fractalpus-upgrade.lock"
DEFAULT_STALE_TTL_SECONDS = 600.0
DEFAULT_WORKTREE_ALERT_THRESHOLD = 20
DEFAULT_TMP_ENV_VAR = "FRACTALPUS_TMP_DIR"
SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {".git", "__pycache__", "node_modules", "worktrees"}
)

CHECK_IDS: tuple[str, ...] = (
    "lock.upgrade_stale",
    "lock.pip_debris",
    "lease.ops_expired",
    "lease.heterarchy_audit",
    "parity.release_semver",
    "parity.live_runtime_plugin",
    "parity.plugin_root_order",
    "parity.ops_lock_json",
    "parity.split_brain",
    "plugin.legacy_conflicts",
    "hooks.registration",
    "hooks.hash_runtime",
    "hooks.stripped_path_canary",
    "shifts.orphaned_cards",
    "worktree.stale_merged",
    "train.hygiene",
    "config.schema_valid",
    "config.banned_models",
    "config.local_gitignored",
    "env.path_shim_shadow",
    "env.powershell_profile",
    "ops.state_files",
    "smartscripts.integrity",
    "prereq.toolchains",
    "organ.runtime_activation",
    "sovereign.mojo_provenance",
)

_RUN_CACHE: ContextVar[dict[str, Any] | None] = ContextVar(
    "_fractalpus_doctor_run_cache", default=None
)
_RUN_CACHE_LOCK = threading.Lock()
_CACHE_MISS = object()


def _cache_get(key: str, default: Any = _CACHE_MISS) -> Any:
    cache = _RUN_CACHE.get()
    if cache is None:
        return default
    with _RUN_CACHE_LOCK:
        return cache.get(key, default)


def _cache_set(key: str, value: Any) -> Any:
    cache = _RUN_CACHE.get()
    if cache is not None:
        with _RUN_CACHE_LOCK:
            cache[key] = value
    return value


def _cache_delete(key: str) -> None:
    cache = _RUN_CACHE.get()
    if cache is not None:
        with _RUN_CACHE_LOCK:
            cache.pop(key, None)


_RESOLVING_DOCTOR_LOCK = threading.RLock()
_RESOLVING_DOCTOR = False


def _resolve_attr(name: str, default: Any) -> Any:
    """Resolve ``name`` from ``fractalpus.doctor`` when loaded (monkeypatch-safe)."""
    global _RESOLVING_DOCTOR
    mod = sys.modules.get("fractalpus.doctor")
    if mod is None:
        with _RESOLVING_DOCTOR_LOCK:
            mod = sys.modules.get("fractalpus.doctor")
            if mod is None and not _RESOLVING_DOCTOR:
                _RESOLVING_DOCTOR = True
                try:
                    mod = importlib.import_module("fractalpus.doctor")
                except Exception:
                    mod = None
                finally:
                    _RESOLVING_DOCTOR = False
    if mod is not None:
        return getattr(mod, name, default)
    return default


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str) -> datetime | None:
    try:
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _sha256_file(path: Path) -> str:
    key = f"sha256_file:{path}"
    cached = _cache_get(key)
    if cached is not _CACHE_MISS:
        return cached
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return _cache_set(key, h.hexdigest())


def _resolve_ops_dir(repo_root: Path, *, filename: str | None = None) -> Path:
    """Resolve the effective ``.ops/`` directory (worktree-inheritance aware)."""
    key = f"ops_dir:{repo_root}:{filename or ''}"
    cached = _cache_get(key)
    if cached is not _CACHE_MISS:
        return cached
    result = repo_root / ".ops"
    try:
        from fractalpus.config_loader import resolve_ops_root as resolver

        if callable(resolver):
            resolved = resolver(repo_root, filename=filename)
            if resolved is not None:
                result = Path(resolved)
    except Exception:
        pass
    return _cache_set(key, result)


def _resolve_primary_repo_root(repo_root: Path) -> Path | None:
    """Return the primary repo root when ``repo_root`` is a linked worktree."""
    key = f"primary_root:{repo_root}"
    cached = _cache_get(key)
    if cached is not _CACHE_MISS:
        return cached
    result: Path | None = None
    try:
        from fractalpus.config_loader import resolve_primary_repo_root as resolver

        if callable(resolver):
            primary = resolver(repo_root)
            result = Path(primary) if primary is not None else None
    except Exception:
        pass
    return _cache_set(key, result)


def _sha256_text_lf(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _sha256_text_crlf(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return hashlib.sha256(data).hexdigest()


def _read_text_cached(path: Path, encoding: str = "utf-8") -> tuple[str | None, str | None]:
    key = f"read_text:{encoding}:{path}"
    cached = _cache_get(key)
    if cached is not _CACHE_MISS:
        return cached
    try:
        result: tuple[str | None, str | None] = (path.read_text(encoding=encoding), None)
    except FileNotFoundError:
        result = (None, "missing")
    except (OSError, UnicodeDecodeError) as exc:
        result = (None, str(exc))
    return _cache_set(key, result)


def _read_json(path: Path) -> tuple[Any | None, str | None]:
    key = f"read_json:{path}"
    cached = _cache_get(key)
    if cached is not _CACHE_MISS:
        return cached
    try:
        result: tuple[Any | None, str | None] = (
            json.loads(path.read_text(encoding="utf-8-sig")),
            None,
        )
    except FileNotFoundError:
        result = (None, "missing")
    except (OSError, ValueError) as exc:
        result = (None, str(exc))
    return _cache_set(key, result)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)
    _cache_delete(f"read_json:{path}")
    _cache_delete(f"sha256_file:{path}")
    _cache_delete(f"read_text:utf-8:{path}")
    _cache_delete(f"read_text:utf-8-sig:{path}")


def _make_check(
    check_id: str,
    *,
    severity: str = "INFO",
    status: str = "ok",
    fixable: bool = False,
    fixed: bool = False,
    destructive: bool = False,
    symptom: str = "",
    root_cause: str = "",
    evidence: dict[str, Any] | None = None,
    remediation: str = "",
    duration_ms: float = 0.0,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "severity": severity,
        "status": status,
        "fixable": bool(fixable),
        "fixed": bool(fixed),
        "destructive": bool(destructive),
        "symptom": symptom,
        "root_cause": root_cause,
        "evidence": evidence if evidence is not None else {},
        "remediation": remediation,
        "duration_ms": round(max(0.0, duration_ms), 3),
    }


def _site_packages_dirs(plugins_dir: Path | None) -> list[Path]:
    key = f"site_packages_dirs:{plugins_dir}"
    cached = _cache_get(key)
    if cached is not _CACHE_MISS:
        return list(cached)
    dirs: list[Path] = []
    if plugins_dir is not None:
        dirs.append(plugins_dir)
    try:
        dirs.extend(Path(p) for p in site.getsitepackages())
    except Exception:
        pass
    try:
        user_site = site.getusersitepackages()
        if user_site:
            dirs.append(Path(user_site))
    except Exception:
        pass
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        key_str = str(d).lower() if sys.platform == "win32" else str(d)
        if key_str not in seen:
            seen.add(key_str)
            out.append(d)
    _cache_set(key, tuple(out))
    return out


def resolve_ops_tmp_dir(repo_root: Path | None = None, *, ensure: bool = False) -> Path:
    """Resolve the writable ops scratch/temp directory.

    Priority:
    1. ``FRACTALPUS_TMP_DIR`` environment variable (when non-empty).
    2. ``repo_root/.ops/fractalpus.json`` keys ``tmp_dir`` or ``ops_tmp_dir``.
    3. ``repo_root/.ops/tmp`` when ``repo_root`` is provided.
    4. ``Path(tempfile.gettempdir()) / "fractalpus-tmp"``.
    """
    resolved: Path | None = None
    env_raw = os.environ.get(DEFAULT_TMP_ENV_VAR, "").strip()
    if env_raw:
        resolved = Path(env_raw).expanduser()
    elif repo_root is not None:
        cfg_data, cfg_err = _read_json(repo_root / ".ops" / "fractalpus.json")
        if cfg_err is None and isinstance(cfg_data, dict):
            for key in ("tmp_dir", "ops_tmp_dir"):
                raw = cfg_data.get(key)
                if isinstance(raw, str) and raw.strip():
                    resolved = Path(raw.strip()).expanduser()
                    break
        if resolved is None:
            resolved = repo_root / ".ops" / "tmp"
    if resolved is None:
        resolved = Path(tempfile.gettempdir()) / "fractalpus-tmp"
    if ensure:
        resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def should_skip_scan_path(
    path: Path | str,
    *,
    skip_dir_names: frozenset[str] = SKIP_DIR_NAMES,
) -> bool:
    """Return True if ``path`` traverses any skipped directory or ``.ops/worktrees``."""
    parts = Path(path).parts
    for idx, part in enumerate(parts):
        if part in skip_dir_names:
            return True
        if part == ".ops" and idx + 1 < len(parts) and parts[idx + 1] == "worktrees":
            return True
    return False


def iter_repo_files(
    root: Path,
    *,
    skip_dir_names: frozenset[str] = SKIP_DIR_NAMES,
) -> Iterator[Path]:
    """Yield files under ``root``, pruning skipped directories and ``.ops/worktrees``."""
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        dirnames[:] = [
            d
            for d in dirnames
            if d not in skip_dir_names
            and not (current.name == ".ops" and d == "worktrees")
        ]
        for filename in filenames:
            yield current / filename


_DISK_CACHE_LOCK = threading.Lock()


def _disk_cache_path(name: str, repo_root: Path | None = None) -> Path:
    safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in name)
    return resolve_ops_tmp_dir(repo_root) / f"fractalpus-doctor-cache-{safe}.json"


def _load_disk_cache(name: str, repo_root: Path | None = None) -> dict[str, Any]:
    """Load an out-of-repo temp disk cache dict (strictly fail-open)."""
    path = _disk_cache_path(name, repo_root=repo_root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_disk_cache(name: str, payload: dict[str, Any], repo_root: Path | None = None) -> None:
    """Persist an out-of-repo temp disk cache dict atomically (strictly fail-open)."""
    path = _disk_cache_path(name, repo_root=repo_root)
    with _DISK_CACHE_LOCK:
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
