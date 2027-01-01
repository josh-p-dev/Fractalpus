"""Zero-Jargon Plain-English Wave Narrator.

Pure Python 3.10+ stdlib module (plus ``fractalpus.fs_atomic`` for atomic
disk persistence) that translates PR, CI, worktree, and blocker telemetry
into clear, zero-jargon human language while enforcing strict Bucket-A
redaction of secrets/tokens, machine-local host paths, emails, usernames,
and raw UUIDs/CIDs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.humanizer.mission_control_narrator import (
    _has_raw_leak,
    redact_mission_text,
)

__all__ = [
    "WaveNarrationReport",
    "narrate_wave_plain_english",
    "write_wave_narration_report",
]

_PLAIN_WAVE_STATUS: Mapping[str, str] = {
    "merged": "merged",
    "green": "passing checks",
    "passing": "passing checks",
    "success": "passing checks",
    "passed": "passing checks",
    "open": "open",
    "draft": "draft",
    "in-progress": "in progress",
    "in_progress": "in progress",
    "in-review": "in review",
    "in_review": "in review",
    "blocked": "blocked",
    "failed": "needs attention",
    "failure": "needs attention",
    "failing": "needs attention",
    "error": "needs attention",
    "pending": "waiting",
    "queued": "waiting",
    "running": "running",
    "clean": "clean",
    "dirty": "has local changes",
    "stale": "needs cleanup",
    "unknown": "status unknown",
}


def _merge_redactions(target: dict[str, int], delta: Mapping[str, int]) -> None:
    for key, val in delta.items():
        target[key] = target.get(key, 0) + int(val)


def _plain_status(raw_status: Any) -> str:
    key = str(raw_status or "").strip().lower()
    if not key:
        return "status unknown"
    return _PLAIN_WAVE_STATUS.get(key, key.replace("_", " ").replace("-", " "))


@dataclass
class WaveNarrationReport:
    """Structured plain-English narration for a wave's PR, CI, worktree, and blocker telemetry."""

    headline: str
    summary: str
    pr_lines: list[str] = field(default_factory=list)
    ci_lines: list[str] = field(default_factory=list)
    worktree_lines: list[str] = field(default_factory=list)
    blocker_lines: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    redaction_receipt: dict[str, Any] = field(default_factory=dict)
    schema_version: str = "WaveNarrationReportV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def render_plain_text(self) -> str:
        """Return the plain-English narration text."""
        return self.summary

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "headline": self.headline,
            "summary": self.summary,
            "pr_lines": list(self.pr_lines),
            "ci_lines": list(self.ci_lines),
            "worktree_lines": list(self.worktree_lines),
            "blocker_lines": list(self.blocker_lines),
            "counts": dict(self.counts),
            "redaction_receipt": dict(self.redaction_receipt),
            "timestamp_utc": self.timestamp_utc,
        }


def narrate_wave_plain_english(
    wave_telemetry: Mapping[str, Any] | None = None,
    *,
    prs: Sequence[Mapping[str, Any]] | None = None,
    ci_runs: Sequence[Mapping[str, Any]] | None = None,
    worktrees: Sequence[Mapping[str, Any]] | None = None,
    blockers: Sequence[Mapping[str, Any] | str] | None = None,
    wave_name: str = "Wave",
    known_usernames: Sequence[str] = (),
) -> WaveNarrationReport:
    """Translate PR, CI, worktree, and blocker telemetry into plain English."""
    data = wave_telemetry if isinstance(wave_telemetry, Mapping) else {}
    prs_in = list(prs if prs is not None else (data.get("prs") or data.get("pull_requests") or ()))
    ci_in = list(ci_runs if ci_runs is not None else (data.get("ci_runs") or data.get("ci") or ()))
    wt_in = list(worktrees if worktrees is not None else (data.get("worktrees") or ()))
    blockers_in = list(blockers if blockers is not None else (data.get("blockers") or ()))

    redactions: dict[str, int] = {"secrets": 0, "paths": 0, "uuids": 0, "usernames": 0}
    raw_wave_name = wave_name if wave_name != "Wave" else (data.get("wave_name") or data.get("name") or "Wave")
    clean_wave_name, c = redact_mission_text(raw_wave_name, known_usernames=known_usernames)
    _merge_redactions(redactions, c)
    if not clean_wave_name:
        clean_wave_name = "Wave"

    pr_lines: list[str] = []
    merged_count = 0
    for idx, pr in enumerate(prs_in, start=1):
        if not isinstance(pr, Mapping):
            continue
        raw_num = pr.get("number") if pr.get("number") is not None else pr.get("id")
        num_label = ""
        if raw_num is not None:
            cleaned_num, c = redact_mission_text(raw_num, known_usernames=known_usernames)
            _merge_redactions(redactions, c)
            if cleaned_num and cleaned_num != "[redacted id]":
                num_label = f"#{cleaned_num}" if cleaned_num.isdigit() else cleaned_num
        title, c = redact_mission_text(pr.get("title") or f"Pull request {idx}", known_usernames=known_usernames)
        _merge_redactions(redactions, c)
        status_raw = str(pr.get("status") or pr.get("state") or "").strip().lower()
        if status_raw == "merged":
            merged_count += 1
        status = _plain_status(status_raw)
        prefix = f"{num_label} " if num_label else ""
        pr_lines.append(f"- {prefix}{title} ({status}).")

    ci_lines: list[str] = []
    passing_ci = 0
    failing_ci = 0
    for idx, run in enumerate(ci_in, start=1):
        if not isinstance(run, Mapping):
            continue
        name, c = redact_mission_text(run.get("name") or run.get("workflow") or f"Check {idx}", known_usernames=known_usernames)
        _merge_redactions(redactions, c)
        status_raw = str(run.get("conclusion") or run.get("status") or "").strip().lower()
        if status_raw in {"green", "passing", "success", "passed"}:
            passing_ci += 1
        elif status_raw in {"failed", "failure", "failing", "error"}:
            failing_ci += 1
        status = _plain_status(status_raw)
        detail_raw = run.get("summary") or run.get("detail") or ""
        if detail_raw:
            detail, c = redact_mission_text(detail_raw, known_usernames=known_usernames)
            _merge_redactions(redactions, c)
            ci_lines.append(f"- {name}: {status} — {detail}")
        else:
            ci_lines.append(f"- {name}: {status}.")

    worktree_lines: list[str] = []
    for idx, wt in enumerate(wt_in, start=1):
        if not isinstance(wt, Mapping):
            continue
        label, c = redact_mission_text(wt.get("name") or wt.get("branch") or wt.get("path") or f"Workspace {idx}", known_usernames=known_usernames)
        _merge_redactions(redactions, c)
        status = _plain_status(wt.get("status") or wt.get("state"))
        note_raw = wt.get("summary") or wt.get("note") or ""
        if note_raw:
            note, c = redact_mission_text(note_raw, known_usernames=known_usernames)
            _merge_redactions(redactions, c)
            worktree_lines.append(f"- {label}: {status} — {note}")
        else:
            worktree_lines.append(f"- {label}: {status}.")

    blocker_lines: list[str] = []
    for item in blockers_in:
        if isinstance(item, Mapping):
            b_text, c = redact_mission_text(
                item.get("summary") or item.get("reason") or item.get("title") or "unspecified blocker",
                known_usernames=known_usernames,
            )
            _merge_redactions(redactions, c)
            scope_raw = item.get("scope") or item.get("area") or item.get("pr")
            if scope_raw:
                scope, c = redact_mission_text(scope_raw, known_usernames=known_usernames)
                _merge_redactions(redactions, c)
                blocker_lines.append(f"- {scope}: {b_text}")
            else:
                blocker_lines.append(f"- {b_text}")
        else:
            b_text, c = redact_mission_text(item, known_usernames=known_usernames)
            _merge_redactions(redactions, c)
            if b_text:
                blocker_lines.append(f"- {b_text}")

    if not pr_lines and not ci_lines and not worktree_lines and not blocker_lines:
        headline = f"{clean_wave_name}: no updates reported."
    else:
        headline = (
            f"{clean_wave_name}: {len(pr_lines)} pull request(s) ({merged_count} merged), "
            f"{len(ci_lines)} check(s) ({passing_ci} passing, {failing_ci} needing attention), "
            f"{len(worktree_lines)} workspace(s), and {len(blocker_lines)} blocker(s)."
        )

    sections: list[str] = [headline]
    sections.append("")
    sections.append("Pull Requests:")
    sections.extend(pr_lines if pr_lines else ["- No pull request updates reported."])
    sections.append("")
    sections.append("Checks:")
    sections.extend(ci_lines if ci_lines else ["- No check updates reported."])
    sections.append("")
    sections.append("Workspaces:")
    sections.extend(worktree_lines if worktree_lines else ["- No workspace updates reported."])
    sections.append("")
    sections.append("Blockers:")
    sections.extend(blocker_lines if blocker_lines else ["- No blockers reported."])

    summary = "\n".join(sections)
    zero_raw_leaks = not _has_raw_leak(summary, known_usernames=known_usernames)
    receipt: dict[str, Any] = {
        "redactions_applied": dict(redactions),
        "total_redactions": sum(redactions.values()),
        "zero_raw_leaks": zero_raw_leaks,
    }

    return WaveNarrationReport(
        headline=headline,
        summary=summary,
        pr_lines=pr_lines,
        ci_lines=ci_lines,
        worktree_lines=worktree_lines,
        blocker_lines=blocker_lines,
        counts={
            "prs": len(pr_lines),
            "merged_prs": merged_count,
            "ci_runs": len(ci_lines),
            "passing_ci": passing_ci,
            "failing_ci": failing_ci,
            "worktrees": len(worktree_lines),
            "blockers": len(blocker_lines),
        },
        redaction_receipt=receipt,
    )


def write_wave_narration_report(report: WaveNarrationReport, path: str | Path) -> Path:
    """Persist a ``WaveNarrationReport`` atomically as JSON via ``fractalpus.fs_atomic``."""
    target = Path(path)
    atomic_write_json(target, report.to_dict())
    return target
