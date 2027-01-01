"""Multi-repo alert & incident timeline exporter for the Goose Cockpit.

Pure Python 3.10+ stdlib module with internal dependencies on
``fractalpus.fs_atomic`` and ``fractalpus.hud.swarm_timeline_exporter``.
Enforces Bucket-A hygiene (secrets, private IP literals, machine-local paths,
UUIDs, emails, usernames) and strict HTML XSS escaping with zero external CDN
references, zero ETA banners/guesses (#8277), and zero invented concurrency caps.
"""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text
from fractalpus.hud.swarm_timeline_exporter import (
    TimelineEvent,
    _clean_text,
    _parse_iso_utc,
    _safe_json_for_script,
    _sanitize_url,
)

__all__ = [
    "IncidentEvent",
    "MultiRepoIncidentExportResult",
    "build_multi_repo_incident_payload",
    "export_multi_repo_incident_timeline",
    "render_multi_repo_incident_html",
    "to_timeline_events",
]

SCHEMA_VERSION = "MultiRepoIncidentTimelineV1"

_EVENT_KIND_LABELS: dict[str, str] = {
    "alert": "Alert raised",
    "incident": "Incident opened",
    "krl_revocation": "Key revoked",
    "breaker_trip": "Circuit breaker tripped",
    "recovery": "Recovered",
}

_STATUS_ACTIVE_LABEL = "Still active (no recovery yet)"
_STATUS_RESOLVED_LABEL = "Recovered"


@dataclass(frozen=True)
class IncidentEvent:
    """Single alert, revocation, breaker-trip, incident, or recovery event."""

    timestamp_utc: str
    repo: str
    incident_id: str
    event_kind: str
    title: str
    severity: str = "warning"
    notes: str = ""
    ref: str = ""
    url: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "timestamp_utc": self.timestamp_utc,
            "repo": self.repo,
            "incident_id": self.incident_id,
            "event_kind": self.event_kind,
            "title": self.title,
            "severity": self.severity,
            "notes": self.notes,
            "ref": self.ref,
            "url": self.url,
        }


@dataclass(frozen=True)
class MultiRepoIncidentExportResult:
    """Summary returned by :func:`export_multi_repo_incident_timeline`."""

    event_count: int
    incident_count: int
    resolved_count: int
    unresolved_count: int
    repo_count: int
    mttr_seconds: float | None
    written: dict[str, str] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "event_count": self.event_count,
            "incident_count": self.incident_count,
            "resolved_count": self.resolved_count,
            "unresolved_count": self.unresolved_count,
            "repo_count": self.repo_count,
            "mttr_seconds": self.mttr_seconds,
            "written": dict(self.written),
        }


def _normalize_event_kind(raw: str) -> str:
    cleaned = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if cleaned in _EVENT_KIND_LABELS:
        return cleaned
    return cleaned or "incident"


def _event_kind_label(kind: str) -> str:
    return _EVENT_KIND_LABELS.get(kind, kind.replace("_", " ").capitalize() or "Incident")


def _coerce_incident_event(
    item: IncidentEvent | Mapping[str, Any],
    *,
    default_repo: str = "",
) -> IncidentEvent:
    if isinstance(item, IncidentEvent):
        if item.repo.strip() or not default_repo:
            return item
        return IncidentEvent(
            timestamp_utc=item.timestamp_utc,
            repo=default_repo,
            incident_id=item.incident_id,
            event_kind=item.event_kind,
            title=item.title,
            severity=item.severity,
            notes=item.notes,
            ref=item.ref,
            url=item.url,
        )
    repo_val = str(item.get("repo") or default_repo or "").strip()
    return IncidentEvent(
        timestamp_utc=str(item.get("timestamp_utc") or "").strip(),
        repo=repo_val,
        incident_id=str(item.get("incident_id") or "").strip(),
        event_kind=str(item.get("event_kind") or "incident").strip(),
        title=str(item.get("title") or "").strip(),
        severity=str(item.get("severity") or "warning").strip(),
        notes=str(item.get("notes") or ""),
        ref=str(item.get("ref") or ""),
        url=str(item.get("url") or ""),
    )


def _iter_repo_streams(
    repo_streams: Mapping[str, Sequence[IncidentEvent | Mapping[str, Any]]]
    | Sequence[IncidentEvent | Mapping[str, Any]],
) -> list[IncidentEvent]:
    collected: list[IncidentEvent] = []
    if isinstance(repo_streams, Mapping):
        for repo_name, items in repo_streams.items():
            for raw_item in items:
                collected.append(
                    _coerce_incident_event(raw_item, default_repo=str(repo_name).strip())
                )
    else:
        for raw_item in repo_streams:
            collected.append(_coerce_incident_event(raw_item))
    return collected


def build_multi_repo_incident_payload(
    repo_streams: Mapping[str, Sequence[IncidentEvent | Mapping[str, Any]]]
    | Sequence[IncidentEvent | Mapping[str, Any]],
    *,
    title: str = "Multi-Repo Incident Timeline",
    known_usernames: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a normalized, Bucket-A-redacted multi-repo incident payload.

    Merges events across enrolled repos in strict chronological UTC order.
    Unresolved incidents never fabricate a recovery time or recovery estimate.
    """
    redaction_counts: dict[str, int] = {
        "secrets": 0,
        "paths": 0,
        "uuids": 0,
        "usernames": 0,
        "private_ips": 0,
    }

    clean_title = _clean_text(title, known_usernames=known_usernames, totals=redaction_counts)
    raw_events = _iter_repo_streams(repo_streams)
    epoch_fallback = datetime.max.replace(tzinfo=timezone.utc)

    sortable: list[tuple[datetime, str, str, str, str, dict[str, Any], datetime | None]] = []
    for ev in raw_events:
        dt = _parse_iso_utc(ev.timestamp_utc)
        repo = _clean_text(ev.repo, known_usernames=known_usernames, totals=redaction_counts) or "unknown-repo"
        incident_id = (
            _clean_text(ev.incident_id, known_usernames=known_usernames, totals=redaction_counts)
            or "unassigned"
        )
        event_kind = _normalize_event_kind(ev.event_kind)
        kind_label = _event_kind_label(event_kind)
        ev_title = (
            _clean_text(ev.title, known_usernames=known_usernames, totals=redaction_counts)
            or "Untitled incident event"
        )
        severity = (
            _clean_text(ev.severity, known_usernames=known_usernames, totals=redaction_counts).lower()
            or "warning"
        )
        notes = _clean_text(ev.notes, known_usernames=known_usernames, totals=redaction_counts)
        ref = _clean_text(ev.ref, known_usernames=known_usernames, totals=redaction_counts)
        url = _sanitize_url(ev.url, known_usernames=known_usernames, totals=redaction_counts)

        entry = {
            "timestamp_utc": ev.timestamp_utc,
            "repo": repo,
            "incident_id": incident_id,
            "event_kind": event_kind,
            "event_kind_label": kind_label,
            "title": ev_title,
            "severity": severity,
            "notes": notes,
            "ref": ref,
            "url": url,
        }
        sort_dt = dt if dt is not None else epoch_fallback
        sortable.append((sort_dt, repo, incident_id, event_kind, ev_title, entry, dt))

    sortable.sort(key=lambda row: (row[0], row[1], row[2], row[3], row[4]))
    sorted_events = [row[5] for row in sortable]

    incident_groups: dict[tuple[str, str], list[tuple[dict[str, Any], datetime | None]]] = {}
    repos_seen: set[str] = set()
    for row in sortable:
        entry = row[5]
        dt = row[6]
        repos_seen.add(entry["repo"])
        incident_groups.setdefault((entry["repo"], entry["incident_id"]), []).append((entry, dt))

    incidents: list[dict[str, Any]] = []
    resolved_durations: list[float] = []
    resolved_count = 0
    unresolved_count = 0

    for (repo, incident_id), group in sorted(incident_groups.items()):
        non_recovery = [(e, d) for e, d in group if e["event_kind"] != "recovery"]
        opened_source = non_recovery if non_recovery else group
        opened_entry, opened_dt = opened_source[0]

        recovered_entry: dict[str, Any] | None = None
        recovered_dt: datetime | None = None
        for entry, dt in group:
            if entry["event_kind"] != "recovery":
                continue
            if opened_dt is None or dt is None or dt >= opened_dt:
                recovered_entry = entry
                recovered_dt = dt
                break

        resolved = recovered_entry is not None
        duration_seconds: float | None = None
        if resolved and opened_dt is not None and recovered_dt is not None:
            duration_seconds = round(max(0.0, (recovered_dt - opened_dt).total_seconds()), 3)
            resolved_durations.append(duration_seconds)

        if resolved:
            resolved_count += 1
            status_label = _STATUS_RESOLVED_LABEL
        else:
            unresolved_count += 1
            status_label = _STATUS_ACTIVE_LABEL

        incidents.append(
            {
                "repo": repo,
                "incident_id": incident_id,
                "title": opened_entry["title"],
                "severity": opened_entry["severity"],
                "opened_utc": opened_entry["timestamp_utc"],
                "recovered_utc": recovered_entry["timestamp_utc"] if recovered_entry else None,
                "resolved": resolved,
                "status_label": status_label,
                "duration_seconds": duration_seconds,
                "event_count": len(group),
            }
        )

    mttr_seconds: float | None = (
        round(sum(resolved_durations) / len(resolved_durations), 3)
        if resolved_durations
        else None
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "title": clean_title or "Multi-Repo Incident Timeline",
        "event_count": len(sorted_events),
        "incident_count": len(incidents),
        "resolved_count": resolved_count,
        "unresolved_count": unresolved_count,
        "repo_count": len(repos_seen),
        "mttr_seconds": mttr_seconds,
        "repos": sorted(repos_seen),
        "incidents": incidents,
        "events": sorted_events,
        "redaction_counts": redaction_counts,
    }


def to_timeline_events(
    repo_streams: Mapping[str, Sequence[IncidentEvent | Mapping[str, Any]]]
    | Sequence[IncidentEvent | Mapping[str, Any]],
) -> list[TimelineEvent]:
    """Bridge multi-repo incident events into standard :class:`TimelineEvent` items."""
    payload = build_multi_repo_incident_payload(repo_streams)
    events: list[TimelineEvent] = []
    for entry in payload["events"]:
        events.append(
            TimelineEvent(
                start_utc=entry["timestamp_utc"],
                lane=entry["repo"],
                title=f"[{entry['incident_id']}] {entry['title']}",
                status=entry["event_kind_label"],
                ref=entry["ref"],
                url=entry["url"],
                notes=entry["notes"],
            )
        )
    return events


def render_multi_repo_incident_html(payload: Mapping[str, Any]) -> str:
    """Render a self-contained HTML cockpit view for a multi-repo incident payload."""
    title_raw = str(payload.get("title") or "Multi-Repo Incident Timeline")
    title_esc = html.escape(title_raw, quote=True)
    schema_version = html.escape(str(payload.get("schema_version") or SCHEMA_VERSION), quote=True)
    repo_count = int(payload.get("repo_count") or 0)
    incident_count = int(payload.get("incident_count") or 0)
    resolved_count = int(payload.get("resolved_count") or 0)
    unresolved_count = int(payload.get("unresolved_count") or 0)
    mttr_raw = payload.get("mttr_seconds")
    mttr_display = (
        f"{float(mttr_raw):.2f}s" if mttr_raw is not None else "No recoveries yet"
    )

    events_raw = payload.get("events") or []
    events_list = [e for e in events_raw if isinstance(e, Mapping)]
    incidents_raw = payload.get("incidents") or []
    incidents_list = [i for i in incidents_raw if isinstance(i, Mapping)]

    repos = sorted({str(ev.get("repo") or "unknown-repo") for ev in events_list})
    kinds = sorted({str(ev.get("event_kind") or "incident") for ev in events_list})

    repo_opts = ['<option value="">All repos</option>'] + [
        f'<option value="{html.escape(r, quote=True)}">{html.escape(r, quote=True)}</option>'
        for r in repos
    ]
    kind_opts = ['<option value="">All kinds</option>'] + [
        f'<option value="{html.escape(k, quote=True)}">'
        f"{html.escape(_event_kind_label(k), quote=True)}</option>"
        for k in kinds
    ]
    status_opts = [
        '<option value="">All statuses</option>',
        '<option value="active">Still active (no recovery yet)</option>',
        '<option value="resolved">Recovered</option>',
    ]

    event_rows: list[str] = []
    for idx, ev in enumerate(events_list):
        ts = html.escape(str(ev.get("timestamp_utc") or ""), quote=True)
        repo = html.escape(str(ev.get("repo") or "unknown-repo"), quote=True)
        inc_id = html.escape(str(ev.get("incident_id") or ""), quote=True)
        kind = html.escape(str(ev.get("event_kind") or "incident"), quote=True)
        kind_label = html.escape(str(ev.get("event_kind_label") or ""), quote=True)
        ev_title = html.escape(str(ev.get("title") or ""), quote=True)
        severity = html.escape(str(ev.get("severity") or "warning"), quote=True)
        notes = html.escape(str(ev.get("notes") or ""), quote=True)
        ref = html.escape(str(ev.get("ref") or ""), quote=True)
        event_rows.append(
            f'<tr class="ev-row" data-idx="{idx}" data-repo="{repo}" data-kind="{kind}">'
            f"<td>{ts}</td>"
            f"<td>{repo}</td>"
            f"<td>{inc_id}</td>"
            f'<td><span class="badge">{kind_label}</span></td>'
            f"<td>{severity}</td>"
            f"<td>{ev_title}</td>"
            f"<td>{notes}</td>"
            f"<td>{ref}</td>"
            "</tr>"
        )

    incident_rows: list[str] = []
    for inc in incidents_list:
        repo = html.escape(str(inc.get("repo") or "unknown-repo"), quote=True)
        inc_id = html.escape(str(inc.get("incident_id") or ""), quote=True)
        inc_title = html.escape(str(inc.get("title") or ""), quote=True)
        opened = html.escape(str(inc.get("opened_utc") or ""), quote=True)
        recovered_val = inc.get("recovered_utc")
        recovered = html.escape(str(recovered_val), quote=True) if recovered_val else "None"
        resolved_flag = bool(inc.get("resolved"))
        status_key = "resolved" if resolved_flag else "active"
        status_label = html.escape(str(inc.get("status_label") or ""), quote=True)
        dur_val = inc.get("duration_seconds")
        dur_str = f"{float(dur_val):.2f}s" if dur_val is not None else "—"
        incident_rows.append(
            f'<tr class="inc-row" data-repo="{repo}" data-status="{status_key}">'
            f"<td>{repo}</td>"
            f"<td>{inc_id}</td>"
            f"<td>{inc_title}</td>"
            f"<td>{opened}</td>"
            f"<td>{recovered}</td>"
            f'<td><span class="badge {status_key}">{status_label}</span></td>'
            f"<td>{dur_str}</td>"
            "</tr>"
        )

    embedded_json = _safe_json_for_script(payload)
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
        "h2{margin:18px 0 8px;font-size:16px;}\n"
        ".cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;padding:16px 24px;}\n"
        ".card{background:#1e293b;border:1px solid #334155;border-radius:8px;padding:12px;}\n"
        ".card .label{font-size:12px;color:#94a3b8;}\n"
        ".card .value{font-size:18px;font-weight:600;margin-top:4px;}\n"
        ".controls{display:flex;gap:12px;flex-wrap:wrap;padding:0 24px 12px;}\n"
        "select,input{background:#1e293b;color:#e2e8f0;border:1px solid #475569;border-radius:6px;padding:6px 10px;font-size:13px;}\n"
        "main{padding:0 24px 24px;}\n"
        "table{width:100%;border-collapse:collapse;font-size:13px;background:#1e293b;border-radius:8px;overflow:hidden;}\n"
        "th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #334155;vertical-align:top;}\n"
        "th{background:#0b1220;color:#94a3b8;font-weight:600;}\n"
        ".badge{display:inline-block;padding:2px 8px;border-radius:999px;background:#334155;font-size:12px;}\n"
        ".badge.active{background:#7c2d12;color:#fed7aa;}\n"
        ".badge.resolved{background:#14532d;color:#bbf7d0;}\n"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        "<header>\n"
        f"<h1>{title_esc}</h1>\n"
        f"<div>Schema: {schema_version}</div>\n"
        "</header>\n"
        '<section class="cards">\n'
        f'<div class="card"><div class="label">Repos</div><div class="value">{repo_count}</div></div>\n'
        f'<div class="card"><div class="label">Incidents</div><div class="value">{incident_count}</div></div>\n'
        f'<div class="card"><div class="label">Resolved</div><div class="value">{resolved_count}</div></div>\n'
        f'<div class="card"><div class="label">Unresolved</div><div class="value">{unresolved_count}</div></div>\n'
        f'<div class="card"><div class="label">MTTR</div><div class="value">{html.escape(mttr_display, quote=True)}</div></div>\n'
        "</section>\n"
        '<section class="controls">\n'
        f'<select id="repoFilter" aria-label="Filter by repo">{"".join(repo_opts)}</select>\n'
        f'<select id="kindFilter" aria-label="Filter by event kind">{"".join(kind_opts)}</select>\n'
        f'<select id="statusFilter" aria-label="Filter by incident status">{"".join(status_opts)}</select>\n'
        '<input id="searchBox" type="search" placeholder="Search repo, incident, title, notes..." aria-label="Search">\n'
        "</section>\n"
        "<main>\n"
        "<h2>Incident Summary</h2>\n"
        "<table>\n"
        "<thead><tr><th>Repo</th><th>Incident</th><th>Title</th><th>Opened (UTC)</th><th>Recovered (UTC)</th><th>Status</th><th>Duration</th></tr></thead>\n"
        f'<tbody id="incidentsBody">{"".join(incident_rows)}</tbody>\n'
        "</table>\n"
        "<h2>Chronological Event Stream</h2>\n"
        "<table>\n"
        "<thead><tr><th>Time (UTC)</th><th>Repo</th><th>Incident</th><th>Kind</th><th>Severity</th><th>Title</th><th>Notes</th><th>Ref</th></tr></thead>\n"
        f'<tbody id="eventsBody">{"".join(event_rows)}</tbody>\n'
        "</table>\n"
        "</main>\n"
        f'<script id="incidentData" type="application/json">{embedded_json}</script>\n'
        "<script>\n"
        "(function(){\n"
        'const repoFilter = document.getElementById("repoFilter");\n'
        'const kindFilter = document.getElementById("kindFilter");\n'
        'const statusFilter = document.getElementById("statusFilter");\n'
        'const searchBox = document.getElementById("searchBox");\n'
        'const eventsBody = document.getElementById("eventsBody");\n'
        'const incidentsBody = document.getElementById("incidentsBody");\n'
        "function applyFilters(){\n"
        "  const r = repoFilter.value;\n"
        "  const k = kindFilter.value;\n"
        "  const s = statusFilter.value;\n"
        "  const q = searchBox.value.trim().toLowerCase();\n"
        "  eventsBody.querySelectorAll('tr.ev-row').forEach(function(tr){\n"
        "    const matchR = !r || tr.getAttribute('data-repo') === r;\n"
        "    const matchK = !k || tr.getAttribute('data-kind') === k;\n"
        "    const matchQ = !q || tr.textContent.toLowerCase().indexOf(q) !== -1;\n"
        "    tr.style.display = (matchR && matchK && matchQ) ? '' : 'none';\n"
        "  });\n"
        "  incidentsBody.querySelectorAll('tr.inc-row').forEach(function(tr){\n"
        "    const matchR = !r || tr.getAttribute('data-repo') === r;\n"
        "    const matchS = !s || tr.getAttribute('data-status') === s;\n"
        "    const matchQ = !q || tr.textContent.toLowerCase().indexOf(q) !== -1;\n"
        "    tr.style.display = (matchR && matchS && matchQ) ? '' : 'none';\n"
        "  });\n"
        "}\n"
        "repoFilter.addEventListener('change', applyFilters);\n"
        "kindFilter.addEventListener('change', applyFilters);\n"
        "statusFilter.addEventListener('change', applyFilters);\n"
        "searchBox.addEventListener('input', applyFilters);\n"
        "})();\n"
        "</script>\n"
        "</body>\n"
        "</html>\n"
    )


def export_multi_repo_incident_timeline(
    repo_streams: Mapping[str, Sequence[IncidentEvent | Mapping[str, Any]]]
    | Sequence[IncidentEvent | Mapping[str, Any]],
    *,
    json_path: Path | str | None = None,
    html_path: Path | str | None = None,
    title: str = "Multi-Repo Incident Timeline",
    known_usernames: Sequence[str] = (),
) -> MultiRepoIncidentExportResult:
    """Build a multi-repo incident payload and atomically write JSON and/or HTML."""
    payload = build_multi_repo_incident_payload(
        repo_streams,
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
        html_doc = render_multi_repo_incident_html(payload)
        atomic_write_text(h_path, html_doc, encoding="utf-8")
        written["html"] = str(h_path)

    return MultiRepoIncidentExportResult(
        event_count=int(payload["event_count"]),
        incident_count=int(payload["incident_count"]),
        resolved_count=int(payload["resolved_count"]),
        unresolved_count=int(payload["unresolved_count"]),
        repo_count=int(payload["repo_count"]),
        mttr_seconds=payload["mttr_seconds"],
        written=written,
    )
