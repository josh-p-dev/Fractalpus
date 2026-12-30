"""Host resource telemetry, DynamicResourceGovernor, subprocess probing, and Jev ambiguity check."""

from __future__ import annotations

import ctypes
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

from fractalpus import subprocess_utils
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from ._common import (
    ACTIVE_SUBPROCESS_NAMES,
    _f,
    _now_ts,
    _read_json,
    _utc_iso,
    _write_json_atomic,
    psutil,
)


def _get_free_ram_gb() -> float:
    """Return live available host RAM in GiB using psutil or OS stdlib fallback."""
    ps = _f("psutil", psutil)
    if ps is not None:
        try:
            return round(ps.virtual_memory().available / (1024**3), 3)
        except Exception:
            pass
    if os.name == "nt":
        try:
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

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return round(stat.ullAvailPhys / (1024**3), 3)
        except Exception:
            pass
    else:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    if line.startswith("MemAvailable:"):
                        kb = int(line.split()[1])
                        return round(kb / (1024**2), 3)
            except Exception:
                pass
        try:
            pages = os.sysconf("SC_AVPHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if pages > 0 and page_size > 0:
                return round((pages * page_size) / (1024**3), 3)
        except Exception:
            pass
    return 0.0


def _get_cpu_percent() -> float:
    """Return current host CPU utilization percentage (0.0-100.0)."""
    ps = _f("psutil", psutil)
    if ps is not None:
        try:
            return round(float(ps.cpu_percent(interval=None)), 2)
        except Exception:
            pass
    if hasattr(os, "getloadavg"):
        try:
            load1 = os.getloadavg()[0]
            cpus = os.cpu_count() or 1
            return round(min(100.0, (load1 / cpus) * 100.0), 2)
        except Exception:
            pass
    return 0.0


def _resolve_windowless_executable(executable: str) -> str:
    """Resolve console executables to windowless siblings on Windows if present."""
    helper = getattr(subprocess_utils, "resolve_windowless_executable", None)
    if callable(helper):
        return str(helper(executable))
    if os.name != "nt" or not executable:
        return executable
    p = Path(executable)
    stem_lower = p.name.lower()
    if stem_lower == "python.exe":
        sibling = p.with_name("pythonw.exe")
        if sibling.is_file():
            return str(sibling)
    elif stem_lower == "fractalpus-native.exe":
        sibling = p.with_name("fractalpus-nativew.exe")
        if sibling.is_file():
            return str(sibling)
    return executable


def _resolve_git_dirs(repo_root: Path) -> tuple[Path | None, Path | None]:
    """Return ``(git_dir, common_dir)`` for ``repo_root`` without spawning git."""
    dot_git = repo_root / ".git"
    try:
        if dot_git.is_dir():
            return dot_git, dot_git
        if dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if raw.lower().startswith("gitdir:"):
                gd_raw = raw.split(":", 1)[1].strip()
                gd = Path(gd_raw)
                if not gd.is_absolute():
                    gd = (repo_root / gd).resolve()
                common = gd
                commondir_file = gd / "commondir"
                if commondir_file.is_file():
                    cd_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    if cd_raw:
                        cd = Path(cd_raw)
                        if not cd.is_absolute():
                            cd = (gd / cd).resolve()
                        common = cd
                return gd, common
    except OSError:
        pass
    return None, None


def _stat_fp_entry(label: str, path: Path, out: list[tuple[str, int, int]]) -> None:
    """Append ``(label, mtime_ns, size)`` to ``out`` if ``path`` can be statted."""
    try:
        st = os.stat(path)
        out.append((label, st.st_mtime_ns, st.st_size))
    except OSError:
        pass


def compute_repo_activity_fingerprint(
    repo_root: Path, shifts_dir: Path | None = None
) -> tuple[tuple[str, int, int], ...]:
    """Compute a pure in-process ``(label, mtime_ns, size)`` activity fingerprint.

    Uses only ``os.stat`` / ``os.scandir`` (0 subprocess spawns).
    """
    root = Path(repo_root)
    ops_dir = root / ".ops"
    eff_shifts = Path(shifts_dir) if shifts_dir is not None else (ops_dir / "shifts")
    entries: list[tuple[str, int, int]] = []

    _stat_fp_entry("shifts_dir", eff_shifts, entries)
    try:
        with os.scandir(eff_shifts) as it:
            for de in it:
                try:
                    st = de.stat(follow_symlinks=False)
                    entries.append((f"shifts/{de.name}", st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
    except OSError:
        pass

    bus_inbox = ops_dir / "bus_inbox"
    _stat_fp_entry("bus_inbox", bus_inbox, entries)
    try:
        with os.scandir(bus_inbox) as it:
            for de in it:
                try:
                    st = de.stat(follow_symlinks=False)
                    entries.append((f"bus_inbox/{de.name}", st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
    except OSError:
        pass

    _stat_fp_entry("autopilot_daemon.pid", ops_dir / "autopilot_daemon.pid", entries)
    try:
        with os.scandir(ops_dir) as it:
            for de in it:
                name = de.name
                if name.endswith((".lock", ".pid")):
                    try:
                        st = de.stat(follow_symlinks=False)
                        entries.append((f"ops/{name}", st.st_mtime_ns, st.st_size))
                    except OSError:
                        continue
    except OSError:
        pass

    git_dir, _common_dir = _resolve_git_dirs(root)
    if git_dir is not None:
        _stat_fp_entry("git/HEAD", git_dir / "HEAD", entries)
        _stat_fp_entry("git/index", git_dir / "index", entries)

    entries.sort()
    return tuple(entries)


def _count_active_worktrees_in_process(repo_root: Path) -> int:
    """Count active git worktrees via pure in-process ``os.scandir`` (0 subprocess spawns)."""
    git_dir, common_dir = _resolve_git_dirs(Path(repo_root))
    if git_dir is None:
        return 0
    count = 1
    wt_root = (common_dir or git_dir) / "worktrees"
    try:
        if wt_root.is_dir():
            with os.scandir(wt_root) as it:
                for de in it:
                    try:
                        if de.is_dir(follow_symlinks=False):
                            count += 1
                    except OSError:
                        continue
    except OSError:
        pass
    return count


def _count_active_worktrees(repo_root: Path) -> int:
    """Count active git worktrees for ``repo_root`` without spawning subprocesses."""
    return _count_active_worktrees_in_process(repo_root)


class DynamicResourceGovernor:
    """Live RAM, CPU, worktree, and HTTP 429/Retry-After spawn governor.

    Intentionally contains ZERO invented slot or worker count caps. Concurrency
    is governed solely by real host resource headroom and upstream 429 backoff.
    """

    def __init__(
        self,
        *,
        repo_root: str | Path | None = None,
        backoff_path: str | Path | None = None,
        min_ram_headroom_gb: float = 10.0,
        ram_per_lane_gb: float = 2.0,
        cpu_pause_threshold: float = 95.0,
        ram_probe: Callable[[], float] | None = None,
        cpu_probe: Callable[[], float] | None = None,
        worktree_probe: Callable[[], int] | None = None,
        clock: Callable[[], float] = _now_ts,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
        self.backoff_path = (
            Path(backoff_path)
            if backoff_path is not None
            else (self.repo_root / ".ops" / "autopilot" / "rate_limit_backoff.json")
        )
        self.min_ram_headroom_gb = float(min_ram_headroom_gb)
        self.ram_per_lane_gb = max(0.25, float(ram_per_lane_gb))
        self.cpu_pause_threshold = float(cpu_pause_threshold)
        self._ram_probe = ram_probe or _f("_get_free_ram_gb", _get_free_ram_gb)
        self._cpu_probe = cpu_probe or _f("_get_cpu_percent", _get_cpu_percent)
        wt_counter = _f("_count_active_worktrees", _count_active_worktrees)
        self._worktree_probe = worktree_probe or (lambda: wt_counter(self.repo_root))
        self._clock = clock

    def record_rate_limit(self, retry_after_sec: float, *, source: str = "http_429") -> dict[str, Any]:
        """Persist an active HTTP 429 Retry-After backoff window."""
        now = self._clock()
        until_ts = now + max(0.0, float(retry_after_sec))
        utc_iso = _f("_utc_iso", _utc_iso)
        write_atomic = _f("_write_json_atomic", _write_json_atomic)
        payload = {
            "retry_after_until": until_ts,
            "retry_after_sec": max(0.0, float(retry_after_sec)),
            "source": source,
            "recorded_at": utc_iso(now),
        }
        write_atomic(self.backoff_path, payload)
        return payload

    def get_retry_after_sec(self) -> float:
        """Return remaining seconds in any active 429 backoff window (0.0 if clear)."""
        read_json = _f("_read_json", _read_json)
        data = read_json(self.backoff_path, {})
        if not isinstance(data, dict):
            return 0.0
        now = self._clock()
        until = data.get("retry_after_until")
        if isinstance(until, (int, float)):
            return round(max(0.0, float(until) - now), 3)
        return 0.0

    def evaluate(self) -> dict[str, Any]:
        """Evaluate live host telemetry and return spawn recommendation."""
        free_ram_gb = round(float(self._ram_probe()), 3)
        cpu_percent = round(float(self._cpu_probe()), 2)
        active_worktrees = int(self._worktree_probe())
        retry_after_sec = self.get_retry_after_sec()

        if retry_after_sec > 0.0:
            can_spawn = False
            recommended_delta = 0
            reason = "rate_limit_backoff_active"
        elif free_ram_gb < self.min_ram_headroom_gb:
            can_spawn = False
            recommended_delta = -1 if free_ram_gb < (self.min_ram_headroom_gb * 0.5) else 0
            reason = "ram_below_headroom"
        elif cpu_percent >= self.cpu_pause_threshold:
            can_spawn = False
            recommended_delta = 0
            reason = "cpu_saturated"
        else:
            can_spawn = True
            headroom_surplus = max(0.0, free_ram_gb - self.min_ram_headroom_gb)
            recommended_delta = max(1, int(headroom_surplus // self.ram_per_lane_gb))
            reason = "headroom_available"

        return {
            "can_spawn": can_spawn,
            "recommended_delta": recommended_delta,
            "free_ram_gb": free_ram_gb,
            "min_ram_headroom_gb": self.min_ram_headroom_gb,
            "cpu_percent": cpu_percent,
            "active_worktrees": active_worktrees,
            "retry_after_sec": retry_after_sec,
            "reason": reason,
        }


def _has_active_worktree_subprocess(worktree_path: str | Path | None) -> bool:
    """Return True if a live build/test/git subprocess is running in ``worktree_path``."""
    ps = _f("psutil", psutil)
    active_names = _f("ACTIVE_SUBPROCESS_NAMES", ACTIVE_SUBPROCESS_NAMES)
    if not worktree_path or ps is None:
        return False
    norm_target = os.path.normcase(str(Path(worktree_path).resolve()))
    for proc in ps.process_iter(attrs=["name", "cwd", "cmdline"]):
        try:
            info = proc.info
            raw_name = (info.get("name") or "").lower()
            stem = raw_name[:-4] if raw_name.endswith(".exe") else raw_name
            if stem not in active_names:
                continue
            cwd = info.get("cwd") or ""
            if cwd and os.path.normcase(cwd).startswith(norm_target):
                return True
            cmdline = " ".join(info.get("cmdline") or [])
            if cmdline and norm_target in os.path.normcase(cmdline):
                return True
        except Exception:
            continue
    return False


def _jev_check_ambiguity(card: dict[str, Any], silence_age_sec: float) -> dict[str, Any]:
    """Optional hosted Jev semantic check for stalled lane ambiguity.

    Imports client/model exclusively from ``fractalpus.jev_adapter`` (SSOT).
    Falls back cleanly when ``JEV_API_KEY`` is absent.
    """
    if not os.environ.get("JEV_API_KEY"):
        return {"used_jev": False, "likely_stalled": True, "reason": "deterministic_no_jev_key"}
    try:
        from fractalpus import jev_adapter

        state = {
            "task": "heartbeat_stall_ambiguity",
            "cid": card.get("cid") or card.get("conversation_id"),
            "role": card.get("role"),
            "silence_age_sec": round(silence_age_sec, 1),
            "status": card.get("status"),
        }
        questions = [
            {
                "id": "likely_stalled",
                "type": "noul",
                "instructions": (
                    "Given a silent agent lane with no active child subprocess, "
                    "should the supervisor treat it as stalled and escalate?"
                ),
            }
        ]
        decision = jev_adapter.ask_pack(
            state,
            questions,
            model=jev_adapter.DEFAULT_MODEL,
            caller_scope="fractalpus.autopilot.heartbeat_supervisor",
            emit_receipt=True,
        )
        if getattr(decision, "status", None) == "ok":
            answers = getattr(decision, "answers", {}) or {}
            ans = answers.get("likely_stalled")
            verdict = True if ans is None else bool(ans)
            return {"used_jev": True, "likely_stalled": verdict, "reason": "jev_verified"}
    except Exception as exc:
        return {
            "used_jev": False,
            "likely_stalled": True,
            "reason": f"jev_fallback:{type(exc).__name__}",
        }
    return {"used_jev": False, "likely_stalled": True, "reason": "jev_fallback_non_ok"}
