"""Post-Restart Autonomous Fleet Resurrection Engine (Issue #4992).

Pure Python 3.10+ stdlib engine that:
- Scans shift state files (``.fractalpus_shift_state.json`` and ``shifts/*.json``)
  in a single fast pass (<5s for 500+ historical cards).
- Runs ``git worktree list --porcelain`` at most ONCE per plan (never per-card).
- Detects corrupted shift state files (empty, NUL/zero-filled, truncated/invalid JSON).
- Detects zombie ``/swarm`` L3 shifts and stalled L1/L2 shifts across dead PIDs,
  reboot boundary mismatches, or stale heartbeats.
- Preserves active worktrees (``--no-worktree-cleanup``, never ``rm -rf``).
- Governs parallel resurrection workers strictly from live OS free RAM and CPU headroom.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

CLASS_HEALTHY = "healthy"
CLASS_CORRUPTED_SHIFT_STATE = "corrupted_shift_state"
CLASS_ZOMBIE_SWARM_L3 = "zombie_swarm_l3"
CLASS_ARCHIVED = "archived"
CLASS_STALLED = "stalled"
DEFAULT_STALE_SECONDS = 300.0

_SCHEMA_ID = "fleet_resurrection_v1"
_ARCHIVED_STATUSES = frozenset(
    {"completed", "complete", "done", "archived", "retired", "closed", "cancelled", "canceled"}
)
_HUMAN_TAKEOVER_STATUSES = frozenset({"human_takeover", "human-takeover", "paused_by_human"})


def _is_human_takeover(payload: dict[str, Any], status: str) -> bool:
    """Return True when a worker record is owned by a human takeover."""
    if status in _HUMAN_TAKEOVER_STATUSES:
        return True
    if bool(payload.get("human_takeover")) or bool(payload.get("taken_over_by_human")):
        return True
    owner_mode = str(payload.get("owner_mode") or "").strip().lower()
    return owner_mode == "human"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_path(value: str | Path) -> str:
    return str(value).replace("\\", "/").rstrip("/").lower()


def _default_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok and exit_code.value == STILL_ACTIVE)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _sample_os_memory_mb() -> tuple[float, float]:
    """Return ``(available_ram_mb, total_ram_mb)`` using stdlib OS APIs."""
    if os.name == "nt":

        class _MEMORYSTATUSEX(ctypes.Structure):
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

        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            avail_mb = status.ullAvailPhys / (1024.0 * 1024.0)
            total_mb = status.ullTotalPhys / (1024.0 * 1024.0)
            return (round(avail_mb, 2), round(total_mb, 2))
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        avail_kb = 0.0
        total_kb = 0.0
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemAvailable:"):
                    avail_kb = float(line.split()[1])
                elif line.startswith("MemTotal:"):
                    total_kb = float(line.split()[1])
            if total_kb > 0:
                return (round(avail_kb / 1024.0, 2), round(total_kb / 1024.0, 2))
        except (OSError, ValueError, IndexError):
            pass
    return (2048.0, 4096.0)


def _sample_os_cpu() -> tuple[int, float]:
    """Return ``(cpu_count, load_ratio)`` using stdlib OS APIs."""
    cpu_count = max(1, int(os.cpu_count() or 1))
    load_ratio = 0.0
    if hasattr(os, "getloadavg"):
        try:
            load1, _, _ = os.getloadavg()
            load_ratio = max(0.0, min(1.0, float(load1) / float(cpu_count)))
        except OSError:
            load_ratio = 0.0
    return (cpu_count, round(load_ratio, 4))


def _is_finite_number(value: Any) -> bool:
    """Return True only for real finite int/float values (rejecting bool, NaN, Inf)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _parse_heartbeat_age(payload: dict[str, Any], file_mtime: float, now_ts: float) -> float:
    raw_age = payload.get("heartbeat_age_seconds")
    if raw_age is not None:
        if not _is_finite_number(raw_age) or float(raw_age) < 0.0:
            return float("inf")
        return float(raw_age)
    for key in ("heartbeat_utc", "last_heartbeat", "updated_utc", "updated_at", "timestamp"):
        val = payload.get(key)
        if val is None:
            continue
        if isinstance(val, bool):
            return float("inf")
        if isinstance(val, (int, float)):
            if not math.isfinite(float(val)):
                return float("inf")
            return max(0.0, now_ts - float(val))
        if isinstance(val, str) and val.strip():
            text = val.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(text)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return max(0.0, now_ts - dt.timestamp())
            except ValueError:
                return float("inf")
    return max(0.0, now_ts - file_mtime)


@dataclass
class WorktreeSnapshot:
    path: str
    branch: str = ""
    head: str = ""
    dirty: bool = False
    unpushed_commits: int = 0
    preserved: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FleetShiftRecord:
    conversation_id: str
    level: str = ""
    role: str = ""
    slot: str = ""
    parent_cid: str = ""
    worktree: str = ""
    pid: int | None = None
    status: str = "unknown"
    classification: str = "unknown"
    reason: str = ""
    source_path: str = ""
    heartbeat_age_seconds: float | None = None
    boot_id: str = ""
    swarm_active: bool = False
    corrupted_bytes: int = 0
    worktree_preserved: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ResurrectionAction:
    action_kind: str
    target_cid: str
    level: str = ""
    role: str = ""
    slot: str = ""
    worktree: str = ""
    command: list[str] = field(default_factory=list)
    preserve_worktree: bool = True
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ResurrectionPlan:
    schema_version: str
    generated_utc: str
    elapsed_ms: float
    ops_dir: str
    repo_dir: str
    boot_id: str
    scanned_cards: int
    skipped_archived: int
    healthy: list[FleetShiftRecord]
    corrupted_shift_states: list[FleetShiftRecord]
    zombie_swarm_l3: list[FleetShiftRecord]
    stalled_shifts: list[FleetShiftRecord]
    worktrees: list[WorktreeSnapshot]
    actions: list[ResurrectionAction]
    dispatch_budget: dict[str, Any]
    dry_run: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "elapsed_ms": self.elapsed_ms,
            "ops_dir": self.ops_dir,
            "repo_dir": self.repo_dir,
            "boot_id": self.boot_id,
            "scanned_cards": self.scanned_cards,
            "skipped_archived": self.skipped_archived,
            "healthy": [r.to_dict() for r in self.healthy],
            "corrupted_shift_states": [r.to_dict() for r in self.corrupted_shift_states],
            "zombie_swarm_l3": [r.to_dict() for r in self.zombie_swarm_l3],
            "stalled_shifts": [r.to_dict() for r in self.stalled_shifts],
            "worktrees": [w.to_dict() for w in self.worktrees],
            "actions": [a.to_dict() for a in self.actions],
            "dispatch_budget": dict(self.dispatch_budget),
            "dry_run": self.dry_run,
        }

    def format_plain_english(self) -> str:
        mode = "DRY-RUN" if self.dry_run else "EXECUTE"
        lines = [
            f"Fleet Resurrection Plan ({mode}) — {self.elapsed_ms:.1f} ms",
            f"  Ops dir: {self.ops_dir}",
            f"  Repo dir: {self.repo_dir}",
            f"  Scanned cards: {self.scanned_cards} (skipped archived: {self.skipped_archived})",
            f"  Healthy: {len(self.healthy)}",
            f"  Corrupted shift states: {len(self.corrupted_shift_states)}",
            f"  Zombie /swarm L3: {len(self.zombie_swarm_l3)}",
            f"  Stalled shifts: {len(self.stalled_shifts)}",
            f"  Worktrees observed: {len(self.worktrees)}",
            f"  Planned actions: {len(self.actions)}",
            (
                f"  Dispatch budget: {self.dispatch_budget.get('parallel_workers', 1)} "
                f"workers (governed by {self.dispatch_budget.get('governed_by', 'live_os_ram_cpu')})"
            ),
        ]
        for action in self.actions:
            lines.append(
                f"  - [{action.action_kind}] {action.target_cid} "
                f"(level={action.level or '?'}, preserve_worktree={action.preserve_worktree}): "
                f"{action.reason}"
            )
        return "\n".join(lines)


@dataclass
class ResurrectionExecutionResult:
    schema_version: str
    executed_utc: str
    elapsed_ms: float
    dry_run: bool
    plan: ResurrectionPlan
    executed_actions: list[dict[str, Any]]
    quarantined_files: list[str]
    preserved_worktrees: list[str]
    errors: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "executed_utc": self.executed_utc,
            "elapsed_ms": self.elapsed_ms,
            "dry_run": self.dry_run,
            "plan": self.plan.to_dict(),
            "executed_actions": list(self.executed_actions),
            "quarantined_files": list(self.quarantined_files),
            "preserved_worktrees": list(self.preserved_worktrees),
            "errors": list(self.errors),
        }


def _parse_state_bytes(raw: bytes) -> tuple[dict[str, Any] | None, str]:
    """Single-pass corruption check + JSON parse for fast scanning."""
    if not raw:
        return (None, "empty shift state file")
    if b"\x00" in raw:
        return (None, "contains NUL/zero-filled bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return (None, f"invalid UTF-8 bytes: {exc}")
    if not text.strip():
        return (None, "whitespace-only shift state file")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return (None, f"truncated or invalid JSON: {exc.msg}")
    if not isinstance(parsed, dict):
        return (None, "shift state JSON root is not an object")
    return (parsed, "")


def is_corrupted_state_bytes(raw: bytes) -> tuple[bool, str]:
    """Check whether raw shift state bytes are empty, NUL-filled, or invalid JSON."""
    parsed, reason = _parse_state_bytes(raw)
    return (parsed is None, reason)


def compute_live_dispatch_budget(
    per_worker_ram_mb: float = 256.0,
    memory_sampler: Callable[[], tuple[float, float]] | None = None,
    cpu_sampler: Callable[[], tuple[int, float]] | None = None,
) -> dict[str, Any]:
    """Compute live parallel worker count strictly from OS free RAM and CPU headroom."""
    mem_fn = memory_sampler or _sample_os_memory_mb
    cpu_fn = cpu_sampler or _sample_os_cpu
    avail_ram_mb, total_ram_mb = mem_fn()
    cpu_count, load_ratio = cpu_fn()

    safe_per_worker = max(1.0, float(per_worker_ram_mb))
    ram_workers = int(max(0.0, float(avail_ram_mb)) // safe_per_worker)
    free_cpu_ratio = max(0.1, 1.0 - max(0.0, min(1.0, float(load_ratio))))
    cpu_workers = int(max(1, int(cpu_count)) * free_cpu_ratio)
    parallel_workers = max(1, min(max(1, ram_workers), max(1, cpu_workers)))

    return {
        "parallel_workers": parallel_workers,
        "avail_ram_mb": round(float(avail_ram_mb), 2),
        "total_ram_mb": round(float(total_ram_mb), 2),
        "cpu_count": int(cpu_count),
        "load_ratio": round(float(load_ratio), 4),
        "per_worker_ram_mb": safe_per_worker,
        "governed_by": "live_os_ram_cpu",
    }


def scan_worktrees_batch(
    repo_dir: Path,
    *,
    check_unpushed: bool = False,
    timeout: float = 1.5,
) -> dict[str, WorktreeSnapshot]:
    """Run ``git worktree list --porcelain`` once and return snapshots keyed by normalized path."""
    snapshots: dict[str, WorktreeSnapshot] = {}
    if not repo_dir.exists() or not (repo_dir / ".git").exists():
        return snapshots
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return snapshots
    if proc.returncode != 0:
        return snapshots

    current_path = ""
    current_head = ""
    current_branch = ""

    def _flush() -> None:
        nonlocal current_path, current_head, current_branch
        if not current_path:
            return
        dirty = False
        unpushed = 0
        if check_unpushed:
            try:
                st = subprocess.run(
                    ["git", "-C", current_path, "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if st.returncode == 0:
                    dirty = bool(st.stdout.strip())
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                rev = subprocess.run(
                    ["git", "-C", current_path, "rev-list", "--count", "@{u}..HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if rev.returncode == 0 and rev.stdout.strip().isdigit():
                    unpushed = int(rev.stdout.strip())
            except (OSError, subprocess.SubprocessError):
                pass
        key = _normalize_path(current_path)
        snapshots[key] = WorktreeSnapshot(
            path=current_path,
            branch=current_branch,
            head=current_head,
            dirty=dirty,
            unpushed_commits=unpushed,
            preserved=True,
        )
        current_path = ""
        current_head = ""
        current_branch = ""

    for line in proc.stdout.splitlines():
        if not line.strip():
            _flush()
            continue
        if line.startswith("worktree "):
            _flush()
            current_path = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current_head = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            raw_branch = line[len("branch ") :].strip()
            current_branch = raw_branch.removeprefix("refs/heads/")
    _flush()
    return snapshots


def _collect_state_files(ops_path: Path, repo_path: Path, shifts_path: Path) -> list[Path]:
    seen: set[str] = set()
    files: list[Path] = []
    for candidate in (
        ops_path / ".fractalpus_shift_state.json",
        repo_path / ".fractalpus_shift_state.json",
    ):
        if candidate.is_file():
            key = os.path.normcase(os.path.abspath(str(candidate)))
            if key not in seen:
                seen.add(key)
                files.append(candidate)
    if shifts_path.is_dir():
        shift_entries: list[str] = []
        with os.scandir(shifts_path) as it:
            for entry in it:
                if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                    shift_entries.append(entry.path)
        shift_entries.sort()
        for raw_path in shift_entries:
            key = os.path.normcase(raw_path)
            if key not in seen:
                seen.add(key)
                files.append(Path(raw_path))
    return files


def build_resurrection_plan(
    *,
    ops_dir: str | Path | None = None,
    repo_dir: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    parent_cid: str | None = None,
    current_boot_id: str | None = None,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    pid_checker: Callable[[int], bool] | None = None,
    worktree_inspector: Callable[[Path], dict[str, WorktreeSnapshot]] | None = None,
    memory_sampler: Callable[[], tuple[float, float]] | None = None,
    cpu_sampler: Callable[[], tuple[int, float]] | None = None,
    dry_run: bool = True,
) -> ResurrectionPlan:
    """Inspect shift state files and build a non-destructive fleet resurrection plan."""
    if not _is_finite_number(stale_seconds) or float(stale_seconds) < 0.0:
        raise ValueError(f"stale_seconds must be a finite non-negative number, got {stale_seconds!r}")
    started = time.perf_counter()
    now_ts = time.time()
    repo_path = Path(repo_dir) if repo_dir else Path.cwd()
    ops_path = Path(ops_dir) if ops_dir else (repo_path / ".ops")
    shifts_path = Path(shifts_dir) if shifts_dir else (ops_path / "shifts")
    check_pid = pid_checker or _default_pid_alive
    inspect_wt = worktree_inspector or scan_worktrees_batch

    worktree_map = inspect_wt(repo_path)
    state_files = _collect_state_files(ops_path, repo_path, shifts_path)

    healthy: list[FleetShiftRecord] = []
    corrupted: list[FleetShiftRecord] = []
    zombies: list[FleetShiftRecord] = []
    stalled: list[FleetShiftRecord] = []
    actions: list[ResurrectionAction] = []
    seen_cids: set[str] = set()
    skipped_archived = 0
    scanned_cards = 0

    def _read_card(path: Path) -> tuple[Path, bytes | None, OSError | None]:
        try:
            return (path, path.read_bytes(), None)
        except OSError as exc:
            return (path, None, exc)

    if len(state_files) > 1:
        io_workers = min(len(state_files), max(2, int(os.cpu_count() or 2)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=io_workers) as pool:
            loaded_cards = list(pool.map(_read_card, state_files))
    else:
        loaded_cards = [_read_card(sf) for sf in state_files]

    for state_file, raw, read_err in loaded_cards:
        scanned_cards += 1
        if read_err is not None or raw is None:
            rec = FleetShiftRecord(
                conversation_id=state_file.stem,
                status="corrupted",
                classification=CLASS_CORRUPTED_SHIFT_STATE,
                reason=f"unreadable shift state file: {read_err}",
                source_path=str(state_file),
                worktree_preserved=True,
            )
            corrupted.append(rec)
            actions.append(
                ResurrectionAction(
                    action_kind="quarantine_and_replace_shift",
                    target_cid=rec.conversation_id,
                    command=[
                        sys.executable,
                        "-m",
                        "fractalpus",
                        "bus-resume",
                        "--ops-dir",
                        str(ops_path),
                    ],
                    preserve_worktree=True,
                    reason=rec.reason,
                )
            )
            continue

        payload, corrupt_reason = _parse_state_bytes(raw)
        if payload is None:
            rec = FleetShiftRecord(
                conversation_id=state_file.stem,
                status="corrupted",
                classification=CLASS_CORRUPTED_SHIFT_STATE,
                reason=corrupt_reason,
                source_path=str(state_file),
                corrupted_bytes=len(raw),
                worktree_preserved=True,
            )
            corrupted.append(rec)
            actions.append(
                ResurrectionAction(
                    action_kind="quarantine_and_replace_shift",
                    target_cid=rec.conversation_id,
                    command=[
                        sys.executable,
                        "-m",
                        "fractalpus",
                        "bus-resume",
                        "--ops-dir",
                        str(ops_path),
                    ],
                    preserve_worktree=True,
                    reason=corrupt_reason,
                )
            )
            continue

        status = str(payload.get("status", "unknown")).strip().lower()
        if status in _ARCHIVED_STATUSES:
            skipped_archived += 1
            continue

        try:
            file_mtime = state_file.stat().st_mtime
        except OSError:
            file_mtime = now_ts

        card_parent = str(payload.get("parent_cid") or payload.get("parent") or "").strip()
        if parent_cid and card_parent and card_parent != parent_cid:
            continue

        cid = str(
            payload.get("conversation_id")
            or payload.get("cid")
            or payload.get("id")
            or state_file.stem
        ).strip()
        if cid in seen_cids:
            continue
        seen_cids.add(cid)

        level = str(payload.get("level") or payload.get("tier") or "").strip().upper()
        role = str(payload.get("role") or "").strip()
        slot = str(payload.get("slot") or "").strip()
        worktree = str(payload.get("worktree") or payload.get("worktree_path") or "").strip()
        raw_pid = payload.get("pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
        boot_id = str(payload.get("boot_id") or "").strip()
        swarm_active = bool(payload.get("swarm_active", False))
        hb_age = _parse_heartbeat_age(payload, file_mtime, now_ts)

        if _is_human_takeover(payload, status):
            healthy.append(
                FleetShiftRecord(
                    conversation_id=cid,
                    level=level,
                    role=role,
                    slot=slot,
                    parent_cid=card_parent,
                    worktree=worktree,
                    pid=pid,
                    status=status,
                    classification=CLASS_HEALTHY,
                    reason="human takeover active — preserved",
                    source_path=str(state_file),
                    heartbeat_age_seconds=round(hb_age, 2),
                    boot_id=boot_id,
                    swarm_active=swarm_active,
                    worktree_preserved=True,
                )
            )
            continue

        reasons: list[str] = []
        if pid is not None and pid <= 0:
            reasons.append(f"invalid PID {pid}")
        elif pid is not None and not check_pid(pid):
            reasons.append(f"dead PID {pid}")
        if current_boot_id and boot_id and boot_id != current_boot_id:
            reasons.append(f"reboot boundary mismatch ({boot_id} != {current_boot_id})")
        if hb_age > float(stale_seconds):
            reasons.append(f"stale heartbeat ({hb_age:.1f}s > {stale_seconds:.1f}s)")

        is_zombie_candidate = level == "L3" or swarm_active
        if reasons:
            reason_text = "; ".join(reasons)
            if is_zombie_candidate:
                rec = FleetShiftRecord(
                    conversation_id=cid,
                    level=level or "L3",
                    role=role,
                    slot=slot,
                    parent_cid=card_parent,
                    worktree=worktree,
                    pid=pid,
                    status=status,
                    classification=CLASS_ZOMBIE_SWARM_L3,
                    reason=reason_text,
                    source_path=str(state_file),
                    heartbeat_age_seconds=round(hb_age, 2) if math.isfinite(hb_age) else None,
                    boot_id=boot_id,
                    swarm_active=swarm_active,
                    worktree_preserved=True,
                )
                zombies.append(rec)
                cmd = [
                    sys.executable,
                    "-m",
                    "fractalpus",
                    "bus",
                    "retire",
                    "--cid",
                    cid,
                    "--no-worktree-cleanup",
                ]
                if worktree:
                    cmd.extend(["--worktree", worktree])
                actions.append(
                    ResurrectionAction(
                        action_kind="retire_zombie_and_relaunch",
                        target_cid=cid,
                        level=rec.level,
                        role=role,
                        slot=slot,
                        worktree=worktree,
                        command=cmd,
                        preserve_worktree=True,
                        reason=reason_text,
                    )
                )
            else:
                rec = FleetShiftRecord(
                    conversation_id=cid,
                    level=level,
                    role=role,
                    slot=slot,
                    parent_cid=card_parent,
                    worktree=worktree,
                    pid=pid,
                    status=status,
                    classification=CLASS_STALLED,
                    reason=reason_text,
                    source_path=str(state_file),
                    heartbeat_age_seconds=round(hb_age, 2) if math.isfinite(hb_age) else None,
                    boot_id=boot_id,
                    swarm_active=swarm_active,
                    worktree_preserved=True,
                )
                stalled.append(rec)
                cmd = [
                    sys.executable,
                    "-m",
                    "fractalpus",
                    "bus-resume",
                    "--ops-dir",
                    str(ops_path),
                    "--parent",
                    card_parent or cid,
                ]
                actions.append(
                    ResurrectionAction(
                        action_kind="redispatch_stalled_shift",
                        target_cid=cid,
                        level=level,
                        role=role,
                        slot=slot,
                        worktree=worktree,
                        command=cmd,
                        preserve_worktree=True,
                        reason=reason_text,
                    )
                )
        else:
            healthy.append(
                FleetShiftRecord(
                    conversation_id=cid,
                    level=level,
                    role=role,
                    slot=slot,
                    parent_cid=card_parent,
                    worktree=worktree,
                    pid=pid,
                    status=status,
                    classification=CLASS_HEALTHY,
                    reason="live PID and fresh heartbeat",
                    source_path=str(state_file),
                    heartbeat_age_seconds=round(hb_age, 2),
                    boot_id=boot_id,
                    swarm_active=swarm_active,
                    worktree_preserved=True,
                )
            )

    dispatch_budget = compute_live_dispatch_budget(
        memory_sampler=memory_sampler,
        cpu_sampler=cpu_sampler,
    )
    active_slots = {r.slot for r in healthy if r.slot}
    if active_slots:
        actions = [a for a in actions if not (a.slot and a.slot in active_slots)]
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return ResurrectionPlan(
        schema_version=_SCHEMA_ID,
        generated_utc=_utc_now_iso(),
        elapsed_ms=elapsed_ms,
        ops_dir=str(ops_path),
        repo_dir=str(repo_path),
        boot_id=str(current_boot_id or ""),
        scanned_cards=scanned_cards,
        skipped_archived=skipped_archived,
        healthy=healthy,
        corrupted_shift_states=corrupted,
        zombie_swarm_l3=zombies,
        stalled_shifts=stalled,
        worktrees=list(worktree_map.values()),
        actions=actions,
        dispatch_budget=dispatch_budget,
        dry_run=bool(dry_run),
    )


def execute_resurrection_plan(
    plan: ResurrectionPlan,
    *,
    dry_run: bool | None = None,
    command_runner: Callable[[list[str]], Any] | None = None,
) -> ResurrectionExecutionResult:
    """Execute (or dry-run) a ``ResurrectionPlan`` without destroying any worktree."""
    started = time.perf_counter()
    effective_dry_run = plan.dry_run if dry_run is None else bool(dry_run)
    preserved_worktrees: list[str] = []
    for wt in plan.worktrees:
        if wt.path not in preserved_worktrees:
            preserved_worktrees.append(wt.path)
    for action in plan.actions:
        if action.worktree and action.worktree not in preserved_worktrees:
            preserved_worktrees.append(action.worktree)

    quarantined_files: list[str] = []
    executed_actions: list[dict[str, Any]] = []
    errors: list[str] = []

    if effective_dry_run:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return ResurrectionExecutionResult(
            schema_version=_SCHEMA_ID,
            executed_utc=_utc_now_iso(),
            elapsed_ms=elapsed_ms,
            dry_run=True,
            plan=plan,
            executed_actions=executed_actions,
            quarantined_files=quarantined_files,
            preserved_worktrees=preserved_worktrees,
            errors=errors,
        )

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for rec in plan.corrupted_shift_states:
        if not rec.source_path:
            continue
        src = Path(rec.source_path)
        if not src.exists():
            continue
        dst = src.with_name(f"{src.name}.corrupt.{ts}")
        suffix = 1
        while dst.exists():
            dst = src.with_name(f"{src.name}.corrupt.{ts}.{suffix}")
            suffix += 1
        try:
            src.rename(dst)
            quarantined_files.append(str(dst))
        except OSError as exc:
            errors.append(f"failed to quarantine {src}: {exc}")

    deduped_actions: list[ResurrectionAction] = []
    seen_action_keys: set[tuple[str, str]] = set()
    for action in plan.actions:
        key = (action.action_kind, action.target_cid)
        if key in seen_action_keys:
            continue
        seen_action_keys.add(key)
        deduped_actions.append(action)

    runner = command_runner or (
        lambda cmd: subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    )
    raw_workers = plan.dispatch_budget.get("parallel_workers", 1)
    max_workers = max(1, int(raw_workers)) if _is_finite_number(raw_workers) else 1

    def _run_action(action: ResurrectionAction) -> dict[str, Any]:
        if not action.command:
            return {
                "action_kind": action.action_kind,
                "target_cid": action.target_cid,
                "ok": True,
                "skipped": True,
                "preserve_worktree": action.preserve_worktree,
            }
        try:
            proc = runner(list(action.command))
            rc = getattr(proc, "returncode", 0)
            is_int_rc = isinstance(rc, int) and not isinstance(rc, bool)
            ok = rc == 0 if is_int_rc else bool(proc)
            return {
                "action_kind": action.action_kind,
                "target_cid": action.target_cid,
                "command": list(action.command),
                "ok": ok,
                "returncode": rc if is_int_rc else None,
                "preserve_worktree": action.preserve_worktree,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "action_kind": action.action_kind,
                "target_cid": action.target_cid,
                "command": list(action.command),
                "ok": False,
                "error": str(exc),
                "preserve_worktree": action.preserve_worktree,
            }

    if deduped_actions:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for item in pool.map(_run_action, deduped_actions):
                executed_actions.append(item)
                if not item.get("ok", False):
                    errors.append(
                        item.get("error")
                        or f"action {item['action_kind']} failed for {item['target_cid']}"
                    )

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return ResurrectionExecutionResult(
        schema_version=_SCHEMA_ID,
        executed_utc=_utc_now_iso(),
        elapsed_ms=elapsed_ms,
        dry_run=False,
        plan=plan,
        executed_actions=executed_actions,
        quarantined_files=quarantined_files,
        preserved_worktrees=preserved_worktrees,
        errors=errors,
    )


def bus_resume_hook(
    *,
    ops_dir: str | Path | None = None,
    repo_dir: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    parent_cid: str | None = None,
    current_boot_id: str | None = None,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    dry_run: bool = True,
    pid_checker: Callable[[int], bool] | None = None,
    worktree_inspector: Callable[[Path], dict[str, WorktreeSnapshot]] | None = None,
    command_runner: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any]:
    """Entry hook for ``bus-resume`` / ``bus-resurrect`` CLI commands."""
    plan = build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=repo_dir,
        shifts_dir=shifts_dir,
        parent_cid=parent_cid,
        current_boot_id=current_boot_id,
        stale_seconds=stale_seconds,
        pid_checker=pid_checker,
        worktree_inspector=worktree_inspector,
        dry_run=dry_run,
    )
    result = execute_resurrection_plan(
        plan,
        dry_run=dry_run,
        command_runner=command_runner,
    )
    return {
        "ok": len(result.errors) == 0,
        "hook": "bus-resume",
        "plan": plan.to_dict(),
        "execution": result.to_dict(),
    }
