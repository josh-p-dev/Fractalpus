"""Unified Live Plain-English Operator Status & Swarm HUD Surfacer.

Pure Python 3.10+ stdlib module (plus internal ``fractalpus`` modules) that
composes multi-train throughput, visible pinned tentacles, degraded organs
(live vs. historical), and recent releases into a single Bucket-A redacted,
zero-jargon operator status projection.

Honesty Ladder invariants:
- Never fabricates counts, release tags, or green statuses.
- Missing or empty `.ops` data is rendered plainly as unavailable or none recorded.
- Zero raw UUID/CID soup, local host paths, usernames, secrets/tokens, or private IPs.
- Zero invented concurrency caps.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text
from fractalpus.hud.bottleneck_radar import (
    build_fleet_bottleneck_radar,
    render_fleet_bottleneck_radar_lines,
)
from fractalpus.hud.executive_swarm_digest import build_executive_swarm_digest
from fractalpus.hud.sidebar_tentacle_hud import load_sidebar_tentacle_hud
from fractalpus.hud.velocity_headroom_cockpit import (
    compute_velocity_headroom_snapshot,
    render_velocity_headroom_panel,
)
from fractalpus.humanizer.mission_control_narrator import redact_mission_text

__all__ = [
    "LiveOperatorStatusV1",
    "build_live_operator_status",
    "export_live_operator_status",
    "format_live_operator_status",
    "format_live_operator_status_lines",
    "redact_operator_text",
]

_REDACTION_KEYS = ("secrets", "paths", "uuids", "usernames", "private_ips")

_IPV4_CANDIDATE_RE = re.compile(
    r"(?<![0-9.])(\d{1,3}(?:\.\d{1,3}){3})(?![0-9.])"
)
_IPV6_CANDIDATE_RE = re.compile(
    r"(?<![0-9A-Fa-f:])("
    r"::1"
    r"|[fF][cCdD][0-9A-Fa-f]{2}:[0-9A-Fa-f:]+"
    r"|[fF][eE][89aAbB][0-9A-Fa-f]:[0-9A-Fa-f:]+"
    r")(?![0-9A-Fa-f:])"
)

def _merge_redactions(target: dict[str, int], delta: Mapping[str, int]) -> None:
    for key in _REDACTION_KEYS:
        target[key] = target.get(key, 0) + int(delta.get(key, 0))


def _is_private_ip_str(candidate: str) -> bool:
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local)


def redact_operator_text(
    value: Any,
    *,
    known_usernames: Sequence[str] = (),
) -> tuple[str, dict[str, int]]:
    """Redact Bucket-A fields including private IPv4/IPv6 addresses.

    Reuses ``redact_mission_text`` for secrets, host paths, emails, usernames,
    and raw UUIDs/CIDs, then scrubs private/loopback/link-local IP addresses.
    """
    cleaned, base_counts = redact_mission_text(value, known_usernames=known_usernames)
    counts: dict[str, int] = {
        "secrets": int(base_counts.get("secrets", 0)),
        "paths": int(base_counts.get("paths", 0)),
        "uuids": int(base_counts.get("uuids", 0)),
        "usernames": int(base_counts.get("usernames", 0)),
        "private_ips": 0,
    }

    def _replace_v4(match: re.Match[str]) -> str:
        token = match.group(1)
        if _is_private_ip_str(token):
            counts["private_ips"] += 1
            return "[redacted ip]"
        return token

    def _replace_v6(match: re.Match[str]) -> str:
        token = match.group(1)
        if _is_private_ip_str(token):
            counts["private_ips"] += 1
            return "[redacted ip]"
        return token

    cleaned = _IPV6_CANDIDATE_RE.sub(_replace_v6, cleaned)
    cleaned = _IPV4_CANDIDATE_RE.sub(_replace_v4, cleaned)
    return cleaned.strip(), counts


def _sanitize(
    value: Any,
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    cleaned, delta = redact_operator_text(value, known_usernames=known_usernames)
    _merge_redactions(redaction_counts, delta)
    return cleaned


def _read_json_if_present(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _extract_trains_and_releases(
    ops_dir: Path,
    *,
    trains: Sequence[Mapping[str, Any]] | None,
    releases: Sequence[Mapping[str, Any]] | None,
    closed_epics: Sequence[Mapping[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    resolved_trains: list[dict[str, Any]] = []
    if trains is not None:
        resolved_trains = [dict(t) for t in trains if isinstance(t, Mapping)]
    else:
        for rel in ("release_train.json", "merge_trains.json", "swarm_digest.json"):
            payload = _read_json_if_present(ops_dir / rel)
            if isinstance(payload, dict) and isinstance(payload.get("trains"), list):
                resolved_trains = [dict(t) for t in payload["trains"] if isinstance(t, Mapping)]
                break

    resolved_releases: list[dict[str, Any]] = []
    if releases is not None:
        resolved_releases = [dict(r) for r in releases if isinstance(r, Mapping)]
    else:
        for rel in ("releases.json", "swarm_digest.json", "release_history.json"):
            payload = _read_json_if_present(ops_dir / rel)
            if isinstance(payload, dict):
                cand = payload.get("releases") or payload.get("release_cadence")
                if isinstance(cand, list):
                    resolved_releases = [dict(r) for r in cand if isinstance(r, Mapping)]
                    break
            elif isinstance(payload, list):
                resolved_releases = [dict(r) for r in payload if isinstance(r, Mapping)]
                break

    resolved_epics: list[dict[str, Any]] = []
    if closed_epics is not None:
        resolved_epics = [dict(e) for e in closed_epics if isinstance(e, Mapping)]
    else:
        payload = _read_json_if_present(ops_dir / "swarm_digest.json")
        if isinstance(payload, dict) and isinstance(payload.get("closed_epics"), list):
            resolved_epics = [dict(e) for e in payload["closed_epics"] if isinstance(e, Mapping)]

    return resolved_trains, resolved_releases, resolved_epics


def _build_degraded_section(
    ops_dir: Path,
    *,
    now: datetime,
    redaction_counts: dict[str, int],
    known_usernames: Sequence[str],
) -> dict[str, Any]:
    if not ops_dir.is_dir():
        return {
            "available": False,
            "live_count": 0,
            "historical_count": 0,
            "total_records": 0,
            "live_organs": [],
            "summary": "No operational state directory found; degraded organ health unavailable.",
        }

    try:
        from fractalpus.feedback.deep_synthesizer import _synthesize_degraded_organs

        degraded = _synthesize_degraded_organs(ops_dir, now=now)
    except (ImportError, OSError, ValueError, RuntimeError):
        return {
            "available": False,
            "live_count": 0,
            "historical_count": 0,
            "total_records": 0,
            "live_organs": [],
            "summary": "Degraded organ health could not be read.",
        }

    live_items = degraded.get("live", []) if isinstance(degraded, Mapping) else []
    stale_items = degraded.get("stale", []) if isinstance(degraded, Mapping) else []
    total_records = int(degraded.get("total_records", 0)) if isinstance(degraded, Mapping) else 0

    sanitized_live: list[dict[str, Any]] = []
    for item in live_items:
        if not isinstance(item, Mapping):
            continue
        organ = _sanitize(item.get("organ") or item.get("name") or "unknown", redaction_counts, known_usernames=known_usernames)
        reason = _sanitize(item.get("reason") or item.get("summary") or "", redaction_counts, known_usernames=known_usernames)
        sanitized_live.append({"organ": organ, "reason": reason})

    live_count = len(sanitized_live)
    historical_count = len(stale_items)
    if live_count == 0 and historical_count == 0:
        summary = "No degraded organs recorded."
    elif live_count == 0:
        summary = f"No live degraded organs ({historical_count} historical)."
    else:
        summary = f"{live_count} live degraded organ(s) need attention ({historical_count} historical)."

    return {
        "available": True,
        "live_count": live_count,
        "historical_count": historical_count,
        "total_records": total_records,
        "live_organs": sanitized_live,
        "summary": summary,
    }


def _build_tentacles_section(
    ops_dir: Path,
    *,
    redaction_counts: dict[str, int],
    known_usernames: Sequence[str],
) -> dict[str, Any]:
    if not ops_dir.is_dir():
        return {
            "available": False,
            "pinned_count": 0,
            "l0_count": 0,
            "l1_count": 0,
            "child_count": 0,
            "orphan_count": 0,
            "pinned": [],
            "summary": "No pinned tentacles recorded (operational state directory missing).",
        }

    hud = load_sidebar_tentacle_hud(ops_dir)
    summary_raw = hud.get("summary") if isinstance(hud.get("summary"), Mapping) else {}
    pinned_raw = hud.get("pinned_tentacles") if isinstance(hud.get("pinned_tentacles"), list) else []

    pinned: list[dict[str, Any]] = []
    for tentacle in pinned_raw:
        if not isinstance(tentacle, Mapping):
            continue
        pinned.append(
            {
                "slug": _sanitize(tentacle.get("slug") or "unknown", redaction_counts, known_usernames=known_usernames),
                "level": _sanitize(tentacle.get("level") or "", redaction_counts, known_usernames=known_usernames),
                "role_label": _sanitize(tentacle.get("role_label") or "", redaction_counts, known_usernames=known_usernames),
                "status": _sanitize(tentacle.get("status") or "unknown", redaction_counts, known_usernames=known_usernames),
            }
        )

    pinned_count = int(summary_raw.get("pinned_count", len(pinned)))
    l0_count = int(summary_raw.get("l0_count", 0))
    l1_count = int(summary_raw.get("l1_count", 0))
    child_count = int(summary_raw.get("child_count", 0))
    orphan_count = int(summary_raw.get("orphan_count", 0))

    if pinned_count == 0:
        summary = "No active pinned tentacles recorded."
    else:
        summary = f"{pinned_count} pinned tentacle(s) active (L0={l0_count}, L1={l1_count}, children={child_count})."

    return {
        "available": True,
        "pinned_count": pinned_count,
        "l0_count": l0_count,
        "l1_count": l1_count,
        "child_count": child_count,
        "orphan_count": orphan_count,
        "pinned": pinned,
        "summary": summary,
    }


def _build_throughput_and_releases(
    ops_dir: Path,
    *,
    trains: Sequence[Mapping[str, Any]] | None,
    releases: Sequence[Mapping[str, Any]] | None,
    closed_epics: Sequence[Mapping[str, Any]] | None,
    redaction_counts: dict[str, int],
    known_usernames: Sequence[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved_trains, resolved_releases, resolved_epics = _extract_trains_and_releases(
        ops_dir,
        trains=trains,
        releases=releases,
        closed_epics=closed_epics,
    )

    if not resolved_trains and not resolved_releases and not resolved_epics:
        throughput = {
            "available": False,
            "train_count": 0,
            "total_prs_merged": 0,
            "total_epics_closed": 0,
            "trains": [],
            "summary": "No active merge train throughput recorded.",
        }
        releases_section = {
            "available": False,
            "count": 0,
            "items": [],
            "summary": "No recent releases recorded.",
        }
        return throughput, releases_section

    digest = build_executive_swarm_digest(
        trains=resolved_trains,
        closed_epics=resolved_epics,
        releases=resolved_releases,
        known_usernames=known_usernames,
    )
    _merge_redactions(redaction_counts, digest.redaction_counts)

    sanitized_trains: list[dict[str, Any]] = []
    for item in digest.trains:
        if not isinstance(item, Mapping):
            continue
        sanitized_trains.append(
            {
                "name": _sanitize(item.get("name") or item.get("train") or "train", redaction_counts, known_usernames=known_usernames),
                "prs_merged": int(item.get("prs_merged", 0) or 0),
                "status": _sanitize(item.get("status") or "unknown", redaction_counts, known_usernames=known_usernames),
            }
        )

    if sanitized_trains:
        t_summary = (
            f"{len(sanitized_trains)} train(s) reporting; "
            f"{digest.total_prs_merged} PR(s) merged, {digest.total_epics_closed} epic(s) closed."
        )
    else:
        t_summary = "No active merge train throughput recorded."

    throughput = {
        "available": bool(sanitized_trains),
        "train_count": len(sanitized_trains),
        "total_prs_merged": int(digest.total_prs_merged),
        "total_epics_closed": int(digest.total_epics_closed),
        "trains": sanitized_trains,
        "summary": t_summary,
    }

    sanitized_releases: list[dict[str, Any]] = []
    for rel in digest.release_cadence:
        if not isinstance(rel, Mapping):
            continue
        tag = _sanitize(rel.get("tag") or rel.get("version") or "", redaction_counts, known_usernames=known_usernames)
        if not tag:
            continue
        note = _sanitize(rel.get("summary") or rel.get("note") or "", redaction_counts, known_usernames=known_usernames)
        sanitized_releases.append({"tag": tag, "summary": note})

    if sanitized_releases:
        r_summary = f"{len(sanitized_releases)} recent release(s): " + ", ".join(
            item["tag"] for item in sanitized_releases
        )
    else:
        r_summary = "No recent releases recorded."

    releases_section = {
        "available": bool(sanitized_releases),
        "count": len(sanitized_releases),
        "items": sanitized_releases,
        "summary": r_summary,
    }
    return throughput, releases_section


@dataclass
class LiveOperatorStatusV1:
    """Unified, Bucket-A redacted operator status & swarm HUD projection."""

    headline: str
    throughput: dict[str, Any] = field(default_factory=dict)
    tentacles: dict[str, Any] = field(default_factory=dict)
    degraded_organs: dict[str, Any] = field(default_factory=dict)
    releases: dict[str, Any] = field(default_factory=dict)
    velocity_headroom: dict[str, Any] = field(default_factory=dict)
    bottleneck_radar: dict[str, Any] = field(default_factory=dict)
    redaction_counts: dict[str, int] = field(default_factory=dict)
    schema_version: str = "LiveOperatorStatusV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "headline": self.headline,
            "throughput": dict(self.throughput),
            "tentacles": dict(self.tentacles),
            "degraded_organs": dict(self.degraded_organs),
            "releases": dict(self.releases),
            "velocity_headroom": dict(self.velocity_headroom),
            "bottleneck_radar": dict(self.bottleneck_radar),
            "redaction_counts": dict(self.redaction_counts),
        }


def build_live_operator_status(
    repo_root: Path | str,
    *,
    now: datetime | None = None,
    trains: Sequence[Mapping[str, Any]] | None = None,
    releases: Sequence[Mapping[str, Any]] | None = None,
    closed_epics: Sequence[Mapping[str, Any]] | None = None,
    known_usernames: Sequence[str] = (),
) -> LiveOperatorStatusV1:
    """Build a unified plain-English operator status & swarm HUD projection."""
    root = Path(repo_root)
    ops_dir = root / ".ops"
    ref_now = now if now is not None else datetime.now(timezone.utc)
    redaction_counts: dict[str, int] = {key: 0 for key in _REDACTION_KEYS}

    throughput, releases_section = _build_throughput_and_releases(
        ops_dir,
        trains=trains,
        releases=releases,
        closed_epics=closed_epics,
        redaction_counts=redaction_counts,
        known_usernames=known_usernames,
    )
    tentacles = _build_tentacles_section(
        ops_dir,
        redaction_counts=redaction_counts,
        known_usernames=known_usernames,
    )
    degraded = _build_degraded_section(
        ops_dir,
        now=ref_now,
        redaction_counts=redaction_counts,
        known_usernames=known_usernames,
    )

    if not ops_dir.is_dir() and not throughput["available"] and not releases_section["available"]:
        headline = "Operator status: no live operational state recorded yet."
    elif degraded["live_count"] > 0:
        headline = f"Operator status: {degraded['live_count']} live degraded organ(s) need attention."
    elif throughput["available"] or tentacles["pinned_count"] > 0:
        headline = (
            f"Operator status: {tentacles['pinned_count']} pinned tentacle(s), "
            f"{throughput['train_count']} active train(s)."
        )
    else:
        headline = "Operator status: idle (no active trains or pinned tentacles recorded)."

    headline = _sanitize(headline, redaction_counts, known_usernames=known_usernames)
    velocity_snapshot = compute_velocity_headroom_snapshot(
        trains=throughput.get("trains") if isinstance(throughput.get("trains"), Sequence) else (),
        now=ref_now,
        known_usernames=known_usernames,
    )
    _merge_redactions(redaction_counts, velocity_snapshot.redaction_counts)
    velocity_headroom = velocity_snapshot.to_dict()
    velocity_headroom["panel"] = render_velocity_headroom_panel(
        velocity_snapshot,
        use_ansi=False,
        known_usernames=known_usernames,
    )
    radar = build_fleet_bottleneck_radar(
        root,
        now=ref_now,
        degraded_live_count=int(degraded.get("live_count", 0)),
        known_usernames=known_usernames,
    )
    _merge_redactions(redaction_counts, radar.redaction_counts)

    return LiveOperatorStatusV1(
        headline=headline,
        throughput=throughput,
        tentacles=tentacles,
        degraded_organs=degraded,
        releases=releases_section,
        velocity_headroom=velocity_headroom,
        bottleneck_radar=radar.to_dict(),
        redaction_counts=redaction_counts,
        timestamp_utc=ref_now.isoformat(),
    )


def format_live_operator_status_lines(status: LiveOperatorStatusV1 | Mapping[str, Any]) -> list[str]:
    """Render compact, zero-jargon plain-English lines for operator display."""
    data = status.to_dict() if isinstance(status, LiveOperatorStatusV1) else dict(status)
    throughput = data.get("throughput") if isinstance(data.get("throughput"), Mapping) else {}
    tentacles = data.get("tentacles") if isinstance(data.get("tentacles"), Mapping) else {}
    degraded = data.get("degraded_organs") if isinstance(data.get("degraded_organs"), Mapping) else {}
    releases = data.get("releases") if isinstance(data.get("releases"), Mapping) else {}

    lines = [
        str(data.get("headline") or "Operator status unavailable."),
        f"  Trains: {throughput.get('summary') or 'No active merge train throughput recorded.'}",
        f"  Tentacles: {tentacles.get('summary') or 'No active pinned tentacles recorded.'}",
        f"  Health: {degraded.get('summary') or 'No degraded organs recorded.'}",
        f"  Releases: {releases.get('summary') or 'No recent releases recorded.'}",
    ]
    vh = data.get("velocity_headroom") if isinstance(data.get("velocity_headroom"), Mapping) else {}
    if vh:
        vh_status = vh.get("headroom_status") or "unavailable"
        vh_rate = (
            f"{vh.get('prs_per_hour')}/hr"
            if vh.get("prs_per_hour") is not None
            else "rate unavailable"
        )
        vh_cpu = vh.get("cpu_count") if vh.get("cpu_count") is not None else "unavailable"
        lines.append(
            f"  Headroom: {vh_status} | CPU={vh_cpu} | velocity={vh_rate}"
        )
    radar = data.get("bottleneck_radar") if isinstance(data.get("bottleneck_radar"), Mapping) else {}
    if radar:
        lines.extend(render_fleet_bottleneck_radar_lines(radar))
    return lines


def format_live_operator_status(status: LiveOperatorStatusV1 | Mapping[str, Any]) -> str:
    """Render the unified operator status as a single Markdown/plain-English string."""
    return "\n".join(format_live_operator_status_lines(status))


def export_live_operator_status(
    status: LiveOperatorStatusV1,
    *,
    json_path: Path | str | None = None,
    markdown_path: Path | str | None = None,
) -> dict[str, str]:
    """Atomically write JSON and/or Markdown representations of the status."""
    written: dict[str, str] = {}
    if json_path is not None:
        target = Path(json_path)
        atomic_write_json(target, status.to_dict())
        written["json"] = str(target)
    if markdown_path is not None:
        target = Path(markdown_path)
        atomic_write_text(target, format_live_operator_status(status) + "\n")
        written["markdown"] = str(target)
    return written
