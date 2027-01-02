"""Live Multi-Train Velocity & OS Headroom Cockpit Renderer.

Pure Python 3.10+ stdlib module (plus internal ``fractalpus`` helpers) that
computes multi-train PR velocity and OS CPU/memory headroom without third-party
dependencies or invented concurrency caps, and renders an ANSI-safe, plain-English,
Bucket-A redacted cockpit panel.

Honesty Ladder invariants:
- Never fabricates throughput rates, CPU load, or memory figures.
- Missing OS probes or empty train inputs are reported plainly as unavailable.
- Zero secrets, private IP literals, raw UUID/CID soup, or local host paths.
- Zero invented concurrency caps.
"""

from __future__ import annotations

import ctypes
import ipaddress
import os
import re
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.humanizer.mission_control_narrator import redact_mission_text

__all__ = [
    "VelocityHeadroomSnapshot",
    "compute_velocity_headroom_snapshot",
    "probe_disk_and_worktree_headroom",
    "render_velocity_headroom_panel",
]

_REDACTION_KEYS = ("secrets", "paths", "uuids", "usernames", "private_ips")

_IPV4_CANDIDATE_RE = re.compile(r"(?<![0-9.])(\d{1,3}(?:\.\d{1,3}){3})(?![0-9.])")
_IPV6_CANDIDATE_RE = re.compile(
    r"(?<![0-9A-Fa-f:])("
    r"::1"
    r"|[fF][cCdD][0-9A-Fa-f]{2}:[0-9A-Fa-f:]+"
    r"|[fF][eE][89aAbB][0-9A-Fa-f]:[0-9A-Fa-f:]+"
    r")(?![0-9A-Fa-f:])"
)

_ACTIVE_STATUSES = frozenset({"active", "running", "merging", "busy", "in_progress", "in-progress"})
_ANSI_RESET = "\x1b[0m"
_ANSI_BOLD = "\x1b[1m"
_ANSI_GREEN = "\x1b[32m"
_ANSI_YELLOW = "\x1b[33m"
_ANSI_RED = "\x1b[31m"
_ANSI_CYAN = "\x1b[36m"


def _merge_redactions(target: dict[str, int], delta: Mapping[str, int]) -> None:
    for key in _REDACTION_KEYS:
        target[key] = target.get(key, 0) + int(delta.get(key, 0))


def _is_private_ip_str(candidate: str) -> bool:
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local)


def _redact_text(
    value: Any,
    *,
    known_usernames: Sequence[str] = (),
) -> tuple[str, dict[str, int]]:
    cleaned, base_counts = redact_mission_text(value, known_usernames=known_usernames)
    counts: dict[str, int] = {
        "secrets": int(base_counts.get("secrets", 0)),
        "paths": int(base_counts.get("paths", 0)),
        "uuids": int(base_counts.get("uuids", 0)),
        "usernames": int(base_counts.get("usernames", 0)),
        "private_ips": 0,
    }

    def _replace_ip(match: re.Match[str]) -> str:
        token = match.group(1)
        if _is_private_ip_str(token):
            counts["private_ips"] += 1
            return "[redacted ip]"
        return token

    cleaned = _IPV6_CANDIDATE_RE.sub(_replace_ip, cleaned)
    cleaned = _IPV4_CANDIDATE_RE.sub(_replace_ip, cleaned)
    return cleaned.strip(), counts


def _sanitize(
    value: Any,
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    cleaned, delta = _redact_text(value, known_usernames=known_usernames)
    _merge_redactions(redaction_counts, delta)
    return cleaned


def _probe_windows_memory() -> tuple[float | None, float | None, str]:
    if sys.platform != "win32":
        return None, None, "unavailable"

    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    try:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        if not ok:
            return None, None, "unavailable"
        mib = 1024.0 * 1024.0
        return round(status.ullTotalPhys / mib, 1), round(status.ullAvailPhys / mib, 1), "windows_global_memory_status"
    except (AttributeError, OSError, ValueError):
        return None, None, "unavailable"


def _probe_proc_meminfo() -> tuple[float | None, float | None, str]:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None, None, "unavailable"
    total_kb: float | None = None
    avail_kb: float | None = None
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2:
                    total_kb = float(parts[1])
            elif line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2:
                    avail_kb = float(parts[1])
    except (OSError, UnicodeDecodeError, ValueError):
        return None, None, "unavailable"
    if total_kb is None and avail_kb is None:
        return None, None, "unavailable"
    total_mb = round(total_kb / 1024.0, 1) if total_kb is not None else None
    avail_mb = round(avail_kb / 1024.0, 1) if avail_kb is not None else None
    return total_mb, avail_mb, "proc_meminfo"


def _probe_os_headroom() -> dict[str, Any]:
    cpu_raw = os.cpu_count()
    cpu_count: int | None = int(cpu_raw) if isinstance(cpu_raw, int) and cpu_raw > 0 else None

    load_avg_1m: float | None = None
    if hasattr(os, "getloadavg"):
        try:
            load_avg_1m = round(float(os.getloadavg()[0]), 2)
        except OSError:
            load_avg_1m = None

    total_mb, avail_mb, mem_source = _probe_windows_memory()
    if mem_source == "unavailable":
        total_mb, avail_mb, mem_source = _probe_proc_meminfo()

    headroom_status = "unavailable"
    if total_mb is not None and avail_mb is not None and total_mb > 0:
        avail_ratio = avail_mb / total_mb
        if avail_ratio >= 0.25:
            headroom_status = "healthy"
        elif avail_ratio >= 0.12:
            headroom_status = "elevated"
        else:
            headroom_status = "constrained"
    elif load_avg_1m is not None and cpu_count is not None and cpu_count > 0:
        load_ratio = load_avg_1m / cpu_count
        if load_ratio < 0.75:
            headroom_status = "healthy"
        elif load_ratio < 1.25:
            headroom_status = "elevated"
        else:
            headroom_status = "constrained"

    return {
        "cpu_count": cpu_count,
        "load_avg_1m": load_avg_1m,
        "memory_total_mb": total_mb,
        "memory_available_mb": avail_mb,
        "memory_source": mem_source,
        "headroom_status": headroom_status,
    }


def _resolve_git_worktrees_dir(repo_root: Path) -> Path | None:
    """Resolve the ``worktrees`` directory for a repo or linked worktree."""
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git / "worktrees"
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if content.startswith("gitdir:"):
            gitdir_raw = content[len("gitdir:"):].strip()
            gitdir = Path(gitdir_raw)
            if not gitdir.is_absolute():
                gitdir = (repo_root / gitdir).resolve()
            commondir_file = gitdir / "commondir"
            if commondir_file.is_file():
                try:
                    common_raw = commondir_file.read_text(encoding="utf-8").strip()
                    common_dir = Path(common_raw)
                    if not common_dir.is_absolute():
                        common_dir = (gitdir / common_dir).resolve()
                    return common_dir / "worktrees"
                except (OSError, UnicodeDecodeError):
                    return None
            if gitdir.parent.name == "worktrees":
                return gitdir.parent
    return None


def probe_disk_and_worktree_headroom(repo_root: Path | str) -> dict[str, Any]:
    """Probe real disk space headroom and linked git worktree count.

    Honesty Ladder: returns ``None`` / ``"unavailable"`` when the OS or ``.git``
    metadata cannot be read; never fabricates figures or caps concurrency.
    """
    root = Path(repo_root)
    disk_total_gb: float | None = None
    disk_free_gb: float | None = None
    disk_free_pct: float | None = None
    disk_status = "unavailable"
    disk_source = "unavailable"

    probe_target = root if root.exists() else root.parent
    if probe_target.exists():
        try:
            usage = shutil.disk_usage(probe_target)
            gib = 1024.0 * 1024.0 * 1024.0
            if usage.total > 0:
                disk_total_gb = round(usage.total / gib, 1)
                disk_free_gb = round(usage.free / gib, 1)
                disk_free_pct = round((usage.free / usage.total) * 100.0, 1)
                disk_source = "shutil_disk_usage"
                if disk_free_pct >= 15.0:
                    disk_status = "healthy"
                elif disk_free_pct >= 5.0:
                    disk_status = "elevated"
                else:
                    disk_status = "constrained"
        except OSError:
            pass

    worktree_count: int | None = None
    worktree_source = "unavailable"
    worktree_status = "unavailable"
    wt_dir = _resolve_git_worktrees_dir(root)
    if wt_dir is not None:
        try:
            if wt_dir.is_dir():
                linked = sum(1 for entry in wt_dir.iterdir() if entry.is_dir())
            else:
                linked = 0
            worktree_count = 1 + linked
            worktree_source = "git_worktrees_dir"
            if worktree_count >= 15:
                worktree_status = "high"
            else:
                worktree_status = "normal"
        except OSError:
            pass

    return {
        "disk_total_gb": disk_total_gb,
        "disk_free_gb": disk_free_gb,
        "disk_free_pct": disk_free_pct,
        "disk_source": disk_source,
        "disk_status": disk_status,
        "worktree_count": worktree_count,
        "worktree_source": worktree_source,
        "worktree_status": worktree_status,
    }


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


@dataclass
class VelocityHeadroomSnapshot:
    """Bucket-A redacted snapshot of multi-train velocity and OS headroom."""

    schema_version: str = "VelocityHeadroomSnapshotV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    train_count: int = 0
    active_train_count: int = 0
    total_prs_merged: int = 0
    total_epics_closed: int = 0
    window_minutes: float | None = None
    prs_per_minute: float | None = None
    prs_per_hour: float | None = None
    trains: list[dict[str, Any]] = field(default_factory=list)
    cpu_count: int | None = None
    load_avg_1m: float | None = None
    memory_total_mb: float | None = None
    memory_available_mb: float | None = None
    memory_source: str = "unavailable"
    headroom_status: str = "unavailable"
    redaction_counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "train_count": self.train_count,
            "active_train_count": self.active_train_count,
            "total_prs_merged": self.total_prs_merged,
            "total_epics_closed": self.total_epics_closed,
            "window_minutes": self.window_minutes,
            "prs_per_minute": self.prs_per_minute,
            "prs_per_hour": self.prs_per_hour,
            "trains": [dict(t) for t in self.trains],
            "cpu_count": self.cpu_count,
            "load_avg_1m": self.load_avg_1m,
            "memory_total_mb": self.memory_total_mb,
            "memory_available_mb": self.memory_available_mb,
            "memory_source": self.memory_source,
            "headroom_status": self.headroom_status,
            "redaction_counts": dict(self.redaction_counts),
        }


def compute_velocity_headroom_snapshot(
    *,
    trains: Sequence[Mapping[str, Any]] | None = None,
    window_minutes: float | None = None,
    now: datetime | None = None,
    probe_os: bool = True,
    os_headroom: Mapping[str, Any] | None = None,
    known_usernames: Sequence[str] = (),
) -> VelocityHeadroomSnapshot:
    """Compute a live multi-train velocity and OS headroom snapshot.

    Follows the Honesty Ladder: never fabricates velocity rates when no
    positive observation window is supplied, and never invents OS figures.
    """
    ref_now = now if now is not None else datetime.now(timezone.utc)
    redaction_counts: dict[str, int] = {key: 0 for key in _REDACTION_KEYS}

    sanitized_trains: list[dict[str, Any]] = []
    total_prs_merged = 0
    total_epics_closed = 0
    active_train_count = 0

    for item in trains or ():
        if not isinstance(item, Mapping):
            continue
        name = _sanitize(
            item.get("name") or item.get("train") or "train",
            redaction_counts,
            known_usernames=known_usernames,
        )
        status = _sanitize(
            item.get("status") or "unknown",
            redaction_counts,
            known_usernames=known_usernames,
        )
        prs_merged = _safe_int(item.get("prs_merged"))
        epics_closed = _safe_int(item.get("epics_closed"))
        total_prs_merged += prs_merged
        total_epics_closed += epics_closed
        if status.lower() in _ACTIVE_STATUSES:
            active_train_count += 1
        sanitized_trains.append(
            {
                "name": name,
                "status": status,
                "prs_merged": prs_merged,
                "epics_closed": epics_closed,
            }
        )

    valid_window = _safe_float(window_minutes)
    prs_per_minute: float | None = None
    prs_per_hour: float | None = None
    if valid_window is not None and sanitized_trains:
        prs_per_minute = round(total_prs_merged / valid_window, 2)
        prs_per_hour = round((total_prs_merged / valid_window) * 60.0, 2)

    if os_headroom is not None:
        cpu_count = _safe_int(os_headroom.get("cpu_count")) or None
        load_avg_1m = _safe_float(os_headroom.get("load_avg_1m"))
        memory_total_mb = _safe_float(os_headroom.get("memory_total_mb"))
        memory_available_mb = _safe_float(os_headroom.get("memory_available_mb"))
        memory_source = _sanitize(
            os_headroom.get("memory_source") or "provided",
            redaction_counts,
            known_usernames=known_usernames,
        )
        headroom_status = _sanitize(
            os_headroom.get("headroom_status") or "unavailable",
            redaction_counts,
            known_usernames=known_usernames,
        )
    elif probe_os:
        probed = _probe_os_headroom()
        cpu_count = probed["cpu_count"]
        load_avg_1m = probed["load_avg_1m"]
        memory_total_mb = probed["memory_total_mb"]
        memory_available_mb = probed["memory_available_mb"]
        memory_source = probed["memory_source"]
        headroom_status = probed["headroom_status"]
    else:
        cpu_count = None
        load_avg_1m = None
        memory_total_mb = None
        memory_available_mb = None
        memory_source = "unavailable"
        headroom_status = "unavailable"

    return VelocityHeadroomSnapshot(
        timestamp_utc=ref_now.isoformat(),
        train_count=len(sanitized_trains),
        active_train_count=active_train_count,
        total_prs_merged=total_prs_merged,
        total_epics_closed=total_epics_closed,
        window_minutes=valid_window,
        prs_per_minute=prs_per_minute,
        prs_per_hour=prs_per_hour,
        trains=sanitized_trains,
        cpu_count=cpu_count,
        load_avg_1m=load_avg_1m,
        memory_total_mb=memory_total_mb,
        memory_available_mb=memory_available_mb,
        memory_source=memory_source,
        headroom_status=headroom_status,
        redaction_counts=redaction_counts,
    )


def _colorize(text: str, color: str, *, use_ansi: bool) -> str:
    if not use_ansi:
        return text
    return f"{color}{text}{_ANSI_RESET}"


def render_velocity_headroom_panel(
    snapshot: VelocityHeadroomSnapshot | Mapping[str, Any],
    *,
    width: int = 78,
    use_ansi: bool = False,
    json_path: Path | str | None = None,
    known_usernames: Sequence[str] = (),
) -> str:
    """Render an ANSI-safe, plain-English, Bucket-A redacted cockpit panel.

    When ``json_path`` is provided, atomically writes the snapshot JSON dict
    to that path via ``fractalpus.fs_atomic.atomic_write_json``.
    """
    raw = snapshot.to_dict() if isinstance(snapshot, VelocityHeadroomSnapshot) else dict(snapshot)
    redaction_counts: dict[str, int] = {key: 0 for key in _REDACTION_KEYS}
    existing_redactions = raw.get("redaction_counts")
    if isinstance(existing_redactions, Mapping):
        _merge_redactions(redaction_counts, existing_redactions)

    train_count = _safe_int(raw.get("train_count"))
    active_count = _safe_int(raw.get("active_train_count"))
    total_prs = _safe_int(raw.get("total_prs_merged"))
    total_epics = _safe_int(raw.get("total_epics_closed"))
    prs_per_min = raw.get("prs_per_minute")
    prs_per_hour = raw.get("prs_per_hour")
    cpu_count = raw.get("cpu_count")
    load_avg_1m = raw.get("load_avg_1m")
    mem_total = raw.get("memory_total_mb")
    mem_avail = raw.get("memory_available_mb")
    headroom_status = _sanitize(
        raw.get("headroom_status") or "unavailable",
        redaction_counts,
        known_usernames=known_usernames,
    )

    if json_path is not None:
        export_payload = dict(raw)
        export_payload["redaction_counts"] = dict(redaction_counts)
        atomic_write_json(Path(json_path), export_payload)

    panel_width = max(40, int(width))
    rule = "-" * panel_width
    title = _colorize("Velocity & OS Headroom Cockpit", _ANSI_BOLD + _ANSI_CYAN, use_ansi=use_ansi)

    if train_count == 0:
        velocity_line = "  Velocity: no merge trains reporting."
    elif prs_per_min is not None and prs_per_hour is not None:
        velocity_line = (
            f"  Velocity: {train_count} train(s) ({active_count} active) | "
            f"{total_prs} PR(s) merged, {total_epics} epic(s) closed | "
            f"{prs_per_min}/min ({prs_per_hour}/hr)"
        )
    else:
        velocity_line = (
            f"  Velocity: {train_count} train(s) ({active_count} active) | "
            f"{total_prs} PR(s) merged, {total_epics} epic(s) closed | rate unavailable"
        )

    cpu_part = f"CPU={cpu_count}" if cpu_count is not None else "CPU=unavailable"
    if load_avg_1m is not None:
        cpu_part += f" (load1m={load_avg_1m})"
    if mem_total is not None and mem_avail is not None:
        mem_part = f"RAM={mem_avail:.0f}/{mem_total:.0f} MiB free"
    else:
        mem_part = "RAM=unavailable"

    status_color = _ANSI_GREEN if headroom_status == "healthy" else _ANSI_YELLOW if headroom_status == "elevated" else _ANSI_RED
    status_label = _colorize(headroom_status, status_color, use_ansi=use_ansi) if headroom_status != "unavailable" else "unavailable"
    headroom_line = f"  Headroom: {status_label} | {cpu_part} | {mem_part}"

    lines = [rule, title, _sanitize(velocity_line, redaction_counts, known_usernames=known_usernames) if not use_ansi else velocity_line, headroom_line]

    trains_raw = raw.get("trains")
    if isinstance(trains_raw, Sequence) and not isinstance(trains_raw, (str, bytes)):
        for item in trains_raw:
            if not isinstance(item, Mapping):
                continue
            name = _sanitize(item.get("name") or "train", redaction_counts, known_usernames=known_usernames)
            status = _sanitize(item.get("status") or "unknown", redaction_counts, known_usernames=known_usernames)
            merged = _safe_int(item.get("prs_merged"))
            lines.append(f"    - {name}: {status} ({merged} PR(s) merged)")

    lines.append(rule)
    return "\n".join(lines)
