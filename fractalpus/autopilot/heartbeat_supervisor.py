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
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import psutil  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - optional dependency
    psutil = None

from fractalpus.bus.reap_orphans import (
    _worktree_has_recent_unpushed_work,
    card_issue,
    card_worktree,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

ACTIVE_SUBPROCESS_NAMES: frozenset[str] = frozenset(
    {
        "pytest",
        "cargo",
        "gh",
        "git",
        "python",
        "python3",
        "node",
        "npm",
        "ruff",
        "blood",
        "codex",
        "rustc",
        "cl",
        "link",
        "pwsh",
        "powershell",
        "cmd",
    }
)
INACTIVE_CARD_STATUSES: frozenset[str] = frozenset(
    {"done", "retired", "archived", "completed", "closed"}
)
RED_ROTATION_ALERT_COOLDOWN_SEC: float = 900.0
_SAFE_CID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_inbox_cid(cid: str) -> str:
    cleaned = _SAFE_CID_RE.sub("_", str(cid or ""))
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.strip("._-")
    return (cleaned[:128] or "unknown")


def _is_card_inactive(data: dict[str, Any]) -> bool:
    """Return True if a shift card represents a retired, archived, or completed lane."""
    status = str(data.get("status") or "").strip().lower()
    if status in INACTIVE_CARD_STATUSES:
        return True
    if bool(data.get("retired")) or bool(data.get("archived")) or bool(data.get("done")):
        return True
    if data.get("active") is False:
        return True
    if str(data.get("retired_utc") or "").strip():
        return True
    if str(data.get("title") or "").strip().startswith("[SHIFT-ENDED]"):
        return True
    return False


def _is_standing_by_or_cos(card: dict[str, Any]) -> bool:
    """Return True if a shift card is a standing-by/waiting coordinator, pinned L0/L1, or chief_of_staff."""
    role = str(card.get("role") or "").strip().lower()
    if role in {"chief_of_staff", "cos"}:
        return True
    for field_name in ("slot", "handle", "name", "title"):
        val = str(card.get(field_name) or "").strip().lower()
        if val and (
            val.startswith("@cos")
            or val.startswith("cos-")
            or "@cos-" in val
            or "chief_of_staff" in val
        ):
            return True
    level = str(card.get("level") or "").strip().upper()
    if level in {"L0", "L1"} and (card.get("pinned") is True or card.get("protected") is True):
        return True
    if bool(card.get("standing_by")):
        return True
    status = str(card.get("status") or "").strip().lower()
    if status in {
        "waiting_for_children",
        "waiting_on_active_child",
        "standing_by",
        "standby",
    }:
        return True
    return False


def _is_unknown_run_state(card: dict[str, Any]) -> bool:
    """Return True if the card explicitly records indeterminate UNKNOWN run_state."""
    raw = str(card.get("run_state") or "").strip().upper()
    raw = raw.replace("RUN_STATE_", "")
    return raw == "UNKNOWN"


def _query_live_conv_state(cid: str) -> str:
    """Return an unconfirmed state if ConversationService is unavailable."""
    try:
        from fractalpus.bus import resolve_org_bus

        ob = resolve_org_bus(None)
        get_state = getattr(ob, "get_conv_state", None)
        if callable(get_state):
            raw = str(get_state(cid) or "").strip().upper()
            return raw
    except Exception:
        pass
    return ""


def _is_parent_in_rotation_grace(
    parent_card: dict[str, Any] | None,
    *,
    now: float,
    grace_sec: float = 900.0,
) -> bool:
    """Return True if parent has successor_cid or retired_utc < grace_sec old."""
    if not isinstance(parent_card, dict):
        return False
    if str(
        parent_card.get("successor_cid")
        or parent_card.get("successor_conversation_id")
        or ""
    ).strip():
        return True
    for field_name in ("retired_utc", "retired_at", "archived_utc"):
        ep = _parse_ts_epoch(parent_card.get(field_name))
        if ep is not None:
            return (now - ep) < max(0.0, float(grace_sec))
    return False


_CONFIRMED_NON_RUNNING_STATES: frozenset[str] = frozenset({"IDLE", "ERROR", "ARCHIVED"})


def _reset_stall(lane_state: dict[str, Any]) -> None:
    """A replacement authorizes retirement only for one continuous stall."""
    for key in ("nudged_at", "rescue_dispatched_at", "rescued_at", "retired_at"):
        lane_state.pop(key, None)


def _worktree_has_recent_edits(worktree_path: str | Path | None, *, now: float, grace_sec: float = 3600.0) -> bool:
    """Protect recent edits and inconclusive Git probes identically in both reapers."""
    return _worktree_has_recent_unpushed_work(
        {"worktree": worktree_path}, now_ts=now, recent_minutes=grace_sec / 60
    )


_DONE_TS_FIELDS: tuple[str, ...] = (
    "completed_epoch",
    "done_epoch",
    "retired_epoch",
    "completed_at",
    "done_at",
    "retired_at",
    "completed_utc",
    "done_utc",
    "retired_utc",
)


def _parse_ts_epoch(val: Any) -> float | None:
    """Parse a Unix epoch (int/float/numeric str) or RFC3339/ISO-8601 string into epoch seconds."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if fval > 0.0 else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            fval = float(s)
            return fval if fval > 0.0 else None
        except ValueError:
            pass
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ep = dt.timestamp()
            return ep if ep > 0.0 else None
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _extract_explicit_child_done_ts(card: dict[str, Any], now: float) -> float:
    """Extract explicit child completion timestamp hints from a shift card."""
    best = 0.0
    ep = _parse_ts_epoch(card.get("latest_child_done_ts"))
    if ep is not None and ep > best:
        best = ep
    raw_age = card.get("child_done_age_sec")
    if (
        raw_age is not None
        and not isinstance(raw_age, bool)
        and isinstance(raw_age, (int, float))
    ):
        ts = now - max(0.0, float(raw_age))
        if ts > best:
            best = ts
    return best


def _latest_done_sentinel_ts(card: dict[str, Any]) -> float:
    paths = []
    if card.get("done_sentinel"):
        paths.append(Path(str(card["done_sentinel"])))
    for directory in (card.get("output_dir"), card_worktree(card)):
        if directory:
            paths.append(Path(str(directory)) / "DONE.json")
    best = 0.0
    for path in paths:
        try:
            if path.is_file():
                best = max(best, path.stat().st_mtime)
        except OSError:
            continue
    return best


def _extract_card_done_ts(card: dict[str, Any], now: float) -> float:
    """Extract the completion timestamp of an inactive/done shift card or manifest entry."""
    best = max(_extract_explicit_child_done_ts(card, now), _latest_done_sentinel_ts(card))
    for field_name in _DONE_TS_FIELDS:
        ep = _parse_ts_epoch(card.get(field_name))
        if ep is not None and ep > best:
            best = ep

    if best <= 0.0:
        ep = _parse_ts_epoch(card.get("last_activity_epoch"))
        if ep is not None and ep > 0.0:
            best = ep

    if best <= 0.0:
        raw_silence = card.get("silence_age_sec")
        if (
            raw_silence is not None
            and not isinstance(raw_silence, bool)
            and isinstance(raw_silence, (int, float))
        ):
            ts = now - max(0.0, float(raw_silence))
            if ts > 0.0:
                best = ts

    if best <= 0.0:
        raw_cp = card.get("_card_path")
        if raw_cp:
            cp = Path(str(raw_cp))
            try:
                if cp.is_file():
                    mt = cp.stat().st_mtime
                    if mt > 0.0:
                        best = mt
            except OSError:
                pass

    return best


def _format_done_ts(ts: float) -> int | float:
    """Format a completion epoch cleanly for JSON receipts."""
    if ts <= 0.0:
        return 0
    if ts == int(ts):
        return int(ts)
    return round(ts, 3)


def resolve_default_shifts_dir(repo_dir: Path | str) -> Path:
    """Resolve default shifts_dir from Fractalpus config, falling back to repo/sibling heuristics.

    Precedence:
    1. ``paths.shifts_dir`` from ``load_config(repo_dir)`` (if non-empty).
    2. ``<paths.ops_runtime_dir>/shifts`` from ``load_config(repo_dir)`` (if non-empty).
    3. Populated ``<repo_dir>/.ops/shifts`` (directory exists and contains ``*.json``).
    4. Sibling ``<repo_dir.parent>/<repo_dir.name>-ops/shifts`` (if directory exists).
    5. ``<repo_dir>/.ops/shifts``.
    """
    repo_path = Path(repo_dir).expanduser().resolve()
    cfg: dict[str, Any] = {}
    try:
        from fractalpus.config_loader import load_config as _load_config

        loaded = _load_config(repo_path)
        if isinstance(loaded, dict):
            cfg = loaded
    except Exception:
        try:
            from scripts.config_loader import load_config as _load_config

            loaded = _load_config(repo_path)
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            cfg = {}

    paths_cfg = cfg.get("paths")
    if isinstance(paths_cfg, dict):
        raw_shifts = paths_cfg.get("shifts_dir")
        if isinstance(raw_shifts, str) and raw_shifts.strip():
            p = Path(raw_shifts.strip()).expanduser()
            return p if p.is_absolute() else (repo_path / p).resolve()
        raw_ops = paths_cfg.get("ops_runtime_dir")
        if isinstance(raw_ops, str) and raw_ops.strip():
            p = Path(raw_ops.strip()).expanduser()
            base = p if p.is_absolute() else (repo_path / p).resolve()
            return base / "shifts"

    repo_shifts = repo_path / ".ops" / "shifts"
    if repo_shifts.is_dir() and any(repo_shifts.glob("*.json")):
        return repo_shifts
    ext_shifts = repo_path.parent / f"{repo_path.name}-ops" / "shifts"
    if ext_shifts.is_dir():
        return ext_shifts
    return repo_shifts
IDLE_STATE_VALUES: frozenset[str] = frozenset({"IDLE", "RUN_STATE_IDLE"})
CANCELLATION_MARKERS: tuple[tuple[str, str], ...] = (
    ("PLANNER_RESPONSE: CANCELED", "planner_response_canceled"),
    ("Step was canceled", "step_was_canceled"),
)


def detect_transcript_cancellation(
    transcript_path: Path | str | None,
    *,
    tail_bytes: int = 32768,
) -> dict[str, Any]:
    """Read the tail of a lane's ``transcript.jsonl`` and detect current cancellation or silent IDLE.

    Inspects non-empty lines from the tail backwards so historical cancellation
    markers superseded by later conversation turns do NOT falsely report the
    lane as currently canceled. Distinguishes terminal ``PLANNER_RESPONSE: CANCELED``
    (``terminal_planner_canceled=True``) from ``Step was canceled``.
    """
    result: dict[str, Any] = {
        "canceled": False,
        "terminal_planner_canceled": False,
        "idle_silent": False,
        "reason": "none",
        "marker": None,
        "source": None,
    }
    if not transcript_path:
        return result
    path = Path(transcript_path)
    if not path.is_file():
        return result
    result["source"] = str(path)
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
            raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
    except Exception:
        return result

    non_empty_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not non_empty_lines:
        return result

    saw_trailing_idle = False
    for line in reversed(non_empty_lines):
        if line in IDLE_STATE_VALUES:
            saw_trailing_idle = True
            continue
        try:
            frame = json.loads(line)
        except ValueError:
            break
        if not isinstance(frame, dict):
            break
        # A turn quoting an error (even one also tagged IDLE) supersedes it.
        event = str(frame.get("event") or frame.get("type") or "").strip().upper()
        role = str(frame.get("role") or "").strip().upper()
        if event in {"TURN", "USER", "ASSISTANT"} or role in {"USER", "ASSISTANT"}:
            break
        status = str(frame.get("status") or "").strip().upper()
        if event == "PLANNER_RESPONSE" and status in {"CANCELED", "CANCELLED"}:
            result.update(
                canceled=True,
                terminal_planner_canceled=True,
                reason="planner_response_canceled",
                marker="PLANNER_RESPONSE: CANCELED",
            )
            return result
        if event in {"ERR", "ERROR", "CANCELED", "CANCELLED"}:
            messages = [
                str(frame.get(key) or "").strip()
                for key in ("detail", "msg", "message", "text", "error")
            ]
            for marker, reason in CANCELLATION_MARKERS:
                if any(msg == marker or msg.startswith(marker + " by ") for msg in messages):
                    result.update(
                        canceled=True,
                        terminal_planner_canceled=reason == "planner_response_canceled",
                        reason=reason,
                        marker=marker,
                    )
                    return result
            break
        run_state = str(frame.get("run_state") or frame.get("runState") or status).strip().upper()
        if run_state in IDLE_STATE_VALUES and event in {"", "STATE", "STATUS", "RUN_STATE"}:
            saw_trailing_idle = True
            continue
        # Any normal turn/tool/output line supersedes earlier cancellation markers.
        break

    if saw_trailing_idle:
        result["idle_silent"] = True
        result["reason"] = "silent_idle"
        result["marker"] = "IDLE"
        return result
    return result


def _inspect_lane_transcript(
    card: dict[str, Any],
    transcript_path: Path | str | None = None,
    *,
    tail_bytes: int = 32768,
) -> dict[str, Any]:
    """Combine transcript tail cancellation detection with shift-card IDLE state."""
    signal = detect_transcript_cancellation(transcript_path, tail_bytes=tail_bytes)
    if signal["canceled"] or signal["idle_silent"]:
        return signal
    for key in ("run_state", "status"):
        val = card.get(key)
        if isinstance(val, str) and val.strip().upper() in IDLE_STATE_VALUES:
            signal["idle_silent"] = True
            signal["reason"] = "silent_idle"
            signal["marker"] = "IDLE"
            return signal
    return signal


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
            **windows_silent_subprocess_kwargs(),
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
    shifts_dir: Path | str | None = None
    brain_dir: Path = field(
        default_factory=lambda: Path.home() / ".gemini" / "antigravity" / "brain"
    )
    state_path: Path | None = None
    events_path: Path | None = None
    interval: int = 15
    nudge_sec: int = 120
    rescue_sec: int = 240
    max_watch_age_sec: float = 3600.0
    dry_run: bool = False
    use_jev: bool = True
    governor: DynamicResourceGovernor | None = None
    subprocess_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
    active_process_checker: Callable[[str | Path | None], bool] | None = None
    live_state_checker: Callable[[str], str] | None = None
    parent_push_dispatcher: Callable[[str, dict[str, Any]], Any] | None = None
    clock: Callable[[], float] = _now_ts

    def __post_init__(self) -> None:
        self.repo_root = Path(self.repo_root).expanduser().resolve()
        if self.shifts_dir is None:
            self.shifts_dir = resolve_default_shifts_dir(self.repo_root)
        else:
            self.shifts_dir = Path(self.shifts_dir).expanduser()
        self.brain_dir = Path(self.brain_dir).expanduser()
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
        custom_runner = self.subprocess_runner is not None
        if self.subprocess_runner is None:
            self.subprocess_runner = self._default_run_cmd
        if self.active_process_checker is None:
            self.active_process_checker = _has_active_worktree_subprocess
        if self.live_state_checker is None:
            self.live_state_checker = (
                (lambda _cid: "") if custom_runner else _query_live_conv_state
            )

    def _live_state(self, cid: str) -> str:
        try:
            raw = self.live_state_checker(cid) if self.live_state_checker else None
            return str(raw or "").strip().upper().removeprefix("RUN_STATE_")
        except Exception:
            return ""

    def _recheck_stall(
        self,
        card: dict[str, Any],
        age: float,
        lane_state: dict[str, Any],
        *,
        require_cancellation: bool = False,
    ) -> tuple[str, str]:
        """Re-read both CS and local evidence after slow Git/launch operations."""
        cid = card["cid"]
        live = self._live_state(cid)
        if live == "RUNNING":
            _reset_stall(lane_state)
            return "skip_live_running", live
        path = Path(card["_card_path"])
        current = _read_json(path, None)
        if not isinstance(current, dict):
            return "skip_unknown_run_state", live
        try:
            current_age, _ = self._transcript_silence_age(cid, path, current)
        except OSError:
            return "skip_unknown_run_state", live
        worktree = card_worktree(current)
        if (
            current_age < age
            or (current.get("cid") or current.get("conversation_id")) != cid
            or (
                current.get("run_state") != card.get("run_state")
                and str(current.get("run_state")).upper() in {"RUNNING", "RUN_STATE_RUNNING"}
            )
            or self._is_entry_completed_or_inactive(current)
            or _is_standing_by_or_cos(current)
            or worktree != card_worktree(card)
            or card_issue(current) != card_issue(card)
            or (self.active_process_checker and self.active_process_checker(worktree))
            or (
                require_cancellation
                and not detect_transcript_cancellation(
                    self._resolve_transcript_path(cid, current)
                )["terminal_planner_canceled"]
            )
        ):
            _reset_stall(lane_state)
            return "skip_fresh_activity", live
        if live not in _CONFIRMED_NON_RUNNING_STATES or _is_unknown_run_state(current):
            return "skip_unknown_run_state", live
        return "", live

    def _collect_rescue_sniper_files(
        self,
        card: dict[str, Any],
        worktree: str | Path | None,
    ) -> list[str]:
        """Collect 1..20 valid repo-relative POSIX paths for `launch-sniper --sniper-file`."""
        candidates: list[str] = []
        for key in ("sniper_files", "owned_globs"):
            raw = card.get(key)
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, str):
                        candidates.append(item)
        if not candidates and worktree:
            wt = Path(str(worktree))
            if wt.is_dir() and (wt / ".git").exists():
                try:
                    proc = subprocess.run(
                        ["git", "-C", str(wt), "--no-optional-locks", "status", "--porcelain", "-z"],
                        **windows_silent_subprocess_kwargs(),
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    proc.check_returncode()
                    if proc.stdout:
                        entries = proc.stdout.split("\0")
                        idx = 0
                        while idx < len(entries):
                            entry = entries[idx]
                            idx += 1
                            if len(entry) < 4:
                                continue
                            status_code = entry[:2]
                            rel = entry[3:]
                            if "R" in status_code or "C" in status_code:
                                # In porcelain -z, rename/copy has an extra NUL-separated path
                                if idx < len(entries):
                                    idx += 1
                            if rel:
                                candidates.append(rel)
                except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
                    raise OSError("Could not inspect rescue worktree") from exc

        cleaned: list[str] = []
        seen: set[str] = set()
        for raw_path in candidates:
            norm = raw_path.strip().replace("\\", "/")
            if not norm or norm.startswith("/") or ".." in Path(norm).parts:
                continue
            if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
                continue
            # Strip trailing slash for directory entries
            norm = norm.rstrip("/")
            if not norm or norm.lower() in seen:
                continue
            seen.add(norm.lower())
            cleaned.append(norm)
            if len(cleaned) >= 20:
                break
        return cleaned or ["README.md"]

    def _build_rescue_sniper_cmd(
        self,
        *,
        cid: str,
        card: dict[str, Any],
        worktree: str | Path,
        issue: Any,
        age: float,
    ) -> tuple[list[str], Path]:
        """Build a parser-valid `fractalpus bus launch-sniper` command and persist its brief."""
        safe_cid = _safe_inbox_cid(cid)
        brief_path = self.repo_root / ".ops" / "autopilot" / "rescue_briefs" / f"rescue_{safe_cid}.md"
        rescue_prompt = (
            f"[HEARTBEAT-RESCUE] Take over stalled lane {cid} "
            f"(silent {int(age)}s) in existing worktree {worktree}"
            + (f" for issue #{issue}" if issue else "")
            + ". Inspect git status/diff, finish remaining work, and close out.\n"
        )
        if not self.dry_run:
            brief_path.parent.mkdir(parents=True, exist_ok=True)
            brief_path.write_text(rescue_prompt, encoding="utf-8")

        sniper_files = self._collect_rescue_sniper_files(card, worktree)
        rescue_cmd = [
            "fractalpus",
            "bus",
            "launch-sniper",
            "--slot",
            f"rescue-{safe_cid[:32]}",
            "--title",
            f"[HEARTBEAT-RESCUE] {cid}",
            "--brief-file",
            str(brief_path),
            "--repo-root",
            str(worktree),
        ]
        for sf in sniper_files:
            rescue_cmd.extend(["--sniper-file", sf])
        epic = str(card.get("epic") or card.get("epic_issue") or "").strip()
        if issue:
            if epic:
                rescue_cmd.extend(["--epic", epic, "--issue", str(issue)])
            else:
                rescue_cmd.extend(["--standalone-issue", str(issue)])
        else:
            rescue_cmd.append("--no-gh-issue")
        parent_cid_for_rescue = str(
            card.get("parent_cid") or card.get("parent_conversation_id") or ""
        ).strip()
        if parent_cid_for_rescue:
            rescue_cmd.extend(["--parent-cid", parent_cid_for_rescue])
        return rescue_cmd, brief_path

    def _default_run_cmd(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            **windows_silent_subprocess_kwargs(),
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def _iter_active_shift_cards(self) -> list[dict[str, Any]]:
        if not self.shifts_dir.is_dir():
            return []
        loaded: list[tuple[Path, dict[str, Any], str]] = []
        cards_by_cid: dict[str, dict[str, Any]] = {}
        for path in sorted(self.shifts_dir.glob("*.json")):
            data = _read_json(path, None)
            if not isinstance(data, dict):
                continue
            cid = str(data.get("cid") or data.get("conversation_id") or "").strip()
            if cid:
                cards_by_cid[cid] = data
            loaded.append((path, data, cid))

        cards: list[dict[str, Any]] = []
        for path, data, cid in loaded:
            if not cid:
                continue
            if self._is_entry_completed_or_inactive(data):
                continue
            if str(data.get("level") or "").strip().upper() == "L0":
                continue
            parent_cid = str(
                data.get("parent_cid") or data.get("parent_conversation_id") or ""
            ).strip()
            if parent_cid and parent_cid in cards_by_cid and _is_card_inactive(cards_by_cid[parent_cid]):
                continue
            card = dict(data)
            card["_card_path"] = str(path)
            card["cid"] = cid
            cards.append(card)
        return cards

    def _resolve_transcript_path(self, cid: str, card: dict[str, Any] | None = None) -> Path | None:
        candidates: list[Path] = []
        if card:
            for key in ("transcript_path", "transcript"):
                raw = card.get(key)
                if raw:
                    candidates.append(Path(str(raw)))
        candidates.extend(
            [
                self.shifts_dir / cid / "transcript.jsonl",
                self.brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl",
                self.brain_dir / cid / "transcript.jsonl",
            ]
        )
        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    def _load_all_shift_cards_by_cid(self) -> dict[str, dict[str, Any]]:
        """Load all valid JSON dict shift cards (active + inactive) keyed by cid."""
        if not self.shifts_dir.is_dir():
            return {}
        all_cards: dict[str, dict[str, Any]] = {}
        for path in sorted(self.shifts_dir.glob("*.json")):
            data = _read_json(path, None)
            if not isinstance(data, dict):
                continue
            cid = str(data.get("cid") or data.get("conversation_id") or "").strip()
            if not cid:
                continue
            card = dict(data)
            card["_card_path"] = str(path)
            card["cid"] = cid
            all_cards[cid] = card
        return all_cards

    def _latest_auxiliary_activity_mtime(
        self,
        cid: str,
        card: dict[str, Any] | None = None,
    ) -> float:
        """Check latest mtime across steps/, .ops/astra_runs/, and worktree .git/index."""
        best = 0.0
        # 1. Conversation steps/ directory
        for steps_dir in (
            self.brain_dir / cid / ".system_generated" / "steps",
            self.brain_dir / cid / "steps",
            self.shifts_dir / cid / "steps",
        ):
            try:
                if steps_dir.is_dir():
                    best = max(best, steps_dir.stat().st_mtime)
                    for child in steps_dir.iterdir():
                        try:
                            best = max(best, child.stat().st_mtime)
                        except OSError:
                            continue
            except OSError:
                continue

        # 2. .ops/astra_runs/ matching this cid or recent run logs
        astra_dir = self.repo_root / ".ops" / "astra_runs"
        try:
            if astra_dir.is_dir():
                for child in astra_dir.iterdir():
                    if cid in child.name:
                        try:
                            best = max(best, child.stat().st_mtime)
                        except OSError:
                            continue
        except OSError:
            pass

        # 3. Worktree .git/index (handles both normal .git/ dir and linked worktree .git file)
        raw_wt = card_worktree(card or {})
        if raw_wt:
            wt = Path(str(raw_wt))
            git_entry = wt / ".git"
            try:
                if git_entry.is_dir():
                    idx_path = git_entry / "index"
                    if idx_path.is_file():
                        best = max(best, idx_path.stat().st_mtime)
                elif git_entry.is_file():
                    raw_txt = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                    if raw_txt.lower().startswith("gitdir:"):
                        gd_raw = raw_txt.split(":", 1)[1].strip()
                        gd_path = Path(gd_raw)
                        if not gd_path.is_absolute():
                            gd_path = (wt / gd_path).resolve()
                        idx_path = gd_path / "index"
                        if idx_path.is_file():
                            best = max(best, idx_path.stat().st_mtime)
            except OSError:
                pass
        return best

    def _transcript_silence_age(
        self,
        cid: str,
        card_path: Path,
        card: dict[str, Any] | None = None,
    ) -> tuple[float, str]:
        now = self.clock()
        aux_mtime = self._latest_auxiliary_activity_mtime(cid, card)
        transcript_path = self._resolve_transcript_path(cid, card)
        # Fresh activity on any channel supersedes a stale transcript.
        card_activity = _parse_ts_epoch((card or {}).get("last_activity_epoch"))
        latest = max(aux_mtime, card_activity or 0.0)
        if transcript_path:
            latest = max(latest, transcript_path.stat().st_mtime)
        source = str(transcript_path or card_path)
        if card is not None:
            raw_silence = card.get("silence_age_sec")
            if (
                raw_silence is not None
                and not isinstance(raw_silence, bool)
                and isinstance(raw_silence, (int, float))
            ):
                base_age = max(0.0, float(raw_silence))
                if latest > 0.0:
                    return min(base_age, max(0.0, now - latest)), source
                return base_age, source
        if transcript_path or card_activity:
            return max(0.0, now - latest), source
        if card_path.is_file():
            latest = max(card_path.stat().st_mtime, aux_mtime)
            return max(0.0, now - latest), str(card_path)
        if aux_mtime > 0.0:
            return max(0.0, now - aux_mtime), ""
        return 0.0, ""

    def _emit(self, event: dict[str, Any]) -> None:
        record = {"ts": _utc_iso(self.clock()), **event}
        _append_jsonl(self.events_path, record)  # type: ignore[arg-type]

    def _resolve_manifest_path(self, raw_path: str | Path, card: dict[str, Any]) -> Path | None:
        p = Path(str(raw_path)).expanduser()
        if p.is_absolute():
            return p if p.is_file() else None
        card_path_raw = card.get("_card_path")
        candidates: list[Path] = []
        if card_path_raw:
            candidates.append((Path(str(card_path_raw)).parent / p).resolve())
        candidates.append((self.repo_root / p).resolve())
        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    def _normalize_manifest_entries(self, raw: Any) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            extracted: list[Any] | None = None
            for key in ("children", "child_cids", "launched_children", "lanes", "entries"):
                val = raw.get(key)
                if isinstance(val, list):
                    extracted = val
                    break
            if extracted is not None:
                items = extracted
            else:
                items = []
                for k, v in raw.items():
                    if isinstance(v, dict):
                        entry = dict(v)
                        entry.setdefault("cid", str(k))
                        items.append(entry)
        else:
            return entries

        for item in items:
            if isinstance(item, str):
                cid = item.strip()
                if cid:
                    entries.append({"cid": cid})
            elif isinstance(item, dict):
                cid = str(item.get("cid") or item.get("conversation_id") or "").strip()
                if cid:
                    entry = dict(item)
                    entry["cid"] = cid
                    entries.append(entry)
        return entries

    def _extract_manifest_children(self, card: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract child entries from manifest files and inline child fields (fail-open)."""
        entries: list[dict[str, Any]] = []
        for key in ("child_manifest", "child_manifest_path", "manifest_path"):
            raw = card.get(key)
            if isinstance(raw, (str, Path)) and str(raw).strip():
                resolved = self._resolve_manifest_path(raw, card)
                if resolved is not None:
                    data = _read_json(resolved, None)
                    if data is not None:
                        entries.extend(self._normalize_manifest_entries(data))
            elif isinstance(raw, (list, dict)):
                entries.extend(self._normalize_manifest_entries(raw))

        for key in ("children", "child_cids", "launched_children"):
            raw = card.get(key)
            if raw is not None:
                entries.extend(self._normalize_manifest_entries(raw))
        return entries

    def _is_entry_completed_or_inactive(self, entry: dict[str, Any]) -> bool:
        return _is_card_inactive(entry) or _latest_done_sentinel_ts(entry) > 0

    def _resolve_shift_budgets_for_level(self, level: str) -> dict[str, float]:
        defaults: dict[str, float] = {
            "yellow_steps": 160.0,
            "red_steps": 280.0,
            "yellow_turns": 150.0,
            "red_turns": 240.0,
            "yellow_context_pct": 0.65,
            "red_context_pct": 0.85,
            "context_window_tokens": 1_000_000.0,
            "yellow_transcript_mb": 4.0,
            "red_transcript_mb": 10.0,
            "pcp_rotation_compactions": 2.0,
            "red_compactions": 4.0,
        }
        try:
            from fractalpus.config_loader import resolve_shift_budgets

            loaded = resolve_shift_budgets(self.repo_root, level=level)
            if isinstance(loaded, dict):
                defaults.update({k: float(v) for k, v in loaded.items() if isinstance(v, (int, float))})
                return defaults
        except Exception:
            pass
        try:
            from scripts.config_loader import resolve_shift_budgets

            loaded = resolve_shift_budgets(self.repo_root, level=level)
            if isinstance(loaded, dict):
                defaults.update({k: float(v) for k, v in loaded.items() if isinstance(v, (int, float))})
        except Exception:
            pass
        return defaults

    def _read_persisted_shift_state(self, cid: str, card: dict[str, Any]) -> dict[str, Any]:
        candidates: list[Path] = []
        for key in ("artifact_dir", "artifactDirectoryPath"):
            raw = card.get(key)
            if isinstance(raw, str) and raw.strip():
                candidates.append(Path(raw.strip()) / "scratch" / ".fractalpus_shift_state.json")
        candidates.append(self.brain_dir / cid / "scratch" / ".fractalpus_shift_state.json")
        candidates.append(Path(tempfile.gettempdir()) / f"fractalpus_shift_state_{_safe_inbox_cid(cid)}.json")
        for cand in candidates:
            data = _read_json(cand, None)
            if isinstance(data, dict):
                entry = data.get(cid)
                if isinstance(entry, dict):
                    return entry
        return {}

    def _evaluate_card_red_zone(
        self,
        cid: str,
        card: dict[str, Any],
    ) -> tuple[str, list[str]]:
        """Evaluate whether an active L0/L1 shift card is in RED staleness (pure stdlib)."""
        for zkey in ("watchdog_zone", "staleness_zone", "zone"):
            raw_z = str(card.get(zkey) or "").strip().upper()
            if raw_z == "RED":
                return "RED", [f"{zkey}=RED"]

        lvl = str(card.get("level") or "").strip().upper() or "L1"
        thresholds = self._resolve_shift_budgets_for_level(lvl)
        persisted = self._read_persisted_shift_state(cid, card)

        red_reasons: list[str] = []
        if str(persisted.get("level") or "").strip().lower() == "red" or str(
            persisted.get("last_zone") or ""
        ).strip().lower() == "red":
            prev_reasons = persisted.get("last_reasons")
            if isinstance(prev_reasons, list) and prev_reasons:
                red_reasons.extend(str(r) for r in prev_reasons if str(r).strip())
            else:
                red_reasons.append("persisted_state=red")

        def _nonneg_int(val: Any) -> int:
            if isinstance(val, bool):
                return 0
            if isinstance(val, (int, float)):
                return max(0, int(val))
            return 0

        eff_steps = max(
            _nonneg_int(card.get("steps") or card.get("initialNumSteps") or card.get("step_count")),
            _nonneg_int(persisted.get("max_steps")),
        )
        compactions = max(
            _nonneg_int(card.get("compactions")),
            _nonneg_int(persisted.get("compactions")),
        )
        has_transcript = False
        real_turns = _nonneg_int(card.get("turns") or card.get("real_turns"))
        latest_token_total: float | None = None
        total_text_bytes = 0
        size_mb = 0.0

        tr_path = self._resolve_transcript_path(cid, card)
        if tr_path is not None and tr_path.is_file():
            try:
                st = tr_path.stat()
                has_transcript = True
                size_mb = st.st_size / (1024.0 * 1024.0)
                red_tr_mb = float(thresholds.get("red_transcript_mb", 10.0))
                if size_mb >= red_tr_mb:
                    red_reasons.append(f"transcript={size_mb:.1f}MB >= {red_tr_mb:.1f}MB")
                else:
                    planner_responses = 0
                    user_inputs = 0
                    tr_compactions = 0
                    with tr_path.open("rb") as fh:
                        for raw_bytes in fh:
                            total_text_bytes += len(raw_bytes)
                            line = raw_bytes.decode("utf-8", errors="replace").strip()
                            if not line:
                                continue
                            try:
                                rec = json.loads(line)
                            except Exception:
                                continue
                            if not isinstance(rec, dict):
                                continue
                            src = rec.get("source")
                            rtype = rec.get("type")
                            role = rec.get("role")
                            if src == "SYSTEM" and rtype == "CHECKPOINT" and rec.get("status") == "DONE":
                                tr_compactions += 1
                            elif (src == "MODEL" and rtype == "PLANNER_RESPONSE") or role == "assistant":
                                planner_responses += 1
                                in_tok = rec.get("input_tokens")
                                cache_tok = rec.get("cache_read_tokens")
                                out_tok = rec.get("output_tokens")
                                if any(isinstance(v, (int, float)) for v in (in_tok, cache_tok, out_tok)):
                                    latest_token_total = sum(
                                        float(v) for v in (in_tok, cache_tok, out_tok) if isinstance(v, (int, float))
                                    )
                            elif (src in ("USER", "USER_EXPLICIT") and rtype == "USER_INPUT") or role == "user":
                                user_inputs += 1
                    tr_turns = planner_responses if planner_responses > 0 else user_inputs
                    real_turns = max(real_turns, tr_turns)
                    compactions = max(compactions, tr_compactions)
            except OSError:
                pass

        red_turns = float(thresholds.get("red_turns", 240.0))
        if real_turns >= red_turns:
            red_reasons.append(f"turns={real_turns} >= {int(red_turns)}")

        if has_transcript:
            ctx_window = float(thresholds.get("context_window_tokens", 1_000_000.0))
            approx_tokens = latest_token_total if latest_token_total is not None else (total_text_bytes / 4.0)
            ctx_pct = (approx_tokens / ctx_window) if ctx_window > 0 else 0.0
            red_ctx = float(thresholds.get("red_context_pct", 0.85))
            if ctx_pct >= red_ctx:
                red_reasons.append(f"context={ctx_pct * 100:.0f}% >= {red_ctx * 100:.0f}%")

        eff_red_steps = max(float(thresholds.get("red_steps", 280.0)), 400.0) if has_transcript else float(thresholds.get("red_steps", 280.0))
        if eff_steps >= eff_red_steps:
            red_reasons.append(f"steps={eff_steps} >= {int(eff_red_steps)}")

        red_compactions = float(thresholds.get("red_compactions", 4.0))
        if compactions >= red_compactions:
            red_reasons.append(f"compactions={compactions} >= {int(red_compactions)}")

        if red_reasons:
            deduped = list(dict.fromkeys(red_reasons))
            return "RED", deduped
        return "GREEN", []

    def _deliver_urgent_handoff_alert(
        self,
        recipient_cid: str,
        alert_payload: dict[str, Any],
        *,
        sender_cid: str,
        now: float,
    ) -> str:
        """Deliver an URGENT HANDOFF envelope to `recipient_cid`'s durable bus inbox."""
        msg_text = (
            f"[RED-ZONE ROTATION ALERT] Shift {alert_payload['cid']} ({alert_payload['level']}) "
            f"is in RED ({', '.join(alert_payload['reasons'])}). "
            "Invoke /shift-handoff and rotate cleanly to Shift N+1."
        )
        ops_dir = self.repo_root / ".ops"
        # 'now' is the persisted start of this recipient's attempt, including retries.
        env_id = f"red-rot-{_safe_inbox_cid(sender_cid)}-{_safe_inbox_cid(recipient_cid)}-{now}"
        message = {
            "to": recipient_cid,
            "kind": "HANDOFF",
            "priority": "URGENT",
            "message": msg_text,
            "payload": alert_payload,
            "sender_cid": sender_cid,
            "sender_role": "heartbeat_supervisor",
            "idempotency_key": env_id,
        }
        try:
            from fractalpus.comms.router import send_comms_message

            res = send_comms_message(
                **message,
                ops_dir=ops_dir,
                shifts_dirs=[self.shifts_dir] if self.shifts_dir is not None else None,
            )
            if res.get("pushed_count", 0) or res.get("spooled_count", 0):
                return "comms_v2"
        except Exception:
            pass

        # A router failure can occur *after* spooling. The shared JSONL writer
        # checks both queued and acknowledged keys under the inbox lock.
        from fractalpus.comms.directory import spool_to_inbox
        from fractalpus.comms.envelope import make_envelope

        spool_to_inbox(recipient_cid, make_envelope(**message), ops_dir=ops_dir)
        return "inbox_jsonl_fallback"

    def _check_red_zone_shift_rotations(
        self,
        all_cards_by_cid: dict[str, dict[str, Any]],
        state: dict[str, Any],
        now: float,
    ) -> list[dict[str, Any]]:
        """Proactively alert active L0/L1 shifts in RED zone (rate-limited 1 per 15 min per CID)."""
        emitted: list[dict[str, Any]] = []
        assert self.state_path is not None
        lanes = state["lanes"]
        for cid, card in sorted(all_cards_by_cid.items()):
            lvl = str(card.get("level") or "").strip().upper()
            if lvl not in ("L0", "L1"):
                continue
            if self._is_entry_completed_or_inactive(card):
                continue
            zone, reasons = self._evaluate_card_red_zone(cid, card)
            if zone != "RED":
                continue
            lane_state = lanes.setdefault(cid, {})
            parent_cid = str(
                card.get("parent_cid") or card.get("parent_conversation_id") or ""
            ).strip()
            recipients: list[str] = [cid]
            if lvl == "L1" and parent_cid and parent_cid != cid:
                recipients.append(parent_cid)

            if "red_rotation_delivered_at" not in lane_state:
                # Legacy timestamps were written only after all recipients succeeded.
                legacy = lane_state.pop("red_rotation_alert_at", None)
                lane_state["red_rotation_delivered_at"] = (
                    dict.fromkeys(recipients, legacy) if isinstance(legacy, (int, float)) else {}
                )
            delivered = lane_state["red_rotation_delivered_at"]
            pending = lane_state.setdefault("red_rotation_pending_since", {})
            recipients = [
                rec for rec in recipients
                if rec not in delivered or now - delivered[rec] >= RED_ROTATION_ALERT_COOLDOWN_SEC
            ]
            if not recipients:
                continue

            alert_payload: dict[str, Any] = {
                "event": "red_zone_rotation_alert",
                "cid": cid,
                "level": lvl,
                "watchdog_zone": "RED",
                "reasons": reasons,
                "recommended_action": "invoke /shift-handoff and rotate to Shift N+1",
            }
            transports: dict[str, str] = {}
            errors: dict[str, str] = {}
            if not self.dry_run:
                for rec_cid in recipients:
                    pending.setdefault(rec_cid, now)
                _write_json_atomic(self.state_path, state)
                for rec_cid in recipients:
                    try:
                        transports[rec_cid] = self._deliver_urgent_handoff_alert(
                            rec_cid, alert_payload, sender_cid=cid, now=pending[rec_cid],
                        )
                    except Exception as exc:
                        errors[rec_cid] = type(exc).__name__
                        continue
                    delivered[rec_cid] = now
                    del pending[rec_cid]
                    _write_json_atomic(self.state_path, state)
                if transports:
                    lane_state["red_rotation_alert_count"] = int(lane_state.get("red_rotation_alert_count", 0)) + 1
            else:
                for rec_cid in recipients:
                    transports[rec_cid] = "dry_run"

            event: dict[str, Any] = {
                "action": "red_zone_rotation_alert",
                "cid": cid,
                "level": lvl,
                "watchdog_zone": "RED",
                "reasons": reasons,
                "recipients": list(transports),
                "errors": errors,
                "transports": transports,
                "dry_run": self.dry_run,
            }
            self._emit(event)
            emitted.append(event)
        return emitted

    def _record_merkle(self, payload: dict[str, Any]) -> None:
        """Lazy, fail-open Merkle provenance recording for supervisor actions."""
        try:
            from fractalpus.merkle_provenance import MerkleProvenanceLedger

            ledger = MerkleProvenanceLedger(self.repo_root / ".ops" / "merkle_provenance.jsonl")
            ledger.record_action("custom", "autopilot.heartbeat_supervisor", payload)
        except Exception:
            pass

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
        all_cards_by_cid = self._load_all_shift_cards_by_cid()
        cards = self._iter_active_shift_cards()
        actions: list[dict[str, Any]] = []
        skipped_stale_history: int = 0
        waiting_parents_protected: int = 0
        post_child_done_grace_protected: int = 0
        standing_by_protected: int = 0

        # Precompute parent->children adjacency across ALL cards (active + inactive)
        # and per-card telemetry for active descendant liveness & post-child-done grace.
        children_by_parent: dict[str, list[str]] = {}
        card_meta: dict[str, dict[str, Any]] = {}
        inactive_entries_by_cid: dict[str, dict[str, Any]] = {}
        proc_check_cache: dict[str, bool] = {}

        def _has_active_proc(target_cid: str) -> bool:
            if target_cid not in proc_check_cache:
                wt = card_meta[target_cid]["worktree"]
                proc_check_cache[target_cid] = bool(self.active_process_checker(wt))  # type: ignore[misc]
            return proc_check_cache[target_cid]

        for cid, all_card in all_cards_by_cid.items():
            parent_cid = str(
                all_card.get("parent_cid") or all_card.get("parent_conversation_id") or ""
            ).strip()
            if parent_cid and parent_cid != cid:
                children_by_parent.setdefault(parent_cid, [])
                if cid not in children_by_parent[parent_cid]:
                    children_by_parent[parent_cid].append(cid)

        for card in cards:
            cid = card["cid"]
            parent_cid = str(
                card.get("parent_cid") or card.get("parent_conversation_id") or ""
            ).strip()
            if parent_cid and parent_cid != cid:
                children_by_parent.setdefault(parent_cid, [])
                if cid not in children_by_parent[parent_cid]:
                    children_by_parent[parent_cid].append(cid)
            worktree = card_worktree(card)
            transcript_path = self._resolve_transcript_path(cid, card)
            age, source_path = self._transcript_silence_age(cid, Path(card["_card_path"]), card)
            signal = _inspect_lane_transcript(card, transcript_path)
            card_meta[cid] = {
                "card": card,
                "worktree": worktree,
                "age": age,
                "source_path": source_path,
                "signal": signal,
            }

        # Wire child_manifest and inline children edges from ALL cards (active + inactive),
        # synthesizing active child_meta ONLY for active children and storing inactive/done
        # entries for post-child-done grace calculation.
        manifest_queue: list[dict[str, Any]] = list(all_cards_by_cid.values())
        for c in cards:
            if c["cid"] not in all_cards_by_cid:
                manifest_queue.append(c)
        processed_manifest_cids: set[str] = set()
        while manifest_queue:
            parent_card = manifest_queue.pop(0)
            p_cid = str(parent_card.get("cid") or "").strip()
            if not p_cid or p_cid in processed_manifest_cids:
                continue
            processed_manifest_cids.add(p_cid)
            for child_entry in self._extract_manifest_children(parent_card):
                c_cid = child_entry["cid"]
                if not c_cid or c_cid == p_cid:
                    continue
                children_by_parent.setdefault(p_cid, [])
                if c_cid not in children_by_parent[p_cid]:
                    children_by_parent[p_cid].append(c_cid)
                if c_cid in card_meta:
                    continue
                # Try to load referenced shift card if present.
                loaded_child: dict[str, Any] = {}
                child_card_path: Path | None = None
                raw_cp = child_entry.get("card_path") or child_entry.get("shift_card")
                if raw_cp:
                    resolved_cp = self._resolve_manifest_path(raw_cp, parent_card)
                    if resolved_cp is not None:
                        child_card_path = resolved_cp
                        data = _read_json(resolved_cp, None)
                        if isinstance(data, dict):
                            loaded_child = data
                elif c_cid in all_cards_by_cid:
                    loaded_child = all_cards_by_cid[c_cid]
                    raw_existing_cp = loaded_child.get("_card_path")
                    if raw_existing_cp:
                        child_card_path = Path(str(raw_existing_cp))
                elif (self.shifts_dir / f"{c_cid}.json").is_file():
                    child_card_path = self.shifts_dir / f"{c_cid}.json"
                    data = _read_json(child_card_path, None)
                    if isinstance(data, dict):
                        loaded_child = data

                merged_child = {**loaded_child, **child_entry, "cid": c_cid}
                if child_card_path is not None:
                    merged_child["_card_path"] = str(child_card_path)
                if self._is_entry_completed_or_inactive(child_entry) or self._is_entry_completed_or_inactive(
                    merged_child
                ):
                    existing_inact = inactive_entries_by_cid.get(c_cid, {})
                    inactive_entries_by_cid[c_cid] = {**existing_inact, **merged_child}
                    if c_cid not in processed_manifest_cids:
                        manifest_queue.append(merged_child)
                    continue

                c_worktree = card_worktree(merged_child)
                c_transcript = self._resolve_transcript_path(c_cid, merged_child)
                c_age, c_source = self._transcript_silence_age(
                    c_cid,
                    child_card_path if child_card_path is not None else Path(""),
                    merged_child,
                )
                c_signal = _inspect_lane_transcript(merged_child, c_transcript)
                card_meta[c_cid] = {
                    "card": merged_child,
                    "worktree": c_worktree,
                    "age": c_age,
                    "source_path": c_source,
                    "signal": c_signal,
                }
                manifest_queue.append(merged_child)

        def _is_descendant_live(target_cid: str) -> bool:
            meta = card_meta.get(target_cid)
            if meta is None:
                return False
            sig = meta["signal"]
            if sig["canceled"]:
                return False
            child_age = meta["age"]
            if child_age < self.nudge_sec:
                return True
            if child_age < self.rescue_sec and not sig["idle_silent"]:
                return True
            return _has_active_proc(target_cid)

        def _refresh_card(entry: dict[str, Any]) -> dict[str, Any]:
            path = entry.get("_card_path")
            current = _read_json(Path(path), None) if path else None
            return {**entry, **current} if isinstance(current, dict) else entry

        def _inspect_descendants(
            root_cid: str, root_card: dict[str, Any], *, refresh: bool = False
        ) -> tuple[list[str], float]:
            live: list[str] = []
            observed_at = self.clock() if refresh else now
            latest_ts = _extract_explicit_child_done_ts(root_card, observed_at)
            visited: set[str] = {root_cid}
            queue: list[str] = list(children_by_parent.get(root_cid, ()))
            while queue:
                desc_cid = queue.pop(0)
                if desc_cid in visited:
                    continue
                visited.add(desc_cid)
                meta_desc = card_meta.get(desc_cid)
                if meta_desc is not None:
                    desc = meta_desc["card"]
                else:
                    desc = {
                        **all_cards_by_cid.get(desc_cid, {}),
                        **inactive_entries_by_cid.get(desc_cid, {}),
                    }
                if refresh:
                    desc = _refresh_card(desc)
                if meta_desc is None or self._is_entry_completed_or_inactive(desc):
                    done_ts = _extract_card_done_ts(desc, observed_at)
                else:
                    if not refresh and _is_descendant_live(desc_cid):
                        live.append(desc_cid)
                    done_ts = _extract_explicit_child_done_ts(desc, observed_at)
                latest_ts = max(latest_ts, done_ts)
                for nxt in children_by_parent.get(desc_cid, ()):
                    if nxt not in visited:
                        queue.append(nxt)
            return sorted(live), latest_ts

        for card in cards:
            cid = card["cid"]
            meta = card_meta[cid]
            worktree = meta["worktree"]
            issue = card_issue(card)
            age = meta["age"]
            source_path = meta["source_path"]
            active_descendants, latest_child_done_ts = _inspect_descendants(cid, card)
            latest_child_done_ts_val = _format_done_ts(latest_child_done_ts)
            parent_last_activity = now - age
            effective_last_activity = (
                max(parent_last_activity, latest_child_done_ts)
                if latest_child_done_ts > 0.0
                else parent_last_activity
            )
            effective_silence = max(0.0, now - effective_last_activity)
            lane_state = lanes.setdefault(cid, {})
            dispatched_at = _parse_ts_epoch(lane_state.get("rescue_dispatched_at"))
            if dispatched_at is not None and effective_last_activity > dispatched_at:
                _reset_stall(lane_state)
            watch_age = effective_silence if latest_child_done_ts > 0.0 else age
            if self.max_watch_age_sec > 0 and watch_age > self.max_watch_age_sec:
                skipped_stale_history += 1
                continue
            signal = meta["signal"]
            if age < self.nudge_sec:
                _reset_stall(lane_state)
                continue

            if _is_standing_by_or_cos(card):
                _reset_stall(lane_state)
                standing_by_protected += 1
                event = {
                    "action": "skip_standing_by",
                    "status": "standing_by",
                    "cid": cid,
                    "role": card.get("role"),
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                }
                self._emit(event)
                actions.append(event)
                continue

            if active_descendants:
                _reset_stall(lane_state)
                waiting_parents_protected += 1
                event = {
                    "action": "skip_waiting_on_active_child",
                    "status": "waiting_on_active_child",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                    "active_child_cids": active_descendants,
                }
                self._emit(event)
                actions.append(event)
                continue

            if latest_child_done_ts > 0.0 and effective_silence < self.nudge_sec:
                _reset_stall(lane_state)
                post_child_done_grace_protected += 1
                waiting_parents_protected += 1
                event = {
                    "action": "skip_post_child_done_grace",
                    "status": "post_child_done_grace",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                }
                self._emit(event)
                actions.append(event)
                continue

            if _has_active_proc(cid):
                _reset_stall(lane_state)
                event = {
                    "action": "skip_active_subprocess",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                    "worktree": worktree,
                }
                self._emit(event)
                actions.append(event)
                continue

            # Fail-safe: Check live ConversationService runState BEFORE any nudge OR reap!
            live_state = self._live_state(cid)
            if live_state == "RUNNING":
                _reset_stall(lane_state)
                event = {
                    "action": "skip_live_running",
                    "cid": cid,
                    "live_run_state": live_state,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                }
                self._emit(event)
                actions.append(event)
                continue
            if (
                live_state == "UNKNOWN"
                or live_state.startswith("ERR(")
                or _is_unknown_run_state(card)
                or (
                    (worktree or lane_state.get("rescue_dispatched_at"))
                    and lane_state.get("nudged_at")
                    and live_state not in _CONFIRMED_NON_RUNNING_STATES
                )
            ):
                event = {
                    "action": "skip_unknown_run_state",
                    "cid": cid,
                    "live_run_state": live_state or "UNKNOWN",
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                }
                self._emit(event)
                actions.append(event)
                continue

            if not lane_state.get("nudged_at"):
                jev_info = (
                    _jev_check_ambiguity(card, effective_silence)
                    if self.use_jev
                    else {"used_jev": False, "likely_stalled": True, "reason": "jev_disabled"}
                )
                if not jev_info.get("likely_stalled", True):
                    event = {
                        "action": "skip_jev_not_stalled",
                        "cid": cid,
                        "silence_age_sec": round(age, 1),
                        "effective_silence_sec": round(effective_silence, 1),
                        "latest_child_done_ts": latest_child_done_ts_val,
                        "jev": jev_info,
                    }
                    self._emit(event)
                    actions.append(event)
                    continue

                nudge_msg = (
                    f"[HEARTBEAT-NUDGE] No transcript activity for {int(effective_silence)}s. "
                    "Please report progress or close out."
                )
                cmd = [
                    "fractalpus",
                    "bus",
                    "send",
                    "--to",
                    cid,
                    "--kind",
                    "HEARTBEAT_ALERT",
                    "--message",
                    nudge_msg,
                ]
                rc = 0
                if not self.dry_run:
                    try:
                        proc = self.subprocess_runner(cmd)
                        rc = proc.returncode
                    except subprocess.TimeoutExpired:
                        rc = 124
                    if rc == 0:
                        lane_state["nudged_at"] = now
                        lane_state["nudge_count"] = int(lane_state.get("nudge_count", 0)) + 1
                        lane_state.pop("last_nudge_error_at", None)
                        lane_state.pop("last_nudge_returncode", None)
                    else:
                        lane_state["nudge_failure_count"] = (
                            int(lane_state.get("nudge_failure_count", 0)) + 1
                        )
                        lane_state["last_nudge_error_at"] = now
                        lane_state["last_nudge_returncode"] = rc
                    self._record_merkle(
                        {
                            "action": "nudge",
                            "cid": cid,
                            "silence_age_sec": round(age, 1),
                            "effective_silence_sec": round(effective_silence, 1),
                            "latest_child_done_ts": latest_child_done_ts_val,
                            "returncode": rc,
                            "nudge_count": int(lane_state.get("nudge_count", 0)),
                            "reason": signal["reason"],
                            "marker": signal["marker"],
                            "canceled": signal["canceled"],
                            "idle_silent": signal["idle_silent"],
                        }
                    )
                event = {
                    "action": "nudge",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                    "dry_run": self.dry_run,
                    "returncode": rc,
                    "source": source_path,
                    "jev": jev_info,
                    "reason": signal["reason"],
                    "marker": signal["marker"],
                    "canceled": signal["canceled"],
                    "idle_silent": signal["idle_silent"],
                }
                self._emit(event)
                actions.append(event)
                continue

            if effective_silence >= self.rescue_sec and not lane_state.get("rescued_at"):
                # Fail-safe 2: 15-min shift-rotation grace window on parent card.
                p_cid_check = str(
                    card.get("parent_cid") or card.get("parent_conversation_id") or ""
                ).strip()
                if p_cid_check and _is_parent_in_rotation_grace(
                    all_cards_by_cid.get(p_cid_check), now=now
                ):
                    event = {
                        "action": "skip_parent_rotation_grace",
                        "cid": cid,
                        "parent_cid": p_cid_check,
                        "silence_age_sec": round(age, 1),
                        "effective_silence_sec": round(effective_silence, 1),
                        "latest_child_done_ts": latest_child_done_ts_val,
                    }
                    self._emit(event)
                    actions.append(event)
                    continue
                # Fail-safe 3: Dirty/unpushed worktree edits < 60 min old.
                if _worktree_has_recent_edits(worktree, now=now):
                    event = {
                        "action": "skip_dirty_worktree",
                        "cid": cid,
                        "silence_age_sec": round(age, 1),
                        "effective_silence_sec": round(effective_silence, 1),
                        "latest_child_done_ts": latest_child_done_ts_val,
                        "worktree": worktree,
                    }
                    self._emit(event)
                    actions.append(event)
                    continue
                if not gov["can_spawn"]:
                    event = {
                        "action": "defer_rescue_governor",
                        "cid": cid,
                        "silence_age_sec": round(age, 1),
                        "effective_silence_sec": round(effective_silence, 1),
                        "latest_child_done_ts": latest_child_done_ts_val,
                        "governor": gov,
                    }
                    self._emit(event)
                    actions.append(event)
                    continue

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
                rescue_skipped = False
                retire_skipped = False
                false_reap = False
                rescue_already_dispatched = bool(lane_state.get("rescue_dispatched_at"))
                confirmed_canceled_dead = (
                    bool(signal.get("terminal_planner_canceled"))
                    and live_state in _CONFIRMED_NON_RUNNING_STATES
                )
                if not self.dry_run:
                    if rescue_already_dispatched:
                        rescue_rc = 0
                        rescue_skipped = True
                    elif worktree:
                        try:
                            rescue_cmd, _brief_path = self._build_rescue_sniper_cmd(
                                cid=cid,
                                card=card,
                                worktree=worktree,
                                issue=issue,
                                age=age,
                            )
                        except OSError as exc:
                            event = {"action": "defer_rescue", "cid": cid, "reason": str(exc)}
                            self._emit(event)
                            actions.append(event)
                            continue
                        skip, live_state = self._recheck_stall(card, age, lane_state)
                        if skip:
                            event = {"action": skip, "cid": cid, "live_run_state": live_state}
                            self._emit(event)
                            actions.append(event)
                            continue
                        try:
                            rescue_rc = self.subprocess_runner(rescue_cmd).returncode
                        except subprocess.TimeoutExpired:
                            rescue_rc = 124
                        if rescue_rc == 0:
                            lane_state["rescue_dispatched_at"] = now
                            lane_state.pop("last_rescue_error_at", None)
                            lane_state.pop("last_rescue_returncode", None)
                        else:
                            lane_state["rescue_failure_count"] = (
                                int(lane_state.get("rescue_failure_count", 0)) + 1
                            )
                            lane_state["last_rescue_error_at"] = now
                            lane_state["last_rescue_returncode"] = rescue_rc
                    else:
                        # If worktree is null, do NOT invoke launch-sniper; escalate to parent.
                        rescue_rc = -1
                        rescue_skipped = True

                    # KILLER-BUG GUARD: NEVER retire the lane unless rescue succeeded
                    # (this tick or a prior tick) OR terminal PLANNER_RESPONSE: CANCELED
                    # is paired with positively confirmed non-running live_state!
                    rescue_succeeded = rescue_already_dispatched or (
                        not rescue_skipped and rescue_rc == 0
                    )
                    if rescue_succeeded or confirmed_canceled_dead:
                        skip, live_state = self._recheck_stall(
                            card, age, lane_state, require_cancellation=not rescue_succeeded
                        )
                        if skip:
                            event = {
                                "action": skip,
                                "cid": cid,
                                "live_run_state": live_state,
                                "rescue_returncode": rescue_rc,
                                "retire_skipped": True,
                            }
                            self._emit(event)
                            actions.append(event)
                            continue
                        try:
                            retire_rc = self.subprocess_runner(retire_cmd).returncode
                        except subprocess.TimeoutExpired:
                            retire_rc = 124
                        if retire_rc == 0:
                            lane_state["retired_at"] = now
                            lane_state["rescued_at"] = now
                            lane_state.pop("last_retire_error_at", None)
                            lane_state.pop("last_retire_returncode", None)
                            reap_audit_path = self.repo_root / ".ops" / "autopilot" / "reap_audit.jsonl"
                            _append_jsonl(
                                reap_audit_path,
                                {
                                    "ts": _utc_iso(now),
                                    "source": "heartbeat_supervisor",
                                    "cid": cid,
                                    "worktree": str(worktree or ""),
                                    "live_run_state": live_state,
                                    "rescue_returncode": rescue_rc,
                                    "retire_returncode": retire_rc,
                                    "confirmed_canceled_dead": confirmed_canceled_dead,
                                    "silence_age_sec": round(age, 1),
                                    "reason": signal["reason"],
                                },
                            )
                        else:
                            lane_state["retire_failure_count"] = (
                                int(lane_state.get("retire_failure_count", 0)) + 1
                            )
                            lane_state["last_retire_error_at"] = now
                            lane_state["last_retire_returncode"] = retire_rc
                    else:
                        retire_rc = -1
                        retire_skipped = True
                    if not retire_skipped and retire_rc == 0:
                        # A DONE can race either command. Retirement itself stamps
                        # retired/archived, so those flags are not proof of DONE.
                        current = _refresh_card(card)
                        _, done_ts = _inspect_descendants(cid, current, refresh=True)
                        false_reap = (
                            bool(current.get("done"))
                            or str(current.get("status")).strip().lower() in {"done", "completed"}
                            or _latest_done_sentinel_ts(current) > 0
                            or (done_ts > 0 and self.clock() - done_ts < self.nudge_sec)
                        )
                    self._record_merkle(
                        {
                            "action": "rescue_and_retire",
                            "cid": cid,
                            "silence_age_sec": round(age, 1),
                            "issue": issue,
                            "rescue_returncode": rescue_rc,
                            "retire_returncode": retire_rc,
                            "false_reap": false_reap,
                        }
                    )

                parent_cid = str(
                    card.get("parent_cid") or card.get("parent_conversation_id") or ""
                ).strip()
                parent_push_escalation: dict[str, Any] | None = None
                if parent_cid:
                    esc_reason = (
                        signal["reason"]
                        if signal["reason"]
                        in {"planner_response_canceled", "step_was_canceled", "silent_idle"}
                        else "stalled"
                    )
                    if signal["canceled"]:
                        recommended_action = "respawn_canceled_child"
                    elif signal["idle_silent"]:
                        recommended_action = "rescue_idle_child"
                    else:
                        recommended_action = "rescue_stalled_child"
                    push_payload: dict[str, Any] = {
                        "event": "parent_push_escalation",
                        "parent_cid": parent_cid,
                        "child_cid": cid,
                        "reason": esc_reason,
                        "silence_age_sec": round(age, 1),
                        "marker": signal["marker"],
                        "recommended_action": recommended_action,
                    }
                    push_rc = 0
                    push_transport = "dry_run"
                    if not self.dry_run:
                        if self.parent_push_dispatcher is not None:
                            self.parent_push_dispatcher(parent_cid, push_payload)
                            push_transport = "custom_dispatcher"
                        else:
                            routed_via_comms_v2 = False
                            try:
                                import importlib

                                comms_router = importlib.import_module(
                                    "fractalpus.comms.router"
                                )

                                send_comms_fn = getattr(
                                    comms_router, "send_comms_message", None
                                )
                                if callable(send_comms_fn):
                                    comms_res = send_comms_fn(
                                        to=parent_cid,
                                        kind="HEARTBEAT_ALERT",
                                        message=json.dumps(push_payload, sort_keys=True),
                                        payload=push_payload,
                                        sender_cid=cid,
                                        sender_role="heartbeat_supervisor",
                                        ops_dir=self.repo_root / ".ops",
                                    )
                                    if comms_res is None:
                                        routed_via_comms_v2 = True
                                    elif isinstance(comms_res, dict):
                                        has_error = bool(comms_res.get("error"))
                                        routed_via_comms_v2 = bool(
                                            (
                                                comms_res.get("ok")
                                                or comms_res.get("delivered")
                                            )
                                            and not has_error
                                        )
                                    else:
                                        routed_via_comms_v2 = bool(comms_res)
                                else:
                                    send_env_fn = getattr(
                                        comms_router, "send_envelope", None
                                    )
                                    if callable(send_env_fn):
                                        env_res = send_env_fn(
                                            recipient=parent_cid,
                                            event="HEARTBEAT_ALERT",
                                            payload=push_payload,
                                        )
                                        if isinstance(env_res, dict):
                                            has_error = bool(env_res.get("error"))
                                            routed_via_comms_v2 = bool(
                                                (
                                                    env_res.get("ok")
                                                    or env_res.get("delivered")
                                                )
                                                and not has_error
                                            )
                                        else:
                                            routed_via_comms_v2 = True
                                if routed_via_comms_v2:
                                    push_transport = "comms_v2"
                                    push_rc = 0
                            except Exception:
                                routed_via_comms_v2 = False

                            if not routed_via_comms_v2:
                                push_cmd = [
                                    "fractalpus",
                                    "bus",
                                    "send",
                                    "--to",
                                    parent_cid,
                                    "--kind",
                                    "HEARTBEAT_ALERT",
                                    "--message",
                                    json.dumps(push_payload, sort_keys=True),
                                ]
                                push_rc = self.subprocess_runner(push_cmd).returncode
                                push_transport = "bus_send"
                        self._record_merkle(
                            {
                                "action": "parent_push_escalation",
                                "parent_cid": parent_cid,
                                "child_cid": cid,
                                "reason": esc_reason,
                                "silence_age_sec": round(age, 1),
                                "marker": signal["marker"],
                                "recommended_action": recommended_action,
                                "transport": push_transport,
                                "returncode": push_rc,
                            }
                        )
                    parent_push_escalation = {
                        **push_payload,
                        "dispatched": not self.dry_run,
                        "transport": push_transport,
                        "returncode": push_rc,
                    }

                event = {
                    "action": "rescue_and_retire",
                    "cid": cid,
                    "silence_age_sec": round(age, 1),
                    "effective_silence_sec": round(effective_silence, 1),
                    "latest_child_done_ts": latest_child_done_ts_val,
                    "worktree": worktree,
                    "issue": issue,
                    "dry_run": self.dry_run,
                    "rescue_returncode": rescue_rc,
                    "rescue_skipped": rescue_skipped,
                    "retire_returncode": retire_rc,
                    "retire_skipped": retire_skipped,
                    "false_reap": false_reap,
                    "reason": signal["reason"],
                    "marker": signal["marker"],
                    "canceled": signal["canceled"],
                    "idle_silent": signal["idle_silent"],
                }
                if parent_push_escalation is not None:
                    event["parent_push_escalation"] = parent_push_escalation
                self._emit(event)
                actions.append(event)

        actions.extend(self._check_red_zone_shift_rotations(all_cards_by_cid, state, now))

        if not self.dry_run:
            state["updated_at"] = _utc_iso(now)
            _write_json_atomic(self.state_path, state)

        return {
            "ok": True,
            "scanned_cards": len(cards),
            "skipped_stale_history": skipped_stale_history,
            "waiting_parents_protected": waiting_parents_protected,
            "post_child_done_grace_protected": post_child_done_grace_protected,
            "standing_by_protected": standing_by_protected,
            "false_reaps": sum(1 for event in actions if event.get("false_reap")),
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
