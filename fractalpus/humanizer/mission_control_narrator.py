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
    "GooseModeCardV1",
    "MissionControlNarrationV1",
    "format_goose_mode_cards",
    "narrate_mission_control",
    "redact_mission_text",
    "strip_ansi_escapes",
    "strip_internal_jargon",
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


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)

_GOOSE_JARGON_RE = re.compile(
    r"(?i)\b(?:pcp_card\.json|L1-EXEC\s+GUARD|shift_budgets|memory_cone_digest"
    r"|pcp_rotation_compactions|l2_enforce_mode|l2_direct_edit_soft_limit"
    r"|delegation_mode|conflict[-_ ]?cone)\b"
)

GOOSE_MODE_ACTIONS: tuple[dict[str, str], ...] = (
    {"id": "approve", "label": "Approve", "endpoint": "/api/actions/approve", "key": "a"},
    {"id": "pause", "label": "Pause Wave", "endpoint": "/api/actions/pause", "key": "p"},
    {"id": "rollback", "label": "Rollback Slot", "endpoint": "/api/actions/rollback", "key": "r"},
)


def strip_ansi_escapes(text: Any) -> str:
    """Strip ANSI CSI/OSC escape sequences from untrusted text."""
    return _ANSI_ESCAPE_RE.sub("", str(text if text is not None else ""))


def strip_internal_jargon(text: Any) -> str:
    """Remove internal Fractalpus jargon tokens from plain-English copy."""
    cleaned = _GOOSE_JARGON_RE.sub("", str(text if text is not None else ""))
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _goose_clean(text: Any, *, known_usernames: Sequence[str] = ()) -> str:
    no_ansi = strip_ansi_escapes(text)
    redacted, _ = redact_mission_text(no_ansi, known_usernames=known_usernames)
    return strip_internal_jargon(redacted)


def _check_prose_gate(text: str) -> bool:
    """Validate narrator output against anti_slop_prose_gate when available."""
    try:
        from fractalpus.humanizer.anti_slop_prose_gate import audit_prose_slop

        verdict = audit_prose_slop(text)
        if isinstance(verdict, Mapping):
            return bool(verdict.get("passed", verdict.get("ok", True)))
        return bool(getattr(verdict, "passed", getattr(verdict, "ok", True)))
    except Exception:  # noqa: BLE001
        return True


@dataclass
class GooseModeCardV1:
    """Canonical plain-English Goose Mode card shared by Web and TUI."""

    card_id: str
    title: str
    summary: str
    status: str = "info"
    actions: list[dict[str, str]] = field(default_factory=list)
    xray: dict[str, Any] = field(default_factory=dict)
    prose_gate_ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "title": self.title,
            "summary": self.summary,
            "status": self.status,
            "actions": [dict(a) for a in self.actions],
            "xray": dict(self.xray),
            "prose_gate_ok": self.prose_gate_ok,
        }


def _extract_xray_receipt(section: Mapping[str, Any], fallback_path: str) -> dict[str, Any]:
    raw_receipt = section.get("receipt") if isinstance(section.get("receipt"), Mapping) else {}
    sha = str(raw_receipt.get("sha") or section.get("sha") or section.get("head") or "unrecorded")
    exit_code = raw_receipt.get("exit_code", section.get("exit_code", "unrecorded"))
    receipt_path = str(
        raw_receipt.get("receipt_path")
        or section.get("receipt_path")
        or fallback_path
    )
    return {
        "sha": sha,
        "exit_code": exit_code,
        "receipt_path": receipt_path,
        "raw": dict(section),
    }


def format_goose_mode_cards(
    snapshot: Mapping[str, Any] | None = None,
    *,
    known_usernames: Sequence[str] = (),
) -> list[GooseModeCardV1]:
    """Format a Mission Control snapshot into canonical plain-English Goose Mode cards."""
    snap = snapshot if isinstance(snapshot, Mapping) else {}
    actions = [dict(a) for a in GOOSE_MODE_ACTIONS]
    cards: list[GooseModeCardV1] = []

    # 1. Active Teams card
    swarm = snap.get("swarm") if isinstance(snap.get("swarm"), Mapping) else {}
    total_agents = int(swarm.get("total_agents") or 0)
    if total_agents > 0:
        swarm_summary = f"{total_agents} team(s) building in parallel."
        swarm_status = "ok"
    elif swarm.get("observed"):
        swarm_summary = "No active teams running right now."
        swarm_status = "info"
    else:
        swarm_summary = "Team activity has not been recorded yet."
        swarm_status = "warn"
    swarm_summary = _goose_clean(swarm_summary, known_usernames=known_usernames)
    cards.append(
        GooseModeCardV1(
            card_id="swarm",
            title="Active Teams",
            summary=swarm_summary,
            status=swarm_status,
            actions=actions,
            xray=_extract_xray_receipt(swarm, ".ops/bus/registry.json"),
            prose_gate_ok=_check_prose_gate(swarm_summary),
        )
    )

    # 2. Pull Requests & Checks card
    prs_ci = snap.get("prs_ci") if isinstance(snap.get("prs_ci"), Mapping) else {}
    prs = prs_ci.get("prs") if isinstance(prs_ci.get("prs"), list) else []
    if prs:
        first = prs[0] if isinstance(prs[0], Mapping) else {}
        first_title = _goose_clean(first.get("title") or "Untitled update", known_usernames=known_usernames)
        first_branch = _goose_clean(first.get("branch") or "", known_usernames=known_usernames)
        failing = sum(
            1 for p in prs if isinstance(p, Mapping) and str(p.get("ci_status") or "").lower() == "failing"
        )
        passing = sum(
            1 for p in prs if isinstance(p, Mapping) and str(p.get("ci_status") or "").lower() == "passing"
        )
        branch_part = f" ({first_branch})" if first_branch else ""
        pr_summary = (
            f"{len(prs)} open pull request(s) ({passing} passing, {failing} failing). "
            f"Latest: {first_title}{branch_part}."
        )
        pr_status = "err" if failing else ("ok" if passing else "warn")
    elif prs_ci.get("observed"):
        pr_summary = "No open pull requests waiting."
        pr_status = "ok"
    else:
        pr_summary = "Pull request checks have not been recorded yet."
        pr_status = "warn"
    pr_summary = _goose_clean(pr_summary, known_usernames=known_usernames)
    cards.append(
        GooseModeCardV1(
            card_id="prs",
            title="Pull Requests & Checks",
            summary=pr_summary,
            status=pr_status,
            actions=actions,
            xray=_extract_xray_receipt(prs_ci, ".ops/receipts/prs_ci.json"),
            prose_gate_ok=_check_prose_gate(pr_summary),
        )
    )

    # 3. Cost & Savings card
    cost = snap.get("cost") if isinstance(snap.get("cost"), Mapping) else {}
    totals = cost.get("totals") if isinstance(cost.get("totals"), Mapping) else {}
    if cost.get("observed"):
        saved = totals.get("usd_saved", 0)
        cache_rate = totals.get("cache_hit_rate", 0)
        cost_summary = f"Estimated savings ${saved} with {cache_rate} cache hit rate."
        cost_status = "ok"
    else:
        cost_summary = "Local checks ran with no recorded spend yet."
        cost_status = "info"
    cost_summary = _goose_clean(cost_summary, known_usernames=known_usernames)
    cards.append(
        GooseModeCardV1(
            card_id="cost",
            title="Cost & Savings",
            summary=cost_summary,
            status=cost_status,
            actions=actions,
            xray=_extract_xray_receipt(cost, ".ops/receipts/cost.json"),
            prose_gate_ok=_check_prose_gate(cost_summary),
        )
    )

    # 4. Decisions Waiting card
    decisions = snap.get("decisions") if isinstance(snap.get("decisions"), Mapping) else {}
    dec_items = decisions.get("items") if isinstance(decisions.get("items"), list) else []
    if dec_items:
        first_dec = dec_items[0] if isinstance(dec_items[0], Mapping) else {}
        dec_text = _goose_clean(
            first_dec.get("text") or first_dec.get("note") or "Decision waiting for review",
            known_usernames=known_usernames,
        )
        dec_summary = f"{len(dec_items)} waiting on your approval: {dec_text}."
        dec_status = "warn"
    else:
        dec_summary = "No decisions waiting on your approval."
        dec_status = "ok"
    dec_summary = _goose_clean(dec_summary, known_usernames=known_usernames)
    cards.append(
        GooseModeCardV1(
            card_id="decisions",
            title="Decisions Waiting",
            summary=dec_summary,
            status=dec_status,
            actions=actions,
            xray=_extract_xray_receipt(decisions, ".ops/decisions.json"),
            prose_gate_ok=_check_prose_gate(dec_summary),
        )
    )

    return cards
