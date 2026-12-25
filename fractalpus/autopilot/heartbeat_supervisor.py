"""Zero-stall autonomic Heartbeat Supervisor Daemon & Dynamic RAM/429 Governor.

Provides:
- ``DynamicResourceGovernor``: live host RAM/CPU/worktree + HTTP 429 ``Retry-After``
  gating with zero invented worker/slot caps.
- ``HeartbeatSupervisorDaemon``: 120s auto-nudge -> 240s scoped rescue sniper +
  archive state machine with live child-subprocess protection and optional
  hosted Jev semantic ambiguity check via ``fractalpus.jev_adapter``.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    import psutil  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - optional dependency
    psutil = None

ACTIVE_SUBPROCESS_NAMES: frozenset[str] = frozenset(
    {"pytest", "cargo", "gh", "git", "python", "python3", "node", "npm", "ruff"}
)
INACTIVE_CARD_STATUSES: frozenset[str] = frozenset(
    {"done", "retired", "archived", "completed", "closed"}
)


def _now_ts() -> float:
    return time.time()


def _utc_iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else _now_ts()))


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _append_jsonl(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")


def _get_free_ram_gb() -> float:
    """Return live available host RAM in GiB using psutil or OS stdlib fallback."""
    if psutil is not None:
        try:
            return round(psutil.virtual_memory().available / (1024**3), 3)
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
    if psutil is not None:
        try:
            return round(float(psutil.cpu_percent(interval=None)), 2)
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


def _count_active_worktrees(repo_root: Path) -> int:
    """Count active git worktrees for ``repo_root``."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return sum(1 for line in proc.stdout.splitlines() if line.startswith("worktree "))
    except Exception:
        pass
    return 0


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
        self._ram_probe = ram_probe or _get_free_ram_gb
        self._cpu_probe = cpu_probe or _get_cpu_percent
        self._worktree_probe = worktree_probe or (lambda: _count_active_worktrees(self.repo_root))
        self._clock = clock

    def record_rate_limit(self, retry_after_sec: float, *, source: str = "http_429") -> dict[str, Any]:
        """Persist an active HTTP 429 Retry-After backoff window."""
        now = self._clock()
        until_ts = now + max(0.0, float(retry_after_sec))
        payload = {
            "retry_after_until": until_ts,
            "retry_after_sec": max(0.0, float(retry_after_sec)),
            "source": source,
            "recorded_at": _utc_iso(now),
        }
        _write_json_atomic(self.backoff_path, payload)
        return payload

    def get_retry_after_sec(self) -> float:
        """Return remaining seconds in any active 429 backoff window (0.0 if clear)."""
        data = _read_json(self.backoff_path, {})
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
    if not worktree_path or psutil is None:
        return False
    norm_target = os.path.normcase(str(Path(worktree_path).resolve()))
    for proc in psutil.process_iter(attrs=["name", "cwd", "cmdline"]):
        try:
            info = proc.info
            raw_name = (info.get("name") or "").lower()
            stem = raw_name[:-4] if raw_name.endswith(".exe") else raw_name
            if stem not in ACTIVE_SUBPROCESS_NAMES:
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


@dataclass
class HeartbeatSupervisorDaemon:
    """Autonomic 120s-nudge / 240s-rescue+archive supervisor for active shift lanes."""

    repo_root: Path = field(default_factory=lambda: Path.cwd().resolve())
    shifts_dir: Path = field(default_factory=lambda: Path("D:/Fractalpus-ops/shifts"))
    brain_dir: Path = field(
        default_factory=lambda: Path.home() / ".gemini" / "antigravity" / "brain"
    )
    state_path: Path | None = None
    events_path: Path | None = None
    interval: int = 15
    nudge_sec: int = 120
    rescue_sec: int = 240
    dry_run: bool = False
    use_jev: bool = True
    governor: DynamicResourceGovernor | None = None
    subprocess_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
    active_process_checker: Callable[[str | Path | None], bool] | None = None
    clock: Callable[[], float] = _now_ts

    def __post_init__(self) -> None:
        self.repo_root = Path(self.repo_root).resolve()
        self.shifts_dir = Path(self.shifts_dir)
        self.brain_dir = Path(self.brain_dir)
        if self.state_path is None:
            self.state_path = self.repo_root / ".ops" / "autopilot" / "heartbeat_state.json"
        else:
            self.state_path = Path(self.state_path)
        if self.events_path is None:
            self.events_path = self.repo_root / ".ops" / "autopilot" / "heartbeat_events.jsonl"
        else:
            self.events_path = Path(self.events_path)
        if self.governor is None:
            self.governor = DynamicResourceGovernor(repo_root=self.repo_root, clock=self.clock)
        if self.subprocess_runner is None:
            self.subprocess_runner = self._default_run_cmd
        if self.active_process_checker is None:
            self.active_process_checker = _has_active_worktree_subprocess

    def _default_run_cmd(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def _iter_active_shift_cards(self) -> list[dict[str, Any]]:
        if not self.shifts_dir.is_dir():
            return []
        cards: list[dict[str, Any]] = []
        for path in sorted(self.shifts_dir.glob("*.json")):
            data = _read_json(path, None)
            if not isinstance(data, dict):
                continue
            status = str(data.get("status") or "").strip().lower()
            if status in INACTIVE_CARD_STATUSES:
                continue
            if data.get("retired") or data.get("archived") or data.get("done"):
                continue
            worktree = data.get("worktree") or data.get("worktree_path")
            if worktree and (Path(worktree) / "DONE.json").is_file():
                continue
            cid = str(data.get("cid") or data.get("conversation_id") or "").strip()
            if not cid:
                continue
            card = dict(data)
            card["_card_path"] = str(path)
            card["cid"] = cid
            cards.append(card)
        return cards

    def _transcript_silence_age(self, cid: str, card_path: Path) -> tuple[float, str]:
        candidates = [
            self.brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl",
            self.brain_dir / cid / "transcript.jsonl",
        ]
        now = self.clock()
        for cand in candidates:
            if cand.is_file():
                return max(0.0, now - cand.stat().st_mtime), str(cand)
        if card_path.is_file():
            return max(0.0, now - card_path.stat().st_mtime), str(card_path)
        return 0.0, ""

    def _emit(self, event: dict[str, Any]) -> None:
        record = {"ts": _utc_iso(self.clock()), **event}
        _append_jsonl(self.events_path, record)  # type: ignore[arg-type]

    def run_once(self) -> dict[str, Any]:
        """Execute one supervisor sweep across all active shift cards."""
        assert self.state_path is not None
        assert self.governor is not None
        assert self.subprocess_runner is not None
        assert self.active_process_checker is not None

        now = self.clock()
        state: dict[str, Any] = _read_json(self.state_path, {"lanes": {}})
        lanes: dict[str, Any] = state.setdefault("lanes", {})
        gov = self.governor.evaluate()
        cards = self._iter_active_shift_cards()
        actions: list[dict[str, Any]] = []

        for card in cards:
            cid = card["cid"]
            worktree = card.get("worktree") or card.get("worktree_path")
            issue = card.get("issue") or card.get("github_issue")
            age, source_path = self._transcript_silence_age(cid, Path(card["_card_path"]))
            lane_state = lanes.setdefault(cid, {})

            if age < self.nudge_sec:
                # Lane is healthy/active; clear prior nudge state if it resumed.
                if lane_state.get("nudged_at"):
                    lane_state.pop("nudged_at", None)
                continue

            if self.active_process_checker(worktree):
                event = {
                    "action": "skip_active_subprocess",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "worktree": worktree,
                }
                self._emit(event)
                actions.append(event)
                continue

            if not lane_state.get("nudged_at"):
                jev_info = (
                    _jev_check_ambiguity(card, age)
                    if self.use_jev
                    else {"used_jev": False, "likely_stalled": True, "reason": "jev_disabled"}
                )
                if not jev_info.get("likely_stalled", True):
                    event = {
                        "action": "skip_jev_not_stalled",
                        "cid": cid,
                        "silence_age_sec": round(age, 1),
                        "jev": jev_info,
                    }
                    self._emit(event)
                    actions.append(event)
                    continue

                nudge_msg = (
                    f"[HEARTBEAT-NUDGE] No transcript activity for {int(age)}s. "
                    "Please report progress or close out."
                )
                cmd = ["fractalpus", "bus", "send", "--cid", cid, "--message", nudge_msg]
                rc = 0
                if not self.dry_run:
                    proc = self.subprocess_runner(cmd)
                    rc = proc.returncode
                    lane_state["nudged_at"] = now
                    lane_state["nudge_count"] = int(lane_state.get("nudge_count", 0)) + 1
                event = {
                    "action": "nudge",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "dry_run": self.dry_run,
                    "returncode": rc,
                    "source": source_path,
                    "jev": jev_info,
                }
                self._emit(event)
                actions.append(event)
                continue

            if age >= self.rescue_sec and not lane_state.get("rescued_at"):
                if not gov["can_spawn"]:
                    event = {
                        "action": "defer_rescue_governor",
                        "cid": cid,
                        "silence_age_sec": round(age, 1),
                        "governor": gov,
                    }
                    self._emit(event)
                    actions.append(event)
                    continue

                rescue_prompt = (
                    f"[HEARTBEAT-RESCUE] Take over stalled lane {cid} "
                    f"(silent {int(age)}s) in existing worktree {worktree or 'N/A'}"
                    + (f" for issue #{issue}" if issue else "")
                    + ". Inspect git status/diff, finish remaining work, and close out."
                )
                rescue_cmd = [
                    "fractalpus",
                    "bus",
                    "launch-sniper",
                    "--prompt",
                    rescue_prompt,
                ]
                if worktree:
                    rescue_cmd.extend(["--worktree", str(worktree)])
                if issue:
                    rescue_cmd.extend(["--issue", str(issue)])
                retire_cmd = [
                    "fractalpus",
                    "bus",
                    "retire",
                    "--cid",
                    cid,
                    "--no-recursive",
                    "--archive",
                ]
                rescue_rc = 0
                retire_rc = 0
                if not self.dry_run:
                    rescue_rc = self.subprocess_runner(rescue_cmd).returncode
                    retire_rc = self.subprocess_runner(retire_cmd).returncode
                    lane_state["rescued_at"] = now
                event = {
                    "action": "rescue_and_retire",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "worktree": worktree,
                    "issue": issue,
                    "dry_run": self.dry_run,
                    "rescue_returncode": rescue_rc,
                    "retire_returncode": retire_rc,
                }
                self._emit(event)
                actions.append(event)

        if not self.dry_run:
            state["updated_at"] = _utc_iso(now)
            _write_json_atomic(self.state_path, state)

        return {
            "ok": True,
            "scanned_cards": len(cards),
            "actions": actions,
            "governor": gov,
            "dry_run": self.dry_run,
        }

    def run_daemon(self, *, max_iterations: int | None = None) -> list[dict[str, Any]]:
        """Run continuous supervisor loop until interrupted or ``max_iterations`` reached."""
        results: list[dict[str, Any]] = []
        iteration = 0
        while max_iterations is None or iteration < max_iterations:
            results.append(self.run_once())
            iteration += 1
            if max_iterations is not None and iteration >= max_iterations:
                break
            time.sleep(max(1, int(self.interval)))
        return results
