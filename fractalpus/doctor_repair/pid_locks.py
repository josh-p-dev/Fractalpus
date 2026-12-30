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
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return int(exit_code.value) == STILL_ACTIVE
            return False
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


def _extract_pid_from_file(path: Path) -> tuple[int | None, dict[str, Any]]:
    """Extract a numeric PID from a plain-text, key=value, or JSON lockfile."""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None, {}
    if not raw:
        return None, {}
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            for key in ("pid", "owner_pid", "holder_pid", "process_id"):
                val = obj.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return val, obj
                if isinstance(val, str) and val.strip().isdigit():
                    return int(val.strip()), obj
            return None, obj
    if raw.isdigit():
        return int(raw), {}
    m = _PID_RE.search(raw)
    if m:
        try:
            return int(m.group(1)), {}
        except ValueError:
            return None, {}
    return None, {}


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
        pid, meta = _extract_pid_from_file(lock_path)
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

        if pid is not None:
            detail = f"Stale PID lockfile (PID {pid} is not running)."
        else:
            detail = "Stale/empty lockfile with no live PID."

        findings.append(
            FaultFinding(
                category="pid_lock",
                code="stale_pid_lock",
                path=rel_str,
                detail=detail,
                severity="error",
                safe_to_repair=True,
                metadata={"pid": pid, "has_json_meta": bool(meta)},
            )
        )
        applied = False
        if not dry_run:
            try:
                lock_path.unlink(missing_ok=True)
                applied = True
            except OSError as exc:
                skips.append(
                    SafetySkip(
                        category="pid_lock",
                        code="lock_unlink_failed",
                        path=rel_str,
                        reason=f"Could not remove stale lockfile: {exc}",
                        metadata={"pid": pid},
                    )
                )
                continue
        repairs.append(
            RepairAction(
                category="pid_lock",
                code="stale_pid_lock",
                path=rel_str,
                action="remove_stale_lockfile",
                detail=detail,
                applied=applied,
                metadata={"pid": pid},
            )
        )

    return findings, repairs, skips
