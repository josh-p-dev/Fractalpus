"""Fast (<5s) Antigravity restart auto-resume & orphaned shift recovery.

Implements the core engine behind ``fractalpus bus-resume`` (Issue #4895):
- Fast git worktree & dirty-state inspection with tight timeouts.
- Shift card discovery under ``<ops_dir>/shifts/`` and memory-safe transcript
  tail scanning under ``<brain_dir>/<cid>/``.
- Classification of ``zombie_swarm_l3`` (L3 / ``/swarm`` conversations stuck on
  a trailing ``SYSTEM_MESSAGE`` with no subsequent ``PLANNER_RESPONSE``) vs
  ``stalled_l1_l2`` vs ``healthy`` / ``completed``.
- Safe zombie replacement that always passes ``--no-worktree-cleanup`` on
  retire so dirty worktree edits are preserved, then launches a fresh L3 onto
  the exact same existing worktree.
- Stalled L1/L2 wake planning/execution and Autopilot liveness check/restart.
- Best-effort open PR listing via ``gh`` with tight timeout (<= 1.5s).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_STALE_SECONDS = 300.0
DEFAULT_WORKTREE_TIMEOUT = 8.0
DEFAULT_DIRTY_TIMEOUT = 5.0
DEFAULT_PR_TIMEOUT = 10.0
DEFAULT_CMD_TIMEOUT = 10.0
_TRANSCRIPT_TAIL_BYTES = 524_288

_COMPLETED_STATUSES = frozenset(
    {"completed", "complete", "done", "retired", "archived", "closed"}
)
_STALLED_STATUSES = frozenset(
    {"stalled", "orphaned", "waiting_resume", "unresponsive", "zombie"}
)
_ACTIVE_STATUSES = frozenset(
    {"active", "running", "healthy", "in_progress", "working", "started"}
)
_HUMAN_TAKEOVER_STATUSES = frozenset({"human_takeover", "human-takeover", "paused_by_human"})


def _is_human_takeover(card: dict[str, Any], status: str) -> bool:
    """Return True when a shift card is under active human takeover."""
    if status in _HUMAN_TAKEOVER_STATUSES:
        return True
    if bool(card.get("human_takeover")) or bool(card.get("taken_over_by_human")):
        return True
    owner_mode = str(card.get("owner_mode") or "").strip().lower()
    return owner_mode == "human"


def _runner_succeeded(result: Any) -> bool:
    rc = getattr(result, "returncode", None)
    if isinstance(rc, int):
        return rc == 0
    return bool(result) if result is not None else True

CommandRunner = Callable[[list[str]], Any]
WorktreeInspector = Callable[[Path], list["WorktreeInfo"]]
PRInspector = Callable[[Path], list["OpenPRSummary"]]
AutopilotChecker = Callable[[Path, float, float], "AutopilotStatus"]


@dataclass
class WorktreeInfo:
    path: str
    branch: str = ""
    head: str = ""
    dirty: bool = False
    dirty_files_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "branch": self.branch,
            "head": self.head,
            "dirty": self.dirty,
            "dirty_files_count": self.dirty_files_count,
        }


@dataclass
class ShiftStatus:
    conversation_id: str
    level: str = ""
    role: str = ""
    slot: str = ""
    parent_cid: str = ""
    worktree: str = ""
    dirty: bool = False
    status: str = "unknown"
    classification: str = "unknown"
    last_step_type: str = ""
    stale_seconds: float | None = None
    swarm_active: bool = False
    source_path: str = ""
    planned_actions: list[list[str]] = field(default_factory=list)
    executed_actions: list[list[str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "level": self.level,
            "role": self.role,
            "slot": self.slot,
            "parent_cid": self.parent_cid,
            "worktree": self.worktree,
            "dirty": self.dirty,
            "status": self.status,
            "classification": self.classification,
            "last_step_type": self.last_step_type,
            "stale_seconds": self.stale_seconds,
            "swarm_active": self.swarm_active,
            "source_path": self.source_path,
            "planned_actions": self.planned_actions,
            "executed_actions": self.executed_actions,
        }


@dataclass
class AutopilotStatus:
    running: bool = False
    pid: int | None = None
    heartbeat_age_seconds: float | None = None
    source: str = ""
    planned_action: list[str] | None = None
    restarted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "pid": self.pid,
            "heartbeat_age_seconds": self.heartbeat_age_seconds,
            "source": self.source,
            "planned_action": self.planned_action,
            "restarted": self.restarted,
        }


@dataclass
class OpenPRSummary:
    number: int
    headRefName: str = ""
    url: str = ""
    title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "headRefName": self.headRefName,
            "url": self.url,
            "title": self.title,
        }


@dataclass
class ResumeReport:
    elapsed_ms: float
    parent_cid: str | None
    ops_dir: str
    brain_dir: str
    worktrees: list[WorktreeInfo]
    shifts: list[ShiftStatus]
    zombies: list[ShiftStatus]
    stalled: list[ShiftStatus]
    open_prs: list[OpenPRSummary]
    autopilot: AutopilotStatus
    planned_commands: list[list[str]]
    executed_commands: list[list[str]]
    dry_run: bool
    auto_replace_zombies: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "elapsed_ms": round(self.elapsed_ms, 2),
            "parent_cid": self.parent_cid,
            "ops_dir": self.ops_dir,
            "brain_dir": self.brain_dir,
            "worktrees": [w.to_dict() for w in self.worktrees],
            "shifts": [s.to_dict() for s in self.shifts],
            "zombies": [s.to_dict() for s in self.zombies],
            "stalled": [s.to_dict() for s in self.stalled],
            "open_prs": [p.to_dict() for p in self.open_prs],
            "autopilot": self.autopilot.to_dict(),
            "planned_commands": self.planned_commands,
            "executed_commands": self.executed_commands,
            "dry_run": self.dry_run,
            "auto_replace_zombies": self.auto_replace_zombies,
        }

    def format_plain_english(self) -> str:
        mode = "DRY-RUN" if self.dry_run else "APPLY"
        lines = [
            f"fractalpus bus-resume ({mode}) — completed in {self.elapsed_ms:.1f} ms",
            f"  Ops dir:   {self.ops_dir}",
            f"  Brain dir: {self.brain_dir}",
            (
                f"  Worktrees: {len(self.worktrees)} "
                f"({sum(1 for w in self.worktrees if w.dirty)} dirty)"
            ),
            (
                f"  Shifts:    {len(self.shifts)} "
                f"({len(self.zombies)} zombie /swarm L3, {len(self.stalled)} stalled L1/L2)"
            ),
            f"  Autopilot: {'RUNNING' if self.autopilot.running else 'STOPPED'}"
            + (f" (pid={self.autopilot.pid})" if self.autopilot.pid is not None else "")
            + (" [restarted]" if self.autopilot.restarted else ""),
            f"  Open PRs:  {len(self.open_prs)}",
        ]
        if self.zombies:
            lines.append("Zombie /swarm L3 shifts:")
            for z in self.zombies:
                dirty_tag = " [DIRTY - edits preserved]" if z.dirty else ""
                lines.append(
                    f"  - {z.conversation_id} (role={z.role or '?'}, "
                    f"worktree={z.worktree or '?'}){dirty_tag}"
                )
        if self.stalled:
            lines.append("Stalled L1/L2 shifts:")
            for s in self.stalled:
                age = (
                    f"{s.stale_seconds:.0f}s"
                    if s.stale_seconds is not None
                    else "unknown"
                )
                lines.append(
                    f"  - {s.conversation_id} (level={s.level or '?'}, "
                    f"role={s.role or '?'}, stale={age})"
                )
        if self.planned_commands:
            lines.append(f"Planned commands ({len(self.planned_commands)}):")
            for cmd in self.planned_commands:
                lines.append("  $ " + " ".join(cmd))
        if self.executed_commands:
            lines.append(f"Executed commands ({len(self.executed_commands)}):")
            for cmd in self.executed_commands:
                lines.append("  > " + " ".join(cmd))
        return "\n".join(lines)


def _norm_path(raw: str) -> str:
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(raw))


def _parse_timestamp(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return ts
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            ts = float(text)
            if ts > 1e12:
                ts /= 1000.0
            return ts
        except ValueError:
            pass
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            from fractalpus.autopilot.cross_os_proc import is_pid_alive

            return bool(is_pid_alive(pid))
        except (ImportError, OSError, ValueError, RuntimeError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, SystemError):
        return False


def _default_command_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=DEFAULT_CMD_TIMEOUT,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _tail_jsonl_records(path: Path, max_bytes: int = _TRANSCRIPT_TAIL_BYTES) -> list[dict[str, Any]]:
    """Read and parse JSONL records from the tail of *path* without loading it all."""
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read()
                # Drop potentially truncated first line
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
    except OSError:
        return []

    records: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _extract_step_type(record: dict[str, Any]) -> str:
    for key in ("step_type", "type", "event_type", "kind"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().upper()
    role = record.get("role")
    if isinstance(role, str) and role.strip():
        r = role.strip().lower()
        if r == "system":
            return "SYSTEM_MESSAGE"
        if r in {"assistant", "planner", "model"}:
            return "PLANNER_RESPONSE"
        return r.upper()
    return ""


def _find_transcript_path(brain_dir: Path, cid: str) -> Path | None:
    candidates = [
        brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl",
        brain_dir / cid / "transcript.jsonl",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _parse_porcelain_worktrees(stdout: str) -> list[WorktreeInfo]:
    worktrees: list[WorktreeInfo] = []
    current: dict[str, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if current.get("path"):
                worktrees.append(
                    WorktreeInfo(
                        path=current["path"],
                        branch=current.get("branch", ""),
                        head=current.get("head", ""),
                    )
                )
            current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            branch = line[len("branch ") :].strip().removeprefix("refs/heads/")
            current["branch"] = branch
    if current.get("path"):
        worktrees.append(
            WorktreeInfo(
                path=current["path"],
                branch=current.get("branch", ""),
                head=current.get("head", ""),
            )
        )
    return worktrees


def _resolve_worktree_probe_workers(worktree_count: int) -> int:
    """Derive worktree probe concurrency from CPU count and worktree count."""
    return max(1, min(worktree_count, (os.cpu_count() or 4) * 2))


def inspect_worktrees(
    repo_root: Path | None = None,
    timeout: float = DEFAULT_WORKTREE_TIMEOUT,
    dirty_timeout: float = DEFAULT_DIRTY_TIMEOUT,
) -> list[WorktreeInfo]:
    """Inspect git worktrees and their dirty state using tight timeouts."""
    cwd = str(repo_root) if repo_root is not None else None
    try:
        proc = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []

    worktrees = _parse_porcelain_worktrees(proc.stdout)
    if not worktrees:
        return []

    def _check_dirty(wt: WorktreeInfo) -> None:
        try:
            st = subprocess.run(
                ["git", "-C", wt.path, "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=dirty_timeout,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if st.returncode == 0:
                lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
                wt.dirty_files_count = len(lines)
                wt.dirty = bool(lines)
        except (OSError, subprocess.SubprocessError):
            pass

    max_workers = _resolve_worktree_probe_workers(len(worktrees))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_check_dirty, wt) for wt in worktrees]
        try:
            for fut in as_completed(futures, timeout=max(timeout, dirty_timeout)):
                fut.result()
        except TimeoutError:
            for fut in futures:
                fut.cancel()
    return worktrees


def inspect_open_prs(
    repo_root: Path | None = None,
    timeout: float = DEFAULT_PR_TIMEOUT,
) -> list[OpenPRSummary]:
    """Best-effort open PR listing via ``gh`` with tight timeout (<= 1.5s)."""
    cwd = str(repo_root) if repo_root is not None else None
    effective_timeout = min(timeout, DEFAULT_PR_TIMEOUT)
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--json",
                "number,headRefName,url,title",
                "--limit",
                "50",
            ],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=effective_timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    prs: list[OpenPRSummary] = []
    for item in data:
        if not isinstance(item, dict) or "number" not in item:
            continue
        prs.append(
            OpenPRSummary(
                number=int(item["number"]),
                headRefName=str(item.get("headRefName", "")),
                url=str(item.get("url", "")),
                title=str(item.get("title", "")),
            )
        )
    return prs


def _extract_cards_from_json(data: Any, source_path: Path) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                cards.append(item)
        return cards
    if not isinstance(data, dict):
        return cards

    if "conversation_id" in data or "cid" in data:
        cards.append(data)
        return cards

    for list_key in ("shifts", "entries", "conversations", "agents"):
        val = data.get(list_key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    cards.append(item)
            return cards
        if isinstance(val, dict):
            for k, v in val.items():
                if isinstance(v, dict):
                    entry = dict(v)
                    entry.setdefault("conversation_id", k)
                    cards.append(entry)
            return cards

    # Dict keyed by conversation_id in registry.json
    if source_path.name == "registry.json":
        for k, v in data.items():
            if isinstance(v, dict) and k not in {"meta", "version", "updated_at"}:
                entry = dict(v)
                entry.setdefault("conversation_id", k)
                cards.append(entry)
    return cards


def _is_swarm_l3_card(card: dict[str, Any], level: str) -> bool:
    if level == "L3":
        return True
    if bool(card.get("swarm_active")):
        return True
    delegation = str(card.get("delegation_mode", "")).strip().lower()
    if delegation == "mode_b":
        return True
    role = str(card.get("role", "")).lower()
    if "/swarm" in role or "swarm" in role:
        return True
    marker = str(card.get("mode", "")).lower()
    return "/swarm" in marker or marker == "swarm"


def inspect_shifts(
    ops_dir: Path,
    brain_dir: Path,
    worktrees: list[WorktreeInfo],
    parent_cid: str | None = None,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    now: float | None = None,
) -> list[ShiftStatus]:
    """Scan ``<ops_dir>/shifts/`` and classify shifts using transcript tails."""
    current_time = now if now is not None else time.time()
    shifts_dir = ops_dir / "shifts"
    if not shifts_dir.is_dir():
        return []

    dirty_by_path: dict[str, bool] = {
        _norm_path(wt.path): wt.dirty for wt in worktrees if wt.path
    }

    seen_cids: set[str] = set()
    results: list[ShiftStatus] = []

    for json_path in sorted(shifts_dir.rglob("*.json")):
        if json_path.name.startswith("."):
            continue
        try:
            data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue

        for card in _extract_cards_from_json(data, json_path):
            cid = str(card.get("conversation_id") or card.get("cid") or "").strip()
            if not cid or cid in seen_cids:
                continue
            seen_cids.add(cid)

            card_parent = str(card.get("parent_cid") or card.get("parent") or "").strip()
            if parent_cid and card_parent and card_parent != parent_cid:
                continue

            level = str(card.get("level") or "").strip().upper()
            role = str(card.get("role") or "").strip()
            slot = str(card.get("slot") or "").strip()
            worktree = str(card.get("worktree") or card.get("worktree_path") or "").strip()
            status = str(card.get("status") or "unknown").strip().lower()
            swarm_active = _is_swarm_l3_card(card, level)

            wt_dirty = bool(card.get("dirty", False))
            if worktree and _norm_path(worktree) in dirty_by_path:
                wt_dirty = wt_dirty or dirty_by_path[_norm_path(worktree)]

            transcript_path = _find_transcript_path(brain_dir, cid)
            last_step_type = ""
            transcript_ts: float | None = None
            has_trailing_system_no_planner = False

            if transcript_path is not None:
                records = _tail_jsonl_records(transcript_path)
                if records:
                    step_types = [_extract_step_type(r) for r in records]
                    non_empty = [st for st in step_types if st]
                    if non_empty:
                        last_step_type = non_empty[-1]
                    last_sys_idx = -1
                    last_plan_idx = -1
                    for idx, st in enumerate(step_types):
                        if st == "SYSTEM_MESSAGE":
                            last_sys_idx = idx
                        elif st == "PLANNER_RESPONSE":
                            last_plan_idx = idx
                    if last_sys_idx >= 0 and last_sys_idx > last_plan_idx:
                        has_trailing_system_no_planner = True
                    for rec in reversed(records):
                        for key in ("timestamp", "ts", "created_at", "time"):
                            parsed = _parse_timestamp(rec.get(key))
                            if parsed is not None:
                                transcript_ts = parsed
                                break
                        if transcript_ts is not None:
                            break
                try:
                    if transcript_ts is None:
                        transcript_ts = transcript_path.stat().st_mtime
                except OSError:
                    pass

            card_ts: float | None = None
            for key in ("last_heartbeat", "updated_at", "last_activity", "heartbeat_at", "started_at"):
                parsed = _parse_timestamp(card.get(key))
                if parsed is not None:
                    card_ts = parsed
                    break

            effective_ts = max(
                (t for t in (transcript_ts, card_ts) if t is not None),
                default=None,
            )
            stale_age: float | None = None
            if effective_ts is not None:
                stale_age = max(0.0, current_time - effective_ts)

            is_stale = stale_age is not None and stale_age >= stale_seconds
            started_before_restart = bool(card.get("started_before_restart", False))

            if status in _COMPLETED_STATUSES:
                classification = "completed"
            elif _is_human_takeover(card, status):
                classification = "healthy"
            elif swarm_active and (
                has_trailing_system_no_planner or (started_before_restart and is_stale)
            ):
                classification = "zombie_swarm_l3"
            elif (level in {"L1", "L2"} or not swarm_active) and (
                is_stale or status in _STALLED_STATUSES
            ):
                classification = "stalled_l1_l2"
            elif status in _ACTIVE_STATUSES:
                classification = "healthy"
            else:
                classification = "unknown"

            results.append(
                ShiftStatus(
                    conversation_id=cid,
                    level=level,
                    role=role,
                    slot=slot,
                    parent_cid=card_parent,
                    worktree=worktree,
                    dirty=wt_dirty,
                    status=status,
                    classification=classification,
                    last_step_type=last_step_type,
                    stale_seconds=round(stale_age, 2) if stale_age is not None else None,
                    swarm_active=swarm_active,
                    source_path=str(json_path),
                )
            )

    return results


def inspect_autopilot(
    ops_dir: Path,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    now: float | None = None,
) -> AutopilotStatus:
    """Inspect Autopilot liveness from ``<ops_dir>/autopilot*`` and ``heartbeat*``."""
    current_time = now if now is not None else time.time()
    status = AutopilotStatus()

    pid_file = ops_dir / "autopilot.pid"
    if pid_file.is_file():
        status.source = str(pid_file)
        try:
            pid = int(pid_file.read_text(encoding="utf-8", errors="replace").strip())
            status.pid = pid
            status.running = _is_pid_alive(pid)
        except (OSError, ValueError):
            status.running = False

    json_candidates: list[Path] = []
    if ops_dir.is_dir():
        json_candidates.extend(sorted(ops_dir.glob("autopilot*.json")))
        json_candidates.extend(sorted(ops_dir.glob("heartbeat*.json")))

    for path in json_candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        status.source = str(path)
        if "pid" in data and data["pid"] is not None:
            try:
                status.pid = int(data["pid"])
            except (TypeError, ValueError):
                pass

        explicit_state = str(data.get("status") or data.get("state") or "").strip().lower()
        explicit_running = data.get("running")

        hb_ts: float | None = None
        for key in ("heartbeat_at", "last_heartbeat", "updated_at", "timestamp", "ts"):
            parsed = _parse_timestamp(data.get(key))
            if parsed is not None:
                hb_ts = parsed
                break
        if hb_ts is not None:
            age = max(0.0, current_time - hb_ts)
            status.heartbeat_age_seconds = round(age, 2)

        if (
            explicit_running is False
            or explicit_state in {"stopped", "dead", "down", "exited"}
            or (
                status.heartbeat_age_seconds is not None
                and status.heartbeat_age_seconds >= stale_seconds
            )
        ):
            status.running = False
        elif explicit_running is True or explicit_state in {"running", "active", "healthy"}:
            status.running = True
        elif status.pid is not None:
            status.running = _is_pid_alive(status.pid)
        break

    if not status.running:
        status.planned_action = ["fractalpus", "autopilot", "start"]
    return status


def build_zombie_retire_cmd(cid: str) -> list[str]:
    """Build exact retire command preserving 100% of dirty worktree edits."""
    return [
        "fractalpus",
        "bus",
        "retire",
        "--conversation-id",
        cid,
        "--archive",
        "--no-recursive",
        "--no-reap-orphans",
        "--no-worktree-cleanup",
    ]


def build_zombie_launch_cmd(shift: ShiftStatus, parent_cid: str | None = None) -> list[str]:
    """Build exact launch-one command onto the exact same existing worktree."""
    cmd = [
        "fractalpus",
        "bus",
        "launch-one",
        "--level",
        "L3",
        "--role",
        shift.role or "l3-worker",
        "--worktree",
        shift.worktree or ".",
    ]
    effective_parent = parent_cid or shift.parent_cid
    if effective_parent:
        cmd.extend(["--parent", effective_parent])
    if shift.slot:
        cmd.extend(["--slot", shift.slot])
    return cmd


def build_wake_cmd(shift: ShiftStatus) -> list[str]:
    """Build wake message command for a stalled L1/L2 shift."""
    return [
        "fractalpus",
        "bus",
        "send",
        "--conversation-id",
        shift.conversation_id,
        "--message",
        "Post-restart auto-resume: please check your current worktree state and continue.",
    ]


def run_bus_resume(
    *,
    parent_cid: str | None = None,
    ops_dir: Path | str | None = None,
    brain_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    dry_run: bool = False,
    auto_replace_zombies: bool = False,
    now: float | None = None,
    command_runner: CommandRunner | None = None,
    worktree_inspector: WorktreeInspector | None = None,
    pr_inspector: PRInspector | None = None,
    autopilot_checker: AutopilotChecker | None = None,
) -> ResumeReport:
    """Inspect fleet state after restart and plan/execute recovery in <5s."""
    t0 = time.perf_counter()
    resolved_repo = Path(repo_root) if repo_root is not None else Path.cwd()
    resolved_ops = Path(ops_dir) if ops_dir is not None else resolved_repo / ".ops"
    resolved_brain = (
        Path(brain_dir)
        if brain_dir is not None
        else Path.home() / ".gemini" / "antigravity" / "brain"
    )
    current_time = now if now is not None else time.time()
    runner = command_runner or _default_command_runner

    if worktree_inspector is not None:
        worktrees = worktree_inspector(resolved_repo)
    else:
        worktrees = inspect_worktrees(resolved_repo)

    if pr_inspector is not None:
        open_prs = pr_inspector(resolved_repo)
    else:
        open_prs = inspect_open_prs(resolved_repo)

    shifts = inspect_shifts(
        ops_dir=resolved_ops,
        brain_dir=resolved_brain,
        worktrees=worktrees,
        parent_cid=parent_cid,
        stale_seconds=stale_seconds,
        now=current_time,
    )

    if autopilot_checker is not None:
        autopilot = autopilot_checker(resolved_ops, stale_seconds, current_time)
    else:
        autopilot = inspect_autopilot(
            ops_dir=resolved_ops,
            stale_seconds=stale_seconds,
            now=current_time,
        )

    zombies = [s for s in shifts if s.classification == "zombie_swarm_l3"]
    stalled = [s for s in shifts if s.classification == "stalled_l1_l2"]
    active_slots = {s.slot for s in shifts if s.classification == "healthy" and s.slot}

    planned_commands: list[list[str]] = []
    executed_commands: list[list[str]] = []

    seen_action_cids: set[str] = set()
    for zombie in zombies:
        if zombie.conversation_id in seen_action_cids:
            continue
        if zombie.slot and zombie.slot in active_slots:
            continue
        seen_action_cids.add(zombie.conversation_id)
        retire_cmd = build_zombie_retire_cmd(zombie.conversation_id)
        launch_cmd = build_zombie_launch_cmd(zombie, parent_cid=parent_cid)
        zombie.planned_actions.extend([retire_cmd, launch_cmd])
        planned_commands.extend([retire_cmd, launch_cmd])
        if auto_replace_zombies and not dry_run:
            retire_res = runner(retire_cmd)
            zombie.executed_actions.append(retire_cmd)
            executed_commands.append(retire_cmd)
            if _runner_succeeded(retire_res):
                runner(launch_cmd)
                zombie.executed_actions.append(launch_cmd)
                executed_commands.append(launch_cmd)

    for shift in stalled:
        if shift.conversation_id in seen_action_cids:
            continue
        seen_action_cids.add(shift.conversation_id)
        wake_cmd = build_wake_cmd(shift)
        shift.planned_actions.append(wake_cmd)
        planned_commands.append(wake_cmd)
        if not dry_run:
            runner(wake_cmd)
            shift.executed_actions.append(wake_cmd)
            executed_commands.append(wake_cmd)

    if not autopilot.running and autopilot.planned_action:
        planned_commands.append(autopilot.planned_action)
        if not dry_run:
            runner(autopilot.planned_action)
            autopilot.restarted = True
            executed_commands.append(autopilot.planned_action)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return ResumeReport(
        elapsed_ms=elapsed_ms,
        parent_cid=parent_cid,
        ops_dir=str(resolved_ops),
        brain_dir=str(resolved_brain),
        worktrees=worktrees,
        shifts=shifts,
        zombies=zombies,
        stalled=stalled,
        open_prs=open_prs,
        autopilot=autopilot,
        planned_commands=planned_commands,
        executed_commands=executed_commands,
        dry_run=dry_run,
        auto_replace_zombies=auto_replace_zombies,
    )
