"""Shared directory transactions for plugin upgrade and the hook watchdog."""
from __future__ import annotations

import ctypes
import errno
import json
import logging
import os
import random
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

_LOGGER = logging.getLogger(__name__)
_NO_WINDOW_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5

PLUGIN_STATE_DIR_NAME = ".fractalpus-plugin-state"
RUNTIME_STATE_DIRS: frozenset[str] = frozenset({".ops"})
MIRROR_EXCLUDE_DIRS: tuple[str, ...] = (
    ".ops",
    "__pycache__",
    ".git",
    ".worktrees",
    "worktrees",
    "build",
    "dist",
    ".ruff_cache",
    "target",
    ".venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
)


def _strip_runtime_state_dirs(slot_dir: Path) -> None:
    """Remove canary-created runtime state dirs (e.g. ``.ops``) from a staged slot."""
    if is_link(slot_dir):
        return
    for name in RUNTIME_STATE_DIRS:
        candidate = slot_dir / name
        if not is_link(candidate) and candidate.exists():
            shutil.rmtree(candidate, ignore_errors=True)


def is_link(path: Path) -> bool:
    """Include NTFS junctions even on Python versions before Path.is_junction.

    Fails closed (returns True) on permission/stat errors other than FileNotFoundError
    so recovery and cleanup never follow uninspectable reparse points.
    """
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt":
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(isinstance(attrs, int) and (attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT))
    return False


def plugin_state_dir(plugins_dir: Path) -> Path:
    """Return the sibling state directory outside ``plugins_dir`` (same filesystem).

    Canonicalizes ``plugins_dir`` so junction/symlink aliases share one lock, and
    scopes non-default sibling plugin directory names so separate installations
    under the same parent never collide on one backup slot.
    """
    resolved = plugins_dir.resolve()
    base = resolved.parent / PLUGIN_STATE_DIR_NAME
    if resolved.name.lower() == "plugins":
        return base
    return base / resolved.name


def _state_dir_for_live(live: Path) -> Path:
    return plugin_state_dir(live.parent)


def legacy_backup_path(live: Path) -> Path:
    """Legacy in-plugins-dir backup path (kept only for backward-compatible rollback migration)."""
    return live.with_name(f".{live.name}.prev_known_good")


def backup_path(live: Path) -> Path:
    """Return the recovery backup slot outside ``plugins_dir``."""
    name = "prev_known_good" if live.name.lower() == "fractalpus" else f"{live.name}.prev_known_good"
    return _state_dir_for_live(live) / name


def staging_path(live: Path, token: str | None = None) -> Path:
    """Return a unique staging directory path outside ``plugins_dir``."""
    state_dir = _state_dir_for_live(live)
    state_dir.mkdir(parents=True, exist_ok=True)
    tok = token or os.urandom(8).hex()
    prefix = "staging" if live.name.lower() == "fractalpus" else f"{live.name}.staging"
    return state_dir / f"{prefix}-{tok}"


def _migrate_legacy_backup_if_needed(live: Path) -> Path:
    """If the new backup slot does not exist yet but a legacy one does, migrate it out of plugins_dir."""
    target = backup_path(live)
    if target.exists() or is_link(target):
        return target
    legacy = legacy_backup_path(live)
    if legacy.exists() and legacy.is_dir() and not is_link(legacy):
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            legacy.rename(target)
        except OSError:
            shutil.move(str(legacy), str(target))
    return target


_RETRYABLE_WINDOWS_REPLACE_ERRORS = frozenset({5, 32})


def _is_retryable_windows_replace_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in _RETRYABLE_WINDOWS_REPLACE_ERRORS
    return isinstance(exc, PermissionError)


def _default_holder_caller() -> str:
    """Infer a concise caller label for lock-holder diagnostics."""
    try:
        frame = sys._getframe(3)
        mod = frame.f_globals.get("__name__", "?")
        fn = frame.f_code.co_name
        return f"{mod}:{fn}"
    except (AttributeError, ValueError):
        return threading.current_thread().name


def _write_meta_atomic(meta_path: Path, payload: str) -> None:
    """Write lock metadata atomically with bounded Windows WinError 5/32 retry."""
    tmp_meta = meta_path.with_name(
        f"{meta_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        tmp_meta.write_text(payload, encoding="utf-8")
        for attempt in range(8):
            try:
                os.replace(tmp_meta, meta_path)
                return
            except OSError as exc:
                if not _is_retryable_windows_replace_error(exc) or attempt >= 7:
                    raise
                time.sleep(min(0.2, 0.01 * (2**attempt) * (0.5 + random.random())))
    except OSError:
        try:
            tmp_meta.unlink(missing_ok=True)
        except OSError:
            pass


def _is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` is alive (fail-closed on permission/query errors)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                err = kernel32.GetLastError()
                return err == _ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return True
                return exit_code.value == _STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except OSError:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _read_lock_meta(meta_path: Path) -> dict[str, object] | None:
    """Read lock metadata sidecar if present and valid JSON."""
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return None


def _compute_lock_age_s(meta: dict[str, object], lock_path: Path) -> float | None:
    """Return lock age in seconds from metadata timestamp or lockfile mtime."""
    now_dt = datetime.now(timezone.utc)
    raw_ts = meta.get("acquired_at_utc") or meta.get("acquired_utc")
    if isinstance(raw_ts, str) and raw_ts.strip():
        try:
            parsed = datetime.fromisoformat(raw_ts.strip())
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0.0, (now_dt - parsed).total_seconds())
        except ValueError:
            pass
    try:
        return max(0.0, time.time() - lock_path.stat().st_mtime)
    except OSError:
        return None


def _format_lock_holder(meta_path: Path) -> str:
    """Return a concise diagnostic string describing the current lock holder."""
    data = _read_lock_meta(meta_path)
    if data is not None:
        pid = data.get("pid", "unknown")
        acquired = data.get("acquired_at_utc") or data.get("acquired_utc") or "unknown"
        thread_id = data.get("thread_id")
        holder_caller = data.get("holder_caller")
        host = data.get("host")
        parts = [f"pid={pid}"]
        if host:
            parts.append(f"host={host}")
        if thread_id is not None:
            parts.append(f"thread_id={thread_id}")
        if holder_caller:
            parts.append(f"holder_caller={holder_caller}")
        parts.append(f"acquired_utc={acquired}")
        return ", ".join(parts)
    return "unknown"


def _try_acquire_lock_nb(lock: object, fd: int) -> None:
    """Attempt a single non-blocking OS lock acquisition on ``lock``/``fd``."""
    if os.name == "nt":
        import msvcrt

        lock.seek(0)  # type: ignore[attr-defined]
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[arg-type]


def _release_lock(lock: object, fd: int) -> None:
    """Release an OS lock on ``lock``/``fd``."""
    if os.name == "nt":
        import msvcrt

        lock.seek(0)  # type: ignore[attr-defined]
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(lock, fcntl.LOCK_UN)  # type: ignore[arg-type]


def _check_stale_lock(
    lock_path: Path,
    meta_path: Path,
    *,
    current_host: str,
    stale_grace_s: float,
    checker: Callable[[int], bool],
) -> tuple[int, str, float] | None:
    """Return ``(stale_pid, host, age_s)`` if lock is provably stale, else None (fail-closed)."""
    meta = _read_lock_meta(meta_path)
    if meta is None:
        return None
    stale_pid = meta.get("pid")
    if not isinstance(stale_pid, int) or isinstance(stale_pid, bool) or stale_pid <= 0:
        return None
    if stale_pid == os.getpid():
        return None
    meta_host = meta.get("host")
    if meta_host is not None and str(meta_host).strip() != "":
        if str(meta_host) != current_host:
            return None
        resolved_host = str(meta_host)
    else:
        resolved_host = current_host
    age_s = _compute_lock_age_s(meta, lock_path)
    if age_s is None or age_s <= float(stale_grace_s):
        return None
    try:
        if checker(stale_pid):
            return None
    except (OSError, RuntimeError, ValueError, TypeError):
        return None
    return stale_pid, resolved_host, age_s


@contextmanager
def plugin_lock(
    live: Path,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.1,
    holder_caller: str | None = None,
    pid_alive_checker: Callable[[int], bool] | None = None,
    stale_grace_s: float = 30.0,
    on_reclaim: Callable[[dict[str, object]], None] | None = None,
) -> Iterator[None]:
    """Bounded-wait process lock, non-inheritable and released by the OS on crash."""
    # Keep a stable inode outside plugins_dir so Antigravity never scans it.
    state_dir = _state_dir_for_live(live)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_name = "activation.lock" if live.name.lower() == "fractalpus" else f"{live.name}.activation.lock"
    lock_path = state_dir / lock_name
    # Store holder metadata in a sibling sidecar so Windows mandatory byte-range
    # locking on byte 0 never blocks contention readers with PermissionError.
    meta_path = state_dir / f"{lock_name}.meta"
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    base_sleep = max(0.005, float(poll_interval_s))
    sleep_ceiling = max(base_sleep, 1.0)
    resolved_caller = str(holder_caller).strip() if holder_caller else _default_holder_caller()
    current_host = socket.gethostname()
    checker = pid_alive_checker if pid_alive_checker is not None else _is_pid_alive
    acquired = False
    attempt = 0

    def _open_lock() -> tuple[object, int]:
        handle = lock_path.open("a+b")
        file_fd = handle.fileno()
        try:
            os.set_inheritable(file_fd, False)
        except OSError:
            pass
        return handle, file_fd

    lock, fd = _open_lock()
    try:
        while True:
            try:
                _try_acquire_lock_nb(lock, fd)
                acquired = True
                break
            except OSError as exc:
                stale_info = _check_stale_lock(
                    lock_path,
                    meta_path,
                    current_host=current_host,
                    stale_grace_s=stale_grace_s,
                    checker=checker,
                )
                if stale_info is not None:
                    stale_pid, stale_host, age_s = stale_info
                    lock.close()  # type: ignore[attr-defined]
                    reclaimed = False
                    stale_tmp = state_dir / f"{lock_name}.stale.{os.getpid()}.{time.time_ns()}"
                    try:
                        try:
                            os.replace(lock_path, stale_tmp)
                            stale_tmp.unlink(missing_ok=True)
                        except OSError:
                            lock_path.unlink(missing_ok=True)
                        meta_path.unlink(missing_ok=True)
                        reclaimed = True
                    except OSError:
                        stale_tmp.unlink(missing_ok=True)
                    lock, fd = _open_lock()
                    if reclaimed:
                        try:
                            _try_acquire_lock_nb(lock, fd)
                            acquired = True
                            receipt: dict[str, object] = {
                                "event": "reclaimed_stale_lock",
                                "stale_pid": stale_pid,
                                "host": stale_host,
                                "lock_path": str(lock_path),
                                "age_s": round(age_s, 3),
                                "reclaimed_at_utc": datetime.now(timezone.utc).isoformat(),
                                "reclaimed_by_pid": os.getpid(),
                            }
                            _LOGGER.warning("Reclaimed stale plugin activation lock: %s", json.dumps(receipt))
                            if on_reclaim is not None:
                                on_reclaim(receipt)
                            break
                        except OSError:
                            pass

                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    holder = _format_lock_holder(meta_path)
                    raise OSError(
                        f"plugin activation lock unavailable for {live} "
                        f"(held by {holder}), retry later"
                    ) from exc
                exp_delay = min(sleep_ceiling, base_sleep * (2 ** min(attempt, 10)))
                jittered_delay = exp_delay * (0.5 + random.random() * 0.5)
                time.sleep(min(jittered_delay, remaining))
                attempt += 1

        now_iso = datetime.now(timezone.utc).isoformat()
        meta_payload = json.dumps(
            {
                "pid": os.getpid(),
                "host": current_host,
                "thread_id": threading.get_ident(),
                "holder_caller": resolved_caller,
                "acquired_utc": now_iso,
                "acquired_at_utc": now_iso,
            }
        )
        _write_meta_atomic(meta_path, meta_payload)
        yield
    finally:
        if acquired:
            try:
                meta_path.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                _release_lock(lock, fd)
            except OSError:
                pass
        try:
            lock.close()  # type: ignore[attr-defined]
        except OSError:
            pass


def _quarantine_path(live: Path) -> Path:
    qdir = _state_dir_for_live(live) / "quarantine"
    qdir.mkdir(parents=True, exist_ok=True)
    return qdir / f"{live.name}.quarantined.{time.time_ns()}"


def _claims_fractalpus_manifest(entry: Path) -> bool:
    """Return True if ``entry`` contains a plugin.json declaring ``name == 'fractalpus'``."""
    for rel in (("plugin.json",), (".claude-plugin", "plugin.json"), (".codex-plugin", "plugin.json")):
        manifest = entry.joinpath(*rel)
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict) and str(data.get("name") or "").strip().lower() == "fractalpus":
            return True
    return False


def is_shadow_plugin_entry(entry: Path) -> tuple[bool, str]:
    """Return ``(is_shadow, reason)`` for a sibling entry inside ``plugins_dir``."""
    lower = entry.name.lower()
    if lower == "fractalpus":
        return False, ""
    if lower.startswith(("..fractalpus", ".fractalpus")):
        return True, "dot-prefixed fractalpus state/staging entry inside plugins_dir shadows live plugin"
    if (lower.startswith(".") and "staging" in lower) or ("fractalpus" in lower and "staging" in lower):
        return True, "staging directory inside plugins_dir can shadow live plugin"
    if (entry.is_dir() or is_link(entry)) and _claims_fractalpus_manifest(entry):
        return True, "duplicate sibling directory declares plugin.json name 'fractalpus'"
    return False, ""


def _normalize_dir_prefix(path: Path) -> str:
    """Return a comparable directory prefix string with a trailing separator."""
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    norm = resolved.replace("\\", "/").rstrip("/")
    if os.name == "nt":
        norm = norm.lower()
    return norm + "/"


def _path_is_inside_dir(raw_path: str, dir_prefix: str) -> bool:
    """Return True if ``raw_path`` refers to ``dir_prefix`` itself or a path inside it."""
    if not raw_path:
        return False
    norm = raw_path.replace("\\", "/")
    if os.name == "nt":
        norm = norm.lower()
    base = dir_prefix[:-1]
    return norm == base or norm.startswith(dir_prefix) or (dir_prefix in norm) or (base + "/" in norm)


def _is_python_or_mcp_process(name: str, cmdline: str) -> bool:
    lower_name = name.lower()
    lower_cmd = cmdline.lower()
    return (
        "python" in lower_name
        or "fractalpus" in lower_name
        or "mcp" in lower_cmd
        or "python" in lower_cmd
        or "fractalpus" in lower_cmd
    )


def _default_list_processes_for_shadow() -> list[dict[str, object]]:
    """Enumerate running processes with PID, name, and command line (best-effort)."""
    procs: list[dict[str, object]] = []
    if os.name == "nt":
        ps_cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                "Get-CimInstance Win32_Process | "
                "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
            ),
        ]
        try:
            proc = subprocess.run(
                ps_cmd,
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0,
                check=False,
            )
            raw = (proc.stdout or "").strip()
            if proc.returncode == 0 and raw:
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    pid = item.get("ProcessId")
                    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                        procs.append(
                            {
                                "pid": pid,
                                "name": str(item.get("Name") or ""),
                                "cmdline": str(item.get("CommandLine") or ""),
                            }
                        )
        except (OSError, json.JSONDecodeError, ValueError, subprocess.TimeoutExpired):
            return []
        return procs

    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,comm=,args="],
            capture_output=True,
            text=True,
            timeout=10.0,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            for line in proc.stdout.splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) < 3:
                    continue
                try:
                    pid = int(parts[0])
                except ValueError:
                    continue
                procs.append({"pid": pid, "name": parts[1], "cmdline": parts[2]})
    except (OSError, subprocess.TimeoutExpired):
        return []
    return procs


def _default_kill_exact_pid(pid: int) -> bool:
    """Terminate an exact numeric PID (never wildcards or process names)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid in (os.getpid(), os.getppid()):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        if os.name == "nt":
            try:
                proc = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    shell=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0,
                    check=False,
                )
                return proc.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                return False
        return False


def _find_shadow_mcp_pids(
    shadow_dir: Path,
    *,
    process_lister: Callable[[], list[dict[str, object]]] | None = None,
) -> list[int]:
    """Return exact numeric PIDs of stale Python/MCP processes bound to ``shadow_dir``."""
    dir_prefix = _normalize_dir_prefix(shadow_dir)
    self_pid = os.getpid()
    parent_pid = os.getppid()
    lister = process_lister if process_lister is not None else _default_list_processes_for_shadow
    matched: set[int] = set()
    for entry in lister() or []:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            continue
        if pid in (self_pid, parent_pid):
            continue
        name = str(entry.get("name") or "")
        cmdline = str(entry.get("cmdline") or "")
        cwd = str(entry.get("cwd") or "")
        if not _is_python_or_mcp_process(name, cmdline):
            continue
        if _path_is_inside_dir(cmdline, dir_prefix) or _path_is_inside_dir(cwd, dir_prefix):
            matched.add(pid)
    return sorted(matched)


def _recycle_shadow_mcp_processes(
    shadow_dir: Path,
    *,
    process_lister: Callable[[], list[dict[str, object]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
) -> list[int]:
    """Terminate exact numeric PIDs of stale Python/MCP processes inside ``shadow_dir``."""
    self_pid = os.getpid()
    parent_pid = os.getppid()
    killer = process_killer if process_killer is not None else _default_kill_exact_pid
    recycled: list[int] = []
    for pid in _find_shadow_mcp_pids(shadow_dir, process_lister=process_lister):
        if pid in (self_pid, parent_pid):
            continue
        try:
            if killer(pid):
                recycled.append(pid)
        except OSError:
            continue
    return recycled


def _move_shadow_entry_out(
    entry: Path,
    dest: Path,
    *,
    process_lister: Callable[[], list[dict[str, object]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
) -> list[int]:
    """Move a shadow entry out of ``plugins_dir``, recycling shadow MCP PIDs on lock error."""
    dest.parent.mkdir(parents=True, exist_ok=True)

    def _try_move() -> None:
        try:
            os.replace(entry, dest)
        except OSError:
            try:
                entry.rename(dest)
            except OSError:
                shutil.move(str(entry), str(dest))

    try:
        _try_move()
        return []
    except OSError:
        if not entry.is_dir() or is_link(entry):
            raise
        recycled = _recycle_shadow_mcp_processes(
            entry,
            process_lister=process_lister,
            process_killer=process_killer,
        )
        if recycled and os.name == "nt" and process_killer is None:
            time.sleep(0.15)
        _try_move()
        return recycled


def evict_shadow_plugin_dirs(
    plugins_dir: Path,
    *,
    process_lister: Callable[[], list[dict[str, object]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
) -> list[dict[str, str]]:
    """Move any shadow/staging/duplicate-fractalpus entries out of ``plugins_dir`` into quarantine.

    Leaves ``plugins_dir / 'fractalpus'``, its resolved link target (if any), and unrelated
    plugins untouched. Migrates a legacy ``.fractalpus.prev_known_good`` into the canonical
    backup slot if no backup exists there yet. If moving a shadow directory fails due to a
    file lock (e.g. Windows ``WinError 32``), recycles only exact numeric PIDs of stale
    Python/MCP processes bound to that shadow directory and retries.
    """
    if not plugins_dir.is_dir():
        return []
    quarantine_dir = plugin_state_dir(plugins_dir) / "quarantine"
    live = plugins_dir / "fractalpus"
    live_resolved: Path | None = None
    if live.exists() or is_link(live):
        try:
            live_resolved = live.resolve()
        except OSError:
            live_resolved = None

    evicted: list[dict[str, str]] = []
    try:
        entries = sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return evicted

    for entry in entries:
        is_shadow, reason = is_shadow_plugin_entry(entry)
        if not is_shadow:
            continue
        if live_resolved is not None:
            try:
                if entry.resolve() == live_resolved:
                    continue
            except OSError:
                pass
        # Preserve a valid legacy backup by migrating it to the canonical backup slot if empty.
        if entry.name.lower() == ".fractalpus.prev_known_good" and entry.is_dir() and not is_link(entry):
            canon_backup = backup_path(live)
            if not canon_backup.exists() and not is_link(canon_backup):
                recycled = _move_shadow_entry_out(
                    entry,
                    canon_backup,
                    process_lister=process_lister,
                    process_killer=process_killer,
                )
                record = {
                    "name": entry.name,
                    "source": str(entry),
                    "destination": str(canon_backup),
                    "reason": "migrated legacy prev_known_good out of plugins_dir",
                }
                if recycled:
                    record["recycled_pids"] = ",".join(str(p) for p in recycled)
                evicted.append(record)
                continue
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        dest = quarantine_dir / entry.name
        if dest.exists() or is_link(dest):
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            dest = quarantine_dir / f"{entry.name}.{stamp}"
            counter = 1
            while dest.exists() or is_link(dest):
                dest = quarantine_dir / f"{entry.name}.{stamp}.{counter}"
                counter += 1
        recycled = _move_shadow_entry_out(
            entry,
            dest,
            process_lister=process_lister,
            process_killer=process_killer,
        )
        record = {
            "name": entry.name,
            "source": str(entry),
            "destination": str(dest),
            "reason": reason,
        }
        if recycled:
            record["recycled_pids"] = ",".join(str(p) for p in recycled)
        evicted.append(record)
    return evicted


def _is_win_lock_error(exc: BaseException) -> bool:
    """Return True for Windows sharing/access violations (WinError 5/32) or PermissionError."""
    if isinstance(exc, PermissionError):
        return True
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in _RETRYABLE_WINDOWS_REPLACE_ERRORS


def _is_fallback_swap_error(exc: BaseException) -> bool:
    """Return True for Windows lock errors (WinError 5/32) or cross-volume rename errors (EXDEV/WinError 17)."""
    if _is_win_lock_error(exc):
        return True
    if not isinstance(exc, OSError):
        return False
    return exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17


def _robocopy_mirror(
    src_dir: Path,
    dst_dir: Path,
    *,
    exclude_dirs: tuple[str, ...] = MIRROR_EXCLUDE_DIRS,
    timeout_s: float = 30.0,
) -> int:
    """Mirror ``src_dir`` into ``dst_dir`` via Windows ``robocopy /MIR /XJ /MT:16 /R:1 /W:0``.

    Robocopy exit codes ``0..7`` indicate success (no change / copied / extras removed);
    exit codes ``>= 8`` indicate a real I/O or copy failure and raise ``OSError``.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    merged_excludes = tuple(dict.fromkeys((*exclude_dirs, *MIRROR_EXCLUDE_DIRS)))
    cmd = [
        "robocopy",
        str(src_dir),
        str(dst_dir),
        "/MIR",
        "/XJ",
        "/MT:16",
        "/R:1",
        "/W:0",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NJS",
        "/NP",
        "/XD",
        *merged_excludes,
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=max(1.0, float(timeout_s)),
        shell=False,
        creationflags=_NO_WINDOW_FLAGS,
        check=False,
    )
    if proc.returncode >= 8:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise OSError(f"robocopy mirror failed (rc={proc.returncode}): {detail}")
    return proc.returncode


def _sync_tree_incremental(
    src_dir: Path,
    dst_dir: Path,
    *,
    exclude_dirs: frozenset[str] = frozenset(MIRROR_EXCLUDE_DIRS),
) -> None:
    """Incremental file-level mirror from ``src_dir`` into ``dst_dir``, skipping ``exclude_dirs`` at all depths."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    src_files: set[Path] = set()
    src_dirs: set[Path] = set()

    for dirpath, dirnames, filenames in os.walk(src_dir, topdown=True, followlinks=False):
        rel_dir = Path(dirpath).relative_to(src_dir)
        dirnames[:] = [d for d in dirnames if d not in exclude_dirs]
        if rel_dir != Path("."):
            src_dirs.add(rel_dir)
            target_dir = dst_dir / rel_dir
            if target_dir.exists() and (is_link(target_dir) or not target_dir.is_dir()):
                target_dir.unlink()
            target_dir.mkdir(parents=True, exist_ok=True)
        for dname in dirnames:
            sub_rel = dname if rel_dir == Path(".") else rel_dir / dname
            target_sub = dst_dir / sub_rel
            if target_sub.exists() and (is_link(target_sub) or not target_sub.is_dir()):
                target_sub.unlink()
            target_sub.mkdir(parents=True, exist_ok=True)
            src_dirs.add(Path(sub_rel))
        for fname in filenames:
            file_rel = Path(fname) if rel_dir == Path(".") else rel_dir / fname
            src_files.add(file_rel)
            src_file = src_dir / file_rel
            dst_file = dst_dir / file_rel
            if dst_file.exists() and dst_file.is_dir() and not is_link(dst_file):
                shutil.rmtree(dst_file)
            elif is_link(dst_file):
                dst_file.unlink()
            tmp_dst = dst_file.with_name(f".{dst_file.name}.{os.getpid()}.tmp")
            try:
                shutil.copy2(src_file, tmp_dst)
                try:
                    os.replace(tmp_dst, dst_file)
                except OSError as exc:
                    if not _is_win_lock_error(exc):
                        raise
                    tmp_dst.unlink(missing_ok=True)
                    shutil.copy2(src_file, dst_file)
            except BaseException:
                tmp_dst.unlink(missing_ok=True)
                raise

    stale_dirs: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(dst_dir, topdown=True, followlinks=False):
        rel_dir = Path(dirpath).relative_to(dst_dir)
        dirnames[:] = [d for d in dirnames if d not in exclude_dirs]
        for fname in filenames:
            file_rel = Path(fname) if rel_dir == Path(".") else rel_dir / fname
            if file_rel not in src_files:
                try:
                    (dst_dir / file_rel).unlink()
                except OSError:
                    pass
        for dname in dirnames:
            sub_rel = Path(dname) if rel_dir == Path(".") else rel_dir / dname
            if sub_rel not in src_dirs:
                stale_dirs.append(sub_rel)

    for sub_rel in sorted(stale_dirs, key=lambda p: len(p.parts), reverse=True):
        sub_path = dst_dir / sub_rel
        try:
            if is_link(sub_path):
                sub_path.unlink()
            else:
                sub_path.rmdir()
        except OSError:
            pass


def mirror_tree_in_place(
    src_dir: Path,
    dst_dir: Path,
    *,
    exclude_dirs: tuple[str, ...] = MIRROR_EXCLUDE_DIRS,
    timeout_s: float = 30.0,
) -> str:
    """Fast bounded in-place mirror (``robocopy`` on Windows, incremental sync otherwise).

    Propagates real I/O failures (including ``robocopy`` exit code ``>= 8``) so callers fail closed.
    """
    merged_excludes = tuple(dict.fromkeys((*exclude_dirs, *MIRROR_EXCLUDE_DIRS)))
    if os.name == "nt" and shutil.which("robocopy"):
        _robocopy_mirror(src_dir, dst_dir, exclude_dirs=merged_excludes, timeout_s=timeout_s)
        return "robocopy_mirror"
    _sync_tree_incremental(src_dir, dst_dir, exclude_dirs=frozenset(merged_excludes))
    return "incremental_sync"


def _promote(candidate: Path, live: Path, displaced: Path | None) -> None:
    """Use same-volume atomic renames only. Never merge two plugin trees."""
    if displaced is not None:
        displaced.parent.mkdir(parents=True, exist_ok=True)
        os.replace(live, displaced)
    try:
        os.replace(candidate, live)
    except BaseException:
        if displaced is not None:
            os.replace(displaced, live)
        raise


def quarantine_and_restore(live: Path, backup: Path) -> Path:
    """Caller holds plugin_lock and has just verified the backup."""
    allowed_backups = {backup_path(live), legacy_backup_path(live)}
    if is_link(live) or is_link(backup) or backup not in allowed_backups:
        raise OSError("refusing rollback outside the two plugin copy slots")
    quarantine = _quarantine_path(live)
    _promote(backup, live, quarantine)
    return quarantine


def activate_staged_plugin(
    staged: Path,
    live: Path,
    verify: Callable[[Path], bool],
    *,
    verify_live_before_swap: bool = True,
    allow_in_place_mirror: bool = True,
) -> str:
    """Activate a preflighted sibling under plugin_lock, undoing failed verification.

    Falls back to a bounded in-place mirror (``robocopy /MIR /XJ /R:1 /W:0`` on Windows
    or incremental file sync) when atomic directory rename fails with a Windows sharing
    violation / ``PermissionError`` (WinError 5 / 32). Always fails closed on real I/O
    errors (e.g. ``robocopy`` rc >= 8) or post-swap verification failure.
    """
    # Never carry canary-created runtime state (e.g. staged/.ops) into the live plugin slot.
    _strip_runtime_state_dirs(staged)
    state_dir = _state_dir_for_live(live)
    state_dir.mkdir(parents=True, exist_ok=True)
    backup = _migrate_legacy_backup_if_needed(live)
    if is_link(live) or is_link(backup) or (backup.exists() and not backup.is_dir()):
        raise OSError("refusing to rotate a linked or invalid plugin copy slot")
    displaced = retired = rollback = None
    if live.exists():
        # An upgrade may be repairing an already bricked installation. Never
        # sacrifice a good backup to make that copy the new recovery target.
        if (not verify_live_before_swap) or verify(live):
            displaced = rollback = backup
            if backup.exists():
                retired = state_dir / f"backup-{time.time_ns()}"
                try:
                    os.replace(backup, retired)
                except OSError as exc:
                    if not (allow_in_place_mirror and _is_fallback_swap_error(exc) and staged.is_dir()):
                        raise
                    return _activate_with_in_place_mirror(
                        staged, live, verify, state_dir=state_dir, backup=backup
                    )
        else:
            displaced = _quarantine_path(live)
            rollback = backup if backup.exists() and verify(backup) else displaced
    try:
        try:
            _promote(staged, live, displaced)
        except OSError as exc:
            if not (
                allow_in_place_mirror
                and _is_fallback_swap_error(exc)
                and live.is_dir()
                and staged.is_dir()
            ):
                raise
            if retired is not None and not backup.exists():
                try:
                    os.replace(retired, backup)
                except OSError:
                    pass
                else:
                    retired = None
            return _activate_with_in_place_mirror(
                staged, live, verify, state_dir=state_dir, backup=backup
            )
        try:
            if not verify(live):
                raise OSError("post-swap hook canary failed")
        except BaseException:
            if rollback is None:
                os.replace(live, staged)
            else:
                _promote(rollback, live, staged)
            raise
    except BaseException:
        if retired is not None and not backup.exists():
            os.replace(retired, backup)
        raise
    if retired is not None:
        shutil.rmtree(retired, ignore_errors=True)
    return "atomic_rename"


def _activate_with_in_place_mirror(
    staged: Path,
    live: Path,
    verify: Callable[[Path], bool],
    *,
    state_dir: Path,
    backup: Path,
) -> str:
    """Snapshot ``live`` for rollback, mirror ``staged`` into ``live`` (skipping non-runtime dirs), and verify."""
    exclude = MIRROR_EXCLUDE_DIRS
    mirror_rollback: Path | None = None
    if live.is_dir() and not is_link(live):
        mirror_rollback = state_dir / f"pre-mirror-{time.time_ns()}"
        mirror_tree_in_place(live, mirror_rollback, exclude_dirs=exclude)
    try:
        strategy = mirror_tree_in_place(staged, live, exclude_dirs=exclude)
        shutil.rmtree(staged, ignore_errors=True)
        if not verify(live):
            raise OSError("post-swap hook canary failed")
    except BaseException:
        if mirror_rollback is not None and mirror_rollback.is_dir():
            try:
                mirror_tree_in_place(mirror_rollback, live, exclude_dirs=exclude)
            except OSError as rb_exc:
                _LOGGER.warning("in-place mirror rollback failed: %s", rb_exc)
            finally:
                shutil.rmtree(mirror_rollback, ignore_errors=True)
        raise
    if mirror_rollback is not None and mirror_rollback.is_dir():
        try:
            if backup.exists():
                retired = state_dir / f"backup-{time.time_ns()}"
                try:
                    os.replace(backup, retired)
                    os.replace(mirror_rollback, backup)
                    shutil.rmtree(retired, ignore_errors=True)
                except OSError:
                    shutil.rmtree(mirror_rollback, ignore_errors=True)
            else:
                os.replace(mirror_rollback, backup)
        except OSError:
            shutil.rmtree(mirror_rollback, ignore_errors=True)
    return strategy
