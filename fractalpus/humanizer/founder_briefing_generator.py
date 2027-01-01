"""Founder Executive Briefing Generator for Humanizer flows.

Pure Python 3.10+ stdlib module that produces concise, plain-English Markdown
executive briefings from live merged epics, velocity metrics, release health,
doctor check results, and next priorities while reusing
``redact_mission_text`` from ``fractalpus.humanizer.mission_control_narrator``
for strict Bucket-A redaction.

Enforces Honesty Ladder semantics (never fabricates counts or fakes green
status), zero invented concurrency caps, and zero raw UUID/CID soup.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.hud.executive_swarm_digest import (
    ExecutiveSwarmDigestV1,
    build_executive_swarm_digest,
    export_executive_swarm_digest,
)
from fractalpus.humanizer.briefing_receipt_grounder import (
    BriefingGroundingReport,
    verify_briefing_receipt_grounding,
)
from fractalpus.humanizer.mission_control_narrator import redact_mission_text

__all__ = [
    "BriefingGroundingReport",
    "ExecutiveSwarmDigestV1",
    "FounderExecutiveBriefingV1",
    "export_founder_briefing_digest",
    "generate_founder_briefing",
]


def _merge_redactions(target: dict[str, int], delta: Mapping[str, int]) -> None:
    for key in ("secrets", "paths", "uuids", "usernames"):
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


def _format_ref_link(ref: str, url: str) -> str:
    clean_ref = ref.strip()
    clean_url = url.strip()
    if clean_url.startswith(("http://", "https://")):
        if clean_ref:
            return f"[{clean_ref}]({clean_url})"
        return clean_url
    return clean_ref


def _append_unique(items: list[str], candidate: str) -> None:
    cleaned = candidate.strip()
    if cleaned and cleaned not in items:
        items.append(cleaned)


def _plain_ref(raw_ref: Any, redaction_counts: dict[str, int], known_usernames: Sequence[str]) -> str:
    if raw_ref is None:
        return ""
    cleaned = _sanitize_text(raw_ref, redaction_counts, known_usernames=known_usernames)
    if not cleaned or cleaned == "[redacted id]":
        return ""
    if cleaned.isdigit():
        return f"#{cleaned}"
    return cleaned


def _safe_url(raw_url: Any, redaction_counts: dict[str, int], known_usernames: Sequence[str]) -> str:
    if raw_url is None:
        return ""
    cleaned = _sanitize_text(raw_url, redaction_counts, known_usernames=known_usernames)
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    return ""


def _build_velocity_summary(
    velocity: Mapping[str, Any] | None,
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    if not isinstance(velocity, Mapping) or not velocity:
        return "Velocity not reported yet."

    parts: list[str] = []
    prs_merged = velocity.get("prs_merged")
    if isinstance(prs_merged, int) and not isinstance(prs_merged, bool):
        parts.append(f"{prs_merged} PR(s) merged")

    epics_closed = velocity.get("epics_closed")
    if isinstance(epics_closed, int) and not isinstance(epics_closed, bool):
        parts.append(f"{epics_closed} epic(s) closed")

    merge_trains = velocity.get("merge_trains")
    if isinstance(merge_trains, int) and not isinstance(merge_trains, bool):
        parts.append(f"{merge_trains} merge train(s) active")

    window_raw = velocity.get("window_label") or velocity.get("window")
    window = (
        _sanitize_text(window_raw, redaction_counts, known_usernames=known_usernames)
        if window_raw
        else ""
    )

    if not parts:
        return "Velocity not reported yet."
    summary = ", ".join(parts)
    if window:
        return f"{summary} ({window})."
    return f"{summary}."


def _build_release_health(
    release_info: Mapping[str, Any] | None,
    receipt_refs: list[str],
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    if not isinstance(release_info, Mapping) or not release_info:
        return "Release status not reported."

    raw_tag = release_info.get("tag") or release_info.get("version")
    tag = (
        _sanitize_text(raw_tag, redaction_counts, known_usernames=known_usernames)
        if raw_tag
        else ""
    )
    raw_status = release_info.get("status")
    status = (
        _sanitize_text(raw_status, redaction_counts, known_usernames=known_usernames)
        if raw_status
        else "status unknown"
    )
    url = _safe_url(release_info.get("url"), redaction_counts, known_usernames)
    notes_raw = release_info.get("notes")
    notes = (
        _sanitize_text(notes_raw, redaction_counts, known_usernames=known_usernames)
        if notes_raw
        else ""
    )

    if tag:
        label = _format_ref_link(tag, url) if url else tag
        if url:
            _append_unique(receipt_refs, _format_ref_link(tag, url))
        base = f"{label}: {status}."
    elif url:
        _append_unique(receipt_refs, url)
        base = f"Release ({url}): {status}."
    else:
        base = f"Release status: {status}."

    if notes:
        return f"{base} {notes}"
    return base


def _build_doctor_health(
    doctor_info: Mapping[str, Any] | None,
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    if not isinstance(doctor_info, Mapping) or not doctor_info:
        return "Doctor check status not reported."

    raw_status = doctor_info.get("status")
    status = (
        _sanitize_text(raw_status, redaction_counts, known_usernames=known_usernames)
        if raw_status
        else "status unknown"
    )

    details: list[str] = []
    passed = doctor_info.get("checks_passed")
    total = doctor_info.get("checks_total")
    if (
        isinstance(passed, int)
        and not isinstance(passed, bool)
        and isinstance(total, int)
        and not isinstance(total, bool)
    ):
        details.append(f"{passed}/{total} checks passed")

    warnings = doctor_info.get("warnings")
    if isinstance(warnings, int) and not isinstance(warnings, bool):
        details.append(f"{warnings} warning(s)")

    failures = doctor_info.get("failures")
    if isinstance(failures, int) and not isinstance(failures, bool):
        details.append(f"{failures} failure(s)")

    if details:
        return f"Doctor status: {status} ({', '.join(details)})."
    return f"Doctor status: {status}."


@dataclass
class FounderExecutiveBriefingV1:
    """Structured plain-English executive briefing for the founder."""

    headline: str
    merged_epics: list[dict[str, Any]] = field(default_factory=list)
    velocity_summary: str = "Velocity not reported yet."
    release_health: str = "Release status not reported."
    doctor_health: str = "Doctor check status not reported."
    next_priorities: list[dict[str, Any]] = field(default_factory=list)
    receipt_refs: list[str] = field(default_factory=list)
    redaction_counts: dict[str, int] = field(default_factory=dict)
    swarm_digest: ExecutiveSwarmDigestV1 | None = None
    grounding_report: BriefingGroundingReport | None = None
    schema_version: str = "FounderExecutiveBriefingV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def render_markdown(self) -> str:
        """Render the executive briefing as concise plain-English Markdown."""
        lines: list[str] = [f"# {self.headline}", "", "## What Shipped"]
        if self.merged_epics:
            for epic in self.merged_epics:
                title = str(epic.get("title") or "Untitled epic")
                status = str(epic.get("status") or "status unknown")
                pr_count = epic.get("pr_count")
                ref = str(epic.get("ref") or "")
                url = str(epic.get("url") or "")
                link = _format_ref_link(ref, url)
                suffix = f" ({link})" if link else ""
                count_part = (
                    f", {pr_count} PR(s)"
                    if isinstance(pr_count, int) and not isinstance(pr_count, bool)
                    else ""
                )
                lines.append(f"- {title}{suffix} — {status}{count_part}.")
        else:
            lines.append("No merged epics recorded yet.")

        lines.extend(
            [
                "",
                "## Pace & Health",
                f"- Velocity: {self.velocity_summary}",
                f"- Release: {self.release_health}",
                f"- Doctor: {self.doctor_health}",
                "",
                "## Next Priorities",
            ]
        )
        if self.next_priorities:
            for item in self.next_priorities:
                title = str(item.get("title") or "Untitled priority")
                ref = str(item.get("ref") or "")
                url = str(item.get("url") or "")
                reason = str(item.get("reason") or "")
                link = _format_ref_link(ref, url)
                suffix = f" ({link})" if link else ""
                if reason:
                    lines.append(f"- {title}{suffix}: {reason}")
                else:
                    lines.append(f"- {title}{suffix}.")
        else:
            lines.append("No next priorities listed yet.")

        lines.extend(["", "## Receipts"])
        if self.receipt_refs:
            for ref in self.receipt_refs:
                lines.append(f"- {ref}")
        else:
            lines.append("No receipt links recorded yet.")

        if self.grounding_report is not None and not self.grounding_report.ok:
            lines.extend(["", "## Grounding Verification Warning"])
            lines.append(
                f"Ungrounded claims detected ({len(self.grounding_report.ungrounded_claims)}); "
                f"grounding ratio: {self.grounding_report.grounding_ratio:.2f}."
            )
            for claim in self.grounding_report.ungrounded_claims:
                lines.append(f"- UNVERIFIED: {claim}")

        if self.swarm_digest is not None:
            lines.extend(["", self.swarm_digest.render_markdown()])

        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "headline": self.headline,
            "merged_epics": [dict(item) for item in self.merged_epics],
            "velocity_summary": self.velocity_summary,
            "release_health": self.release_health,
            "doctor_health": self.doctor_health,
            "next_priorities": [dict(item) for item in self.next_priorities],
            "receipt_refs": list(self.receipt_refs),
            "redaction_counts": dict(self.redaction_counts),
            "timestamp_utc": self.timestamp_utc,
        }
        if self.grounding_report is not None:
            payload["grounding_report"] = self.grounding_report.to_dict()
        if self.swarm_digest is not None:
            payload["swarm_digest"] = self.swarm_digest.to_dict()
        return payload


def generate_founder_briefing(
    *,
    merged_epics: Sequence[Mapping[str, Any]] = (),
    velocity: Mapping[str, Any] | None = None,
    release_info: Mapping[str, Any] | None = None,
    doctor_info: Mapping[str, Any] | None = None,
    next_priorities: Sequence[Mapping[str, Any]] = (),
    trains: Sequence[Mapping[str, Any]] = (),
    releases: Sequence[Mapping[str, Any]] = (),
    known_usernames: Sequence[str] = (),
    title: str = "Founder Executive Briefing",
    receipts: Sequence[Any] | None = None,
) -> FounderExecutiveBriefingV1:
    """Generate a Bucket-A redacted plain-English founder executive briefing."""
    redaction_counts: dict[str, int] = {
        "secrets": 0,
        "paths": 0,
        "uuids": 0,
        "usernames": 0,
    }
    receipt_refs: list[str] = []

    clean_title = _sanitize_text(title, redaction_counts, known_usernames=known_usernames)
    if not clean_title:
        clean_title = "Founder Executive Briefing"

    clean_epics: list[dict[str, Any]] = []
    for raw_epic in merged_epics:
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
        pr_count_raw = raw_epic.get("pr_count")
        pr_count = (
            pr_count_raw
            if isinstance(pr_count_raw, int) and not isinstance(pr_count_raw, bool)
            else None
        )
        epic_ref = _plain_ref(raw_epic.get("ref") or raw_epic.get("number"), redaction_counts, known_usernames)
        epic_url = _safe_url(raw_epic.get("url"), redaction_counts, known_usernames)
        link = _format_ref_link(epic_ref, epic_url)
        if link:
            _append_unique(receipt_refs, link)
        entry: dict[str, Any] = {
            "title": epic_title,
            "status": epic_status,
            "pr_count": pr_count,
        }
        if epic_ref:
            entry["ref"] = epic_ref
        if epic_url:
            entry["url"] = epic_url
        clean_epics.append(entry)

    velocity_summary = _build_velocity_summary(
        velocity,
        redaction_counts,
        known_usernames=known_usernames,
    )
    release_health = _build_release_health(
        release_info,
        receipt_refs,
        redaction_counts,
        known_usernames=known_usernames,
    )
    doctor_health = _build_doctor_health(
        doctor_info,
        redaction_counts,
        known_usernames=known_usernames,
    )

    clean_priorities: list[dict[str, Any]] = []
    for raw_item in next_priorities:
        if not isinstance(raw_item, Mapping):
            continue
        item_title = _sanitize_text(
            raw_item.get("title") or "Untitled priority",
            redaction_counts,
            known_usernames=known_usernames,
        )
        item_ref = _plain_ref(raw_item.get("ref") or raw_item.get("number"), redaction_counts, known_usernames)
        item_url = _safe_url(raw_item.get("url"), redaction_counts, known_usernames)
        item_reason = _sanitize_text(
            raw_item.get("reason") or "",
            redaction_counts,
            known_usernames=known_usernames,
        )
        link = _format_ref_link(item_ref, item_url)
        if link:
            _append_unique(receipt_refs, link)
        entry = {
            "title": item_title,
            "reason": item_reason,
        }
        if item_ref:
            entry["ref"] = item_ref
        if item_url:
            entry["url"] = item_url
        clean_priorities.append(entry)

    if clean_epics:
        headline = f"{clean_title}: {len(clean_epics)} merged epic(s) recorded"
    else:
        headline = f"{clean_title}: no merged epics recorded yet"

    swarm_digest: ExecutiveSwarmDigestV1 | None = None
    if trains or releases:
        swarm_digest = build_executive_swarm_digest(
            trains=trains,
            closed_epics=merged_epics,
            releases=releases,
            known_usernames=known_usernames,
            title=f"{clean_title} Swarm Digest",
        )
        _merge_redactions(redaction_counts, swarm_digest.redaction_counts)

    briefing = FounderExecutiveBriefingV1(
        headline=headline,
        merged_epics=clean_epics,
        velocity_summary=velocity_summary,
        release_health=release_health,
        doctor_health=doctor_health,
        next_priorities=clean_priorities,
        receipt_refs=receipt_refs,
        redaction_counts=redaction_counts,
        swarm_digest=swarm_digest,
    )
    ledger = receipt_refs if receipts is None else receipts
    briefing.grounding_report = verify_briefing_receipt_grounding(
        briefing.render_markdown(),
        ledger,
    )
    return briefing


def export_founder_briefing_digest(
    digest: ExecutiveSwarmDigestV1,
    *,
    json_path: Path | str | None = None,
    markdown_path: Path | str | None = None,
) -> dict[str, str]:
    """Export an ``ExecutiveSwarmDigestV1`` atomically to JSON and/or Markdown."""
    return export_executive_swarm_digest(
        digest,
        json_path=json_path,
        markdown_path=markdown_path,
    )
