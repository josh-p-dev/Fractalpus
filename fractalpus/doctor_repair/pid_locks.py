"""Fault handler 1: Stale/dead PID lockfiles under ``.ops/``."""

from __future__ import annotations

import ctypes
import json
import os
import re
from pathlib import Path
from typing import Any

from fractalpus.doctor_repair.models import FaultFinding, RepairAction, SafetySkip

_PID_RE = re.compile(r"(?:pid\s*[:=]\s*)?(\d+)", re.IGNORECASE)
_LOCK_SUFFIXES = (".pid", ".lock")
_LOCK_NAME_HINTS = ("autopilot", "hook_daemon", "mcp", "upgrade", "daemon", "server", "lock")


def is_pid_alive(pid: int) -> bool:
    """Return True iff ``pid`` refers to a currently running OS process."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        ERROR_INVALID_PARAMETER = 87
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = kernel32.GetLastError()
            if err == ERROR_ACCESS_DENIED:
                return True
            # Fail-closed on uncertain Windows errors so a live PID is never evicted.
            return err != ERROR_INVALID_PARAMETER
        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return int(exit_code.value) == STILL_ACTIVE
            # Fail-closed if exit code query fails on an open handle.
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _inspect_lockfile(path: Path) -> tuple[int | None, dict[str, Any], bool]:
    """Inspect a lockfile and return ``(pid, meta, was_torn_json)``."""
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return None, {}, False
    if not raw_bytes:
        return None, {}, False
    is_json_file = path.suffix.lower() == ".json"
    if b"\x00" in raw_bytes:
        return None, {}, is_json_file
    raw = raw_bytes.decode("utf-8", errors="replace").strip()
    if not raw:
        return None, {}, False
    is_json_shaped = raw.startswith(("{", "["))
    was_torn_json = False
    if is_json_shaped or is_json_file:
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            obj = None
            was_torn_json = True
        if isinstance(obj, dict):
            for key in ("pid", "owner_pid", "holder_pid", "process_id"):
                val = obj.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return val, obj, False
                if isinstance(val, str) and val.strip().isdigit():
                    parsed = int(val.strip())
                    if parsed > 0:
                        return parsed, obj, False
            return None, obj, False
    if raw.isdigit():
        parsed = int(raw)
        return (parsed if parsed > 0 else None), {}, was_torn_json
    m = _PID_RE.search(raw)
    if m:
        # Reject negative numbers like "-123" or "pid=-123" so they are never misread as positive PIDs.
        start = m.start(1)
        if start > 0 and raw[start - 1] == "-":
            return None, {}, was_torn_json
        try:
            parsed = int(m.group(1))
            return (parsed if parsed > 0 else None), {}, was_torn_json
        except ValueError:
            return None, {}, was_torn_json
    return None, {}, was_torn_json


def _extract_pid_from_file(path: Path) -> tuple[int | None, dict[str, Any]]:
    """Extract a numeric PID from a plain-text, key=value, or JSON lockfile."""
    pid, meta, _ = _inspect_lockfile(path)
    return pid, meta


def _is_candidate_lockfile(path: Path, ops_dir: Path) -> bool:
    if not path.is_file():
        return False
    try:
        rel = path.relative_to(ops_dir)
    except ValueError:
        return False
    parts = [p.lower() for p in rel.parts]
    if "quarantine" in parts:
        return False
    name = path.name.lower()
    if name == "fractalpus.lock.json":
        return False
    if name.startswith(".reclaiming.") and name.endswith(".tmp"):
        return False
    if path.suffix.lower() in _LOCK_SUFFIXES:
        return True
    if name.endswith(("_lock.json", ".lock.json")):
        return True
    if "locks" in parts and path.suffix.lower() == ".json":
        return True
    return bool(
        any(hint in name for hint in _LOCK_NAME_HINTS)
        and path.suffix.lower() in {".pid", ".lock"}
    )


def scan_and_repair_pid_locks(
    repo_root: Path,
    *,
    dry_run: bool = False,
) -> tuple[list[FaultFinding], list[RepairAction], list[SafetySkip]]:
    """Detect and safely remove stale/dead PID lockfiles under ``.ops/``.

    Live PID lockfiles are NEVER removed or killed; they are recorded in
    ``skipped_safety``.
    """
    ops_dir = repo_root / ".ops"
    findings: list[FaultFinding] = []
    repairs: list[RepairAction] = []
    skips: list[SafetySkip] = []
    if not ops_dir.is_dir():
        return findings, repairs, skips

    candidates = sorted(
        p for p in ops_dir.rglob("*") if _is_candidate_lockfile(p, ops_dir)
    )
    for lock_path in candidates:
        pid, meta, was_torn_json = _inspect_lockfile(lock_path)
        rel_str = str(lock_path.relative_to(repo_root)).replace("\\", "/")
        if pid is not None and is_pid_alive(pid):
            skips.append(
                SafetySkip(
                    category="pid_lock",
                    code="live_pid_lock_protected",
                    path=rel_str,
                    reason=f"PID {pid} is still alive; lockfile preserved.",
                    metadata={"pid": pid},
                )
            )
            continue

        if was_torn_json and pid is not None:
            detail = f"Torn/corrupt JSON lockfile (PID {pid} is not running)."
        elif was_torn_json:
            detail = "Torn/corrupt JSON lockfile with no live PID."
        elif pid is not None:
            detail = f"Stale PID lockfile (PID {pid} is not running)."
        else:
            detail = "Stale/empty lockfile with no live PID."

        finding = FaultFinding(
            category="pid_lock",
            code="stale_pid_lock",
            path=rel_str,
            detail=detail,
            severity="error",
            safe_to_repair=True,
            metadata={
                "pid": pid,
                "has_json_meta": bool(meta),
                "was_torn_json": was_torn_json,
            },
        )
        applied = False
        if not dry_run:
            # TOCTOU race guard: re-read before atomic rename reclamation.
            pre_pid, _pre_meta, pre_torn = _inspect_lockfile(lock_path)
            if pre_pid is not None and is_pid_alive(pre_pid):
                skips.append(
                    SafetySkip(
                        category="pid_lock",
                        code="live_pid_lock_protected",
                        path=rel_str,
                        reason=f"PID {pre_pid} became alive before reclamation; lockfile preserved.",
                        metadata={"pid": pre_pid},
                    )
                )
                continue
            pid = pre_pid
            was_torn_json = pre_torn or was_torn_json
            temp_path = lock_path.with_name(
                f".reclaiming.{os.getpid()}.{lock_path.name}.tmp"
            )
            try:
                lock_path.replace(temp_path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                skips.append(
                    SafetySkip(
                        category="pid_lock",
                        code="lock_unlink_failed",
                        path=rel_str,
                        reason=f"Could not atomically reclaim stale lockfile: {exc}",
                        metadata={"pid": pid, "was_torn_json": was_torn_json},
                    )
                )
                continue

            recheck_pid, _recheck_meta, _recheck_torn = _inspect_lockfile(temp_path)
            if recheck_pid is not None and is_pid_alive(recheck_pid):
                try:
                    temp_path.replace(lock_path)
                except OSError:
                    pass
                skips.append(
                    SafetySkip(
                        category="pid_lock",
                        code="live_pid_lock_protected",
                        path=rel_str,
                        reason=f"PID {recheck_pid} is alive in reclaimed lockfile; restored.",
                        metadata={"pid": recheck_pid},
                    )
                )
                continue

            try:
                temp_path.unlink(missing_ok=True)
                applied = True
            except OSError as exc:
                skips.append(
                    SafetySkip(
                        category="pid_lock",
                        code="lock_unlink_failed",
                        path=rel_str,
                        reason=f"Could not remove reclaimed temp lockfile: {exc}",
                        metadata={"pid": pid, "was_torn_json": was_torn_json},
                    )
                )
                continue

        findings.append(finding)
        repairs.append(
            RepairAction(
                category="pid_lock",
                code="stale_pid_lock",
                path=rel_str,
                action="remove_stale_lockfile",
                detail=detail,
                applied=applied,
                metadata={
                    "pid": pid,
                    "reclaimed_atomically": True,
                    "was_torn_json": was_torn_json,
                },
            )
        )

    return findings, repairs, skips
