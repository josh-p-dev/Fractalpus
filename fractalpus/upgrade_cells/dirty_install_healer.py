"""Self-healing orchestrator for dirty Fractalpus installs (#3271).

Handles:
1. Split-brain multi-Python & site-packages conflicts / pip debris.
2. Stale ``fractalpus mcp serve`` daemon detection & exact numeric PID recycling.
3. Stale ``.ops/fractalpus.lock.json`` reconciliation against authoritative repo metadata.
4. ``hooks.json`` bare ``python``/``python3`` repair to quoted absolute ``sys.executable``.
5. Resilient shadow plugin eviction (with ``dry_run`` and graceful ``WinError 3`` no-op).
6. Post-heal ``fractalpus doctor`` verification.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import site
import subprocess
import sys
import sysconfig
import tempfile
import time
from typing import Any

from fractalpus.local_self_upgrade import _is_exact_mcp_serve_cmdline
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.activation_receipt import probe_all_local_pythons
from fractalpus.upgrade_cells.shadow_eviction import (
    evict_shadow_plugin_dirs_resilient,
    is_missing_path_error,
    is_transient_lock_error,
)

_DIST_EGG_RE = re.compile(
    r"^fractalpus-(?P<ver>[^/\\]+?)(?:-py\d[\d.]*)?\.(?:egg|egg-info|dist-info)$",
    re.IGNORECASE,
)
_PIP_DEBRIS_RE = re.compile(
    r"^~[+-][^/\\]*?(?:ractalpus|fractalpus)[^/\\]*$",
    re.IGNORECASE,
)
_PYPROJECT_VERSION_RE = re.compile(
    r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']'
)
_BARE_PYTHON_CMD_RE = re.compile(
    r'^(?P<lead>\s*)(?P<exe>python3?)(?P<tail>(?:\s+.*)?)$',
    re.IGNORECASE,
)
_SELF_QUERY_RE = re.compile(
    r"\b(?:Get-CimInstance|Get-WmiObject|Win32_Process)\b",
    re.IGNORECASE,
)
_SEMVER_KEY_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(.*)$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_version_key(ver: str) -> tuple[int, int, int, int, str]:
    text = str(ver or "").strip()
    m = _SEMVER_KEY_RE.match(text)
    if not m:
        return (0, 0, 0, 0, text)
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    rest = m.group(4) or ""
    # Stable release (no prerelease suffix) sorts after prerelease.
    is_stable = 1 if not rest.startswith("-") else 0
    return (major, minor, patch, is_stable, rest)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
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
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _read_authoritative_version(repo_root: Path) -> str:
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8")
            m = _PYPROJECT_VERSION_RE.search(text)
            if m and m.group(1).strip():
                return m.group(1).strip()
        except OSError:
            pass
    for rel in (
        ".claude-plugin/plugin.json",
        ".codex-plugin/plugin.json",
        "plugin.json",
    ):
        cand = repo_root / rel
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                ver = str(data.get("version") or "").strip() if isinstance(data, dict) else ""
                if ver:
                    return ver
            except (OSError, ValueError, TypeError):
                pass
    return ""


def _read_git_head_sha(repo_root: Path) -> str:
    if not (repo_root / ".git").exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _discover_site_packages_dirs(site_packages_dirs: list[Path | str] | None) -> list[Path]:
    if site_packages_dirs is not None:
        return [Path(p) for p in site_packages_dirs]
    seen: set[str] = set()
    out: list[Path] = []

    def _add(raw: str | Path | None) -> None:
        if not raw:
            return
        p = Path(raw)
        key = os.path.normcase(str(p))
        if key in seen:
            return
        seen.add(key)
        out.append(p)

    try:
        from fractalpus.doctor_cells._common import _site_packages_dirs

        for sp in _site_packages_dirs():
            _add(sp)
    except Exception:
        pass

    try:
        paths = sysconfig.get_paths()
        _add(paths.get("purelib"))
        _add(paths.get("platlib"))
    except Exception:
        pass

    try:
        for sp in site.getsitepackages():
            _add(sp)
    except Exception:
        pass

    try:
        _add(site.getusersitepackages())
    except Exception:
        pass

    return out


def _default_remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def remove_path_resilient(
    path: Path | str,
    *,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    remove_fn: Callable[[Path], Any] | None = None,
    on_lock_callback: Callable[[BaseException], Any] | None = None,
) -> dict[str, Any]:
    """Remove a file or directory with bounded retry on transient lock errors.

    Missing-path errors (``FileNotFoundError``, ``WinError 2/3``, ``ENOENT``)
    are treated as clean no-ops.
    """
    target = Path(path)
    remover = remove_fn if remove_fn is not None else _default_remove_path
    attempts = max(1, int(max_retries))
    lock_callback_fired = False
    last_exc: BaseException | None = None

    for attempt in range(1, attempts + 1):
        try:
            remover(target)
            return {
                "ok": True,
                "path": str(target),
                "removed": True,
                "already_missing": False,
                "attempts": attempt,
            }
        except Exception as exc:
            if is_missing_path_error(exc):
                return {
                    "ok": True,
                    "path": str(target),
                    "removed": False,
                    "already_missing": True,
                    "attempts": attempt,
                }
            if not is_transient_lock_error(exc):
                return {
                    "ok": False,
                    "path": str(target),
                    "removed": False,
                    "already_missing": False,
                    "attempts": attempt,
                    "error": str(exc) or type(exc).__name__,
                }
            last_exc = exc
            if (
                on_lock_callback is not None
                and not lock_callback_fired
                and attempt < attempts
            ):
                lock_callback_fired = True
                try:
                    on_lock_callback(exc)
                except Exception:
                    pass
            if attempt < attempts and retry_delay_s > 0:
                time.sleep(retry_delay_s)

    return {
        "ok": False,
        "path": str(target),
        "removed": False,
        "already_missing": False,
        "attempts": attempts,
        "error": str(last_exc) if last_exc is not None else "transient lock error",
    }


def _default_list_mcp_processes() -> list[dict[str, Any]]:
    try:
        from fractalpus.release_activation_gate import _default_list_mcp_processes as _gate_list

        return list(_gate_list() or [])
    except Exception:
        return []


def _default_kill_pid(pid: int) -> bool:
    numeric_pid = int(pid)
    if numeric_pid <= 0:
        return False
    try:
        if os.name == "nt":
            proc = subprocess.run(
                ["taskkill", "/PID", str(numeric_pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            return proc.returncode == 0
        os.kill(numeric_pid, signal.SIGTERM)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def find_stale_mcp_daemon_pids(
    *,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Return stale ``fractalpus mcp serve`` process dicts, excluding self and parent PID."""
    lister = process_lister if process_lister is not None else _default_list_mcp_processes
    try:
        raw_procs = lister() or []
    except Exception:
        return []

    protected_pids = {os.getpid(), os.getppid()}
    candidates: list[dict[str, Any]] = []
    seen: set[int] = set()
    for proc in raw_procs:
        if not isinstance(proc, dict):
            continue
        raw_pid = proc.get("pid") if proc.get("pid") is not None else proc.get("ProcessId")
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid in protected_pids or pid in seen:
            continue
        cmdline = str(proc.get("cmdline") or proc.get("CommandLine") or "").strip()
        if not cmdline:
            continue
        if _SELF_QUERY_RE.search(cmdline):
            continue
        if not _is_exact_mcp_serve_cmdline(cmdline):
            continue
        seen.add(pid)
        candidates.append({"pid": pid, "cmdline": cmdline})
    return candidates


def recycle_mcp_pids(
    pids: list[int] | list[dict[str, Any]],
    *,
    dry_run: bool = False,
    process_killer: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Terminate exact numeric stale MCP PIDs (never kill-by-name)."""
    protected_pids = {os.getpid(), os.getppid()}
    numeric_pids: list[int] = []
    seen: set[int] = set()
    for item in pids:
        raw_pid = item.get("pid") if isinstance(item, dict) else item
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid in protected_pids or pid in seen:
            continue
        seen.add(pid)
        numeric_pids.append(pid)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "candidate_pids": numeric_pids,
            "recycled_pids": [],
            "failed_pids": [],
        }

    killer = process_killer if process_killer is not None else _default_kill_pid
    recycled: list[int] = []
    failed: list[int] = []
    for pid in numeric_pids:
        try:
            ok = bool(killer(int(pid)))
        except Exception:
            ok = False
        if ok:
            recycled.append(pid)
        else:
            failed.append(pid)
    return {
        "ok": len(failed) == 0,
        "dry_run": False,
        "candidate_pids": numeric_pids,
        "recycled_pids": recycled,
        "failed_pids": failed,
    }


def scan_site_packages_conflicts(
    *,
    site_packages_dirs: list[Path | str] | None = None,
    authoritative_version: str = "",
) -> dict[str, Any]:
    """Scan site-packages dirs for conflicting fractalpus distributions and pip debris."""
    dirs = _discover_site_packages_dirs(site_packages_dirs)
    auth_ver = str(authoritative_version or "").strip()
    conflicts: list[dict[str, Any]] = []
    debris: list[dict[str, Any]] = []

    for sp_dir in dirs:
        if not sp_dir.is_dir():
            continue
        try:
            entries = sorted(sp_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue

        matched_dists: list[tuple[Path, str]] = []
        for entry in entries:
            name = entry.name
            if _PIP_DEBRIS_RE.match(name):
                debris.append(
                    {
                        "name": name,
                        "path": str(entry),
                        "site_packages": str(sp_dir),
                        "reason": "pip debris",
                    }
                )
                continue
            m = _DIST_EGG_RE.match(name)
            if m:
                matched_dists.append((entry, m.group("ver")))

        if not matched_dists:
            continue

        if auth_ver:
            for entry, ver in matched_dists:
                if ver != auth_ver:
                    conflicts.append(
                        {
                            "name": entry.name,
                            "path": str(entry),
                            "site_packages": str(sp_dir),
                            "version": ver,
                            "authoritative_version": auth_ver,
                            "reason": "version mismatch against authoritative version",
                        }
                    )
        elif len(matched_dists) > 1:
            # Keep the highest semver distribution; flag all others as stale.
            highest_ver = max(
                (ver for _, ver in matched_dists),
                key=_parse_version_key,
            )
            for entry, ver in matched_dists:
                if ver != highest_ver:
                    conflicts.append(
                        {
                            "name": entry.name,
                            "path": str(entry),
                            "site_packages": str(sp_dir),
                            "version": ver,
                            "authoritative_version": highest_ver,
                            "reason": "stale duplicate distribution",
                        }
                    )

    return {
        "site_packages_dirs": [str(d) for d in dirs],
        "authoritative_version": auth_ver,
        "conflicts": conflicts,
        "debris": debris,
    }


def reconcile_ops_lockfile(
    repo_root: Path | str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compare and reconcile ``.ops/fractalpus.lock.json`` against repo version and git HEAD."""
    root = Path(repo_root)
    lock_path = root / ".ops" / "fractalpus.lock.json"
    if not lock_path.is_file():
        return {
            "ok": True,
            "present": False,
            "path": str(lock_path),
            "drifted": False,
            "updated": False,
            "dry_run": bool(dry_run),
            "changes": {},
        }

    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "present": True,
            "path": str(lock_path),
            "drifted": False,
            "updated": False,
            "dry_run": bool(dry_run),
            "changes": {},
            "error": str(exc) or type(exc).__name__,
        }

    if not isinstance(data, dict):
        return {
            "ok": False,
            "present": True,
            "path": str(lock_path),
            "drifted": False,
            "updated": False,
            "dry_run": bool(dry_run),
            "changes": {},
            "error": "lockfile root must be a JSON object",
        }

    auth_version = _read_authoritative_version(root)
    head_sha = _read_git_head_sha(root)
    changes: dict[str, dict[str, Any]] = {}
    new_data = dict(data)

    if auth_version:
        for key in ("installed_version", "version"):
            if key in new_data and str(new_data.get(key) or "").strip() != auth_version:
                changes[key] = {"old": new_data.get(key), "new": auth_version}
                new_data[key] = auth_version
    if head_sha:
        if "commit_sha" in new_data and str(new_data.get("commit_sha") or "").strip() != head_sha:
            changes["commit_sha"] = {"old": new_data.get("commit_sha"), "new": head_sha}
            new_data["commit_sha"] = head_sha

    drifted = bool(changes)
    if not drifted or dry_run:
        return {
            "ok": True,
            "present": True,
            "path": str(lock_path),
            "drifted": drifted,
            "updated": False,
            "dry_run": bool(dry_run),
            "authoritative_version": auth_version,
            "head_sha": head_sha,
            "changes": changes,
        }

    stamp = _utc_now_iso()
    new_data["updated_utc"] = stamp
    new_data["updated_at"] = stamp
    _write_json_atomic(lock_path, new_data)
    return {
        "ok": True,
        "present": True,
        "path": str(lock_path),
        "drifted": True,
        "updated": True,
        "dry_run": False,
        "authoritative_version": auth_version,
        "head_sha": head_sha,
        "changes": changes,
    }


def _rewrite_bare_python_command(cmd: str, python_exe: str) -> tuple[str, bool]:
    m = _BARE_PYTHON_CMD_RE.match(cmd)
    if not m:
        return cmd, False
    quoted_exe = f'"{python_exe}"'
    return f"{m.group('lead')}{quoted_exe}{m.group('tail')}", True


def _walk_and_repair_hooks_obj(
    obj: Any,
    python_exe: str,
    repairs: list[dict[str, str]],
) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "command" and isinstance(v, str):
                new_cmd, changed = _rewrite_bare_python_command(v, python_exe)
                if changed:
                    repairs.append({"old": v, "new": new_cmd})
                out[k] = new_cmd
            else:
                out[k] = _walk_and_repair_hooks_obj(v, python_exe, repairs)
        return out
    if isinstance(obj, list):
        return [_walk_and_repair_hooks_obj(item, python_exe, repairs) for item in obj]
    return obj


def repair_hooks_json(
    plugins_dir: Path | str,
    *,
    dry_run: bool = False,
    hook_canary_runner: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Repair bare ``python``/``python3`` commands in ``plugins_dir/fractalpus/hooks.json``."""
    hooks_path = Path(plugins_dir) / "fractalpus" / "hooks.json"
    if not hooks_path.is_file():
        return {
            "ok": True,
            "present": False,
            "path": str(hooks_path),
            "needs_repair": False,
            "repaired": False,
            "dry_run": bool(dry_run),
            "repairs": [],
            "canary": None,
        }

    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": False,
            "repaired": False,
            "dry_run": bool(dry_run),
            "repairs": [],
            "canary": None,
            "error": str(exc) or type(exc).__name__,
        }

    repairs: list[dict[str, str]] = []
    new_data = _walk_and_repair_hooks_obj(data, sys.executable, repairs)
    needs_repair = bool(repairs)

    if dry_run or not needs_repair:
        return {
            "ok": True,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": needs_repair,
            "repaired": False,
            "dry_run": bool(dry_run),
            "repairs": repairs,
            "canary": None,
        }

    _write_json_atomic(hooks_path, new_data)

    canary_result: dict[str, Any] | None = None
    if hook_canary_runner is not None:
        try:
            canary_result = hook_canary_runner(hooks_path)
        except Exception as exc:
            canary_result = {"ok": False, "error": str(exc) or type(exc).__name__}
    else:
        try:
            from fractalpus.hook_isolation_canary import run_stripped_path_hook_canary

            canary_result = run_stripped_path_hook_canary(hooks_path)
        except Exception:
            canary_result = None

    return {
        "ok": True if canary_result is None else bool(canary_result.get("ok", True)),
        "present": True,
        "path": str(hooks_path),
        "needs_repair": True,
        "repaired": True,
        "dry_run": False,
        "repairs": repairs,
        "canary": canary_result,
    }


def heal_dirty_install(
    *,
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    dry_run: bool = False,
    site_packages_dirs: list[Path | str] | None = None,
    python_prober: Callable[[str | Path], dict[str, Any]] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    run_doctor_check: bool = True,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    auto_recycle_mcp_on_lock: bool = True,
    hook_canary_runner: Callable[[Path], dict[str, Any]] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
) -> dict[str, Any]:
    """Run all self-healing steps for a dirty Fractalpus install."""
    resolved_home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()
    resolved_repo = Path(repo_root).expanduser().resolve() if repo_root else Path.cwd().resolve()
    resolved_plugins = (
        Path(plugins_dir).expanduser().resolve()
        if plugins_dir
        else (resolved_home / ".gemini" / "config" / "plugins")
    )
    errors: list[str] = []

    # 1. MCP stale PID detection (before site-packages removal so lock callback can recycle)
    stale_mcp_entries = find_stale_mcp_daemon_pids(process_lister=process_lister)
    candidate_pids = [entry["pid"] for entry in stale_mcp_entries]
    mcp_result: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "candidate_pids": candidate_pids,
        "recycled_pids": [],
        "failed_pids": [],
    }
    recycled_for_lock = False

    def _recycle_once(_exc: BaseException) -> None:
        nonlocal recycled_for_lock, mcp_result
        if dry_run or not auto_recycle_mcp_on_lock or recycled_for_lock or not candidate_pids:
            return
        recycled_for_lock = True
        mcp_result = recycle_mcp_pids(
            candidate_pids,
            dry_run=False,
            process_killer=process_killer,
        )

    # 2. Split-brain multi-Python & site-packages conflict/debris scan + repair
    pythons_probe = probe_all_local_pythons(repo_root=resolved_repo, prober=python_prober)
    auth_version = _read_authoritative_version(resolved_repo)
    sp_scan = scan_site_packages_conflicts(
        site_packages_dirs=site_packages_dirs,
        authoritative_version=auth_version,
    )
    removed: list[dict[str, Any]] = []
    skipped_missing: list[dict[str, Any]] = []
    remove_failures: list[dict[str, Any]] = []

    if not dry_run:
        targets = list(sp_scan["conflicts"]) + list(sp_scan["debris"])
        for item in targets:
            res = remove_path_resilient(
                item["path"],
                max_retries=max_retries,
                retry_delay_s=retry_delay_s,
                remove_fn=remove_fn,
                on_lock_callback=_recycle_once if auto_recycle_mcp_on_lock else None,
            )
            if res.get("already_missing"):
                skipped_missing.append(res)
            elif res.get("removed"):
                removed.append(res)
            elif not res.get("ok"):
                remove_failures.append(res)
                errors.append(f"site_packages_remove_failed:{item['path']}:{res.get('error', '')}")

    split_brain_result: dict[str, Any] = {
        "ok": len(remove_failures) == 0,
        "dry_run": bool(dry_run),
        "pythons": pythons_probe,
        "site_packages_dirs": sp_scan["site_packages_dirs"],
        "authoritative_version": auth_version,
        "conflicts": sp_scan["conflicts"],
        "debris": sp_scan["debris"],
        "removed": removed,
        "skipped_missing": skipped_missing,
        "failures": remove_failures,
    }

    # If not dry_run and we still have stale MCP PIDs that weren't recycled during a lock event,
    # recycle them now.
    if not dry_run and candidate_pids and not recycled_for_lock:
        mcp_result = recycle_mcp_pids(
            candidate_pids,
            dry_run=False,
            process_killer=process_killer,
        )
    if not mcp_result.get("ok", True):
        errors.append(f"mcp_recycle_failed:{mcp_result.get('failed_pids')}")

    # 3. Reconcile .ops/fractalpus.lock.json
    lockfile_result = reconcile_ops_lockfile(resolved_repo, dry_run=dry_run)
    if not lockfile_result.get("ok", True):
        errors.append(f"lockfile_reconcile_failed:{lockfile_result.get('error', '')}")

    # 4. Repair hooks.json bare python/python3 commands
    hooks_result = repair_hooks_json(
        resolved_plugins,
        dry_run=dry_run,
        hook_canary_runner=hook_canary_runner,
    )
    if not hooks_result.get("ok", True):
        errors.append(f"hooks_repair_failed:{hooks_result.get('error', '')}")

    # 5. Resilient shadow plugin eviction
    shadow_result = evict_shadow_plugin_dirs_resilient(
        resolved_plugins,
        dry_run=dry_run,
        max_attempts=max_retries,
        retry_delay_s=retry_delay_s,
        move_fn=move_fn,
    )
    if not shadow_result.get("ok", True):
        errors.append(f"shadow_eviction_failed:{shadow_result.get('error', '')}")

    # 6. Post-heal doctor verification
    doctor_summary: dict[str, Any] | None = None
    if run_doctor_check:
        try:
            from fractalpus.doctor import run_doctor

            doc = run_doctor(
                repo_root=resolved_repo,
                plugins_dir=resolved_plugins,
                fix=False,
            )
            checks = doc.get("checks") if isinstance(doc, dict) else []
            doctor_summary = {
                "ok": bool(doc.get("ok", False)) if isinstance(doc, dict) else False,
                "status": str(doc.get("status", "")) if isinstance(doc, dict) else "",
                "exit_code": doc.get("exit_code") if isinstance(doc, dict) else None,
                "summary": doc.get("summary") if isinstance(doc, dict) else None,
                "counts": doc.get("counts") if isinstance(doc, dict) else None,
                "checks_count": len(checks) if isinstance(checks, list) else 0,
            }
        except Exception as exc:
            doctor_summary = {
                "ok": False,
                "status": "error",
                "exit_code": 1,
                "summary": str(exc) or type(exc).__name__,
                "counts": None,
                "checks_count": 0,
            }
            errors.append(f"doctor_check_failed:{doctor_summary['summary']}")

    ok = (
        len(errors) == 0
        and split_brain_result["ok"]
        and mcp_result["ok"]
        and lockfile_result["ok"]
        and hooks_result["ok"]
        and shadow_result["ok"]
        and (True if doctor_summary is None else doctor_summary["ok"])
    )

    return {
        "ok": bool(ok),
        "dry_run": bool(dry_run),
        "repo_root": str(resolved_repo),
        "plugins_dir": str(resolved_plugins),
        "errors": errors,
        "split_brain": split_brain_result,
        "mcp_processes": mcp_result,
        "lockfile": lockfile_result,
        "hooks": hooks_result,
        "shadow_eviction": shadow_result,
        "doctor": doctor_summary,
    }
