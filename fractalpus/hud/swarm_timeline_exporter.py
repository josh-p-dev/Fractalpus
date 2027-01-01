"""Interactive self-contained HTML and JSON swarm timeline exporter.

Pure Python 3.10+ stdlib module with internal dependencies on
``fractalpus.fs_atomic`` and ``fractalpus.humanizer.mission_control_narrator``.
Enforces Bucket-A hygiene (secrets, private IP literals, machine-local paths,
UUIDs, emails, usernames) and strict HTML XSS escaping with zero external CDN
references and zero invented concurrency caps.
"""

from __future__ import annotations

import html
import ipaddress
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text
from fractalpus.humanizer.mission_control_narrator import redact_mission_text

__all__ = [
    "SwarmTimelineExportResult",
    "TimelineEvent",
    "build_swarm_timeline_payload",
    "export_swarm_timeline",
    "render_swarm_timeline_html",
]

SCHEMA_VERSION = "SwarmTimelineV1"
_IPV4_PATTERN = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


@dataclass(frozen=True)
class TimelineEvent:
    """Single timeline event entry for swarm timeline exports."""

    start_utc: str
    lane: str
    title: str
    status: str
    end_utc: str | None = None
    duration_s: float | None = None
    ref: str = ""
    url: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "lane": self.lane,
            "title": self.title,
            "status": self.status,
            "duration_s": self.duration_s,
            "ref": self.ref,
            "url": self.url,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class SwarmTimelineExportResult:
    """Summary returned by :func:`export_swarm_timeline`."""

    event_count: int
    lane_count: int
    total_duration_s: float
    written: dict[str, str] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "event_count": self.event_count,
            "lane_count": self.lane_count,
            "total_duration_s": self.total_duration_s,
            "written": dict(self.written),
        }


def _parse_iso_utc(value: Any) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _redact_private_ips(text: str) -> tuple[str, int]:
    count = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal count
        candidate = match.group(0)
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError:
            return candidate
        if addr.is_private or addr.is_loopback or addr.is_link_local:
            count += 1
            return "[redacted ip]"
        return candidate

    return _IPV4_PATTERN.sub(_replace, text), count


def _clean_text(
    value: Any,
    *,
    known_usernames: Sequence[str],
    totals: dict[str, int],
) -> str:
    cleaned, counts = redact_mission_text(value, known_usernames=known_usernames)
    for key, val in counts.items():
        totals[key] = totals.get(key, 0) + val
    cleaned, ip_count = _redact_private_ips(cleaned)
    totals["private_ips"] = totals.get("private_ips", 0) + ip_count
    return cleaned


def _sanitize_url(
    raw_url: Any,
    *,
    known_usernames: Sequence[str],
    totals: dict[str, int],
) -> str:
    cleaned = _clean_text(raw_url, known_usernames=known_usernames, totals=totals)
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return cleaned


def _coerce_event(item: TimelineEvent | Mapping[str, Any]) -> TimelineEvent:
    if isinstance(item, TimelineEvent):
        return item
    end_raw = item.get("end_utc")
    dur_raw = item.get("duration_s")
    duration: float | None
    if dur_raw is None or dur_raw == "":
        duration = None
    else:
        try:
            duration = float(dur_raw)
        except (TypeError, ValueError):
            duration = None
    return TimelineEvent(
        start_utc=str(item.get("start_utc") or "").strip(),
        lane=str(item.get("lane") or "").strip(),
        title=str(item.get("title") or "").strip(),
        status=str(item.get("status") or "").strip(),
        end_utc=str(end_raw).strip() if end_raw is not None and str(end_raw).strip() else None,
        duration_s=duration,
        ref=str(item.get("ref") or ""),
        url=str(item.get("url") or ""),
        notes=str(item.get("notes") or ""),
    )


def build_swarm_timeline_payload(
    events: Sequence[TimelineEvent | Mapping[str, Any]],
    *,
    title: str = "Swarm Timeline",
    known_usernames: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a normalized, Bucket-A-redacted JSON payload for swarm timelines.

    ``lanes[i]["duration_s"]`` is the sum of event durations in that lane.
    ``total_duration_s`` is the overall wall-clock span from earliest start to
    latest end across events with valid UTC timestamps, falling back to the sum
    of event durations when no valid timestamps are present.
    """
    redaction_counts: dict[str, int] = {
        "secrets": 0,
        "paths": 0,
        "uuids": 0,
        "usernames": 0,
        "private_ips": 0,
    }

    clean_title = _clean_text(title, known_usernames=known_usernames, totals=redaction_counts)
    normalized_rows: list[tuple[datetime, str, str, dict[str, Any]]] = []
    min_start: datetime | None = None
    max_end: datetime | None = None
    duration_sum = 0.0

    epoch_fallback = datetime.max.replace(tzinfo=timezone.utc)

    for raw_item in events:
        ev = _coerce_event(raw_item)
        start_dt = _parse_iso_utc(ev.start_utc)
        end_dt = _parse_iso_utc(ev.end_utc)

        if ev.duration_s is not None:
            duration_s = max(0.0, float(ev.duration_s))
        elif start_dt is not None and end_dt is not None and end_dt >= start_dt:
            duration_s = (end_dt - start_dt).total_seconds()
        else:
            duration_s = 0.0

        duration_s = round(duration_s, 3)
        duration_sum += duration_s

        if start_dt is not None:
            if min_start is None or start_dt < min_start:
                min_start = start_dt
            candidate_end = end_dt if end_dt is not None and end_dt >= start_dt else start_dt
            if max_end is None or candidate_end > max_end:
                max_end = candidate_end

        lane = _clean_text(ev.lane, known_usernames=known_usernames, totals=redaction_counts)
        ev_title = _clean_text(ev.title, known_usernames=known_usernames, totals=redaction_counts)
        status = _clean_text(ev.status, known_usernames=known_usernames, totals=redaction_counts)
        ref = _clean_text(ev.ref, known_usernames=known_usernames, totals=redaction_counts)
        url = _sanitize_url(ev.url, known_usernames=known_usernames, totals=redaction_counts)
        notes = _clean_text(ev.notes, known_usernames=known_usernames, totals=redaction_counts)

        entry = {
            "start_utc": ev.start_utc,
            "end_utc": ev.end_utc,
            "lane": lane or "unassigned",
            "title": ev_title or "Untitled event",
            "status": status or "unknown",
            "duration_s": duration_s,
            "ref": ref,
            "url": url,
            "notes": notes,
        }
        sort_dt = start_dt if start_dt is not None else epoch_fallback
        normalized_rows.append((sort_dt, entry["lane"], entry["title"], entry))

    normalized_rows.sort(key=lambda row: (row[0], row[1], row[2]))
    sorted_events = [row[3] for row in normalized_rows]

    lane_buckets: dict[str, list[dict[str, Any]]] = {}
    for entry in sorted_events:
        lane_buckets.setdefault(entry["lane"], []).append(entry)

    lanes: list[dict[str, Any]] = []
    for lane_name in sorted(lane_buckets):
        lane_events = lane_buckets[lane_name]
        lane_duration = round(sum(float(item["duration_s"]) for item in lane_events), 3)
        lanes.append(
            {
                "lane": lane_name,
                "event_count": len(lane_events),
                "duration_s": lane_duration,
                "events": lane_events,
            }
        )

    if min_start is not None and max_end is not None:
        total_duration_s = round(max(0.0, (max_end - min_start).total_seconds()), 3)
    else:
        total_duration_s = round(duration_sum, 3)

    return {
        "schema_version": SCHEMA_VERSION,
        "title": clean_title or "Swarm Timeline",
        "event_count": len(sorted_events),
        "lane_count": len(lanes),
        "total_duration_s": total_duration_s,
        "lanes": lanes,
        "events": sorted_events,
        "redaction_counts": redaction_counts,
    }


def _safe_json_for_script(payload: Mapping[str, Any]) -> str:
    return (
        json.dumps(payload, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def render_swarm_timeline_html(payload: Mapping[str, Any]) -> str:
    """Render a self-contained interactive HTML document for a timeline payload."""
    title_raw = str(payload.get("title") or "Swarm Timeline")
    title_esc = html.escape(title_raw, quote=True)
    event_count = int(payload.get("event_count") or 0)
    lane_count = int(payload.get("lane_count") or 0)
    total_duration_s = float(payload.get("total_duration_s") or 0.0)
    schema_version = html.escape(str(payload.get("schema_version") or SCHEMA_VERSION), quote=True)

    events_raw = payload.get("events") or []
    events_list = list(events_raw) if isinstance(events_raw, Sequence) else []
    lanes = sorted({str(ev.get("lane") or "unassigned") for ev in events_list if isinstance(ev, Mapping)})
    statuses = sorted({str(ev.get("status") or "unknown") for ev in events_list if isinstance(ev, Mapping)})

    lane_options = ['<option value="">All lanes</option>']
    for lane in lanes:
        esc = html.escape(lane, quote=True)
        lane_options.append(f'<option value="{esc}">{esc}</option>')

    status_options = ['<option value="">All statuses</option>']
    for status in statuses:
        esc = html.escape(status, quote=True)
        status_options.append(f'<option value="{esc}">{esc}</option>')

    rows_html: list[str] = []
    for idx, ev in enumerate(events_list):
        if not isinstance(ev, Mapping):
            continue
        lane = html.escape(str(ev.get("lane") or "unassigned"), quote=True)
        ev_title = html.escape(str(ev.get("title") or "Untitled event"), quote=True)
        status = html.escape(str(ev.get("status") or "unknown"), quote=True)
        start_utc = html.escape(str(ev.get("start_utc") or ""), quote=True)
        dur_s = float(ev.get("duration_s") or 0.0)
        ref = html.escape(str(ev.get("ref") or ""), quote=True)
        rows_html.append(
            f'<tr class="ev-row" data-idx="{idx}" data-lane="{lane}" data-status="{status}">'
            f"<td>{start_utc}</td>"
            f"<td>{lane}</td>"
            f"<td>{ev_title}</td>"
            f'<td><span class="badge">{status}</span></td>'
            f"<td>{dur_s:.2f}s</td>"
            f"<td>{ref}</td>"
            "</tr>"
        )

    embedded_json = _safe_json_for_script(payload)
    lane_opts_html = "".join(lane_options)
    status_opts_html = "".join(status_options)
    table_body_html = "".join(rows_html)

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{title_esc}</title>\n"
        "<style>\n"
        "body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#0f172a;color:#e2e8f0;}\n"
        "header{padding:16px 24px;background:#1e293b;border-bottom:1px solid #334155;}\n"
        "h1{margin:0 0 6px;font-size:20px;}\n"
        ".meta{font-size:13px;color:#94a3b8;display:flex;gap:16px;flex-wrap:wrap;}\n"
        ".controls{display:flex;gap:12px;flex-wrap:wrap;padding:12px 24px;background:#111827;border-bottom:1px solid #334155;}\n"
        "select,input{background:#1e293b;color:#e2e8f0;border:1px solid #475569;border-radius:6px;padding:6px 10px;font-size:13px;}\n"
        "main{display:grid;grid-template-columns:1fr 340px;gap:16px;padding:16px 24px;}\n"
        "@media (max-width:900px){main{grid-template-columns:1fr;}}\n"
        "table{width:100%;border-collapse:collapse;font-size:13px;background:#1e293b;border-radius:8px;overflow:hidden;}\n"
        "th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #334155;}\n"
        "th{background:#0b1220;color:#94a3b8;font-weight:600;}\n"
        "tr.ev-row{cursor:pointer;}\n"
        "tr.ev-row:hover,tr.ev-row.active{background:#334155;}\n"
        ".badge{display:inline-block;padding:2px 8px;border-radius:999px;background:#334155;font-size:12px;}\n"
        "aside{background:#1e293b;border:1px solid #334155;border-radius:8px;padding:14px;font-size:13px;}\n"
        "aside h2{margin:0 0 10px;font-size:15px;}\n"
        ".detail-line{margin:6px 0;word-break:break-word;}\n"
        "a{color:#38bdf8;}\n"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        "<header>\n"
        f"<h1>{title_esc}</h1>\n"
        f'<div class="meta"><span>Schema: {schema_version}</span>'
        f"<span>Events: {event_count}</span>"
        f"<span>Lanes: {lane_count}</span>"
        f"<span>Total span: {total_duration_s:.2f}s</span></div>\n"
        "</header>\n"
        '<section class="controls">\n'
        f'<select id="laneFilter" aria-label="Filter by lane">{lane_opts_html}</select>\n'
        f'<select id="statusFilter" aria-label="Filter by status">{status_opts_html}</select>\n'
        '<input id="searchBox" type="search" placeholder="Search title, ref, notes..." aria-label="Search events">\n'
        "</section>\n"
        "<main>\n"
        "<section>\n"
        "<table>\n"
        "<thead><tr><th>Start (UTC)</th><th>Lane</th><th>Title</th><th>Status</th><th>Duration</th><th>Ref</th></tr></thead>\n"
        f'<tbody id="eventsBody">{table_body_html}</tbody>\n'
        "</table>\n"
        "</section>\n"
        '<aside id="detailPanel"><h2>Event Detail</h2><p>Select an event row to inspect details.</p></aside>\n'
        "</main>\n"
        f'<script id="timelineData" type="application/json">{embedded_json}</script>\n'
        "<script>\n"
        "(function(){\n"
        'const data = JSON.parse(document.getElementById("timelineData").textContent || "{}");\n'
        "const events = Array.isArray(data.events) ? data.events : [];\n"
        'const laneFilter = document.getElementById("laneFilter");\n'
        'const statusFilter = document.getElementById("statusFilter");\n'
        'const searchBox = document.getElementById("searchBox");\n'
        'const body = document.getElementById("eventsBody");\n'
        'const detailPanel = document.getElementById("detailPanel");\n'
        "function esc(s){return String(s==null?'':s).replace(/[&<>\"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c];});}\n"
        "function showDetail(ev){\n"
        "  if(!ev){return;}\n"
        "  let linkHtml = '';\n"
        "  if(ev.url && (ev.url.startsWith('http://') || ev.url.startsWith('https://'))){\n"
        "    linkHtml = '<div class=\"detail-line\"><strong>URL:</strong> <a href=\"'+esc(ev.url)+'\" target=\"_blank\" rel=\"noopener noreferrer\">'+esc(ev.url)+'</a></div>';\n"
        "  }\n"
        "  detailPanel.innerHTML = '<h2>'+esc(ev.title)+'</h2>'"
        " + '<div class=\"detail-line\"><strong>Lane:</strong> '+esc(ev.lane)+'</div>'"
        " + '<div class=\"detail-line\"><strong>Status:</strong> '+esc(ev.status)+'</div>'"
        " + '<div class=\"detail-line\"><strong>Start:</strong> '+esc(ev.start_utc)+'</div>'"
        " + '<div class=\"detail-line\"><strong>End:</strong> '+esc(ev.end_utc || '')+'</div>'"
        " + '<div class=\"detail-line\"><strong>Duration:</strong> '+Number(ev.duration_s||0).toFixed(2)+'s</div>'"
        " + '<div class=\"detail-line\"><strong>Ref:</strong> '+esc(ev.ref || '')+'</div>'"
        " + linkHtml"
        " + '<div class=\"detail-line\"><strong>Notes:</strong> '+esc(ev.notes || '')+'</div>';\n"
        "}\n"
        "function applyFilters(){\n"
        "  const lane = laneFilter.value;\n"
        "  const status = statusFilter.value;\n"
        "  const q = searchBox.value.trim().toLowerCase();\n"
        "  body.querySelectorAll('tr.ev-row').forEach(function(tr){\n"
        "    const idx = Number(tr.getAttribute('data-idx'));\n"
        "    const ev = events[idx] || {};\n"
        "    const matchLane = !lane || tr.getAttribute('data-lane') === lane;\n"
        "    const matchStatus = !status || tr.getAttribute('data-status') === status;\n"
        "    const hay = [ev.title, ev.lane, ev.status, ev.ref, ev.notes].join(' ').toLowerCase();\n"
        "    const matchQ = !q || hay.indexOf(q) !== -1;\n"
        "    tr.style.display = (matchLane && matchStatus && matchQ) ? '' : 'none';\n"
        "  });\n"
        "}\n"
        "body.querySelectorAll('tr.ev-row').forEach(function(tr){\n"
        "  tr.addEventListener('click', function(){\n"
        "    body.querySelectorAll('tr.ev-row.active').forEach(function(a){a.classList.remove('active');});\n"
        "    tr.classList.add('active');\n"
        "    showDetail(events[Number(tr.getAttribute('data-idx'))]);\n"
        "  });\n"
        "});\n"
        "laneFilter.addEventListener('change', applyFilters);\n"
        "statusFilter.addEventListener('change', applyFilters);\n"
        "searchBox.addEventListener('input', applyFilters);\n"
        "})();\n"
        "</script>\n"
        "</body>\n"
        "</html>\n"
    )


def export_swarm_timeline(
    events: Sequence[TimelineEvent | Mapping[str, Any]],
    *,
    json_path: Path | str | None = None,
    html_path: Path | str | None = None,
    title: str = "Swarm Timeline",
    known_usernames: Sequence[str] = (),
) -> SwarmTimelineExportResult:
    """Build a swarm timeline payload and atomically write JSON and/or HTML outputs."""
    payload = build_swarm_timeline_payload(
        events,
        title=title,
        known_usernames=known_usernames,
    )
    written: dict[str, str] = {}
    if json_path is not None:
        j_path = Path(json_path)
        atomic_write_json(j_path, payload)
        written["json"] = str(j_path)
    if html_path is not None:
        h_path = Path(html_path)
        html_doc = render_swarm_timeline_html(payload)
        atomic_write_text(h_path, html_doc, encoding="utf-8")
        written["html"] = str(h_path)

    return SwarmTimelineExportResult(
        event_count=int(payload["event_count"]),
        lane_count=int(payload["lane_count"]),
        total_duration_s=float(payload["total_duration_s"]),
        written=written,
    )


def export_multi_repo_incidents(
    repo_streams: Mapping[str, Sequence[Any]] | Sequence[Any],
    *,
    json_path: Path | str | None = None,
    html_path: Path | str | None = None,
    title: str = "Multi-Repo Incident Timeline",
    known_usernames: Sequence[str] = (),
) -> Any:
    """Delegate multi-repo incident export to :mod:`multi_repo_incident_timeline`."""
    from fractalpus.hud.multi_repo_incident_timeline import (
        export_multi_repo_incident_timeline,
    )

    return export_multi_repo_incident_timeline(
        repo_streams,
        json_path=json_path,
        html_path=html_path,
        title=title,
        known_usernames=known_usernames,
    )


from fractalpus.hud.multi_repo_incident_timeline import (
    IncidentEvent,
    MultiRepoIncidentExportResult,
    build_multi_repo_incident_payload,
    export_multi_repo_incident_timeline,
    render_multi_repo_incident_html,
    to_timeline_events,
)

__all__ = [
    "IncidentEvent",
    "MultiRepoIncidentExportResult",
    "SwarmTimelineExportResult",
    "TimelineEvent",
    "build_multi_repo_incident_payload",
    "build_swarm_timeline_payload",
    "export_multi_repo_incident_timeline",
    "export_multi_repo_incidents",
    "export_swarm_timeline",
    "render_multi_repo_incident_html",
    "render_swarm_timeline_html",
    "to_timeline_events",
]
