"""Live Multi-Train Executive Swarm Digest Exporter.

Pure Python 3.10+ stdlib module (plus internal ``fractalpus.fs_atomic`` and
``fractalpus.humanizer.mission_control_narrator``) that aggregates multi-train
PR velocity, closed epics, and release cadence into a plain-English,
Bucket-A redacted executive digest and exports JSON/Markdown atomically.

Honesty Ladder invariants:
- Never fabricates counts or fakes green statuses.
- Missing or unknown values remain plainly reported.
- Rejects non-http(s) URLs.
- Zero raw UUID/CID soup, secrets, emails, usernames, or local host paths.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text
from fractalpus.hud.fleet_sla_aggregator import (
    FleetSlaReportV1,
    RepoSlaSnapshotV1,
    aggregate_fleet_sla,
)
from fractalpus.hud.swarm_timeline_exporter import export_swarm_timeline
from fractalpus.humanizer.mission_control_narrator import redact_mission_text
from fractalpus.telemetry_cells.otlp_fleet_exporter import (
    build_otlp_resource_metrics,
    digest_to_otlp_metrics,
    export_otlp_ndjson,
)

__all__ = [
    "ExecutiveSwarmDigestV1",
    "build_executive_swarm_digest",
    "export_executive_swarm_digest",
]

_REDACTION_KEYS = ("secrets", "paths", "uuids", "usernames")


def _merge_redactions(target: dict[str, int], delta: Mapping[str, int]) -> None:
    for key in _REDACTION_KEYS:
        target[key] = target.get(key, 0) + int(delta.get(key, 0))


def _sanitize_text(
    value: Any,
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    cleaned, counts = redact_mission_text(value, known_usernames=known_usernames)
    _merge_redactions(redaction_counts, counts)
    return cleaned


def _safe_url(
    raw_url: Any,
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    if raw_url is None:
        return ""
    cleaned = _sanitize_text(raw_url, redaction_counts, known_usernames=known_usernames)
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    return ""


def _plain_ref(
    raw_ref: Any,
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    if raw_ref is None:
        return ""
    cleaned = _sanitize_text(raw_ref, redaction_counts, known_usernames=known_usernames)
    if not cleaned or cleaned == "[redacted id]":
        return ""
    if cleaned.isdigit():
        return f"#{cleaned}"
    return cleaned


def _format_ref_link(ref: str, url: str) -> str:
    clean_ref = ref.strip()
    clean_url = url.strip()
    if clean_url.startswith(("http://", "https://")):
        if clean_ref:
            return f"[{clean_ref}]({clean_url})"
        return clean_url
    return clean_ref


def _optional_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


@dataclass
class ExecutiveSwarmDigestV1:
    """Structured multi-train executive swarm digest."""

    headline: str
    trains: list[dict[str, Any]] = field(default_factory=list)
    total_prs_merged: int = 0
    total_epics_closed: int = 0
    closed_epics: list[dict[str, Any]] = field(default_factory=list)
    release_cadence: list[dict[str, Any]] = field(default_factory=list)
    executive_summary: str = ""
    redaction_counts: dict[str, int] = field(default_factory=dict)
    fleet_sla: FleetSlaReportV1 | None = None
    schema_version: str = "ExecutiveSwarmDigestV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Serialize the digest into a plain JSON-compatible dictionary."""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "headline": self.headline,
            "trains": [dict(item) for item in self.trains],
            "total_prs_merged": self.total_prs_merged,
            "total_epics_closed": self.total_epics_closed,
            "closed_epics": [dict(item) for item in self.closed_epics],
            "release_cadence": [dict(item) for item in self.release_cadence],
            "executive_summary": self.executive_summary,
            "redaction_counts": dict(self.redaction_counts),
            "timestamp_utc": self.timestamp_utc,
        }
        if self.fleet_sla is not None:
            payload["fleet_sla"] = self.fleet_sla.to_dict()
        return payload

    def render_markdown(self) -> str:
        """Render the digest as plain-English Markdown."""
        lines: list[str] = [
            f"# {self.headline}",
            "",
            "## Executive Summary",
            self.executive_summary or "No swarm activity reported yet.",
            "",
            "## Multi-Train Velocity",
        ]
        if self.trains:
            for train in self.trains:
                name = str(train.get("name") or "Unnamed train")
                status = str(train.get("status") or "status unknown")
                prs_merged = train.get("prs_merged")
                epics_closed = train.get("epics_closed")
                notes = str(train.get("notes") or "")
                details: list[str] = [status]
                if isinstance(prs_merged, int) and not isinstance(prs_merged, bool):
                    details.append(f"{prs_merged} PR(s) merged")
                else:
                    details.append("PR count not reported")
                if isinstance(epics_closed, int) and not isinstance(epics_closed, bool):
                    details.append(f"{epics_closed} epic(s) closed")
                line = f"- **{name}**: {', '.join(details)}"
                if notes:
                    line = f"{line} — {notes}"
                lines.append(line)
        else:
            lines.append("No merge trains reported yet.")

        lines.extend(["", "## Closed Epics"])
        if self.closed_epics:
            for epic in self.closed_epics:
                epic_title = str(epic.get("title") or "Untitled epic")
                status = str(epic.get("status") or "status unknown")
                ref = str(epic.get("ref") or "")
                url = str(epic.get("url") or "")
                link = _format_ref_link(ref, url)
                suffix = f" ({link})" if link else ""
                lines.append(f"- {epic_title}{suffix} — {status}")
        else:
            lines.append("No closed epics recorded yet.")

        lines.extend(["", "## Release Cadence"])
        if self.release_cadence:
            for rel in self.release_cadence:
                tag = str(rel.get("tag") or "Untagged release")
                status = str(rel.get("status") or "status unknown")
                sha = str(rel.get("sha") or "")
                url = str(rel.get("url") or "")
                notes = str(rel.get("notes") or "")
                label = _format_ref_link(tag, url) if url else tag
                parts: list[str] = [status]
                if sha:
                    parts.append(f"commit {sha}")
                line = f"- **{label}**: {', '.join(parts)}"
                if notes:
                    line = f"{line} — {notes}"
                lines.append(line)
        else:
            lines.append("No releases recorded yet.")

        if self.fleet_sla is not None:
            lines.extend(["", "## Fleet SLA & Error Budget"])
            lines.append(f"- **Fleet Status**: {self.fleet_sla.fleet_status}")
            if self.fleet_sla.fleet_p99_ms is not None:
                lines.append(
                    f"- **Worst-Case P99 Latency**: {self.fleet_sla.fleet_p99_ms:.1f} ms "
                    f"(budget: {self.fleet_sla.p99_budget_ms:.1f} ms)"
                )
            if self.fleet_sla.ci_first_pass_rate is not None:
                lines.append(
                    f"- **CI First-Pass Rate**: {self.fleet_sla.ci_first_pass_rate * 100.0:.1f}%"
                )
            if self.fleet_sla.error_budget_remaining is not None:
                lines.append(
                    f"- **Error Budget Remaining**: "
                    f"{self.fleet_sla.error_budget_remaining * 100.0:.1f}%"
                )
            if self.fleet_sla.summary:
                lines.append(self.fleet_sla.summary)

        return "\n".join(lines)


def build_executive_swarm_digest(
    *,
    trains: Sequence[Mapping[str, Any]] = (),
    closed_epics: Sequence[Mapping[str, Any]] = (),
    releases: Sequence[Mapping[str, Any]] = (),
    repo_sla_snapshots: Sequence[Mapping[str, Any] | RepoSlaSnapshotV1] = (),
    fleet_sla_report: FleetSlaReportV1 | None = None,
    known_usernames: Sequence[str] = (),
    title: str = "Executive Swarm Digest",
) -> ExecutiveSwarmDigestV1:
    """Build a Bucket-A redacted ``ExecutiveSwarmDigestV1`` from live inputs."""
    redaction_counts: dict[str, int] = {key: 0 for key in _REDACTION_KEYS}

    clean_title = _sanitize_text(title, redaction_counts, known_usernames=known_usernames)
    if not clean_title:
        clean_title = "Executive Swarm Digest"

    clean_trains: list[dict[str, Any]] = []
    total_prs_merged = 0
    for raw_train in trains:
        if not isinstance(raw_train, Mapping):
            continue
        name = _sanitize_text(
            raw_train.get("name") or raw_train.get("train") or "Unnamed train",
            redaction_counts,
            known_usernames=known_usernames,
        )
        status = _sanitize_text(
            raw_train.get("status") or "status unknown",
            redaction_counts,
            known_usernames=known_usernames,
        )
        prs_merged = _optional_int(raw_train.get("prs_merged"))
        if prs_merged is not None:
            total_prs_merged += prs_merged
        epics_closed = _optional_int(raw_train.get("epics_closed"))
        notes_raw = raw_train.get("notes")
        notes = (
            _sanitize_text(notes_raw, redaction_counts, known_usernames=known_usernames)
            if notes_raw
            else ""
        )
        entry: dict[str, Any] = {
            "name": name,
            "status": status,
            "prs_merged": prs_merged,
            "epics_closed": epics_closed,
        }
        if notes:
            entry["notes"] = notes
        clean_trains.append(entry)

    clean_epics: list[dict[str, Any]] = []
    for raw_epic in closed_epics:
        if not isinstance(raw_epic, Mapping):
            continue
        epic_title = _sanitize_text(
            raw_epic.get("title") or "Untitled epic",
            redaction_counts,
            known_usernames=known_usernames,
        )
        epic_status = _sanitize_text(
            raw_epic.get("status") or "status unknown",
            redaction_counts,
            known_usernames=known_usernames,
        )
        ref = _plain_ref(
            raw_epic.get("ref") or raw_epic.get("number"),
            redaction_counts,
            known_usernames=known_usernames,
        )
        url = _safe_url(
            raw_epic.get("url"),
            redaction_counts,
            known_usernames=known_usernames,
        )
        entry = {
            "title": epic_title,
            "status": epic_status,
        }
        if ref:
            entry["ref"] = ref
        if url:
            entry["url"] = url
        clean_epics.append(entry)

    clean_releases: list[dict[str, Any]] = []
    for raw_rel in releases:
        if not isinstance(raw_rel, Mapping):
            continue
        tag = _sanitize_text(
            raw_rel.get("tag") or raw_rel.get("version") or "Untagged release",
            redaction_counts,
            known_usernames=known_usernames,
        )
        status = _sanitize_text(
            raw_rel.get("status") or "status unknown",
            redaction_counts,
            known_usernames=known_usernames,
        )
        sha_raw = raw_rel.get("sha") or raw_rel.get("commit_sha")
        sha = (
            _sanitize_text(sha_raw, redaction_counts, known_usernames=known_usernames)
            if sha_raw
            else ""
        )
        url = _safe_url(
            raw_rel.get("url"),
            redaction_counts,
            known_usernames=known_usernames,
        )
        notes_raw = raw_rel.get("notes")
        notes = (
            _sanitize_text(notes_raw, redaction_counts, known_usernames=known_usernames)
            if notes_raw
            else ""
        )
        entry = {
            "tag": tag,
            "status": status,
        }
        if sha:
            entry["sha"] = sha
        if url:
            entry["url"] = url
        if notes:
            entry["notes"] = notes
        clean_releases.append(entry)

    total_epics_closed = len(clean_epics)

    if not clean_trains and not clean_epics and not clean_releases:
        headline = f"{clean_title}: no swarm activity reported yet"
        executive_summary = (
            "No merge trains, closed epics, or releases have been reported yet. "
            "Statuses and counts will appear once live data is supplied."
        )
    else:
        headline = (
            f"{clean_title}: {len(clean_trains)} train(s), "
            f"{total_prs_merged} PR(s) merged, {total_epics_closed} epic(s) closed"
        )
        summary_parts: list[str] = []
        if clean_trains:
            summary_parts.append(
                f"{len(clean_trains)} merge train(s) reported {total_prs_merged} merged PR(s)."
            )
        else:
            summary_parts.append("No merge trains reported yet.")
        if total_epics_closed:
            summary_parts.append(f"{total_epics_closed} epic(s) closed.")
        else:
            summary_parts.append("No closed epics recorded yet.")
        if clean_releases:
            summary_parts.append(f"{len(clean_releases)} release(s) recorded.")
        else:
            summary_parts.append("No releases recorded yet.")
        executive_summary = " ".join(summary_parts)

    resolved_fleet_sla: FleetSlaReportV1 | None = fleet_sla_report
    if resolved_fleet_sla is None and repo_sla_snapshots:
        resolved_fleet_sla = aggregate_fleet_sla(
            repo_sla_snapshots,
            known_usernames=known_usernames,
        )
        _merge_redactions(redaction_counts, resolved_fleet_sla.redaction_counts)
    elif resolved_fleet_sla is not None:
        _merge_redactions(redaction_counts, resolved_fleet_sla.redaction_counts)

    return ExecutiveSwarmDigestV1(
        headline=headline,
        trains=clean_trains,
        total_prs_merged=total_prs_merged,
        total_epics_closed=total_epics_closed,
        closed_epics=clean_epics,
        release_cadence=clean_releases,
        executive_summary=executive_summary,
        redaction_counts=redaction_counts,
        fleet_sla=resolved_fleet_sla,
    )


def export_executive_swarm_digest(
    digest: ExecutiveSwarmDigestV1,
    *,
    json_path: Path | str | None = None,
    markdown_path: Path | str | None = None,
    timeline_json_path: Path | str | None = None,
    timeline_html_path: Path | str | None = None,
    timeline_events: Sequence[Any] = (),
    fleet_sla_json_path: Path | str | None = None,
    otlp_ndjson_path: Path | str | None = None,
) -> dict[str, str]:
    """Atomically export an ``ExecutiveSwarmDigestV1`` to JSON and/or Markdown."""
    written: dict[str, str] = {}
    if json_path is not None:
        target = Path(json_path)
        atomic_write_json(target, digest.to_dict())
        written["json"] = str(target)
    if markdown_path is not None:
        target = Path(markdown_path)
        atomic_write_text(target, digest.render_markdown() + "\n")
        written["markdown"] = str(target)
    if timeline_json_path is not None or timeline_html_path is not None:
        timeline_result = export_swarm_timeline(
            timeline_events,
            json_path=timeline_json_path,
            html_path=timeline_html_path,
            title=digest.headline or "Swarm Timeline",
        )
        if "json" in timeline_result.written:
            written["timeline_json"] = timeline_result.written["json"]
        if "html" in timeline_result.written:
            written["timeline_html"] = timeline_result.written["html"]
    if fleet_sla_json_path is not None and digest.fleet_sla is not None:
        target = Path(fleet_sla_json_path)
        atomic_write_json(target, digest.fleet_sla.to_dict())
        written["fleet_sla_json"] = str(target)
    if otlp_ndjson_path is not None:
        target = Path(otlp_ndjson_path)
        metrics = digest_to_otlp_metrics(digest)
        payload = build_otlp_resource_metrics(metrics)
        export_otlp_ndjson(payload, target)
        written["otlp_ndjson"] = str(target)
    return written
