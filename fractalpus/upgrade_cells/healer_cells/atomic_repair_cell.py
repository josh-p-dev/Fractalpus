"""Atomic repair cell for ``dirty_install_healer`` (#9938).

Handles:
- Atomic temp-write + fsync + replace with transient-lock retry and optimistic concurrency checks.
- Resilient file/directory deletion (missing paths treated as clean no-ops).
- Exact numeric stale MCP PID recycling with live revalidation before termination.
- ``.ops/fractalpus.lock.json`` reconciliation under sibling exclusive file lock.
- ``hooks.json`` bare ``python``/``python3`` repair with canary check and rollback.
- Exclusive upgrade lock acquisition aligned with ``scripts/upgrade_lock.py``.
- Stale ``~*`` temp directory sweeping under plugin root and ``skills/``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from fractalpus.plugin_recovery import is_link
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.healer_cells import get_facade
from fractalpus.upgrade_cells.shadow_eviction import (
    is_missing_path_error,
    is_transient_lock_error,
)

_BARE_PYTHON_CMD_RE = re.compile(
    r'^(?P<lead>\s*)(?P<exe>python3?)(?P<tail>(?:\s+.*)?)$',
    re.IGNORECASE,
)


def write_bytes_atomic(
    path: Path,
    content: bytes,
    *,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
    expected_bytes: bytes | None = None,
) -> None:
    """Atomically write ``content`` to ``path`` with bounded retry on transient locks."""
    facade = get_facade()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    attempts = max(1, int(max_attempts))
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        last_exc: BaseException | None = None
        for attempt in range(1, attempts + 1):
            if expected_bytes is not None and path.read_bytes() != expected_bytes:
                raise RuntimeError("concurrent_modification_before_write")
            try:
                facade.os.replace(tmp_path, path)
                tmp_path = None
                return
            except OSError as exc:
                if not is_transient_lock_error(exc) or attempt >= attempts:
                    raise
                last_exc = exc
                if retry_delay_s > 0:
                    facade.time.sleep(retry_delay_s)
        if last_exc is not None:
            raise last_exc
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def write_json_atomic(
    path: Path,
    payload: dict[str, Any],
    *,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
) -> None:
    """Serialize ``payload`` as UTF-8 JSON and write atomically."""
    raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    write_bytes_atomic(path, raw, max_attempts=max_attempts, retry_delay_s=retry_delay_s)


def default_remove_path(path: Path) -> None:
    """Remove a symlink, file, or directory tree."""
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
    facade = get_facade()
    target = Path(path)
    remover = remove_fn if remove_fn is not None else facade._default_remove_path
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
        except Exception as exc:  # noqa: BLE001 - caller-supplied remove_fn may raise arbitrary errors
            if is_missing_path_error(exc):
                if not target.exists() and not is_link(target):
                    return {
                        "ok": True,
                        "path": str(target),
                        "removed": False,
                        "already_missing": True,
                        "attempts": attempt,
                    }
                return {
                    "ok": False,
                    "path": str(target),
                    "removed": False,
                    "already_missing": False,
                    "source_still_exists": True,
                    "attempts": attempt,
                    "error": str(exc) or type(exc).__name__,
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
                with contextlib.suppress(Exception):
                    on_lock_callback(exc)
            if attempt < attempts and retry_delay_s > 0:
                facade.time.sleep(retry_delay_s)

    return {
        "ok": False,
        "path": str(target),
        "removed": False,
        "already_missing": False,
        "attempts": attempts,
        "error": str(last_exc) if last_exc is not None else "transient lock error",
    }


def default_list_mcp_processes() -> list[dict[str, Any]]:
    """List live MCP server processes via ``release_activation_gate``."""
    from fractalpus.release_activation_gate import (
        _default_list_mcp_processes as _gate_list,
    )

    return list(_gate_list() or [])


def default_kill_pid(pid: int) -> bool:
    """Terminate an exact numeric PID using ``taskkill`` (no ``/T``) or ``SIGTERM``."""
    facade = get_facade()
    numeric_pid = int(pid)
    if numeric_pid <= 0:
        return False
    try:
        if facade.os.name == "nt":
            proc = facade.subprocess.run(
                ["taskkill", "/PID", str(numeric_pid), "/F"],
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            return proc.returncode == 0
        facade.os.kill(numeric_pid, signal.SIGTERM)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def recycle_mcp_pids(
    pids: list[int] | list[dict[str, Any]],
    *,
    dry_run: bool = False,
    process_killer: Callable[[int], bool] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Terminate exact numeric stale MCP PIDs (never kill-by-name)."""
    from fractalpus.release_activation_gate import (
        _extract_process_fields,
        _is_mcp_serve_cmdline,
    )

    facade = get_facade()
    protected_pids = {os.getpid(), os.getppid()}
    entries: list[tuple[int, str, str]] = []
    seen: set[int] = set()
    for item in pids:
        if isinstance(item, dict):
            raw_pid = item.get("pid")
            expected_cmd = str(item.get("cmdline") or "").strip()
            expected_start = str(item.get("started_utc") or "").strip()
        else:
            raw_pid = item
            expected_cmd = ""
            expected_start = ""
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid in protected_pids or pid in seen:
            continue
        seen.add(pid)
        entries.append((pid, expected_cmd, expected_start))

    numeric_pids = [pid for pid, _, _ in entries]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "candidate_pids": numeric_pids,
            "recycled_pids": [],
            "failed_pids": [],
        }

    # Always revalidate exact PID + command line + creation time immediately
    # before each termination so a PID reused mid-loop is never killed.
    lister = process_lister if process_lister is not None else facade._default_list_mcp_processes
    killer = process_killer if process_killer is not None else facade._default_kill_pid
    recycled: list[int] = []
    failed: list[int] = []
    skipped_changed: list[int] = []
    list_error = ""
    for pid, expected_cmd, expected_start in entries:
        live_by_pid: dict[int, tuple[str, str]] = {}
        try:
            for proc in lister() or []:
                if not isinstance(proc, dict):
                    continue
                lp_id, lp_cmd, lp_start = _extract_process_fields(proc)
                if lp_id is not None and lp_id > 0:
                    live_by_pid[lp_id] = (
                        str(lp_cmd or "").strip(),
                        str(lp_start or "").strip(),
                    )
        except Exception as exc:  # noqa: BLE001 - injected process_lister may fail with arbitrary errors
            list_error = str(exc) or type(exc).__name__
            failed.append(pid)
            continue
        live_info = live_by_pid.get(pid)
        if live_info is None:
            skipped_changed.append(pid)
            continue
        current_cmd, current_start = live_info
        if not _is_mcp_serve_cmdline(current_cmd):
            skipped_changed.append(pid)
            continue
        if expected_cmd and current_cmd != expected_cmd:
            skipped_changed.append(pid)
            continue
        if expected_start and current_start != expected_start:
            skipped_changed.append(pid)
            continue
        try:
            ok = bool(killer(int(pid)))
        except Exception:  # noqa: BLE001 - injected process_killer may fail with arbitrary errors
            ok = False
        if ok:
            recycled.append(pid)
        else:
            failed.append(pid)
    result: dict[str, Any] = {
        "ok": len(failed) == 0,
        "dry_run": False,
        "candidate_pids": numeric_pids,
        "recycled_pids": recycled,
        "failed_pids": failed,
        "skipped_changed_pids": skipped_changed,
    }
    if list_error:
        result["error"] = list_error
    return result


def reconcile_ops_lockfile(
    repo_root: Path | str,
    *,
    dry_run: bool = False,
    plugins_dir: Path | str | None = None,
    installed_version: str | None = None,
) -> dict[str, Any]:
    """Compare and reconcile ``.ops/fractalpus.lock.json`` against verified Fractalpus provenance."""
    root = Path(repo_root)
    lock_path = root / ".ops" / "fractalpus.lock.json"

    @contextlib.contextmanager
    def _sibling_lock(path: Path) -> Iterator[None]:
        if dry_run:
            yield
            return
        sibling = path if path.name.lower().endswith(".lock") else path.with_name(path.name + ".lock")
        sibling.parent.mkdir(parents=True, exist_ok=True)
        with open(sibling, "a+b") as fh:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    import msvcrt

                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass

    with _sibling_lock(lock_path):
        return reconcile_ops_lockfile_unlocked(
            root=root,
            lock_path=lock_path,
            dry_run=dry_run,
            plugins_dir=plugins_dir,
            installed_version=installed_version,
        )


def reconcile_ops_lockfile_unlocked(
    *,
    root: Path,
    lock_path: Path,
    dry_run: bool,
    plugins_dir: Path | str | None,
    installed_version: str | None = None,
) -> dict[str, Any]:
    """Reconcile ``.ops/fractalpus.lock.json`` assuming caller holds the sibling lock."""
    facade = get_facade()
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
        original_lock_bytes = lock_path.read_bytes()
        data = json.loads(original_lock_bytes.decode("utf-8"))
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

    is_self_repo = facade._is_fractalpus_pyproject(root)
    receipt: dict[str, Any] | None = None
    repo_scoped_receipt = False
    if not is_self_repo:
        # Check for an explicit repo-scoped receipt first; never trust an unrelated
        # shared plugin receipt to overwrite a downstream repo's pinned provenance.
        try:
            from fractalpus.upgrade_cells.activation_receipt import (
                REPO_RECEIPT_REL_PATH,
            )

            repo_receipt_file = root / REPO_RECEIPT_REL_PATH
            if repo_receipt_file.is_file():
                parsed_repo_receipt = json.loads(repo_receipt_file.read_text(encoding="utf-8"))
                if isinstance(parsed_repo_receipt, dict):
                    receipt = parsed_repo_receipt
                    repo_scoped_receipt = True
        except (OSError, ValueError, TypeError, ImportError):
            receipt = None
        if receipt is None:
            try:
                shared = facade.read_activation_receipt(
                    repo_root=root,
                    plugins_dir=Path(plugins_dir) if plugins_dir is not None else None,
                )
                if isinstance(shared, dict):
                    shared_repo = str(shared.get("repo_root") or "").strip()
                    if (
                        shared_repo
                        and facade._normalize_scope_path(shared_repo)
                        == facade._normalize_scope_path(root)
                    ):
                        receipt = shared
                        repo_scoped_receipt = True
            except (OSError, ValueError, TypeError, RuntimeError):
                receipt = None
    else:
        try:
            receipt = facade.read_activation_receipt(
                repo_root=root,
                plugins_dir=Path(plugins_dir) if plugins_dir is not None else None,
            )
        except (OSError, ValueError, TypeError, RuntimeError):
            receipt = None

    receipt_version_mismatch = False
    if is_self_repo:
        auth_version = facade._read_authoritative_version(root)
        receipt_ver = (
            str(receipt.get("activated_version") or "").strip()
            if isinstance(receipt, dict)
            else ""
        )
        if isinstance(receipt, dict) and receipt_ver and auth_version and receipt_ver != auth_version:
            head_sha = ""
            receipt_version_mismatch = True
        else:
            head_sha = (
                str(receipt.get("activated_commit_sha") or "").strip()
                if isinstance(receipt, dict)
                else ""
            )
    elif repo_scoped_receipt and isinstance(receipt, dict) and receipt.get("activated_version"):
        auth_version = str(receipt.get("activated_version") or "").strip()
        head_sha = str(receipt.get("activated_commit_sha") or "").strip()
    elif installed_version and str(installed_version).strip().lstrip("vV"):
        auth_version = str(installed_version).strip().lstrip("vV")
        head_sha = ""
    else:
        return {
            "ok": True,
            "present": True,
            "path": str(lock_path),
            "drifted": False,
            "updated": False,
            "skipped_unverified_repo": True,
            "dry_run": bool(dry_run),
            "changes": {},
        }

    lockfile_version_keys = facade.LOCKFILE_VERSION_KEYS
    changes: dict[str, dict[str, Any]] = {}
    new_data = dict(data)
    issue = ""

    if auth_version:
        has_nonempty_version_key = any(
            key in new_data and str(new_data.get(key) or "").strip()
            for key in lockfile_version_keys
        )
        if not has_nonempty_version_key:
            issue = "missing_version"
            changes["installed_version"] = {
                "old": new_data.get("installed_version"),
                "new": auth_version,
            }
            new_data["installed_version"] = auth_version
        else:
            for key in lockfile_version_keys:
                if key in new_data and str(new_data.get(key) or "").strip() != auth_version:
                    changes[key] = {"old": new_data.get(key), "new": auth_version}
                    new_data[key] = auth_version
    if (
        head_sha
        and "commit_sha" in new_data
        and str(new_data.get("commit_sha") or "").strip() != head_sha
    ):
        changes["commit_sha"] = {"old": new_data.get("commit_sha"), "new": head_sha}
        new_data["commit_sha"] = head_sha

    drifted = bool(changes)
    if not drifted or dry_run:
        res: dict[str, Any] = {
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
        if issue:
            res["issue"] = issue
        if receipt_version_mismatch:
            res["receipt_version_mismatch"] = True
        return res

    stamp = facade._utc_now_iso()
    new_data["updated_utc"] = stamp
    new_data["updated_at"] = stamp
    reconciled_bytes = (json.dumps(new_data, indent=2) + "\n").encode("utf-8")
    try:
        facade._write_bytes_atomic(
            lock_path,
            reconciled_bytes,
            expected_bytes=original_lock_bytes,
        )
    except (OSError, RuntimeError) as exc:
        err_res: dict[str, Any] = {
            "ok": False,
            "present": True,
            "path": str(lock_path),
            "drifted": True,
            "updated": False,
            "dry_run": False,
            "authoritative_version": auth_version,
            "head_sha": head_sha,
            "changes": changes,
            "error": str(exc) or type(exc).__name__,
        }
        if issue:
            err_res["issue"] = issue
        return err_res
    ok_res: dict[str, Any] = {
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
    if issue:
        ok_res["issue"] = issue
    return ok_res


def rewrite_bare_python_command(cmd: str, python_exe: str) -> tuple[str, bool]:
    """Rewrite a bare leading ``python``/``python3`` command to quoted ``python_exe``."""
    m = _BARE_PYTHON_CMD_RE.match(cmd)
    if not m:
        return cmd, False
    quoted_exe = f'"{python_exe}"'
    return f"{m.group('lead')}{quoted_exe}{m.group('tail')}", True


def walk_and_repair_hooks_obj(
    obj: Any,
    python_exe: str,
    repairs: list[dict[str, str]],
) -> Any:
    """Recursively rewrite bare python commands inside parsed ``hooks.json`` structures."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "command" and isinstance(v, str):
                new_cmd, changed = rewrite_bare_python_command(v, python_exe)
                if changed:
                    repairs.append({"old": v, "new": new_cmd})
                out[k] = new_cmd
            else:
                out[k] = walk_and_repair_hooks_obj(v, python_exe, repairs)
        return out
    if isinstance(obj, list):
        return [walk_and_repair_hooks_obj(item, python_exe, repairs) for item in obj]
    return obj


def repair_hooks_json(
    plugins_dir: Path | str,
    *,
    dry_run: bool = False,
    hook_canary_runner: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Repair bare ``python``/``python3`` commands in ``plugins_dir/fractalpus/hooks.json``."""
    facade = get_facade()
    plugin_root = Path(plugins_dir) / "fractalpus"
    hooks_path = plugin_root / "hooks.json"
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

    if is_link(plugin_root):
        return {
            "ok": True,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": False,
            "repaired": False,
            "skipped_linked_install": True,
            "dry_run": bool(dry_run),
            "repairs": [],
            "canary": None,
        }

    try:
        original_bytes = hooks_path.read_bytes()
        data = json.loads(original_bytes.decode("utf-8"))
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
    new_data = walk_and_repair_hooks_obj(data, facade.sys.executable, repairs)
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

    repaired_bytes = (json.dumps(new_data, indent=2) + "\n").encode("utf-8")
    try:
        pre_write_bytes = hooks_path.read_bytes()
    except OSError as exc:
        return {
            "ok": False,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": True,
            "repaired": False,
            "dry_run": False,
            "repairs": repairs,
            "canary": None,
            "error": str(exc) or type(exc).__name__,
        }
    if pre_write_bytes != original_bytes:
        return {
            "ok": False,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": True,
            "repaired": False,
            "dry_run": False,
            "repairs": repairs,
            "canary": None,
            "error": "concurrent_modification_before_write",
        }
    try:
        facade._write_bytes_atomic(
            hooks_path,
            repaired_bytes,
            expected_bytes=original_bytes,
        )
    except (OSError, RuntimeError) as exc:
        return {
            "ok": False,
            "present": True,
            "path": str(hooks_path),
            "needs_repair": True,
            "repaired": False,
            "dry_run": False,
            "repairs": repairs,
            "canary": None,
            "error": str(exc) or type(exc).__name__,
        }

    canary_result: dict[str, Any]
    if hook_canary_runner is not None:
        try:
            canary_result = hook_canary_runner(hooks_path.parent)
            if not isinstance(canary_result, dict):
                canary_result = {"ok": False, "error": "canary_returned_non_dict"}
        except Exception as exc:  # noqa: BLE001 - caller-supplied hook_canary_runner may raise arbitrary errors
            canary_result = {"ok": False, "error": str(exc) or type(exc).__name__}
    else:
        try:
            from fractalpus.hook_isolation_canary import run_stripped_path_hook_canary

            canary_result = run_stripped_path_hook_canary(
                hooks_path.parent,
                hooks_json_path=hooks_path,
            )
            if not isinstance(canary_result, dict):
                canary_result = {"ok": False, "error": "canary_returned_non_dict"}
        except Exception as exc:  # noqa: BLE001 - canary execution must fail closed into rollback
            canary_result = {"ok": False, "error": str(exc) or type(exc).__name__}

    canary_ok = bool(canary_result.get("ok", False))
    restored = False
    rollback_skipped = False
    if not canary_ok:
        try:
            facade._write_bytes_atomic(
                hooks_path,
                original_bytes,
                expected_bytes=repaired_bytes,
            )
            restored = True
        except RuntimeError:
            restored = False
            rollback_skipped = True
        except OSError:
            restored = False

    out: dict[str, Any] = {
        "ok": canary_ok,
        "present": True,
        "path": str(hooks_path),
        "needs_repair": True,
        "repaired": canary_ok,
        "restored": restored,
        "dry_run": False,
        "repairs": repairs,
        "canary": canary_result,
    }
    if rollback_skipped:
        out["rollback_skipped_concurrent_modification"] = True
    return out


@contextlib.contextmanager
def healer_upgrade_lock() -> Iterator[tuple[bool, Path, str | None]]:
    """Acquire exclusive lockfile(s) aligned with ``scripts/upgrade_lock.py``."""
    facade = get_facade()
    try:
        from scripts.upgrade_lock import default_upgrade_lock_path

        default_lock_path = Path(default_upgrade_lock_path())
    except (ImportError, OSError, RuntimeError):
        default_lock_path = Path(tempfile.gettempdir()) / facade.DEFAULT_UPGRADE_LOCK_NAME

    lock_paths: list[Path] = [default_lock_path]
    env_override = os.environ.get("FRACTALPUS_UPGRADE_LOCK")
    if env_override:
        override_path = Path(env_override)
        if os.path.normcase(os.path.normpath(str(override_path))) != os.path.normcase(
            os.path.normpath(str(default_lock_path))
        ):
            lock_paths.append(override_path)

    # Acquire in deterministic sorted order to prevent deadlocks.
    lock_paths.sort(key=lambda p: os.path.normcase(os.path.normpath(str(p))))
    acquired: list[tuple[Path, str]] = []

    def _release_if_owned(lp: Path, token: str) -> None:
        try:
            raw = json.loads(lp.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if isinstance(raw, dict) and raw.get("token") == token:
            try:
                lp.unlink(missing_ok=True)
            except OSError:
                pass

    for lp in lock_paths:
        fd: int | None = None
        token = uuid.uuid4().hex
        meta = json.dumps(
            {"pid": os.getpid(), "token": token, "started_at": facade.time.time()}
        ).encode("utf-8")
        try:
            lp.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, meta)
            os.close(fd)
            fd = None
            acquired.append((lp, token))
        except FileExistsError:
            for prev_lp, prev_tok in reversed(acquired):
                _release_if_owned(prev_lp, prev_tok)
            yield False, lp, f"upgrade_lock_busy:{lp}"
            return
        except OSError as exc:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            for prev_lp, prev_tok in reversed(acquired):
                _release_if_owned(prev_lp, prev_tok)
            yield False, lp, str(exc) or type(exc).__name__
            return

    try:
        yield True, lock_paths[0], None
    finally:
        for lp, tok in reversed(acquired):
            _release_if_owned(lp, tok)


def sweep_stale_tilde_temp_dirs(
    plugin_root: Path | str,
    *,
    dry_run: bool = False,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    remove_fn: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Detect and sweep stale ``~*`` temp directories under plugin root and ``skills/``.

    Uses bounded retry via ``remove_path_resilient`` on transient lock errors
    (e.g. Windows ``WinError 5/32/33``). Never removes non-tilde live directories,
    files, or symlinks.
    """
    facade = get_facade()
    root = Path(plugin_root)
    scan_dirs: list[Path] = []
    seen_dirs: set[str] = set()
    for cand in (root, root / "skills"):
        key = os.path.normcase(str(cand))
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        if cand.is_dir() and not is_link(cand):
            scan_dirs.append(cand)

    targets: list[Path] = []
    for base in scan_dirs:
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.name.startswith("~"):
                continue
            try:
                if entry.is_dir() and not is_link(entry):
                    targets.append(entry)
            except OSError:
                continue

    removed: list[dict[str, Any]] = []
    skipped_missing: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    if not dry_run:
        for target in targets:
            res = facade.remove_path_resilient(
                target,
                max_retries=max_retries,
                retry_delay_s=retry_delay_s,
                remove_fn=remove_fn,
            )
            if res.get("already_missing"):
                skipped_missing.append(res)
            elif res.get("removed"):
                removed.append(res)
            elif not res.get("ok"):
                failed.append(res)

    return {
        "ok": len(failed) == 0,
        "dry_run": bool(dry_run),
        "plugin_root": str(root),
        "scanned_dirs": [str(d) for d in scan_dirs],
        "found": [str(p) for p in targets],
        "removed": removed,
        "skipped_missing": skipped_missing,
        "failed": failed,
        "removed_count": len(removed),
        "failed_count": len(failed),
    }


__all__ = [
    "_BARE_PYTHON_CMD_RE",
    "default_kill_pid",
    "default_list_mcp_processes",
    "default_remove_path",
    "healer_upgrade_lock",
    "reconcile_ops_lockfile",
    "reconcile_ops_lockfile_unlocked",
    "recycle_mcp_pids",
    "remove_path_resilient",
    "repair_hooks_json",
    "rewrite_bare_python_command",
    "sweep_stale_tilde_temp_dirs",
    "walk_and_repair_hooks_obj",
    "write_bytes_atomic",
    "write_json_atomic",
]
