"""Local self-upgrade planning, discovery, locking, and shift-gate helpers.

Extracted from ``fractalpus.local_self_upgrade`` via Strangler-Fig decomposition
(BH-18B #9588). Zero top-level imports of ``local_self_upgrade`` to avoid circular
imports; sibling lookups resolve lazily through ``_host()`` so existing monkeypatches
on ``fractalpus.local_self_upgrade.*`` remain 100% effective.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

DEFAULT_SHIFT_LOCK_STALE_SECONDS: float = 6 * 3600.0


def _host() -> Any:
    """Lazily resolve ``fractalpus.local_self_upgrade`` for monkeypatch-safe delegation."""
    from fractalpus import local_self_upgrade as host

    return host


def resolve_user_global_upgrade_lock_path(lock_path: Path | str | None = None) -> Path:
    """Resolve the user-global upgrade lock path (overridable via arg or env var)."""
    if lock_path is not None:
        return Path(lock_path).expanduser().resolve()
    env_override = os.environ.get(_host()._GLOBAL_UPGRADE_LOCK_ENV, "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    return (Path.home() / ".fractalpus" / _host()._GLOBAL_UPGRADE_LOCK_FILENAME).resolve()


def _is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` refers to a live OS process."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            process_query_limited_info = 0x1000
            still_active = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(process_query_limited_info, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _parse_pid_value(raw: Any) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return 0


def _read_lock_payload(lock_file: Path) -> dict[str, Any]:
    """Best-effort read of a lock file payload (JSON dict or bare integer PID)."""
    try:
        text = lock_file.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return {}
    if not text:
        return {}
    if text.isdigit():
        return {"pid": int(text)}
    try:
        raw = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, int) and not isinstance(raw, bool):
        return {"pid": raw}
    return {}


def _is_global_lock_stale(
    payload: dict[str, Any],
    lock_file: Path,
    *,
    stale_ttl_s: float,
    now_epoch: float,
) -> bool:
    """Return True when the lock holder PID is dead or the lock TTL has expired."""
    holder_pid = (
        _parse_pid_value(payload.get("pid"))
        or _parse_pid_value(payload.get("owner_pid"))
        or _parse_pid_value(payload.get("process_id"))
    )

    if holder_pid > 0 and not _host()._is_pid_alive(holder_pid):
        return True

    started_epoch: float | None = None
    raw_started = payload.get("started_epoch")
    if isinstance(raw_started, (int, float)) and not isinstance(raw_started, bool):
        started_epoch = float(raw_started)
    if started_epoch is None:
        try:
            started_epoch = float(lock_file.stat().st_mtime)
        except OSError:
            return True

    if stale_ttl_s > 0.0 and (now_epoch - started_epoch) >= stale_ttl_s:
        return True

    return holder_pid <= 0 and (now_epoch - started_epoch) >= 5.0


def reap_stale_upgrade_lock(
    lock_path: Path | str,
    *,
    stale_ttl_s: float = 600.0,
) -> bool:
    """Auto-reap ``lock_path`` if it exists and its holder PID is dead or TTL expired."""
    target = Path(lock_path).expanduser()
    if not target.exists():
        return False
    payload = _host()._read_lock_payload(target)
    if _host()._is_global_lock_stale(
        payload,
        target,
        stale_ttl_s=float(stale_ttl_s),
        now_epoch=time.time(),
    ):
        try:
            target.unlink(missing_ok=True)
            return True
        except OSError:
            return False
    return False


@contextlib.contextmanager
def user_global_upgrade_lock(
    lock_path: Path | str | None = None,
    *,
    timeout_s: float = 30.0,
    stale_ttl_s: float = 600.0,
    poll_interval_s: float = 0.05,
) -> Iterator[Path]:
    """Cross-platform, same-process re-entrant user-global upgrade lock.

    Atomically creates ``~/.fractalpus/.upgrade_in_progress.lock`` (or override)
    with ``O_CREAT | O_EXCL``, recovers stale locks (dead PID or expired TTL),
    waits up to ``timeout_s`` on live contention, and unlinks in ``finally``.
    """
    target = _host().resolve_user_global_upgrade_lock_path(lock_path)
    lock_key = os.path.normcase(str(target))
    current_tid = threading.get_ident()
    current_pid = os.getpid()

    # Fast-path same-process re-entrancy (prevents local_main_sync -> local_self_upgrade self-deadlock).
    with _host()._GLOBAL_UPGRADE_LOCK_REENTRANT_GUARD:
        entry = _host()._GLOBAL_UPGRADE_LOCK_STATE.get(lock_key)
        if entry is not None and entry.get("pid") == current_pid:
            entry["depth"] = int(entry.get("depth", 0)) + 1
            entered_reentrant = True
        else:
            entered_reentrant = False

    if entered_reentrant:
        try:
            yield target
        finally:
            with _host()._GLOBAL_UPGRADE_LOCK_REENTRANT_GUARD:
                entry = _host()._GLOBAL_UPGRADE_LOCK_STATE.get(lock_key)
                if entry is not None:
                    new_depth = int(entry.get("depth", 1)) - 1
                    if new_depth <= 0:
                        _host()._GLOBAL_UPGRADE_LOCK_STATE.pop(lock_key, None)
                    else:
                        entry["depth"] = new_depth
        return

    target.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    acquired = False
    last_holder: dict[str, Any] = {}

    while True:
        try:
            fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                payload = {
                    "schema_version": _host()._SCHEMA_VERSION,
                    "pid": current_pid,
                    "tid": current_tid,
                    "token": token,
                    "timestamp_utc": _host()._utc_now_iso(),
                    "started_epoch": time.time(),
                }
                os.write(fd, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            last_holder = _host()._read_lock_payload(target)
            if _host()._is_global_lock_stale(
                last_holder,
                target,
                stale_ttl_s=float(stale_ttl_s),
                now_epoch=time.time(),
            ):
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                holder_pid = last_holder.get("pid")
                raise _host().UserGlobalUpgradeLockError(
                    f"Timed out waiting for user-global upgrade lock {target} "
                    f"(held by pid={holder_pid}, timeout_s={timeout_s})"
                ) from None
            time.sleep(max(0.01, float(poll_interval_s)))

    with _host()._GLOBAL_UPGRADE_LOCK_REENTRANT_GUARD:
        _host()._GLOBAL_UPGRADE_LOCK_STATE[lock_key] = {
            "pid": current_pid,
            "token": token,
            "depth": 1,
        }
    try:
        yield target
    finally:
        should_unlink = False
        with _host()._GLOBAL_UPGRADE_LOCK_REENTRANT_GUARD:
            entry = _host()._GLOBAL_UPGRADE_LOCK_STATE.get(lock_key)
            if entry is not None and entry.get("token") == token:
                new_depth = int(entry.get("depth", 1)) - 1
                if new_depth <= 0:
                    _host()._GLOBAL_UPGRADE_LOCK_STATE.pop(lock_key, None)
                    should_unlink = True
                else:
                    entry["depth"] = new_depth
        if acquired and should_unlink:
            try:
                current_payload = _host()._read_lock_payload(target)
                if not current_payload or current_payload.get("token") == token:
                    target.unlink(missing_ok=True)
            except OSError:
                pass


def _available_ram_mb() -> float | None:
    """Best-effort available physical RAM in MiB, or None if unavailable."""
    if os.name == "nt":
        try:
            import ctypes

            class _MemStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat_buf = _MemStatusEx()
            stat_buf.dwLength = ctypes.sizeof(_MemStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat_buf)):
                return float(stat_buf.ullAvailPhys) / (1024.0 * 1024.0)
        except Exception:  # noqa: BLE001
            return None
        return None
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return float(parts[1]) / 1024.0
        except OSError:
            return None
    return None


def _compute_parallel_worker_count(
    item_count: int,
    *,
    cpu_count: int | None = None,
    ram_mb_probe: Callable[[], float | None] | None = None,
) -> int:
    """Size a thread pool dynamically from real OS CPU/RAM headroom (zero invented caps)."""
    count = int(item_count)
    if count <= 1:
        return max(1, count)
    cpu_headroom = (os.cpu_count() if cpu_count is None else cpu_count) or 1
    ram_mb = _host()._available_ram_mb() if ram_mb_probe is None else ram_mb_probe()
    if ram_mb is not None and ram_mb > 0.0:
        # Budget ~128 MiB per concurrent pip/canary subprocess.
        ram_headroom = max(1, int(ram_mb // 128.0))
        headroom = min(cpu_headroom, ram_headroom)
    else:
        headroom = cpu_headroom
    return max(1, min(count, headroom))


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _is_symlink_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a symlink, junction, or Windows reparse point."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junction_fn = getattr(path, "is_junction", None)
    if callable(is_junction_fn):
        try:
            if is_junction_fn():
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


def _is_skipped_scan_dir(name: str, *, at_root: bool, excluded_dirs: frozenset[str]) -> bool:
    """Return True when ``name`` should be pruned during recursive tree scans."""
    if name in excluded_dirs:
        return True
    if at_root and name in _host().RUNTIME_STATE_DIRS:
        return True
    return bool(name.lower().startswith("staging-"))


def _tree_has_nul_text_files(
    root: Path,
    *,
    max_file_bytes: int = 8 * 1024 * 1024,
    timeout_s: float = 30.0,
) -> list[str]:
    """Return sorted relative paths of critical text files containing NUL bytes.

    Detects post-BSOD / power-loss NTFS unwritten extents (zero-filled files)
    while skipping ``RUNTIME_STATE_DIRS`` (e.g. ``.ops``), build/cache/binary
    dirs, nested ``staging-*`` dirs, reparse/symlink cycles, and huge files.
    Enforces a bounded wall-clock ``timeout_s`` to prevent post-staging CPU spin.
    """
    corrupted: list[str] = []
    if not root.is_dir():
        return corrupted
    host = _host()
    excluded_dirs: frozenset[str] = (
        getattr(host, "PLUGIN_COPY_EXCLUDED_DIRS", frozenset()) | host._PLUGIN_COPY_EXCLUDES
    )
    text_suffixes = host._NUL_CANARY_TEXT_SUFFIXES
    deadline = time.monotonic() + max(0.01, float(timeout_s)) if timeout_s > 0 else None
    visited_dirs: set[tuple[int, int]] = set()
    chunk_size = 262144

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError(
                f"_tree_has_nul_text_files exceeded timeout_s={timeout_s} scanning {root}"
            )
        dir_p = Path(dirpath)
        try:
            dir_stat = os.lstat(dir_p)
            if dir_stat.st_ino:
                dir_key = (int(dir_stat.st_dev), int(dir_stat.st_ino))
                if dir_key in visited_dirs:
                    dirnames[:] = []
                    continue
                visited_dirs.add(dir_key)
        except OSError:
            dirnames[:] = []
            continue

        at_root = dir_p == root
        kept_dirs: list[str] = []
        for d in dirnames:
            if _is_skipped_scan_dir(d, at_root=at_root, excluded_dirs=excluded_dirs):
                continue
            if _is_symlink_or_junction(dir_p / d):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in filenames:
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError(
                    f"_tree_has_nul_text_files exceeded timeout_s={timeout_s} scanning {root}"
                )
            if Path(fname).suffix.lower() not in text_suffixes:
                continue
            fpath = dir_p / fname
            if _is_symlink_or_junction(fpath):
                continue
            try:
                fstat = os.lstat(fpath)
                if not stat.S_ISREG(fstat.st_mode):
                    continue
                if fstat.st_size == 0:
                    continue
                if max_file_bytes > 0 and fstat.st_size > max_file_bytes:
                    continue
                scanned = 0
                with fpath.open("rb") as fh:
                    while True:
                        if deadline is not None and time.monotonic() > deadline:
                            raise TimeoutError(
                                f"_tree_has_nul_text_files exceeded timeout_s={timeout_s} scanning {root}"
                            )
                        chunk = fh.read(chunk_size)
                        if not chunk:
                            break
                        if b"\x00" in chunk:
                            corrupted.append(fpath.relative_to(root).as_posix())
                            break
                        scanned += len(chunk)
                        if max_file_bytes > 0 and scanned >= max_file_bytes:
                            break
            except OSError:
                corrupted.append(fpath.relative_to(root).as_posix())
    corrupted.sort()
    return corrupted


def _run_git(
    repo_root: Path,
    *git_args: str,
    timeout: float = 15.0,
    retries: int = 0,
) -> subprocess.CompletedProcess[str]:
    """Run a git subprocess with a bounded 15s default timeout and fail-fast retries=0."""
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        try:
            return subprocess.run(
                ["git", *git_args],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                creationflags=_host()._NO_WINDOW_FLAGS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            if attempt + 1 >= attempts:
                raise
    raise AssertionError("unreachable")


def is_fractalpus_source_checkout(repo_root: Path | str | None) -> bool:
    """Return True if ``repo_root`` is a Fractalpus source checkout (not a downstream consumer repo)."""
    if repo_root is None:
        return False
    root = Path(repo_root)
    if (root / "fractalpus" / "__init__.py").is_file():
        pyproject = root / "pyproject.toml"
        if pyproject.is_file():
            try:
                py_text = pyproject.read_text(encoding="utf-8-sig")
                if re.search(r'(?mi)^\s*name\s*=\s*["\']fractalpus["\']\s*$', py_text):
                    return True
            except (OSError, UnicodeDecodeError):
                pass
        git_entry = root / ".git"
        git_config: Path | None = None
        if git_entry.is_dir():
            git_config = git_entry / "config"
        elif git_entry.is_file():
            try:
                text = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                if text.lower().startswith("gitdir:"):
                    gitdir_raw = text.split(":", 1)[1].strip()
                    gitdir = Path(gitdir_raw)
                    if not gitdir.is_absolute():
                        gitdir = (root / gitdir).resolve()
                    commondir_file = gitdir / "commondir"
                    if commondir_file.is_file():
                        cd_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                        cd_path = Path(cd_raw)
                        if not cd_path.is_absolute():
                            cd_path = (gitdir / cd_path).resolve()
                        git_config = cd_path / "config"
                    else:
                        git_config = gitdir / "config"
            except OSError:
                git_config = None
        if git_config is not None and git_config.is_file():
            try:
                if "josh-p-dev/fractalpus" in git_config.read_text(
                    encoding="utf-8", errors="replace"
                ).lower():
                    return True
            except OSError:
                pass
    plugin_json = root / "plugin.json"
    if plugin_json.is_file():
        try:
            data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                name = str(data.get("name") or "").strip().lower()
                if name == "fractalpus":
                    return True
        except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
            pass
    return False


def _resolve_installed_fractalpus_version() -> str:
    """Resolve the real activated Fractalpus plugin/package version (never '0.0.0' if known)."""
    try:
        plugin_json = _host()._default_plugins_dir() / "fractalpus" / "plugin.json"
        if plugin_json.is_file():
            data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                ver = str(data.get("version") or "").strip().lstrip("vV")
                if ver and ver != "0.0.0":
                    return ver
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        pass
    try:
        import fractalpus

        ver = str(getattr(fractalpus, "__version__", "") or "").strip().lstrip("vV")
        if ver and ver != "0.0.0":
            return ver
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        import importlib.metadata

        ver = str(importlib.metadata.version("fractalpus") or "").strip().lstrip("vV")
        if ver and ver != "0.0.0":
            return ver
    except Exception:  # noqa: BLE001, S110
        pass
    return "0.0.0"


def _read_repo_version(repo_root: Path) -> str:
    if _host().is_fractalpus_source_checkout(repo_root):
        plugin_json = repo_root / "plugin.json"
        if plugin_json.is_file():
            try:
                data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    ver = str(data.get("version") or "").strip().lstrip("vV")
                    if ver and ver != "0.0.0":
                        return ver
            except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
                pass
        pyproject = repo_root / "pyproject.toml"
        if pyproject.is_file():
            try:
                text = pyproject.read_text(encoding="utf-8-sig")
                match = _host()._VERSION_IN_PYPROJECT_RE.search(text)
                if match:
                    ver = match.group(1).strip().lstrip("vV")
                    if ver and ver != "0.0.0":
                        return ver
            except (OSError, UnicodeDecodeError):
                pass
    return _host()._resolve_installed_fractalpus_version()


def _default_plugins_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins"


def _default_native_stage_dirs(repo_root: Path) -> list[Path]:
    candidates: list[Path] = [
        repo_root / ".ops" / "native",
        _host()._default_plugins_dir() / "fractalpus" / ".ops" / "native",
    ]
    try:
        from fractalpus.commands.cli_cells.upgrade_github_cell import (
            _find_wheel_plugin_root,
        )

        wheel_root = _find_wheel_plugin_root()
        if wheel_root is not None:
            candidates.append(wheel_root / ".ops" / "native")
    except Exception:  # noqa: BLE001, S110
        pass
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else Path.home() / "AppData" / "Local"
        candidates.append(base / "fractalpus" / "bin")
    else:
        candidates.append(Path.home() / ".local" / "bin")
    seen: set[str] = set()
    dirs: list[Path] = []
    for cand in candidates:
        key = os.path.normcase(os.path.abspath(str(cand)))
        if key not in seen:
            seen.add(key)
            dirs.append(cand)
    return dirs


def _native_binary_name() -> str:
    return "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"


def _is_exact_mcp_serve_cmdline(cmdline: str) -> bool:
    """Match only real ``fractalpus mcp serve`` or ``python -m fractalpus mcp serve`` invocations."""
    return _host()._is_exact_mcp_serve_cmdline_impl(
        cmdline,
        fractalpus_exe_re=_host()._FRACTALPUS_EXE_RE,
        python_exe_re=_host()._PYTHON_EXE_RE,
        python_value_flags=_host()._PYTHON_VALUE_FLAGS,
        python_bool_flags_re=_host()._PYTHON_BOOL_FLAGS_RE,
    )


def _is_windows_apps_stub(candidate: str | Path) -> bool:
    parts = [p.lower() for p in Path(str(candidate)).parts]
    return "windowsapps" in parts


def _has_pyvenv_cfg(exe: Path) -> bool:
    """Return True when ``exe`` belongs to a real virtual environment (has ``pyvenv.cfg``)."""
    try:
        return (exe.parent / "pyvenv.cfg").is_file() or (exe.parent.parent / "pyvenv.cfg").is_file()
    except OSError:
        return False


def _has_uv_python_cache_parts(path_obj: Path) -> bool:
    """Return True if consecutive lowercased path parts contain ``('uv', 'python')``."""
    parts = [p.lower() for p in path_obj.parts]
    return any(parts[i] == "uv" and parts[i + 1] == "python" for i in range(len(parts) - 1))


def _has_pep668_marker_near_python(exe: Path) -> bool:
    """Return True if a PEP 668 ``EXTERNALLY-MANAGED`` marker exists near ``exe``."""
    exe_dir = exe.parent
    try:
        if (exe_dir / "EXTERNALLY-MANAGED").is_file():
            return True
    except OSError:
        pass
    for prefix in (exe_dir, exe_dir.parent):
        for rel_dir in ("Lib", "lib"):
            try:
                if (prefix / rel_dir / "EXTERNALLY-MANAGED").is_file():
                    return True
            except OSError:
                pass
        for lib_dir_name in ("lib", "lib64"):
            lib_dir = prefix / lib_dir_name
            try:
                if not lib_dir.is_dir():
                    continue
                for py_dir in lib_dir.glob("python*"):
                    if (py_dir / "EXTERNALLY-MANAGED").is_file():
                        return True
            except OSError:
                pass
    return False


def _is_externally_managed_base_python(exe_path: str | Path) -> bool:
    """Return True for PEP 668 / ``uv``-managed base Pythons (never skipping real venvs)."""
    raw = str(exe_path or "").strip()
    if not raw:
        return False
    p = Path(raw)
    if not p.is_absolute() and len(p.parts) <= 1:
        return False
    if _host()._has_pyvenv_cfg(p):
        return False
    candidates = [p]
    try:
        resolved = Path(os.path.realpath(str(p)))
        if resolved != p:
            if _host()._has_pyvenv_cfg(resolved):
                return False
            candidates.append(resolved)
    except OSError:
        pass
    for candidate in candidates:
        if _host()._has_uv_python_cache_parts(candidate) or _host()._has_pep668_marker_near_python(candidate):
            return True
    return False


def _is_pep668_pip_error(output: str | None) -> bool:
    """Return True if pip output indicates a PEP 668 externally-managed environment error."""
    text = str(output or "").lower()
    return (
        "externally-managed-environment" in text
        or "this environment is externally managed" in text
        or "externally-managed" in text
    )


def _read_configured_interpreters(repo_root: Path | None) -> list[str]:
    out: list[str] = []
    env_val = os.environ.get("FRACTALPUS_LOCAL_PYTHONS", "").strip()
    if env_val:
        for chunk in re.split(r"[,;\r\n]+", env_val):
            cleaned = chunk.strip().strip('"').strip("'")
            if cleaned:
                out.append(cleaned)
    if repo_root is not None:
        for cfg_path in (repo_root / ".ops" / "fractalpus.json", repo_root / "fractalpus.config.json"):
            if not cfg_path.is_file():
                continue
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            for section_key in ("local_upgrade", "upgrade"):
                section = data.get(section_key)
                if isinstance(section, dict):
                    raw_list = section.get("python_interpreters")
                    if isinstance(raw_list, list):
                        for item in raw_list:
                            if isinstance(item, str) and item.strip():
                                out.append(item.strip())
    return out


def _probe_python_interpreter(candidate: str | Path, timeout: float = 5.0) -> str | None:
    if _host()._is_windows_apps_stub(candidate):
        return None
    raw_str = str(candidate).strip()
    if not raw_str:
        return None
    try:
        proc = subprocess.run(
            [
                raw_str,
                "-I",
                "-S",
                "-B",
                "-c",
                "import json, sys; print(json.dumps({'exe': sys.executable, 'ver': list(sys.version_info[:3])}))",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            creationflags=_host()._NO_WINDOW_FLAGS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, ValueError, IndexError):
        return None
    if not isinstance(info, dict):
        return None
    ver = info.get("ver")
    if not isinstance(ver, list) or len(ver) < 2:
        return None
    if (int(ver[0]), int(ver[1])) < (3, 10):
        return None
    exe = str(info.get("exe") or "").strip()
    if not exe or _host()._is_windows_apps_stub(exe):
        return None
    return exe


def _discover_standard_host_pythons() -> list[str]:
    """Discover standard host Python installations beyond ``PATH``/``where.exe``."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(path_obj: Path | str) -> None:
        raw = str(path_obj).strip().strip('"')
        if not raw:
            return
        p = Path(raw)
        try:
            if not p.is_file():
                return
        except OSError:
            return
        key = os.path.normcase(os.path.normpath(str(p)))
        if key not in seen:
            seen.add(key)
            found.append(str(p))

    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["py", "-0p"],
                capture_output=True,
                text=True,
                timeout=5.0,
                shell=False,
                check=False,
                **_host().windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout:
                for match in re.finditer(
                    r"([A-Za-z]:\\[^\r\n\"]+?python\.exe)",
                    proc.stdout,
                    re.IGNORECASE,
                ):
                    _add(match.group(1).strip())
        except (OSError, subprocess.TimeoutExpired):
            pass

        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        prog_files = os.environ.get("PROGRAMFILES", "").strip()
        user_profile = os.environ.get("USERPROFILE", "").strip()
        prog_data = os.environ.get("PROGRAMDATA", "").strip()

        scan_patterns: list[tuple[Path, str]] = [
            (Path("C:/"), "Python3*/python.exe"),
        ]
        if local_app:
            scan_patterns.append((Path(local_app) / "Programs" / "Python", "Python3*/python.exe"))
        if prog_files:
            scan_patterns.append((Path(prog_files), "Python3*/python.exe"))

        for base_dir, pattern in scan_patterns:
            try:
                if base_dir.is_dir():
                    for candidate in sorted(base_dir.glob(pattern)):
                        _add(candidate)
            except OSError:
                continue

        conda_bases: list[Path] = [Path("C:/"), Path("C:/tools")]
        for env_root in (user_profile, local_app, prog_data):
            if env_root:
                conda_bases.append(Path(env_root))
        for base_dir in conda_bases:
            for conda_name in ("miniconda3", "anaconda3", "Miniforge3", "mambaforge"):
                _add(base_dir / conda_name / "python.exe")
    else:
        for base_dir in (Path("/usr/bin"), Path("/usr/local/bin"), Path("/opt/homebrew/bin")):
            try:
                if base_dir.is_dir():
                    for candidate in sorted(base_dir.glob("python3*")):
                        if re.fullmatch(r"python3(?:\.\d+)*", candidate.name):
                            _add(candidate)
            except OSError:
                continue
        home = Path.home()
        for conda_name in ("miniconda3", "anaconda3", "miniforge3"):
            _add(home / conda_name / "bin" / "python")

    return found


def discover_local_python_interpreters(
    *,
    repo_root: Path | str | None = None,
    extra_interpreters: Sequence[str | Path] | None = None,
    probe_where: bool = True,
) -> list[str]:
    """Discover, probe (>=3.10), filter WindowsApps stubs, and deduplicate local Python binaries."""
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else None
    candidates: list[tuple[str, bool]] = [(sys.executable, True)]

    if extra_interpreters:
        for item in extra_interpreters:
            text = str(item).strip()
            if text:
                candidates.append((text, True))

    for cfg_item in _host()._read_configured_interpreters(root):
        candidates.append((cfg_item, True))

    if probe_where:
        cmd = ["where.exe", "python"] if os.name == "nt" else ["which", "-a", "python3", "python"]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5.0,
                shell=False,
                check=False,
                **_host().windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout:
                for line in proc.stdout.splitlines():
                    cleaned = line.strip()
                    if cleaned:
                        candidates.append((cleaned, False))
        except (OSError, subprocess.TimeoutExpired):
            pass
        for std_item in _host()._discover_standard_host_pythons():
            candidates.append((std_item, False))

    discovered: list[str] = []
    seen_canonical: set[str] = set()
    for cand, is_explicit in candidates:
        if _host()._is_windows_apps_stub(cand):
            continue
        if not is_explicit and _host()._is_externally_managed_base_python(cand):
            continue
        resolved_exe = _host()._probe_python_interpreter(cand)
        if resolved_exe is None:
            continue
        if not is_explicit and _host()._is_externally_managed_base_python(resolved_exe):
            continue
        canonical = os.path.normcase(os.path.realpath(resolved_exe))
        if canonical in seen_canonical:
            continue
        seen_canonical.add(canonical)
        discovered.append(os.path.realpath(resolved_exe))
    return discovered


def _is_local_tree_newer_than_wheel(repo_root: Path, wheel_path: Path) -> bool:
    """Return True if local source files are newer than ``wheel_path`` (or on ``OSError``)."""
    try:
        wheel_mtime_ns = wheel_path.stat().st_mtime_ns
    except OSError:
        return True
    for meta_name in ("pyproject.toml", "plugin.json"):
        meta_path = repo_root / meta_name
        if meta_path.is_file():
            try:
                if meta_path.stat().st_mtime_ns > wheel_mtime_ns:
                    return True
            except OSError:
                return True
    pkg_dir = repo_root / "fractalpus"
    if pkg_dir.is_dir():
        try:
            visited_pkg: set[tuple[int, int]] = set()
            for dirpath, dirnames, filenames in os.walk(pkg_dir, topdown=True, followlinks=False):
                dir_p = Path(dirpath)
                try:
                    dst = os.lstat(dir_p)
                    if dst.st_ino:
                        key = (int(dst.st_dev), int(dst.st_ino))
                        if key in visited_pkg:
                            dirnames[:] = []
                            continue
                        visited_pkg.add(key)
                except OSError:
                    dirnames[:] = []
                    continue
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in _host()._PLUGIN_COPY_EXCLUDES
                    and not d.lower().startswith("staging-")
                    and not _is_symlink_or_junction(dir_p / d)
                ]
                for fname in filenames:
                    if not fname.endswith(".py"):
                        continue
                    fpath = dir_p / fname
                    if fpath.stat().st_mtime_ns > wheel_mtime_ns:
                        return True
        except OSError:
            return True
    return False


def _read_cached_wheel_info(
    repo_root: Path,
    *,
    merge_commit_sha: str,
    version: str,
    dirty: bool = False,
) -> dict[str, Any] | None:
    """Return cached wheel metadata when HEAD SHA + version match a prior verified build."""
    if dirty or not str(merge_commit_sha or "").strip():
        return None
    cache_dir = repo_root / _host()._WHEEL_CACHE_REL_PATH
    if not cache_dir.is_dir():
        return None
    receipt_file = repo_root / _host()._RECEIPT_REL_PATH
    if not receipt_file.is_file():
        return None
    matched_name: str | None = None
    matched_sha256: str | None = None
    lines = _host()._read_tail_lines(receipt_file)
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not (isinstance(row, dict) and row.get("ok") is True):
            continue
        if row.get("dirty_checkout") is True:
            continue
        if str(row.get("merge_commit_sha") or "").strip() != merge_commit_sha:
            continue
        if str(row.get("version") or "").strip() != version:
            continue
        w_name = str(row.get("wheel_name") or "").strip()
        w_sha = str(row.get("wheel_sha256") or "").strip().lower()
        if w_name and _host()._HEX64_RE.match(w_sha):
            matched_name = w_name
            matched_sha256 = w_sha
            break
    if not matched_name or not matched_sha256:
        return None
    cand = cache_dir / matched_name
    if not cand.is_file():
        return None
    if _host()._sha256_file(cand) != matched_sha256:
        return None
    if _host()._is_local_tree_newer_than_wheel(repo_root, cand):
        return None
    return {
        "wheel_path": cand,
        "wheel_name": cand.name,
        "wheel_sha256": matched_sha256,
        "elapsed_s": 0.0,
        "reused": True,
    }


def _cache_built_wheel(repo_root: Path, wheel_info: dict[str, Any]) -> None:
    """Persist a verified wheel in ``.ops/cache/wheels`` for SHA-keyed reuse."""
    src = Path(wheel_info["wheel_path"])
    if not src.is_file():
        return
    cache_dir = repo_root / _host()._WHEEL_CACHE_REL_PATH
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        dest = cache_dir / src.name
        _host()._atomic_copy_file(src, dest)
    except OSError:
        pass


def discover_local_blood_compiler() -> Path | None:
    """Locate a local Blood compiler binary without hardcoded usernames."""
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand.resolve()

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            cand = Path(local_app) / "Programs" / "Blood" / "bin" / "blood.exe"
            if cand.is_file():
                return cand.resolve()

    which_blood = shutil.which("blood")
    if which_blood:
        cand = Path(which_blood)
        if cand.is_file():
            return cand.resolve()

    home_name = "blood.exe" if os.name == "nt" else "blood"
    home_cand = Path.home() / ".blood" / "bin" / home_name
    if home_cand.is_file():
        return home_cand.resolve()

    return None


def _native_source_changed_since_last_receipt(repo_root: Path) -> bool:
    last_sha = _host()._read_last_receipt_sha(repo_root, require_native_rebuilt=True)
    if not last_sha:
        return True
    diff_proc = _host()._run_git(repo_root, "diff", "--name-only", last_sha, "HEAD", "--", "fractalpus-native")
    if diff_proc.returncode != 0:
        return True
    return bool(diff_proc.stdout.strip())


def _default_shared_blood_db() -> Path:
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else Path.home() / "AppData" / "Local"
        return base / "fractalpus" / "cache" / _host()._DEFAULT_SHARED_DB_NAME
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg_cache) if xdg_cache else Path.home() / ".cache"
    return base / "fractalpus" / _host()._DEFAULT_SHARED_DB_NAME


def _is_pid_alive_safe(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ctypes.windll.kernel32.GetLastError() == 5
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _shift_card_is_live(
    card: dict[str, Any],
    card_path: Path,
    *,
    now_ts: float,
    stale_after_seconds: float,
) -> bool:
    status = str(card.get("status") or "").strip().lower()
    if status in _host()._INACTIVE_SHIFT_STATUSES:
        return False
    if (
        bool(card.get("retired"))
        or bool(card.get("archived"))
        or bool(card.get("done"))
        or card.get("active") is False
        or any(bool(card.get(field)) for field in _host()._INACTIVE_SHIFT_TIMESTAMP_FIELDS)
    ):
        return False
    raw_pid = card.get("pid")
    if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
        return _host()._is_pid_alive_safe(raw_pid)
    embedded_timestamps = [
        ts
        for field in _host()._LIVE_SHIFT_TIMESTAMP_FIELDS
        if (ts := _host()._parse_iso_timestamp_seconds(card.get(field))) is not None
    ]
    if embedded_timestamps:
        latest_ts = max(embedded_timestamps)
        if (now_ts - latest_ts) > stale_after_seconds:
            return False
    lock_candidates = (
        card_path.with_suffix(".lock"),
        card_path.parent / f".{card_path.stem}.lock",
    )
    for lock_path in lock_candidates:
        if lock_path.is_file():
            try:
                lock_age = now_ts - lock_path.stat().st_mtime
                if lock_age <= stale_after_seconds:
                    return True
            except OSError:
                continue
    if embedded_timestamps:
        return True
    try:
        card_age = now_ts - card_path.stat().st_mtime
    except OSError:
        return False
    return card_age <= stale_after_seconds


def check_active_shifts_for_upgrade(
    repo_root: Path | str | None = None,
    *,
    shifts_dirs: Sequence[Path | str] | None = None,
    exclude_cids: Sequence[str] = (),
    stale_after_seconds: float = DEFAULT_SHIFT_LOCK_STALE_SECONDS,
) -> dict[str, Any]:
    """Check live shift cards and lock freshness across repo ``.ops/shifts`` and configured shift dirs."""
    now_ts = time.time()
    excluded = {str(c).strip() for c in exclude_cids if str(c).strip()}
    candidate_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    def _add_dir(raw: Path | str | None) -> None:
        if raw is None:
            return
        p = Path(raw).expanduser()
        key = os.path.normcase(os.path.normpath(str(p)))
        if key not in seen_dirs:
            seen_dirs.add(key)
            candidate_dirs.append(p)

    if repo_root is not None:
        root = Path(repo_root).expanduser()
        _add_dir(root / ".ops" / "shifts")
        _add_dir(root / ".ops" / "shifts" / "active")
        cfg_path = root / ".ops" / "fractalpus.json"
        if cfg_path.is_file():
            try:
                repo_cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(repo_cfg, dict):
                    paths_cfg = repo_cfg.get("paths")
                    if (
                        isinstance(paths_cfg, dict)
                        and isinstance(paths_cfg.get("shifts_dir"), str)
                        and paths_cfg["shifts_dir"].strip()
                    ):
                        _add_dir(paths_cfg["shifts_dir"].strip())
                    elif isinstance(repo_cfg.get("shifts_dir"), str) and repo_cfg["shifts_dir"].strip():
                        _add_dir(repo_cfg["shifts_dir"].strip())
            except (OSError, json.JSONDecodeError, ValueError):
                pass

    if shifts_dirs is not None:
        for sd in shifts_dirs:
            _add_dir(sd)

    active_ids: list[str] = []
    seen_ids: set[str] = set()
    inactive_ids: set[str] = set()
    for sdir in candidate_dirs:
        if not sdir.is_dir():
            continue
        try:
            entries = sorted(sdir.glob("*.json"))
        except OSError:
            continue
        for card_path in entries:
            if card_path.name.lower().endswith(".staleness.json"):
                continue
            try:
                card = json.loads(card_path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if not isinstance(card, dict):
                continue
            shift_id = str(
                card.get("cid")
                or card.get("conversation_id")
                or card.get("slot")
                or ""
            ).strip()
            if not _host()._shift_card_is_live(
                card,
                card_path,
                now_ts=now_ts,
                stale_after_seconds=stale_after_seconds,
            ):
                if shift_id:
                    inactive_ids.add(shift_id)
                continue
            if not shift_id:
                if not any(k in card for k in ("level", "role", "status")):
                    continue
                shift_id = card_path.stem
            if shift_id in excluded:
                continue
            if shift_id not in seen_ids:
                seen_ids.add(shift_id)
                active_ids.append(shift_id)

    active_ids = [sid for sid in active_ids if sid not in inactive_ids]
    return {
        "active_shifts": len(active_ids),
        "active_shift_ids": active_ids,
    }

discover_host_python_interpreters = discover_local_python_interpreters
