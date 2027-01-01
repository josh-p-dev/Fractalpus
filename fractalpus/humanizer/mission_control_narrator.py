"""Plain-English Multi-Train Mission Control Narrator.

Pure Python 3.10+ stdlib module that turns multi-train PR merges, active epics,
and blockers into concise plain-English operator updates while enforcing:
- Strict Bucket-A redaction (secrets/tokens, machine-local host paths, emails,
  usernames, and raw UUIDs/CIDs).
- Zero internal jargon and zero raw UUID/CID soup.
- Honesty Ladder semantics (never inventing counts or faking green status;
  empty or unknown states are reported plainly).
- Zero invented concurrency caps.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "MissionControlNarrationV1",
    "narrate_mission_control",
    "redact_mission_text",
]

# Bucket-A redaction patterns.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|token)"
        r"\s*[=:]\s*['\"]?[^\s'\";,]+['\"]?"
    ),
)

_LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\(?:[^\\\s\"']+\\)*[^\\\s\"']*"),
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:/(?:[^/\s\"']+/)*[^/\s\"']*"),
    re.compile(r"(?<![A-Za-z0-9])/(?:Users|home)/[^\s\"']+"),
)

_UUID_PATTERN = re.compile(
    r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
)

_EMAIL_PATTERN = re.compile(
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"
)

_USERNAME_KV_PATTERN = re.compile(
    r"(?i)\b(user(?:name)?|owner_user|account_user)\s*([=:])\s*['\"]?([A-Za-z0-9._\-]+)['\"]?"
)

_STATUS_PLAIN: Mapping[str, str] = {
    "merged": "merged",
    "green": "passing checks",
    "passing": "passing checks",
    "open": "open",
    "in-progress": "in progress",
    "in_progress": "in progress",
    "in-review": "in review",
    "in_review": "in review",
    "blocked": "blocked",
    "failed": "needs attention",
    "failing": "needs attention",
    "pending": "waiting",
    "queued": "waiting",
    "unknown": "status unknown",
}


def redact_mission_text(
    value: Any,
    *,
    known_usernames: Sequence[str] = (),
) -> tuple[str, dict[str, int]]:
    """Redact secrets, host paths, emails, usernames, and raw UUIDs/CIDs.

    Returns ``(clean_text, counts_by_category)``.
    """
    text = str(value if value is not None else "")
    counts: dict[str, int] = {
        "secrets": 0,
        "paths": 0,
        "uuids": 0,
        "usernames": 0,
    }

    for pattern in _SECRET_PATTERNS:
        text, n = pattern.subn("[redacted secret]", text)
        counts["secrets"] += n

    for pattern in _LOCAL_PATH_PATTERNS:
        text, n = pattern.subn("[redacted path]", text)
        counts["paths"] += n

    text, n = _UUID_PATTERN.subn("[redacted id]", text)
    counts["uuids"] += n

    text, n = _EMAIL_PATTERN.subn("[redacted user]", text)
    counts["usernames"] += n

    text, n = _USERNAME_KV_PATTERN.subn(r"\1\2[redacted user]", text)
    counts["usernames"] += n

    for uname in known_usernames:
        cleaned = str(uname).strip()
        if not cleaned:
            continue
        pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(cleaned)}(?![A-Za-z0-9_])")
        text, n = pat.subn("[redacted user]", text)
        counts["usernames"] += n

    return text.strip(), counts


def _merge_counts(target: dict[str, int], delta: Mapping[str, int]) -> None:
    for key, val in delta.items():
        target[key] = target.get(key, 0) + int(val)


def _has_raw_leak(text: str, *, known_usernames: Sequence[str] = ()) -> bool:
    if _UUID_PATTERN.search(text):
        return True
    if _EMAIL_PATTERN.search(text):
        return True
    if any(p.search(text) for p in _LOCAL_PATH_PATTERNS):
        return True
    if any(p.search(text) for p in _SECRET_PATTERNS):
        return True
    for uname in known_usernames:
        cleaned = str(uname).strip()
        if cleaned and re.search(rf"(?<![A-Za-z0-9_]){re.escape(cleaned)}(?![A-Za-z0-9_])", text):
            return True
    return False


def _plain_status(raw_status: Any) -> str:
    key = str(raw_status or "").strip().lower()
    if not key:
        return "status unknown"
    return _STATUS_PLAIN.get(key, key.replace("_", " ").replace("-", " "))


@dataclass
class MissionControlNarrationV1:
    """Structured plain-English narration for multi-train mission control."""

    title: str
    headline: str
    summary: str
    train_lines: list[str] = field(default_factory=list)
    epic_lines: list[str] = field(default_factory=list)
    blocker_lines: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    redaction_receipt: dict[str, Any] = field(default_factory=dict)
    schema_version: str = "MissionControlNarrationV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def render_plain_text(self) -> str:
        """Return the concise plain-English narration text."""
        return self.summary

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "title": self.title,
            "headline": self.headline,
            "summary": self.summary,
            "train_lines": list(self.train_lines),
            "epic_lines": list(self.epic_lines),
            "blocker_lines": list(self.blocker_lines),
            "counts": dict(self.counts),
            "redaction_receipt": dict(self.redaction_receipt),
            "timestamp_utc": self.timestamp_utc,
        }


def narrate_mission_control(
    snapshot: Mapping[str, Any] | None = None,
    *,
    merge_trains: Sequence[Mapping[str, Any]] | None = None,
    active_epics: Sequence[Mapping[str, Any]] | None = None,
    blockers: Sequence[Mapping[str, Any] | str] | None = None,
    wave_telemetry: Mapping[str, Any] | None = None,
    title: str = "Mission Control",
    known_usernames: Sequence[str] = (),
) -> MissionControlNarrationV1:
    """Narrate multi-train PR merges, active epics, and blockers in plain English."""
    data = snapshot if isinstance(snapshot, Mapping) else {}
    trains_in = list(merge_trains if merge_trains is not None else (data.get("merge_trains") or ()))
    epics_in = list(active_epics if active_epics is not None else (data.get("active_epics") or ()))
    blockers_in = list(blockers if blockers is not None else (data.get("blockers") or ()))
    wave_in = wave_telemetry if wave_telemetry is not None else data.get("wave_telemetry")

    redactions: dict[str, int] = {"secrets": 0, "paths": 0, "uuids": 0, "usernames": 0}

    clean_title, c = redact_mission_text(title or data.get("title") or "Mission Control", known_usernames=known_usernames)
    _merge_counts(redactions, c)
    if not clean_title:
        clean_title = "Mission Control"

    train_lines: list[str] = []
    merged_pr_count = 0
    for idx, train in enumerate(trains_in, start=1):
        if not isinstance(train, Mapping):
            continue
        name, c = redact_mission_text(train.get("name") or train.get("label") or f"Train {idx}", known_usernames=known_usernames)
        _merge_counts(redactions, c)
        status = _plain_status(train.get("status"))
        merged_raw = train.get("merged_prs")
        if isinstance(merged_raw, Sequence) and not isinstance(merged_raw, (str, bytes)):
            pr_labels: list[str] = []
            for item in merged_raw:
                cleaned_pr, c = redact_mission_text(item, known_usernames=known_usernames)
                _merge_counts(redactions, c)
                if cleaned_pr:
                    pr_labels.append(f"#{cleaned_pr}" if cleaned_pr.isdigit() else cleaned_pr)
            merged_pr_count += len(pr_labels)
            if pr_labels:
                train_lines.append(f"- {name} ({status}): merged {', '.join(pr_labels)}.")
            else:
                train_lines.append(f"- {name} ({status}): no merged pull requests reported.")
        elif isinstance(train.get("merged_count"), int):
            count_val = max(0, train["merged_count"])
            merged_pr_count += count_val
            train_lines.append(f"- {name} ({status}): merged {count_val} pull request(s).")
        else:
            train_lines.append(f"- {name} ({status}): merge count unknown.")

    epic_lines: list[str] = []
    for idx, epic in enumerate(epics_in, start=1):
        if not isinstance(epic, Mapping):
            continue
        epic_title, c = redact_mission_text(epic.get("title") or epic.get("name") or f"Epic {idx}", known_usernames=known_usernames)
        _merge_counts(redactions, c)
        raw_num = epic.get("number") or epic.get("id")
        num_str = ""
        if raw_num is not None:
            cleaned_num, c = redact_mission_text(raw_num, known_usernames=known_usernames)
            _merge_counts(redactions, c)
            if cleaned_num and cleaned_num != "[redacted id]":
                num_str = f" (#{cleaned_num})" if cleaned_num.isdigit() else f" ({cleaned_num})"
        status = _plain_status(epic.get("status"))
        detail_raw = epic.get("summary") or epic.get("next_step") or ""
        if detail_raw:
            detail, c = redact_mission_text(detail_raw, known_usernames=known_usernames)
            _merge_counts(redactions, c)
            epic_lines.append(f"- {epic_title}{num_str} — {status}: {detail}")
        else:
            epic_lines.append(f"- {epic_title}{num_str} — {status}.")

    blocker_lines: list[str] = []
    for item in blockers_in:
        if isinstance(item, Mapping):
            b_text, c = redact_mission_text(item.get("summary") or item.get("reason") or item.get("title") or "unspecified blocker", known_usernames=known_usernames)
            _merge_counts(redactions, c)
            scope_raw = item.get("scope") or item.get("train") or item.get("epic")
            if scope_raw:
                scope, c = redact_mission_text(scope_raw, known_usernames=known_usernames)
                _merge_counts(redactions, c)
                blocker_lines.append(f"- {scope}: {b_text}")
            else:
                blocker_lines.append(f"- {b_text}")
        else:
            b_text, c = redact_mission_text(item, known_usernames=known_usernames)
            _merge_counts(redactions, c)
            if b_text:
                blocker_lines.append(f"- {b_text}")

    if not train_lines and not epic_lines and not blocker_lines:
        headline = f"{clean_title}: no updates reported yet."
    else:
        headline = (
            f"{clean_title}: {len(train_lines)} merge lane(s), "
            f"{merged_pr_count} merged pull request(s), "
            f"{len(epic_lines)} active epic(s), and "
            f"{len(blocker_lines)} blocker(s)."
        )

    sections: list[str] = [headline]
    sections.append("")
    sections.append("Merged Updates:")
    if train_lines:
        sections.extend(train_lines)
    else:
        sections.append("- No merge updates reported yet.")

    sections.append("")
    sections.append("Active Epics:")
    if epic_lines:
        sections.extend(epic_lines)
    else:
        sections.append("- No active epics reported.")

    sections.append("")
    sections.append("Blockers:")
    if blocker_lines:
        sections.extend(blocker_lines)
    else:
        sections.append("- No blockers reported.")

    if isinstance(wave_in, Mapping):
        from fractalpus.humanizer.plain_english_wave_narrator import (
            narrate_wave_plain_english,
        )

        wave_report = narrate_wave_plain_english(
            wave_in,
            known_usernames=known_usernames,
        )
        _merge_counts(redactions, wave_report.redaction_receipt.get("redactions_applied") or {})
        sections.append("")
        sections.append("Wave Updates:")
        sections.append(wave_report.headline)
        sections.extend(
            wave_report.pr_lines
            + wave_report.ci_lines
            + wave_report.worktree_lines
            + wave_report.blocker_lines
        )

    summary = "\n".join(sections)
    zero_raw_leaks = not _has_raw_leak(summary, known_usernames=known_usernames)
    receipt: dict[str, Any] = {
        "redactions_applied": dict(redactions),
        "total_redactions": sum(redactions.values()),
        "zero_raw_leaks": zero_raw_leaks,
    }

    return MissionControlNarrationV1(
        title=clean_title,
        headline=headline,
        summary=summary,
        train_lines=train_lines,
        epic_lines=epic_lines,
        blocker_lines=blocker_lines,
        counts={
            "merge_trains": len(train_lines),
            "merged_prs": merged_pr_count,
            "active_epics": len(epic_lines),
            "blockers": len(blocker_lines),
        },
        redaction_receipt=receipt,
    )
