"""Resilient shadow plugin directory eviction with bounded retries and retry queue."""
from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.plugin_recovery import (
    backup_path,
    is_link,
    is_shadow_plugin_entry,
    plugin_state_dir,
)
from fractalpus.subprocess_utils import (
    build_powershell_command,
    windows_silent_subprocess_kwargs,
)

SHADOW_RETRY_FILENAME: str = "shadow_eviction_retry.json"
_RETRY_QUEUE_SCHEMA_VERSION: str = "1.0"
_TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32, 33})
_MISSING_PATH_WINERRORS: frozenset[int] = frozenset({2, 3})
_TRANSIENT_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EACCES,
        errno.EPERM,
        errno.EBUSY,
        errno.ETXTBSY,
    }
)
_PROTECTED_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "antigravity.exe",
        "antigravity",
        "code.exe",
        "code",
        "electron.exe",
        "electron",
        "explorer.exe",
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "windowsterminal.exe",
        "conhost.exe",
        "svchost.exe",
        "csrss.exe",
        "lsass.exe",
        "services.exe",
        "wininit.exe",
        "winlogon.exe",
        "system",
        "systemd",
        "init",
        "launchd",
    }
)
_NEUTRALIZE_MANIFEST_RELPATHS: tuple[str, ...] = (
    "plugin.json",
    "hooks.json",
    "mcp_config.json",
    "rules/AGENTS.md",
)


def plugin_backups_dir(plugins_dir: Path | None = None) -> Path:
    """Return the out-of-``plugins/`` backup/staging directory to avoid Antigravity ``WinError 32`` locks."""
    if plugins_dir is not None:
        return plugin_state_dir(Path(plugins_dir)) / "backups"
    return Path.home() / ".gemini" / "config" / ".fractalpus-plugin-state" / "backups"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_missing_path_error(exc: BaseException) -> bool:
    """Return True for FileNotFoundError or OSError with WinError 2/3 or ENOENT."""
    if isinstance(exc, FileNotFoundError):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in _MISSING_PATH_WINERRORS:
            return True
        if getattr(exc, "errno", None) == errno.ENOENT:
            return True
    return False


def is_transient_lock_error(exc: BaseException) -> bool:
    """Return True for transient permission/sharing-lock errors eligible for retry."""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in _TRANSIENT_WINERRORS:
            return True
        if getattr(exc, "errno", None) in _TRANSIENT_ERRNOS:
            return True
    return False


def _default_move(src: Path, dest: Path) -> None:
    """Move ``src`` to ``dest`` preferring atomic replace, then rename, then shutil.move.

    Transient lock errors are re-raised immediately so callers retry cleanly
    instead of falling through to ``shutil.move``'s copytree+rmtree fallback,
    which can leave a partial copy behind on a locked Windows directory.
    """
    try:
        os.replace(src, dest)
    except OSError as exc:
        if is_transient_lock_error(exc):
            raise
        try:
            src.rename(dest)
        except OSError as exc2:
            if is_transient_lock_error(exc2):
                raise
            shutil.move(str(src), str(dest))


def _unique_quarantine_dest(quarantine_dir: Path, entry_name: str) -> Path:
    dest = quarantine_dir / entry_name
    if not dest.exists() and not is_link(dest):
        return dest
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = quarantine_dir / f"{entry_name}.{stamp}"
    counter = 1
    while candidate.exists() or is_link(candidate):
        candidate = quarantine_dir / f"{entry_name}.{stamp}.{counter}"
        counter += 1
    return candidate


def _validate_retry_params(max_attempts: int, retry_delay_s: float) -> tuple[int, float]:
    """Fail-closed validation for retry count and delay parameters."""
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError(f"max_attempts must be a positive int, got {max_attempts!r}")
    if isinstance(retry_delay_s, bool) or not isinstance(retry_delay_s, (int, float)):
        raise TypeError(f"retry_delay_s must be a finite non-negative number, got {retry_delay_s!r}")
    delay = float(retry_delay_s)
    if not math.isfinite(delay) or delay < 0.0:
        raise ValueError(f"retry_delay_s must be a finite non-negative number, got {retry_delay_s!r}")
    return max_attempts, delay


def _write_json_atomic(
    path: Path,
    payload: dict[str, Any],
    *,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
) -> None:
    attempts, delay_s = _validate_retry_params(max_attempts, retry_delay_s)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        last_exc: BaseException | None = None
        for attempt in range(1, attempts + 1):
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                return
            except OSError as exc:
                if not is_transient_lock_error(exc) or attempt >= attempts:
                    raise
                last_exc = exc
                if delay_s > 0:
                    time.sleep(delay_s)
        if last_exc is not None:
            raise last_exc
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _normalize_path_for_match(raw: str) -> str:
    cleaned = raw.strip().strip('"').strip("'").replace("/", "\\") if os.name == "nt" else raw.strip().strip('"').strip("'")
    normalized = os.path.normpath(cleaned)
    return normalized.lower() if os.name == "nt" else normalized


def _text_references_shadow_dir(text: str, target_norm: str) -> bool:
    if not text or not target_norm:
        return False
    haystack = text.replace("/", "\\").lower() if os.name == "nt" else text
    sep = "\\" if os.name == "nt" else "/"
    prefix = target_norm.rstrip(sep)
    if not prefix:
        return False
    start = 0
    while True:
        idx = haystack.find(prefix, start)
        if idx < 0:
            return False
        before_ok = idx == 0 or haystack[idx - 1] in (' ', '\t', '"', "'", "=", ";", ",")
        end = idx + len(prefix)
        after_ok = end == len(haystack) or haystack[end] in (sep, ' ', '\t', '"', "'", ";", ",")
        if before_ok and after_ok:
            return True
        start = idx + 1


def _default_list_processes() -> list[dict[str, Any]]:
    if os.name == "nt":
        ps_script = (
            "Get-CimInstance Win32_Process "
            "| Select-Object ProcessId,Name,ExecutablePath,CommandLine "
            "| ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                build_powershell_command(ps_script),
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return []
            raw = json.loads(proc.stdout)
            items = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
            results: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                results.append(
                    {
                        "pid": item.get("ProcessId"),
                        "name": str(item.get("Name") or ""),
                        "executable_path": str(item.get("ExecutablePath") or ""),
                        "cmdline": str(item.get("CommandLine") or ""),
                    }
                )
            return results
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, ValueError):
            return []

    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,comm=,args="],
            capture_output=True,
            text=True,
            timeout=5.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not proc.stdout:
            return []
        results = []
        for line in proc.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            name = parts[1]
            cmdline = parts[2] if len(parts) > 2 else name
            results.append(
                {
                    "pid": pid,
                    "name": name,
                    "executable_path": "",
                    "cmdline": cmdline,
                }
            )
        return results
    except (OSError, subprocess.TimeoutExpired):
        return []


def _default_kill_pid(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError(f"pid must be a positive int, got {pid!r}")
    killed = False
    try:
        os.kill(pid, signal.SIGTERM)
        killed = True
    except OSError:
        pass
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True,
                text=True,
                timeout=5.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                killed = True
        except (OSError, subprocess.TimeoutExpired):
            pass
    return killed


def terminate_shadow_dir_processes(
    shadow_dir: Path,
    *,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
) -> list[int]:
    """Terminate only exact numeric PIDs running inside ``shadow_dir``."""
    target = Path(shadow_dir)
    if target.name.lower() == "fractalpus":
        return []
    try:
        target_resolved = target.resolve()
    except OSError:
        target_resolved = target
    target_norm = _normalize_path_for_match(str(target_resolved))
    raw_norm = _normalize_path_for_match(str(target))
    protected_pids = {os.getpid(), os.getppid()}

    lister = process_lister if process_lister is not None else _default_list_processes
    killer = process_killer if process_killer is not None else _default_kill_pid

    try:
        procs = lister() or []
    except Exception:  # noqa: BLE001
        return []

    terminated: list[int] = []
    seen_pids: set[int] = set()
    for proc in procs:
        if not isinstance(proc, dict):
            continue
        raw_pid = proc.get("pid") if "pid" in proc else proc.get("ProcessId")
        if not isinstance(raw_pid, int) or isinstance(raw_pid, bool) or raw_pid <= 0:
            continue
        if raw_pid in protected_pids or raw_pid in seen_pids:
            continue
        name = str(proc.get("name") or proc.get("Name") or "").strip().lower()
        if name in _PROTECTED_PROCESS_NAMES:
            continue
        exe_path = str(proc.get("executable_path") or proc.get("ExecutablePath") or "")
        cmdline = str(proc.get("cmdline") or proc.get("CommandLine") or "")
        matches = (
            _text_references_shadow_dir(exe_path, target_norm)
            or _text_references_shadow_dir(cmdline, target_norm)
            or (raw_norm != target_norm and (
                _text_references_shadow_dir(exe_path, raw_norm)
                or _text_references_shadow_dir(cmdline, raw_norm)
            ))
        )
        if not matches:
            continue
        seen_pids.add(raw_pid)
        try:
            if killer(raw_pid):
                terminated.append(raw_pid)
        except Exception:  # noqa: BLE001, S112
            continue

    terminated.sort()
    return terminated


def neutralize_locked_shadow_plugin_dir(shadow_dir: Path) -> dict[str, Any]:
    """Fail-closed neutralizer: disable plugin manifests inside a locked shadow dir."""
    target = Path(shadow_dir)
    if target.name.lower() == "fractalpus":
        return {
            "ok": False,
            "refused": True,
            "reason": "refused_live_plugin_dir",
            "neutralized": False,
            "neutralized_files": [],
            "errors": [],
        }

    neutralized_files: list[str] = []
    errors: list[str] = []
    for rel in _NEUTRALIZE_MANIFEST_RELPATHS:
        fpath = target / rel
        if not fpath.exists() and not is_link(fpath):
            continue
        try:
            fpath.unlink()
            neutralized_files.append(rel)
            continue
        except OSError:
            pass
        try:
            os.chmod(fpath, 0o666)
            fpath.unlink()
            neutralized_files.append(rel)
            continue
        except OSError:
            pass
        try:
            disabled_path = fpath.with_name(f"{fpath.name}.disabled.{os.getpid()}")
            os.replace(fpath, disabled_path)
            neutralized_files.append(rel)
        except OSError as exc:
            errors.append(f"{rel}: {exc}")

    return {
        "ok": not errors,
        "refused": False,
        "neutralized": bool(neutralized_files),
        "neutralized_files": neutralized_files,
        "errors": errors,
    }


def evict_shadow_plugin_dirs_resilient(
    plugins_dir: Path,
    *,
    dry_run: bool = False,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
    retry_queue_path: Path | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Evict shadow/staging/duplicate plugin entries with bounded lock retries.

    Leaves ``plugins_dir / 'fractalpus'``, its resolved link target (if any), and
    unrelated plugins untouched. Migrates a legacy ``.fractalpus.prev_known_good``
    directory into ``backup_path(live)`` when no canonical backup exists yet;
    otherwise moves entries into ``plugin_state_dir(plugins_dir) / 'quarantine'``.

    When ``dry_run=True``, inspects shadow plugin directories and reports them
    in ``planned`` without mutating disk, creating directories, or writing the
    retry queue.

    Missing-path errors (``FileNotFoundError``, ``WinError 3`` / ``ENOENT``)
    during eviction are treated as clean no-ops and recorded in
    ``skipped_missing``.

    Transient lock errors (such as Windows ``PermissionError`` ``[WinError 32]``)
    are retried up to ``max_attempts`` times and, if still locked, recorded in a
    JSON retry queue instead of crashing the caller. Non-transient exceptions
    propagate immediately.
    """
    attempts, delay_s = _validate_retry_params(max_attempts, retry_delay_s)
    plugins_path = Path(plugins_dir)
    queue_path = (
        Path(retry_queue_path).expanduser()
        if retry_queue_path is not None
        else (plugin_state_dir(plugins_path) / SHADOW_RETRY_FILENAME)
    )
    evicted: list[dict[str, str]] = []
    planned: list[dict[str, str]] = []
    skipped_missing: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []

    if not plugins_path.is_dir():
        return {
            "ok": True,
            "degraded": False,
            "dry_run": bool(dry_run),
            "evicted": evicted,
            "planned": planned,
            "skipped_missing": skipped_missing,
            "deferred": deferred,
            "retry_queue_path": str(queue_path),
        }

    mover = move_fn if move_fn is not None else _default_move
    quarantine_dir = plugin_state_dir(plugins_path) / "quarantine"
    live = plugins_path / "fractalpus"
    live_resolved: Path | None = None
    if live.exists() or is_link(live):
        try:
            live_resolved = live.resolve()
        except OSError:
            live_resolved = None

    try:
        entries = sorted(plugins_path.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        err_msg = str(exc) or type(exc).__name__
        deferred.append(
            {
                "name": plugins_path.name,
                "source": str(plugins_path),
                "destination": "",
                "reason": "failed to enumerate plugins_dir",
                "error": err_msg,
                "winerror": getattr(exc, "winerror", None),
                "attempts": 1,
                "queued_utc": _utc_now_iso(),
            }
        )
        return {
            "ok": False,
            "degraded": True,
            "dry_run": bool(dry_run),
            "evicted": evicted,
            "planned": planned,
            "skipped_missing": skipped_missing,
            "deferred": deferred,
            "error": err_msg,
            "retry_queue_path": str(queue_path),
        }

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

        dest: Path
        effective_reason = reason
        if (
            entry.name.lower() == ".fractalpus.prev_known_good"
            and entry.is_dir()
            and not is_link(entry)
        ):
            canon_backup = backup_path(live)
            if not canon_backup.exists() and not is_link(canon_backup):
                if not dry_run:
                    canon_backup.parent.mkdir(parents=True, exist_ok=True)
                dest = canon_backup
                effective_reason = "migrated legacy prev_known_good out of plugins_dir"
            else:
                if not dry_run:
                    quarantine_dir.mkdir(parents=True, exist_ok=True)
                dest = _unique_quarantine_dest(quarantine_dir, entry.name)
        else:
            if not dry_run:
                quarantine_dir.mkdir(parents=True, exist_ok=True)
            dest = _unique_quarantine_dest(quarantine_dir, entry.name)

        if dry_run:
            planned.append(
                {
                    "name": entry.name,
                    "source": str(entry),
                    "destination": str(dest),
                    "reason": effective_reason,
                }
            )
            continue

        last_exc: BaseException | None = None
        moved = False
        already_missing = False
        source_still_exists = False
        for attempt in range(1, attempts + 1):
            try:
                mover(entry, dest)
                moved = True
                break
            except Exception as exc:
                if is_missing_path_error(exc):
                    if not entry.exists() and not is_link(entry):
                        already_missing = True
                        break
                    last_exc = exc
                    source_still_exists = True
                    break
                if not is_transient_lock_error(exc):
                    raise
                last_exc = exc
                if attempt < attempts and delay_s > 0:
                    time.sleep(delay_s)

        terminated_pids: list[int] = []
        if (
            not moved
            and not already_missing
            and not source_still_exists
            and last_exc is not None
            and is_transient_lock_error(last_exc)
        ):
            terminated_pids = terminate_shadow_dir_processes(
                entry,
                process_lister=process_lister,
                process_killer=process_killer,
            )
            if terminated_pids:
                try:
                    mover(entry, dest)
                    moved = True
                except Exception as exc:
                    if is_missing_path_error(exc):
                        if not entry.exists() and not is_link(entry):
                            already_missing = True
                        else:
                            last_exc = exc
                            source_still_exists = True
                    elif is_transient_lock_error(exc):
                        last_exc = exc
                    else:
                        raise

        if already_missing:
            skipped_missing.append(
                {
                    "name": entry.name,
                    "source": str(entry),
                    "destination": str(dest),
                    "reason": effective_reason,
                    "already_missing": True,
                }
            )
        elif moved:
            evicted_entry: dict[str, Any] = {
                "name": entry.name,
                "source": str(entry),
                "destination": str(dest),
                "reason": effective_reason,
            }
            if terminated_pids:
                evicted_entry["terminated_pids"] = terminated_pids
            evicted.append(evicted_entry)
        else:
            assert last_exc is not None
            neutralize_info = (
                neutralize_locked_shadow_plugin_dir(entry)
                if (not source_still_exists and is_transient_lock_error(last_exc))
                else {"neutralized": False, "neutralized_files": []}
            )
            entry_deferred: dict[str, Any] = {
                "name": entry.name,
                "source": str(entry),
                "destination": str(dest),
                "reason": effective_reason,
                "error": str(last_exc) or type(last_exc).__name__,
                "winerror": getattr(last_exc, "winerror", None),
                "attempts": attempts,
                "queued_utc": _utc_now_iso(),
                "terminated_pids": terminated_pids,
                "neutralized_files": list(neutralize_info.get("neutralized_files") or []),
                "neutralized": bool(neutralize_info.get("neutralized")),
            }
            if source_still_exists:
                entry_deferred["source_still_exists"] = True
            deferred.append(entry_deferred)

    if not dry_run and (deferred or queue_path.exists()):
        payload: dict[str, Any] = {
            "schema_version": _RETRY_QUEUE_SCHEMA_VERSION,
            "plugins_dir": str(plugins_path),
            "updated_utc": _utc_now_iso(),
            "deferred": deferred,
        }
        try:
            _write_json_atomic(queue_path, payload, max_attempts=attempts, retry_delay_s=delay_s)
        except OSError as exc:
            err_msg = str(exc) or type(exc).__name__
            return {
                "ok": False,
                "degraded": True,
                "dry_run": bool(dry_run),
                "evicted": evicted,
                "planned": planned,
                "skipped_missing": skipped_missing,
                "deferred": deferred,
                "error": err_msg,
                "retry_queue_path": str(queue_path),
            }

    has_source_still_exists = any(item.get("source_still_exists") for item in deferred)
    return {
        "ok": not has_source_still_exists,
        "degraded": bool(deferred),
        "dry_run": bool(dry_run),
        "evicted": evicted,
        "planned": planned,
        "skipped_missing": skipped_missing,
        "deferred": deferred,
        "retry_queue_path": str(queue_path),
    }


@contextlib.contextmanager
def resilient_shadow_eviction_context(
    plugins_dir: Path | None = None,
) -> Iterator[dict[str, Any]]:
    """Temporarily route legacy ``evict_shadow_plugin_dirs`` calls through the resilient evictor."""
    import fractalpus.local_self_upgrade as _lsu
    import fractalpus.plugin_recovery as _pr

    orig_pr = _pr.evict_shadow_plugin_dirs
    orig_lsu = _lsu.evict_shadow_plugin_dirs
    state: dict[str, Any] = {"calls": [], "deferred": []}

    def _resilient_evict(target_dir: Path | str | None = None) -> list[dict[str, str]]:
        resolved_target = target_dir if target_dir is not None else plugins_dir
        if resolved_target is None:
            return []
        res = evict_shadow_plugin_dirs_resilient(Path(resolved_target))
        state["calls"].append(res)
        if res.get("deferred"):
            state["deferred"].extend(res["deferred"])
        if not res.get("ok", True):
            raise RuntimeError(str(res.get("error") or "shadow_eviction_failed"))
        return list(res.get("evicted") or [])

    _pr.evict_shadow_plugin_dirs = _resilient_evict
    _lsu.evict_shadow_plugin_dirs = _resilient_evict
    try:
        yield state
    finally:
        _pr.evict_shadow_plugin_dirs = orig_pr
        _lsu.evict_shadow_plugin_dirs = orig_lsu


def purge_stale_old_artifacts(
    target_dir: Path,
    *,
    max_age_s: float = 0.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Lazily delegate stale ``*.old.<pid>.<hex>`` native artifact purging (fail-open)."""
    try:
        from fractalpus.native_cutover.installer import purge_stale_old_native_files

        return purge_stale_old_native_files(
            target_dir,
            max_age_s=max_age_s,
            dry_run=dry_run,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "directory": str(target_dir),
            "dry_run": bool(dry_run),
            "candidates": [],
            "removed": [],
            "removed_count": 0,
            "bytes_reclaimed": 0,
            "skipped_locked": [],
            "failed": [{"path": str(target_dir), "error": f"{type(exc).__name__}: {exc}"}],
            "elapsed_ms": 0.0,
        }


def is_shadow_eviction_converged(
    plugins_dir: Path | str,
    *,
    retry_queue_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only convergence check for shadow plugin eviction in *plugins_dir*."""
    plugins_path = Path(plugins_dir)
    queue_path = (
        Path(retry_queue_path).expanduser()
        if retry_queue_path is not None
        else (plugin_state_dir(plugins_path) / SHADOW_RETRY_FILENAME)
    )
    remaining: list[str] = []
    if plugins_path.is_dir():
        try:
            for entry in sorted(plugins_path.iterdir(), key=lambda p: p.name.lower()):
                is_shadow, _reason = is_shadow_plugin_entry(entry)
                if is_shadow:
                    remaining.append(entry.name)
        except OSError:
            return {
                "converged": False,
                "remaining": remaining,
                "retry_queue_exists": queue_path.exists(),
                "error": "failed_to_scan_plugins_dir",
            }
    return {
        "converged": len(remaining) == 0,
        "remaining": remaining,
        "retry_queue_exists": queue_path.exists(),
    }


DISGUISED_NATIVE_MAX_SCRIPT_BYTES: int = 1024 * 1024
_DISGUISED_WRAPPER_NAMES: tuple[str, ...] = ("fractalpus.exe", "fractalpus")
_NATIVE_BINARY_NAMES: tuple[str, ...] = ("fractalpus-native.exe", "fractalpus-native")


def _default_probe_version(candidate: Path) -> str:
    """Safely probe ``<candidate> --version`` and return combined stdout+stderr."""
    try:
        proc = subprocess.run(
            [str(candidate), "--version"],
            capture_output=True,
            text=True,
            timeout=3.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return f"{proc.stdout or ''}{proc.stderr or ''}".strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _iter_deduped_dirs(search_dirs: Sequence[Path | str] | None) -> list[Path]:
    raw_dirs: Sequence[Path | str] = (
        [Path.home() / ".local" / "bin"] if search_dirs is None else search_dirs
    )
    result: list[Path] = []
    seen: set[str] = set()
    for raw in raw_dirs:
        if not raw:
            continue
        p = Path(raw)
        key = _normalize_path_for_match(str(p))
        if key in seen:
            continue
        seen.add(key)
        result.append(p)
    return result


def detect_disguised_native_binaries(
    search_dirs: Sequence[Path | str] | None = None,
    *,
    size_threshold_bytes: int = DISGUISED_NATIVE_MAX_SCRIPT_BYTES,
    probe_version: bool = True,
    version_runner: Callable[[Path], str] | None = None,
) -> list[dict[str, Any]]:
    """Detect disguised native binaries sitting under wrapper names ``fractalpus(.exe)``.

    Never flags legitimate ``fractalpus-native`` or ``fractalpus-native.exe`` binaries.
    """
    runner = version_runner if version_runner is not None else _default_probe_version
    detected: list[dict[str, Any]] = []
    for directory in _iter_deduped_dirs(search_dirs):
        if not directory.is_dir():
            continue
        for name in _DISGUISED_WRAPPER_NAMES:
            candidate = directory / name
            if not candidate.is_file():
                continue
            try:
                size_bytes = candidate.stat().st_size
            except OSError:
                continue
            reasons: list[str] = []
            if size_bytes > size_threshold_bytes:
                reasons.append("size_exceeds_threshold")
            version_output = ""
            if probe_version:
                try:
                    version_output = str(runner(candidate) or "")
                except (OSError, subprocess.TimeoutExpired):
                    version_output = ""
                if "fractalpus-native" in version_output.lower():
                    reasons.append("reports_fractalpus_native")
            if not reasons:
                continue
            detected.append(
                {
                    "path": str(candidate),
                    "name": name,
                    "dir": str(directory),
                    "size_bytes": size_bytes,
                    "reasons": reasons,
                    "reason": ",".join(reasons),
                    "version_output": version_output,
                }
            )
    return detected


def evict_disguised_native_binaries(
    search_dirs: Sequence[Path | str] | None = None,
    *,
    quarantine_dir: Path | None = None,
    dry_run: bool = False,
    size_threshold_bytes: int = DISGUISED_NATIVE_MAX_SCRIPT_BYTES,
    probe_version: bool = True,
    version_runner: Callable[[Path], str] | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
) -> dict[str, Any]:
    """Quarantine disguised native binaries found under wrapper names ``fractalpus(.exe)``.

    Preserves legitimate ``fractalpus-native(.exe)`` binaries and genuine Python
    ``fractalpus(.exe)`` console scripts.
    """
    attempts, delay_s = _validate_retry_params(max_attempts, retry_delay_s)
    dirs = _iter_deduped_dirs(search_dirs)
    qdir = (
        Path(quarantine_dir)
        if quarantine_dir is not None
        else (plugin_backups_dir().parent / "quarantine" / "native-shadow")
    )
    detected = detect_disguised_native_binaries(
        dirs,
        size_threshold_bytes=size_threshold_bytes,
        probe_version=probe_version,
        version_runner=version_runner,
    )
    detected_keys = {_normalize_path_for_match(item["path"]) for item in detected}
    preserved: list[dict[str, Any]] = []
    for directory in dirs:
        if not directory.is_dir():
            continue
        for name in (*_NATIVE_BINARY_NAMES, *_DISGUISED_WRAPPER_NAMES):
            candidate = directory / name
            if not candidate.is_file():
                continue
            if _normalize_path_for_match(str(candidate)) in detected_keys:
                continue
            try:
                size_bytes = candidate.stat().st_size
            except OSError:
                continue
            preserved.append(
                {
                    "path": str(candidate),
                    "name": name,
                    "dir": str(directory),
                    "size_bytes": size_bytes,
                }
            )

    mover = move_fn if move_fn is not None else _default_move
    evicted: list[dict[str, Any]] = []
    planned: list[dict[str, Any]] = []
    skipped_missing: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []

    for item in detected:
        src = Path(item["path"])
        dest = _unique_quarantine_dest(qdir, src.name)
        if dry_run:
            planned.append(
                {
                    "name": src.name,
                    "source": str(src),
                    "destination": str(dest),
                    "reason": item["reason"],
                    "reasons": list(item["reasons"]),
                    "size_bytes": item["size_bytes"],
                }
            )
            continue

        qdir.mkdir(parents=True, exist_ok=True)
        last_exc: BaseException | None = None
        moved = False
        already_missing = False
        for attempt in range(1, attempts + 1):
            try:
                mover(src, dest)
                moved = True
                break
            except Exception as exc:
                if is_missing_path_error(exc):
                    already_missing = True
                    break
                if not is_transient_lock_error(exc):
                    raise
                last_exc = exc
                if attempt < attempts and delay_s > 0:
                    time.sleep(delay_s)

        if already_missing:
            skipped_missing.append(
                {
                    "name": src.name,
                    "source": str(src),
                    "destination": str(dest),
                    "reason": item["reason"],
                    "already_missing": True,
                }
            )
        elif moved:
            evicted.append(
                {
                    "name": src.name,
                    "source": str(src),
                    "destination": str(dest),
                    "reason": item["reason"],
                    "reasons": list(item["reasons"]),
                    "size_bytes": item["size_bytes"],
                }
            )
        else:
            assert last_exc is not None
            deferred.append(
                {
                    "name": src.name,
                    "source": str(src),
                    "destination": str(dest),
                    "reason": item["reason"],
                    "reasons": list(item["reasons"]),
                    "error": str(last_exc) or type(last_exc).__name__,
                    "winerror": getattr(last_exc, "winerror", None),
                    "attempts": attempts,
                    "queued_utc": _utc_now_iso(),
                }
            )

    return {
        "ok": len(deferred) == 0,
        "degraded": bool(deferred),
        "dry_run": bool(dry_run),
        "detected": detected,
        "evicted": evicted,
        "planned": planned,
        "skipped_missing": skipped_missing,
        "deferred": deferred,
        "preserved": preserved,
        "quarantine_dir": str(qdir),
    }


def verify_shadow_eviction_parity(
    plugins_dir: Path | str,
    *,
    canonical_binary: Path | str | None = None,
    search_dirs: Sequence[Path | str] | None = None,
    dry_run: bool = False,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
    retry_queue_path: Path | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    version_runner: Callable[[Path], str] | None = None,
    probe_version: bool = False,
    shim_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Delegate shadow eviction parity verification and SHA-384 receipt emission."""
    from fractalpus.upgrade_cells import (
        shadow_eviction_parity_verifier as _shadow_eviction_parity_verifier,
    )

    resolved_shim_names = (
        _shadow_eviction_parity_verifier.DEFAULT_SHIM_NAMES
        if shim_names is None
        else shim_names
    )
    return _shadow_eviction_parity_verifier.verify_shadow_eviction_parity(
        plugins_dir,
        canonical_binary=canonical_binary,
        search_dirs=search_dirs,
        dry_run=dry_run,
        max_attempts=max_attempts,
        retry_delay_s=retry_delay_s,
        retry_queue_path=retry_queue_path,
        move_fn=move_fn,
        process_lister=process_lister,
        process_killer=process_killer,
        version_runner=version_runner,
        probe_version=probe_version,
        shim_names=resolved_shim_names,
    )
