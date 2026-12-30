"""Local ``main`` full-sync orchestration for MG15 live-release activation.

Coordinates resilient shadow-plugin eviction, local-main self-upgrade execution,
multi-interpreter wheel synchronization, ``~/.local/bin`` native binary staging,
out-of-CWD Python ``site-packages`` probing, and dual activation receipt writes.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import inspect
import io
import json
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.local_self_upgrade import (
    _RECEIPT_REL_PATH,
    _atomic_copy_file,
    _atomic_write_bytes,
    _native_binary_name,
    _read_cached_wheel_info,
    _read_repo_version,
    _read_tail_lines,
    _run_git,
    build_wheel_once,
    discover_local_python_interpreters,
    install_wheel_across_interpreters,
    run_local_self_upgrade_cli,
)
from fractalpus.upgrade_cells.activation_receipt import (
    build_activation_receipt,
    compute_file_sha256,
    probe_all_local_pythons,
    read_plugin_json_version,
    write_activation_receipts,
)
from fractalpus.upgrade_cells.shadow_eviction import (
    evict_shadow_plugin_dirs_resilient,
    resilient_shadow_eviction_context,
)

_LOGGER = logging.getLogger(__name__)


def _is_retryable_rmtree_error(exc: OSError) -> bool:
    """Return True when ``exc`` is a transient Windows/POSIX file-lock or permission error."""
    if isinstance(exc, PermissionError):
        return True
    if getattr(exc, "winerror", None) in (5, 32):
        return True
    return getattr(exc, "errno", None) in (errno.EACCES, errno.EBUSY)


def _chmod_and_retry(func: Callable[..., Any], target_path: str) -> None:
    """Clear read-only attributes on ``target_path`` and retry ``func``."""
    try:
        os.chmod(target_path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    func(target_path)


def _call_rmtree(rmtree_fn: Callable[..., Any], target: Path) -> None:
    """Invoke ``rmtree_fn`` with ``onexc``/``onerror`` read-only handling when supported."""
    kwargs: dict[str, Any] = {}
    try:
        params = inspect.signature(rmtree_fn).parameters
    except (TypeError, ValueError):
        params = {}
    if "onexc" in params:
        kwargs["onexc"] = lambda func, p, _exc: _chmod_and_retry(func, p)
    elif "onerror" in params:
        kwargs["onerror"] = lambda func, p, _exc_info: _chmod_and_retry(func, p)
    rmtree_fn(target, **kwargs)


def resilient_rmtree(
    path: Path | str,
    *,
    max_attempts: int = 5,
    base_delay_s: float = 0.1,
    sleep_fn: Callable[[float], Any] = time.sleep,
    rmtree_fn: Callable[..., Any] = shutil.rmtree,
) -> dict[str, Any]:
    """Remove a directory tree with read-only handling and bounded exponential backoff.

    Never raises on ``OSError``; returns a structured result dict and logs a warning
    if the directory cannot be removed.
    """
    target = Path(path)
    total_attempts = max(1, int(max_attempts))
    last_exc: OSError | None = None
    attempts_made = 0

    for attempt in range(total_attempts):
        attempts_made = attempt + 1
        if not target.exists():
            return {
                "ok": True,
                "path": str(path),
                "attempts": attempts_made,
                "warning": None,
            }
        try:
            _call_rmtree(rmtree_fn, target)
            return {
                "ok": True,
                "path": str(path),
                "attempts": attempts_made,
                "warning": None,
            }
        except FileNotFoundError:
            return {
                "ok": True,
                "path": str(path),
                "attempts": attempts_made,
                "warning": None,
            }
        except OSError as exc:
            last_exc = exc
            if _is_retryable_rmtree_error(exc) and attempt < total_attempts - 1:
                sleep_fn(base_delay_s * (2**attempt))
                continue
            break

    warning: dict[str, Any] = {
        "path": str(path),
        "attempts": attempts_made,
        "error": f"{type(last_exc).__name__}: {last_exc}" if last_exc is not None else "unknown error",
        "winerror": getattr(last_exc, "winerror", None),
        "errno": getattr(last_exc, "errno", None),
    }
    _LOGGER.warning(
        "resilient_rmtree failed after %d attempt(s) for %s (winerror=%s, errno=%s): %s",
        attempts_made,
        warning["path"],
        warning["winerror"],
        warning["errno"],
        warning["error"],
    )
    return {
        "ok": False,
        "path": str(path),
        "attempts": attempts_made,
        "warning": warning,
    }


@contextlib.contextmanager
def resilient_temp_dir(
    *,
    prefix: str = "fractalpus-mg15-whl-",
    max_attempts: int = 5,
    base_delay_s: float = 0.1,
    sleep_fn: Callable[[float], Any] = time.sleep,
    rmtree_fn: Callable[..., Any] = shutil.rmtree,
    on_cleanup_warning: Callable[[dict[str, Any]], Any] | None = None,
) -> Iterator[str]:
    """Create a temporary directory and clean it up resiliently without raising on failure."""
    temp_dir = tempfile.mkdtemp(prefix=prefix)
    try:
        yield temp_dir
    finally:
        cleanup_res = resilient_rmtree(
            temp_dir,
            max_attempts=max_attempts,
            base_delay_s=base_delay_s,
            sleep_fn=sleep_fn,
            rmtree_fn=rmtree_fn,
        )
        if not cleanup_res["ok"] and on_cleanup_warning is not None:
            on_cleanup_warning(cleanup_res["warning"])


def sync_ops_lockfile(
    repo_root: Path | str,
    *,
    installed_version: str,
    commit_sha: str = "",
) -> dict[str, Any]:
    """Update ``.ops/fractalpus.lock.json`` when present so doctor parity stays green."""
    root = Path(repo_root).expanduser().resolve()
    lock_path = root / ".ops" / "fractalpus.lock.json"
    if not lock_path.is_file():
        return {
            "ok": True,
            "updated": False,
            "reason": "lockfile_not_present",
            "path": str(lock_path),
        }
    norm_ver = str(installed_version or "").strip().lstrip("v")
    if not norm_ver:
        return {
            "ok": False,
            "updated": False,
            "reason": "empty_installed_version",
            "path": str(lock_path),
        }
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        raw = {}
    data: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    prev_ver = str(data.get("installed_version") or "").strip().lstrip("v")
    if prev_ver and prev_ver != norm_ver:
        data["previous_version"] = prev_ver
    data.setdefault("schema_version", "1.0")
    data["installed_version"] = norm_ver
    data["ref"] = f"v{norm_ver}"
    if commit_sha:
        data["commit_sha"] = str(commit_sha).strip()
    data["updated_utc"] = (
        datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    try:
        _atomic_write_bytes(lock_path, (json.dumps(data, indent=2) + "\n").encode("utf-8"))
    except OSError as exc:
        return {
            "ok": False,
            "updated": False,
            "path": str(lock_path),
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "ok": True,
        "updated": True,
        "path": str(lock_path),
        "installed_version": norm_ver,
        "commit_sha": str(data.get("commit_sha") or ""),
    }


def default_user_local_bin_native_path(*, home_dir: Path | None = None) -> Path:
    """Return ``~/.local/bin/fractalpus-native(.exe)`` (or under ``home_dir``)."""
    base = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    return base / ".local" / "bin" / bin_name


def _cleanup_stale_old_binaries(directory: Path, binary_name: str) -> list[str]:
    """Best-effort removal of stale ``<binary_name>.old.*`` rename-aside files."""
    removed: list[str] = []
    if not directory.is_dir():
        return removed
    pattern = f"{binary_name}.old.*"
    for stale in directory.glob(pattern):
        try:
            stale.unlink(missing_ok=True)
            removed.append(str(stale))
        except OSError:
            continue
    return removed


def replace_binary_with_rename_aside(
    src: Path,
    dest: Path,
    *,
    make_executable: bool = True,
) -> dict[str, Any]:
    """Replace ``dest`` with ``src``, using Windows rename-aside on ``WinError 5``/``32``.

    Sequence on Windows when direct replace is blocked by active hook traffic:
    ``target -> target.old.<pid>``, ``stage -> target``, plus best-effort cleanup
    of stale ``*.old.*`` files.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    cleaned = _cleanup_stale_old_binaries(dest.parent, dest.name)
    stage = dest.parent / f"{dest.name}.stage.{os.getpid()}"
    backup_aside: Path | None = None
    try:
        _atomic_copy_file(src, stage, make_executable=make_executable)
        try:
            os.replace(stage, dest)
            return {
                "ok": True,
                "method": "atomic_replace",
                "backup_aside": "",
                "cleaned_stale": cleaned,
            }
        except OSError as exc:
            is_lock = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
            if os.name != "nt" or not is_lock or not dest.exists():
                raise
            candidate = dest.with_name(f"{dest.name}.old.{os.getpid()}")
            counter = 1
            while candidate.exists():
                candidate = dest.with_name(f"{dest.name}.old.{os.getpid()}.{counter}")
                counter += 1
            os.replace(dest, candidate)
            backup_aside = candidate
            os.replace(stage, dest)
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass
            return {
                "ok": True,
                "method": "rename_aside",
                "backup_aside": str(candidate),
                "cleaned_stale": cleaned,
            }
    finally:
        if stage.exists():
            try:
                stage.unlink(missing_ok=True)
            except OSError:
                pass
    return {
        "ok": False,
        "method": "failed",
        "backup_aside": str(backup_aside or ""),
        "cleaned_stale": cleaned,
    }


def sync_windows_native_sha256sums(
    sums_path: Path,
    sha256: str,
    *,
    binary_name: str = "fractalpus-native.exe",
) -> bool:
    """Write/refresh ``SHA256SUMS.txt`` with Windows alias entries kept in sync.

    On Windows (or for ``.exe`` binaries), writes both
    ``<sha256>  fractalpus-native.exe`` and
    ``<sha256>  fractalpus-native-windows-x86_64.exe``.
    """
    digest = str(sha256 or "").strip().lower()
    if not digest:
        return False
    sums_path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[str] = []
    if sums_path.is_file():
        existing_lines = sums_path.read_text(encoding="utf-8", errors="replace").splitlines()

    is_windows_bin = os.name == "nt" or binary_name.lower().endswith(".exe")
    if is_windows_bin:
        desired_names = [binary_name]
        if binary_name.lower() == "fractalpus-native.exe":
            desired_names.append("fractalpus-native-windows-x86_64.exe")
        elif binary_name.lower() == "fractalpus-native-windows-x86_64.exe":
            desired_names.insert(0, "fractalpus-native.exe")
    else:
        desired_names = [binary_name]

    updated_lines: list[str] = []
    seen_names: set[str] = set()
    desired_lower = {name.lower() for name in desired_names}
    for line in existing_lines:
        stripped = line.lstrip()
        parts = line.split()
        entry_name = parts[1].lstrip("*") if (not stripped.startswith("#") and len(parts) >= 2) else ""
        if entry_name and (
            entry_name.lower() in desired_lower
            or (not is_windows_bin and entry_name.startswith("fractalpus-native"))
        ):
            canonical = next((n for n in desired_names if n.lower() == entry_name.lower()), desired_names[0])
            if canonical.lower() not in seen_names:
                updated_lines.append(f"{digest}  {canonical}")
                seen_names.add(canonical.lower())
            continue
        updated_lines.append(line)
    for name in desired_names:
        if name.lower() not in seen_names:
            updated_lines.append(f"{digest}  {name}")
            seen_names.add(name.lower())
    _atomic_write_bytes(sums_path, ("\n".join(updated_lines) + "\n").encode("utf-8"))
    return True


def sync_native_binary_to_local_bin(
    source_binary: Path | str | None,
    *,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Atomically copy ``source_binary`` into ``~/.local/bin`` and update ``SHA256SUMS.txt``.

    Never raises; returns ``ok=False`` with a descriptive ``error`` on missing,
    empty, non-file, or failed copies.
    """
    dest = default_user_local_bin_native_path(home_dir=home_dir)
    raw = str(source_binary or "").strip() if source_binary is not None else ""
    if not raw:
        return {
            "ok": False,
            "source": "",
            "destination": str(dest),
            "sha256": "",
            "error": "source binary path is empty",
        }

    src = Path(raw).expanduser()
    try:
        if not src.exists():
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": "",
                "error": f"source binary does not exist: {src}",
            }
        if not src.is_file():
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": "",
                "error": f"source binary is not a regular file: {src}",
            }
        if src.stat().st_size == 0:
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": "",
                "error": f"source binary is empty: {src}",
            }

        sha = compute_file_sha256(src)
        if not sha:
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": "",
                "error": f"failed to compute SHA-256 for source binary: {src}",
            }

        same_file = False
        try:
            same_file = dest.is_file() and src.resolve() == dest.resolve()
        except OSError:
            same_file = False

        if not same_file:
            replace_binary_with_rename_aside(src, dest, make_executable=True)

        dest_sha = compute_file_sha256(dest)
        if dest_sha != sha:
            return {
                "ok": False,
                "source": str(src),
                "destination": str(dest),
                "sha256": dest_sha,
                "error": f"SHA-256 mismatch after copy: expected {sha}, got {dest_sha or 'empty'}",
            }

        sums_path = dest.parent / "SHA256SUMS.txt"
        sync_windows_native_sha256sums(sums_path, sha, binary_name=dest.name)
        return {
            "ok": True,
            "source": str(src),
            "destination": str(dest),
            "sha256": sha,
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "source": str(src),
            "destination": str(dest),
            "sha256": "",
            "error": f"{type(exc).__name__}: {exc}",
        }


def find_fresh_native_binary(repo_root: Path) -> Path | None:
    """Return the freshest existing ``fractalpus-native(.exe)`` candidate, or ``None``."""
    root = Path(repo_root).expanduser()
    bin_name = _native_binary_name()
    candidates: list[Path] = [
        root / ".ops" / "native" / bin_name,
        root / "fractalpus-native" / "cli" / "target" / "release" / bin_name,
        root / "fractalpus-native" / "target" / "release" / bin_name,
    ]
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            candidates.append(Path(local_app) / "fractalpus" / "bin" / bin_name)
    candidates.append(default_user_local_bin_native_path())

    freshest_path: Path | None = None
    freshest_mtime_ns = -1
    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            mtime_ns = cand.stat().st_mtime_ns
        except OSError:
            continue
        if mtime_ns > freshest_mtime_ns:
            freshest_mtime_ns = mtime_ns
            freshest_path = cand
    return freshest_path


def _read_latest_recycled_mcp_pids(repo_root: Path) -> list[int]:
    """Read ``mcp_recycled_pids`` from the latest valid host upgrade receipt row."""
    receipt_file = repo_root / _RECEIPT_REL_PATH
    if not receipt_file.is_file():
        return []
    lines = _read_tail_lines(receipt_file)
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        raw_pids = row.get("mcp_recycled_pids")
        if not isinstance(raw_pids, list):
            return []
        pids: list[int] = []
        for item in raw_pids:
            if isinstance(item, bool):
                continue
            try:
                pids.append(int(item))
            except (TypeError, ValueError):
                continue
        return pids
    return []


def run_local_main_with_full_sync(
    args: argparse.Namespace,
    *,
    upgrade_runner: Callable[[argparse.Namespace], int] | None = None,
    repo_root: Path | None = None,
    plugins_dir: Path | None = None,
    home_dir: Path | None = None,
    python_prober: Callable[[str | Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run resilient shadow eviction, local-main upgrade, full sync, and receipt writes."""
    raw_repo = (
        repo_root
        if repo_root is not None
        else (getattr(args, "repo_root", None) or getattr(args, "repo", None))
    )
    root = Path(raw_repo).expanduser().resolve() if raw_repo else Path.cwd().resolve()

    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()
    raw_plugins = plugins_dir if plugins_dir is not None else getattr(args, "plugins_dir", None)
    p_dir = (
        Path(raw_plugins).expanduser().resolve()
        if raw_plugins
        else (home / ".gemini" / "config" / "plugins")
    )
    runner_args = argparse.Namespace(**vars(args))
    runner_args.plugins_dir = str(p_dir)
    dry_run = bool(getattr(args, "dry_run", False))

    # Step 1: Resilient shadow-plugin eviction (no mutation during dry-run).
    if dry_run:
        shadow_eviction: dict[str, Any] = {
            "ok": True,
            "degraded": False,
            "evicted": [],
            "deferred": [],
            "skipped": "dry_run",
        }
    else:
        shadow_eviction = evict_shadow_plugin_dirs_resilient(p_dir)
        if not shadow_eviction.get("ok", True):
            err_msg = str(shadow_eviction.get("error") or "shadow eviction failed")
            return {
                "ok": False,
                "rc": 1,
                "exit_code": 1,
                "shadow_eviction": shadow_eviction,
                "failed_steps": [f"shadow_eviction: {err_msg}"],
                "error": err_msg,
                "receipt_paths": {},
            }

    # Step 2: Execute local-main upgrade runner under resilient shadow eviction.
    runner = upgrade_runner or run_local_self_upgrade_cli
    capture_json = bool(getattr(args, "json", False))
    upgrade_result: dict[str, Any] | None = None
    upgrade_output: str | None = None
    upgrade_ok = True
    with resilient_shadow_eviction_context(p_dir) as evict_ctx:
        try:
            if capture_json:
                stdout_buf = io.StringIO()
                with contextlib.redirect_stdout(stdout_buf):
                    rc = int(runner(runner_args))
                captured = stdout_buf.getvalue().strip()
                if captured:
                    try:
                        parsed = json.loads(captured)
                    except (json.JSONDecodeError, ValueError):
                        upgrade_output = captured
                    else:
                        if isinstance(parsed, dict):
                            upgrade_result = parsed
                            upgrade_ok = bool(parsed.get("ok", True))
                        else:
                            upgrade_output = captured
            else:
                rc = int(runner(runner_args))
        except RuntimeError as exc:
            failed_call = next(
                (
                    c
                    for c in (evict_ctx.get("calls") or [])
                    if isinstance(c, dict) and not c.get("ok", True)
                ),
                None,
            )
            if failed_call is not None:
                err_msg = str(exc) or "shadow_eviction_failed"
                return {
                    "ok": False,
                    "rc": 1,
                    "exit_code": 1,
                    "shadow_eviction": failed_call,
                    "failed_steps": [f"shadow_eviction: {err_msg}"],
                    "error": err_msg,
                    "receipt_paths": {},
                }
            raise

    if rc != 0:
        upgrade_ok = False

    upgrade_deferred = isinstance(upgrade_result, dict) and bool(
        upgrade_result.get("deferred")
    )
    deferred_reason = (
        str(upgrade_result.get("reason") or "active_shifts_running")
        if upgrade_deferred
        else ""
    )

    extra_calls = evict_ctx.get("calls") or []
    for call_res in extra_calls:
        if isinstance(call_res, dict) and not call_res.get("ok", True):
            shadow_eviction["ok"] = False
            shadow_eviction["degraded"] = True
            if not shadow_eviction.get("error"):
                shadow_eviction["error"] = str(
                    call_res.get("error") or "shadow eviction failed"
                )

    extra_deferred = evict_ctx.get("deferred") or []
    if extra_deferred:
        existing_deferred = list(shadow_eviction.get("deferred") or [])
        existing_keys = {
            (
                str(item.get("source") or ""),
                str(item.get("name") or ""),
                str(item.get("reason") or ""),
            )
            for item in existing_deferred
            if isinstance(item, dict)
        }
        for item in extra_deferred:
            key = (
                (
                    str(item.get("source") or ""),
                    str(item.get("name") or ""),
                    str(item.get("reason") or ""),
                )
                if isinstance(item, dict)
                else (str(item), "", "")
            )
            if key not in existing_keys:
                existing_deferred.append(item)
                existing_keys.add(key)
        shadow_eviction["deferred"] = existing_deferred
        shadow_eviction["degraded"] = True

    # Step 3: Resolve target version and HEAD commit SHA.
    target_version = _read_repo_version(root)
    target_sha = ""
    try:
        sha_proc = _run_git(root, "rev-parse", "HEAD")
        if sha_proc.returncode == 0:
            target_sha = (sha_proc.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        target_sha = ""

    # Step 4: Probe all local Pythons strictly out-of-CWD.
    python_site_packages = probe_all_local_pythons(repo_root=root, prober=python_prober)

    # Step 5: Ensure wheel is installed across all missing/stale discovered Pythons (real runs only).
    norm_target = target_version.lstrip("v")
    wheel_sync: dict[str, Any] = {
        "attempted": False,
        "ok": True,
        "stale_interpreters": [],
        "results": [],
        "error": "",
    }
    if rc == 0 and not dry_run and not upgrade_deferred and python_prober is None:
        stale_interpreters = [
            interp
            for interp, res in python_site_packages.items()
            if (not res.get("ok"))
            or (str(res.get("version") or "").strip().lstrip("v") != norm_target)
        ]
        wheel_sync["stale_interpreters"] = stale_interpreters
        if stale_interpreters:
            wheel_sync["attempted"] = True
            try:
                cached_wheel = (
                    _read_cached_wheel_info(
                        root,
                        merge_commit_sha=target_sha,
                        version=target_version,
                    )
                    if target_sha
                    else None
                )
                if cached_wheel is not None:
                    install_results = install_wheel_across_interpreters(
                        cached_wheel["wheel_path"],
                        stale_interpreters,
                        expected_version=target_version,
                    )
                    wheel_info = cached_wheel
                else:
                    all_interpreters = discover_local_python_interpreters(repo_root=root)
                    build_exe = all_interpreters[0] if all_interpreters else stale_interpreters[0]

                    def _record_cleanup_warning(warning: dict[str, Any]) -> None:
                        wheel_sync["cleanup_warning"] = warning

                    with resilient_temp_dir(
                        prefix="fractalpus-mg15-whl-",
                        on_cleanup_warning=_record_cleanup_warning,
                    ) as wheel_dir:
                        wheel_info = build_wheel_once(root, wheel_dir, python_exe=build_exe)
                        install_results = install_wheel_across_interpreters(
                            wheel_info["wheel_path"],
                            stale_interpreters,
                            expected_version=target_version,
                        )
                wheel_sync["results"] = install_results
                wheel_sync["ok"] = all(bool(r.get("ok")) for r in install_results)
                if not wheel_sync["ok"]:
                    failed_parts: list[str] = []
                    for item in install_results:
                        if isinstance(item, dict) and not item.get("ok"):
                            interp = str(
                                item.get("python") or item.get("interpreter") or "python"
                            ).strip()
                            err = str(
                                item.get("error")
                                or item.get("stderr")
                                or item.get("reason")
                                or "install failed"
                            ).strip()
                            failed_parts.append(f"{interp}: {err}")
                    wheel_sync["error"] = "; ".join(failed_parts) or "wheel install failed"
                wheel_sync["wheel_name"] = wheel_info.get("wheel_name", "")
                wheel_sync["wheel_sha256"] = wheel_info.get("wheel_sha256", "")
                python_site_packages = probe_all_local_pythons(repo_root=root, prober=None)
            except Exception as exc:  # noqa: BLE001
                wheel_sync["ok"] = False
                wheel_sync["error"] = f"{type(exc).__name__}: {exc}"
    elif dry_run:
        wheel_sync["skipped"] = "dry_run"
    elif upgrade_deferred:
        wheel_sync["skipped"] = "deferred_active_shifts"
    elif rc != 0:
        wheel_sync["skipped"] = "upgrade_failed"
    elif python_prober is not None:
        wheel_sync["skipped"] = "custom_prober"

    # Step 6: Sync freshest native binary to ~/.local/bin (or record skipped/not-found honestly).
    fresh_bin = find_fresh_native_binary(root)
    skip_native = bool(getattr(args, "skip_native", False))
    dest_native = default_user_local_bin_native_path(home_dir=home)
    if (
        rc == 0
        and not dry_run
        and not upgrade_deferred
        and not skip_native
        and fresh_bin is not None
    ):
        native_sync = sync_native_binary_to_local_bin(fresh_bin, home_dir=home)
    elif dry_run or skip_native or upgrade_deferred:
        skip_reason = (
            "dry_run"
            if dry_run
            else ("deferred_active_shifts" if upgrade_deferred else "skip_native")
        )
        native_sync = {
            "ok": True,
            "source": str(fresh_bin) if fresh_bin is not None else "",
            "destination": str(dest_native),
            "sha256": compute_file_sha256(fresh_bin) if fresh_bin is not None else "",
            "skipped": skip_reason,
            "error": "",
        }
    elif fresh_bin is None:
        native_sync = {
            "ok": False,
            "source": "",
            "destination": str(dest_native),
            "sha256": "",
            "skipped": "not_found",
            "error": "no fresh native binary found",
        }
    else:
        native_sync = {
            "ok": True,
            "source": str(fresh_bin),
            "destination": str(dest_native),
            "sha256": compute_file_sha256(fresh_bin),
            "skipped": "upgrade_failed",
            "error": "",
        }

    # Step 7: Gather metadata and evaluate strict sync outcomes.
    wheel_ok = bool(wheel_sync.get("ok", True))
    native_skipped = native_sync.get("skipped") in (
        "dry_run",
        "skip_native",
        "deferred_active_shifts",
    )
    native_ok = bool(native_sync.get("ok", False)) or native_skipped
    if (native_sync.get("ok") and not native_sync.get("skipped")) or native_skipped:
        native_sha = str(native_sync.get("sha256") or "")
    else:
        native_sha = ""

    shadow_ok = bool(shadow_eviction.get("ok", True))
    overall_ok = (rc == 0) and upgrade_ok and wheel_ok and native_ok and shadow_ok

    plugin_json_version = read_plugin_json_version(p_dir / "fractalpus")
    recycled_mcp_pids = _read_latest_recycled_mcp_pids(root)

    # Step 8: Build and (only on live full success) persist both activation receipts.
    receipt = build_activation_receipt(
        activated_version=target_version,
        activated_commit_sha=target_sha,
        python_site_packages=python_site_packages,
        plugin_json_version=plugin_json_version,
        native_binary_sha256=native_sha,
        recycled_mcp_pids=recycled_mcp_pids,
        source="local_main",
    )
    receipt_paths: dict[str, Any] = {}
    write_errors: Any = None
    lockfile_sync: dict[str, Any] = {"ok": True, "updated": False, "reason": "skipped"}
    if not dry_run and overall_ok and not upgrade_deferred:
        receipt_paths = write_activation_receipts(receipt, repo_root=root, plugins_dir=p_dir)
        if receipt_paths.get("write_errors"):
            write_errors = receipt_paths["write_errors"]
            overall_ok = False
        lockfile_sync = sync_ops_lockfile(
            root,
            installed_version=target_version,
            commit_sha=target_sha,
        )
    elif upgrade_deferred:
        lockfile_sync = {
            "ok": True,
            "updated": False,
            "reason": "deferred_active_shifts",
        }

    failed_steps: list[str] = []
    if rc != 0:
        up_err = ""
        if isinstance(upgrade_result, dict):
            up_err = str(upgrade_result.get("error") or upgrade_result.get("reason") or "").strip()
        failed_steps.append(
            f"upgrade_result: {up_err} (exit_code={rc})" if up_err else f"upgrade_result: exit_code={rc}"
        )
    elif not upgrade_ok:
        up_err = ""
        if isinstance(upgrade_result, dict):
            up_err = str(upgrade_result.get("error") or upgrade_result.get("reason") or "").strip()
        failed_steps.append(f"upgrade_result: {up_err or 'ok=False'}")
    if not shadow_ok:
        sh_err = str(shadow_eviction.get("error") or "shadow eviction failed").strip()
        failed_steps.append(f"shadow_eviction: {sh_err}")
    if not wheel_ok:
        wh_err = str(wheel_sync.get("error") or "").strip()
        if not wh_err:
            wh_parts: list[str] = []
            for item in wheel_sync.get("results") or []:
                if isinstance(item, dict) and not item.get("ok"):
                    interp = str(item.get("python") or item.get("interpreter") or "python").strip()
                    err = str(
                        item.get("error")
                        or item.get("stderr")
                        or item.get("reason")
                        or "install failed"
                    ).strip()
                    wh_parts.append(f"{interp}: {err}")
            wh_err = "; ".join(wh_parts) or "wheel sync failed"
        failed_steps.append(f"wheel_sync: {wh_err}")
    if not native_ok:
        nat_err = str(
            native_sync.get("error") or native_sync.get("skipped") or "native sync failed"
        ).strip()
        failed_steps.append(f"native_sync: {nat_err}")
    if write_errors:
        if isinstance(write_errors, dict):
            we_err = ", ".join(f"{k}: {v}" for k, v in write_errors.items())
        elif isinstance(write_errors, list):
            we_err = ", ".join(str(x) for x in write_errors)
        else:
            we_err = str(write_errors)
        failed_steps.append(f"write_errors: {we_err}")

    rc_out = 0 if overall_ok else (rc if rc != 0 else 1)
    result: dict[str, Any] = {
        "ok": overall_ok,
        "rc": rc_out,
        "exit_code": rc_out,
        "failed_steps": failed_steps,
        "shadow_eviction": shadow_eviction,
        "wheel_sync": wheel_sync,
        "native_sync": native_sync,
        "lockfile_sync": lockfile_sync,
        "python_site_packages": python_site_packages,
        "receipt": receipt,
        "receipt_paths": receipt_paths,
    }
    if upgrade_deferred:
        result["deferred"] = True
        result["deferred_reason"] = deferred_reason
        result["hint"] = (
            "plugin swap deferred due to active shifts; re-run with --force to swap live"
        )
    if not overall_ok:
        result["error"] = "; ".join(failed_steps) or "local_main sync failed"
    if upgrade_result is not None:
        result["upgrade_result"] = upgrade_result
    if upgrade_output is not None:
        result["upgrade_output"] = upgrade_output
    if write_errors is not None:
        result["write_errors"] = write_errors
    return result
