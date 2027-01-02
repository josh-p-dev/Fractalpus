"""Living Fleet Bottleneck, RAM/Worktree & Compounding ROI Radar.

Pure Python 3.10+ stdlib module (plus internal ``fractalpus`` helpers) that
builds an honest, Bucket-A redacted snapshot of:
- Stalled lanes / active shift pressure (from real ``.ops/shifts/active/`` entries)
- Worktree, disk, and RAM headroom pressure (from real OS probes)
- SmartScript compounding vitality / ROI (from real capability ledger telemetry)
- Deterministic one-tap self-heal command hints for detected bottlenecks

Honesty Ladder invariants:
- Never fabricates counts, percentages, savings, or green statuses.
- Missing or empty ``.ops`` artifacts are reported plainly as unavailable / none recorded.
- Zero raw secrets/tokens, host paths, UUIDs/CIDs, usernames, or private IP addresses.
- Zero invented concurrency caps.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.hud.velocity_headroom_cockpit import (
    _REDACTION_KEYS,
    _merge_redactions,
    _redact_text,
    compute_velocity_headroom_snapshot,
    probe_disk_and_worktree_headroom,
)

__all__ = [
    "FleetBottleneckRadarV1",
    "build_fleet_bottleneck_radar",
    "render_fleet_bottleneck_radar_lines",
]

DEFAULT_STALL_THRESHOLD_MINUTES = 30.0
_HEARTBEAT_KEYS = (
    "heartbeat_utc",
    "last_heartbeat",
    "updated_at",
    "timestamp_utc",
    "timestamp",
    "last_seen",
)


def _sanitize(
    value: Any,
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    cleaned, delta = _redact_text(value, known_usernames=known_usernames)
    _merge_redactions(redaction_counts, delta)
    return cleaned


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_lane_heartbeat_dt(entry: Path) -> datetime | None:
    """Return the best-available heartbeat timestamp for an active shift entry."""
    candidates: list[Path] = []
    if entry.is_file() and entry.suffix.lower() == ".json":
        candidates.append(entry)
    elif entry.is_dir():
        for name in ("heartbeat.json", "state.json", "shift.json", "status.json"):
            cand = entry / name
            if cand.is_file():
                candidates.append(cand)

    for cand in candidates:
        try:
            payload = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, Mapping):
            for key in _HEARTBEAT_KEYS:
                dt = _parse_iso_dt(payload.get(key))
                if dt is not None:
                    return dt

    try:
        return datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _inspect_stalled_lanes(
    ops_dir: Path,
    *,
    now: datetime,
    stall_threshold_minutes: float,
    redaction_counts: dict[str, int],
    known_usernames: Sequence[str],
) -> dict[str, Any]:
    active_dir = ops_dir / "shifts" / "active"
    if not active_dir.is_dir():
        return {
            "available": False,
            "active_count": 0,
            "stalled_count": 0,
            "stall_threshold_minutes": float(stall_threshold_minutes),
            "lanes": [],
            "summary": "No active shift directory found; stalled-lane status unavailable.",
        }

    try:
        entries = sorted(active_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return {
            "available": False,
            "active_count": 0,
            "stalled_count": 0,
            "stall_threshold_minutes": float(stall_threshold_minutes),
            "lanes": [],
            "summary": "Active shift directory could not be read.",
        }

    active_entries = [p for p in entries if p.is_dir() or p.suffix.lower() in {".json", ".jsonl"}]
    stalled: list[dict[str, Any]] = []
    for entry in active_entries:
        hb = _extract_lane_heartbeat_dt(entry)
        if hb is None:
            continue
        age_minutes = round(max(0.0, (now - hb).total_seconds() / 60.0), 1)
        if age_minutes >= stall_threshold_minutes:
            label = _sanitize(entry.stem if entry.is_file() else entry.name, redaction_counts, known_usernames=known_usernames)
            stalled.append({"lane": label or "lane", "age_minutes": age_minutes})

    active_count = len(active_entries)
    stalled_count = len(stalled)
    if active_count == 0:
        summary = "No active lanes recorded."
    elif stalled_count == 0:
        summary = f"{active_count} active lane(s); none stalled."
    else:
        summary = f"{stalled_count} of {active_count} active lane(s) appear stalled (>={stall_threshold_minutes:.0f}m without heartbeat)."

    return {
        "available": True,
        "active_count": active_count,
        "stalled_count": stalled_count,
        "stall_threshold_minutes": float(stall_threshold_minutes),
        "lanes": stalled,
        "summary": summary,
    }


def _inspect_resource_pressure(
    repo_root: Path,
    *,
    now: datetime,
    probe_os: bool,
    os_headroom: Mapping[str, Any] | None,
    disk_headroom: Mapping[str, Any] | None,
    redaction_counts: dict[str, int],
    known_usernames: Sequence[str],
) -> dict[str, Any]:
    snap = compute_velocity_headroom_snapshot(
        trains=(),
        now=now,
        probe_os=probe_os,
        os_headroom=os_headroom,
        known_usernames=known_usernames,
    )
    _merge_redactions(redaction_counts, snap.redaction_counts)

    if disk_headroom is not None:
        disk_info = _sanitize_disk_headroom(disk_headroom, redaction_counts, known_usernames)
    elif probe_os:
        disk_info = probe_disk_and_worktree_headroom(repo_root)
    else:
        disk_info = {
            "disk_total_gb": None,
            "disk_free_gb": None,
            "disk_free_pct": None,
            "disk_source": "unavailable",
            "disk_status": "unavailable",
            "worktree_count": None,
            "worktree_source": "unavailable",
            "worktree_status": "unavailable",
        }

    parts: list[str] = []
    if snap.memory_total_mb is not None and snap.memory_available_mb is not None:
        parts.append(
            f"RAM {snap.headroom_status} ({snap.memory_available_mb:.0f}/{snap.memory_total_mb:.0f} MiB free)"
        )
    elif snap.headroom_status != "unavailable":
        parts.append(f"RAM/CPU {snap.headroom_status}")
    else:
        parts.append("RAM unavailable")

    disk_free_gb = disk_info.get("disk_free_gb")
    disk_free_pct = disk_info.get("disk_free_pct")
    disk_status = str(disk_info.get("disk_status") or "unavailable")
    if disk_free_gb is not None and disk_free_pct is not None:
        parts.append(f"disk {disk_status} ({disk_free_gb:.1f} GiB / {disk_free_pct:.1f}% free)")
    else:
        parts.append("disk unavailable")

    wt_count = disk_info.get("worktree_count")
    wt_status = str(disk_info.get("worktree_status") or "unavailable")
    if wt_count is not None:
        parts.append(f"worktrees={wt_count} ({wt_status})")
    else:
        parts.append("worktrees unavailable")

    return {
        "ram_status": snap.headroom_status,
        "cpu_count": snap.cpu_count,
        "memory_total_mb": snap.memory_total_mb,
        "memory_available_mb": snap.memory_available_mb,
        "memory_source": snap.memory_source,
        "disk_status": disk_status,
        "disk_total_gb": disk_info.get("disk_total_gb"),
        "disk_free_gb": disk_free_gb,
        "disk_free_pct": disk_free_pct,
        "disk_source": str(disk_info.get("disk_source") or "unavailable"),
        "worktree_count": wt_count,
        "worktree_status": wt_status,
        "worktree_source": str(disk_info.get("worktree_source") or "unavailable"),
        "summary": "; ".join(parts),
    }


def _sanitize_disk_headroom(
    disk_headroom: Mapping[str, Any],
    redaction_counts: dict[str, int],
    known_usernames: Sequence[str],
) -> dict[str, Any]:
    return {
        "disk_total_gb": disk_headroom.get("disk_total_gb"),
        "disk_free_gb": disk_headroom.get("disk_free_gb"),
        "disk_free_pct": disk_headroom.get("disk_free_pct"),
        "disk_source": _sanitize(
            disk_headroom.get("disk_source") or "provided",
            redaction_counts,
            known_usernames=known_usernames,
        ),
        "disk_status": _sanitize(
            disk_headroom.get("disk_status") or "unavailable",
            redaction_counts,
            known_usernames=known_usernames,
        ),
        "worktree_count": disk_headroom.get("worktree_count"),
        "worktree_source": _sanitize(
            disk_headroom.get("worktree_source") or "provided",
            redaction_counts,
            known_usernames=known_usernames,
        ),
        "worktree_status": _sanitize(
            disk_headroom.get("worktree_status") or "unavailable",
            redaction_counts,
            known_usernames=known_usernames,
        ),
    }


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _inspect_roi_vitality(
    repo_root: Path,
    ops_dir: Path,
    *,
    redaction_counts: dict[str, int],
    known_usernames: Sequence[str],
) -> dict[str, Any]:
    ledger_jsonl = ops_dir / "capability_ledger.jsonl"
    prev_jsonl = ops_dir / "capability_ledger.prev.jsonl"
    receipts_jsonl = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    ledger_json = ops_dir / "capability_ledger.json"

    if ledger_jsonl.is_file() or prev_jsonl.is_file() or receipts_jsonl.is_file():
        try:
            from fractalpus.smartscripts.ledger_bridge import (
                summarize_capability_ledger,
            )

            summary_data = summarize_capability_ledger(repo_root)
        except (ImportError, OSError, ValueError, RuntimeError):
            return {
                "available": False,
                "source": "unavailable",
                "available_count": 0,
                "enabled_count": 0,
                "invoked_count": 0,
                "effective_count": 0,
                "effectiveness_rate": None,
                "tokens_saved": 0,
                "ms_saved": 0.0,
                "usd_saved": 0.0,
                "summary": "SmartScript ledger could not be read.",
            }
        counts = summary_data.get("counts") if isinstance(summary_data.get("counts"), Mapping) else {}
        savings = summary_data.get("savings") if isinstance(summary_data.get("savings"), Mapping) else {}
        telemetry = summary_data.get("telemetry") if isinstance(summary_data.get("telemetry"), Mapping) else {}
        invoked = _safe_int(counts.get("invoked"))
        effective = _safe_int(counts.get("effective"))
        tokens_saved = _safe_int(savings.get("tokens_saved"))
        ms_saved = round(_safe_float(savings.get("ms_saved")), 2)
        usd_saved = round(_safe_float(savings.get("usd_saved")), 6)
        eff_rate = round(_safe_float(telemetry.get("effectiveness_rate")), 4) if invoked > 0 else None
        if invoked == 0 and tokens_saved == 0:
            summary = "SmartScript ledger present; no live invocations recorded yet."
        else:
            rate_str = f"{eff_rate * 100:.1f}%" if eff_rate is not None else "n/a"
            summary = (
                f"{effective}/{invoked} effective ({rate_str}); "
                f"saved ~{tokens_saved} tok / {ms_saved:.0f}ms / ${usd_saved:.4f}"
            )
        return {
            "available": True,
            "source": "capability_ledger_jsonl",
            "available_count": _safe_int(counts.get("available")),
            "enabled_count": _safe_int(counts.get("enabled")),
            "invoked_count": invoked,
            "effective_count": effective,
            "effectiveness_rate": eff_rate,
            "tokens_saved": tokens_saved,
            "ms_saved": ms_saved,
            "usd_saved": usd_saved,
            "summary": _sanitize(summary, redaction_counts, known_usernames=known_usernames),
        }

    if ledger_json.is_file():
        try:
            payload = json.loads(ledger_json.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            payload = None
        if isinstance(payload, Mapping):
            counts = payload.get("counts") if isinstance(payload.get("counts"), Mapping) else payload
            savings = payload.get("savings") if isinstance(payload.get("savings"), Mapping) else payload
            invoked = _safe_int(counts.get("invoked"))
            effective = _safe_int(counts.get("effective"))
            tokens_saved = _safe_int(savings.get("tokens_saved"))
            ms_saved = round(_safe_float(savings.get("ms_saved")), 2)
            usd_saved = round(_safe_float(savings.get("usd_saved")), 6)
            eff_rate = round(effective / invoked, 4) if invoked > 0 else None
            rate_str = f"{eff_rate * 100:.1f}%" if eff_rate is not None else "n/a"
            summary = (
                f"{effective}/{invoked} effective ({rate_str}); "
                f"saved ~{tokens_saved} tok / {ms_saved:.0f}ms / ${usd_saved:.4f}"
            )
            return {
                "available": True,
                "source": "capability_ledger_json",
                "available_count": _safe_int(counts.get("available")),
                "enabled_count": _safe_int(counts.get("enabled")),
                "invoked_count": invoked,
                "effective_count": effective,
                "effectiveness_rate": eff_rate,
                "tokens_saved": tokens_saved,
                "ms_saved": ms_saved,
                "usd_saved": usd_saved,
                "summary": _sanitize(summary, redaction_counts, known_usernames=known_usernames),
            }

    return {
        "available": False,
        "source": "unavailable",
        "available_count": 0,
        "enabled_count": 0,
        "invoked_count": 0,
        "effective_count": 0,
        "effectiveness_rate": None,
        "tokens_saved": 0,
        "ms_saved": 0.0,
        "usd_saved": 0.0,
        "summary": "No SmartScript ledger or execution telemetry recorded yet.",
    }


def _compute_bottlenecks_and_hints(
    stalled: Mapping[str, Any],
    resources: Mapping[str, Any],
    *,
    degraded_live_count: int,
) -> tuple[str, list[str], list[dict[str, str]]]:
    bottlenecks: list[str] = []
    hints: list[dict[str, str]] = []
    seen_commands: set[str] = set()

    def _add_hint(reason: str, command: str) -> None:
        if command not in seen_commands:
            seen_commands.add(command)
            hints.append({"reason": reason, "command": command})

    stalled_count = _safe_int(stalled.get("stalled_count"))
    if stalled_count > 0:
        bottlenecks.append(f"{stalled_count} stalled lane(s) detected")
        _add_hint("Clean up stale or stalled lanes", "fractalpus bus tidy")
        _add_hint("Check crash-rescue watchdog status", "fractalpus autopilot status")

    ram_status = str(resources.get("ram_status") or "unavailable")
    if ram_status == "constrained":
        bottlenecks.append("RAM headroom is constrained")
        _add_hint("Diagnose resource or daemon pressure", "fractalpus doctor")
    elif ram_status == "elevated":
        bottlenecks.append("RAM headroom is elevated")

    disk_status = str(resources.get("disk_status") or "unavailable")
    if disk_status == "constrained":
        bottlenecks.append("Disk headroom is constrained")
        _add_hint("Prune stale git worktree metadata", "git worktree prune")
    elif disk_status == "elevated":
        bottlenecks.append("Disk headroom is elevated")
        _add_hint("Prune stale git worktree metadata", "git worktree prune")

    wt_status = str(resources.get("worktree_status") or "unavailable")
    if wt_status == "high":
        wt_count = resources.get("worktree_count")
        bottlenecks.append(f"High worktree count ({wt_count})")
        _add_hint("Prune stale git worktree metadata", "git worktree prune")

    if degraded_live_count > 0:
        bottlenecks.append(f"{degraded_live_count} live degraded organ(s)")
        _add_hint("Run health diagnostics", "fractalpus doctor")

    if ram_status == "constrained" or disk_status == "constrained":
        overall = "constrained"
    elif bottlenecks:
        overall = "attention"
    elif (
        not stalled.get("available")
        and ram_status == "unavailable"
        and disk_status == "unavailable"
        and wt_status == "unavailable"
    ):
        overall = "unavailable"
    else:
        overall = "healthy"

    return overall, bottlenecks, hints


@dataclass
class FleetBottleneckRadarV1:
    """Bucket-A redacted fleet bottleneck, resource pressure & ROI radar snapshot."""

    overall_status: str
    stalled_lanes: dict[str, Any] = field(default_factory=dict)
    resource_pressure: dict[str, Any] = field(default_factory=dict)
    roi_vitality: dict[str, Any] = field(default_factory=dict)
    bottlenecks: list[str] = field(default_factory=list)
    self_heal_hints: list[dict[str, str]] = field(default_factory=list)
    redaction_counts: dict[str, int] = field(default_factory=dict)
    schema_version: str = "FleetBottleneckRadarV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "overall_status": self.overall_status,
            "stalled_lanes": dict(self.stalled_lanes),
            "resource_pressure": dict(self.resource_pressure),
            "roi_vitality": dict(self.roi_vitality),
            "bottlenecks": list(self.bottlenecks),
            "self_heal_hints": [dict(h) for h in self.self_heal_hints],
            "redaction_counts": dict(self.redaction_counts),
        }


def build_fleet_bottleneck_radar(
    repo_root: Path | str,
    *,
    now: datetime | None = None,
    stall_threshold_minutes: float = DEFAULT_STALL_THRESHOLD_MINUTES,
    probe_os: bool = True,
    os_headroom: Mapping[str, Any] | None = None,
    disk_headroom: Mapping[str, Any] | None = None,
    degraded_live_count: int = 0,
    known_usernames: Sequence[str] = (),
) -> FleetBottleneckRadarV1:
    """Build an honest, Bucket-A redacted fleet bottleneck and ROI radar."""
    root = Path(repo_root)
    ops_dir = root / ".ops"
    ref_now = now if now is not None else datetime.now(timezone.utc)
    redaction_counts: dict[str, int] = {key: 0 for key in _REDACTION_KEYS}

    stalled = _inspect_stalled_lanes(
        ops_dir,
        now=ref_now,
        stall_threshold_minutes=stall_threshold_minutes,
        redaction_counts=redaction_counts,
        known_usernames=known_usernames,
    )
    resources = _inspect_resource_pressure(
        root,
        now=ref_now,
        probe_os=probe_os,
        os_headroom=os_headroom,
        disk_headroom=disk_headroom,
        redaction_counts=redaction_counts,
        known_usernames=known_usernames,
    )
    roi = _inspect_roi_vitality(
        root,
        ops_dir,
        redaction_counts=redaction_counts,
        known_usernames=known_usernames,
    )

    overall_status, bottlenecks, hints = _compute_bottlenecks_and_hints(
        stalled,
        resources,
        degraded_live_count=max(0, int(degraded_live_count)),
    )

    return FleetBottleneckRadarV1(
        overall_status=overall_status,
        stalled_lanes=stalled,
        resource_pressure=resources,
        roi_vitality=roi,
        bottlenecks=[
            _sanitize(b, redaction_counts, known_usernames=known_usernames)
            for b in bottlenecks
        ],
        self_heal_hints=[
            {
                "reason": _sanitize(h["reason"], redaction_counts, known_usernames=known_usernames),
                "command": _sanitize(h["command"], redaction_counts, known_usernames=known_usernames),
            }
            for h in hints
        ],
        redaction_counts=redaction_counts,
        timestamp_utc=ref_now.isoformat(),
    )


def render_fleet_bottleneck_radar_lines(
    radar: FleetBottleneckRadarV1 | Mapping[str, Any],
) -> list[str]:
    """Render concise plain-English lines for the fleet bottleneck & ROI radar."""
    data = radar.to_dict() if isinstance(radar, FleetBottleneckRadarV1) else dict(radar)
    overall = str(data.get("overall_status") or "unavailable")
    stalled = data.get("stalled_lanes") if isinstance(data.get("stalled_lanes"), Mapping) else {}
    resources = data.get("resource_pressure") if isinstance(data.get("resource_pressure"), Mapping) else {}
    roi = data.get("roi_vitality") if isinstance(data.get("roi_vitality"), Mapping) else {}
    hints = data.get("self_heal_hints") if isinstance(data.get("self_heal_hints"), Sequence) else ()

    lines = [
        f"  Bottleneck Radar: {overall}",
        f"    Lanes: {stalled.get('summary') or 'Stalled-lane status unavailable.'}",
        f"    Resources: {resources.get('summary') or 'Resource pressure unavailable.'}",
        f"    SmartScript ROI: {roi.get('summary') or 'No SmartScript ledger or execution telemetry recorded yet.'}",
    ]
    if hints:
        hint_cmds = ", ".join(
            str(h.get("command") or "").strip()
            for h in hints
            if isinstance(h, Mapping) and str(h.get("command") or "").strip()
        )
        if hint_cmds:
            lines.append(f"    Self-heal hints: {hint_cmds}")
    return lines
