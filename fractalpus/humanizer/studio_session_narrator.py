"""Studio Session Narrator for live-verified multi-seat real-computer receipts.

Pure Python 3.10+ stdlib module that turns multi-seat real-computer receipts
and Tier B consent events into concise plain-English operator digests while
enforcing:
- Strict Honesty Ladder separation (never conflating ``unit_verified``,
  ``mocked``, ``dry_run``, ``unverified``, or ``planned`` with ``live_verified``).
- Canon Law 1 compliance reporting (hybrid read / hardware write).
- Explicit Tier B consent pause tracking (payments, external posts/messages,
  destructive mutations, login/MFA/CAPTCHA walls).
- Strict Bucket-A hygiene redaction (secrets and machine-local host paths).
- Zero invented concurrency caps.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "CANON_LAW_1_LABEL",
    "HONESTY_RUNGS",
    "TIER_B_CATEGORIES",
    "SessionNarrationDigestV1",
    "classify_honesty_rung",
    "narrate_studio_session",
    "redact_operator_text",
]

HONESTY_RUNGS: tuple[str, ...] = (
    "live_verified",
    "unit_verified",
    "mocked",
    "dry_run",
    "unverified",
    "planned",
)

_RUNG_ALIASES: Mapping[str, str] = {
    "live": "live_verified",
    "live_verified": "live_verified",
    "e2e_live": "live_verified",
    "unit": "unit_verified",
    "unit_verified": "unit_verified",
    "test_verified": "unit_verified",
    "mock": "mocked",
    "mocked": "mocked",
    "stub": "mocked",
    "stubbed": "mocked",
    "simulated": "mocked",
    "dry-run": "dry_run",
    "dry_run": "dry_run",
    "dryrun": "dry_run",
    "planned": "planned",
    "pending": "planned",
    "intended": "planned",
    "unverified": "unverified",
    "unknown": "unverified",
}

CANON_LAW_1_LABEL = "Canon Law 1 (hybrid read / hardware write)"

TIER_B_CATEGORIES: tuple[str, ...] = (
    "payment",
    "external_post",
    "external_message",
    "destructive_mutation",
    "login_mfa_captcha",
)

_TIER_B_ALIASES: Mapping[str, str] = {
    "payment": "payment",
    "payments": "payment",
    "purchase": "payment",
    "checkout": "payment",
    "billing": "payment",
    "external_post": "external_post",
    "post": "external_post",
    "publish": "external_post",
    "external_message": "external_message",
    "message": "external_message",
    "email": "external_message",
    "dm": "external_message",
    "destructive": "destructive_mutation",
    "destructive_mutation": "destructive_mutation",
    "delete": "destructive_mutation",
    "login": "login_mfa_captcha",
    "mfa": "login_mfa_captcha",
    "captcha": "login_mfa_captcha",
    "auth_wall": "login_mfa_captcha",
    "login_mfa_captcha": "login_mfa_captcha",
}

# Bucket-A redaction patterns: secrets & machine-local host paths.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{12,}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}"), "Bearer [REDACTED_SECRET]"),
    (
        re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|token)\s*([=:])\s*['\"]?[^\s'\";,]+['\"]?"),
        r"\1\2[REDACTED_SECRET]",
    ),
)

_LOCAL_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\(?:[^\\\s\"']+\\)*[^\\\s\"']*"), "[REDACTED_PATH]"),
    (re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:/(?:[^/\s\"']+/)*[^/\s\"']*"), "[REDACTED_PATH]"),
    (re.compile(r"(?<![A-Za-z0-9])/(?:Users|home)/[^\s\"']+"), "[REDACTED_PATH]"),
)


def redact_operator_text(value: Any) -> str:
    """Redact stray secret-like values and machine-local host paths from text."""
    text = str(value if value is not None else "")
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    for pattern, repl in _LOCAL_PATH_PATTERNS:
        text = pattern.sub(repl, text)
    return text.strip()


def classify_honesty_rung(receipt: Mapping[str, Any]) -> str:
    """Return the exact Honesty Ladder rung for a receipt.

    Never promotes ``unit_verified``, ``mocked``, ``dry_run``, ``unverified``,
    or ``planned`` to ``live_verified``.
    """
    raw = str(
        receipt.get("verification_rung")
        or receipt.get("honesty_rung")
        or receipt.get("verification_status")
        or receipt.get("status_rung")
        or ""
    ).strip().lower()
    if raw in _RUNG_ALIASES:
        return _RUNG_ALIASES[raw]

    if receipt.get("mocked") is True:
        return "mocked"
    if receipt.get("dry_run") is True:
        return "dry_run"
    if receipt.get("live_verified") is True and not receipt.get("mocked") and not receipt.get("dry_run"):
        return "live_verified"
    if receipt.get("unit_verified") is True:
        return "unit_verified"
    if receipt.get("planned") is True:
        return "planned"
    return "unverified"


def _normalize_tier_b_category(event: Mapping[str, Any]) -> str:
    raw = str(event.get("category") or event.get("kind") or event.get("action_type") or "").strip().lower()
    return _TIER_B_ALIASES.get(raw, raw or "unspecified_tier_b")


@dataclass
class SessionNarrationDigestV1:
    """Structured plain-English operator digest for a multi-seat studio session."""

    session_id: str
    headline: str
    seat_summaries: list[dict[str, Any]] = field(default_factory=list)
    rung_counts: dict[str, int] = field(default_factory=dict)
    canon_law_1_status: str = "unverified"
    canon_law_1_violations: list[str] = field(default_factory=list)
    tier_b_pauses: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    receipt_refs: list[str] = field(default_factory=list)
    narrative_lines: list[str] = field(default_factory=list)
    schema_version: str = "SessionNarrationDigestV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "headline": self.headline,
            "seat_summaries": list(self.seat_summaries),
            "rung_counts": dict(self.rung_counts),
            "canon_law_1_status": self.canon_law_1_status,
            "canon_law_1_violations": list(self.canon_law_1_violations),
            "tier_b_pauses": list(self.tier_b_pauses),
            "blockers": list(self.blockers),
            "receipt_refs": list(self.receipt_refs),
            "narrative_lines": list(self.narrative_lines),
            "timestamp_utc": self.timestamp_utc,
        }

    def render_markdown(self) -> str:
        """Render the operator digest as concise redacted Markdown."""
        lines: list[str] = [f"## Studio Session Digest: `{self.session_id}`", "", self.headline, ""]
        if self.rung_counts:
            rung_parts = [f"{rung}={self.rung_counts[rung]}" for rung in HONESTY_RUNGS if self.rung_counts.get(rung)]
            if rung_parts:
                lines.append(f"- **Honesty Ladder:** {', '.join(rung_parts)}")
        lines.append(f"- **{CANON_LAW_1_LABEL}:** `{self.canon_law_1_status}`")
        if self.canon_law_1_violations:
            lines.append(f"- **Canon Law 1 Violations:** {'; '.join(self.canon_law_1_violations)}")
        if self.seat_summaries:
            lines.append("")
            lines.append("### Seats")
            for seat in self.seat_summaries:
                ref_suffix = f" (ref: `{seat['receipt_ref']}`)" if seat.get("receipt_ref") else ""
                lines.append(
                    f"- **{seat['seat_id']}** [{seat['verification_rung']}]: {seat['summary']}{ref_suffix}"
                )
        if self.tier_b_pauses:
            lines.append("")
            lines.append("### Tier B Consent Pauses")
            for pause in self.tier_b_pauses:
                ref_suffix = f" (ref: `{pause['receipt_ref']}`)" if pause.get("receipt_ref") else ""
                lines.append(
                    f"- **{pause['category']}** ({pause['status']}): {pause['reason']}{ref_suffix}"
                )
        if self.blockers:
            lines.append("")
            lines.append("### Blockers")
            for blocker in self.blockers:
                lines.append(f"- {blocker}")
        if self.receipt_refs:
            lines.append("")
            lines.append(f"- **Receipt Refs:** {', '.join(f'`{r}`' for r in self.receipt_refs)}")
        return "\n".join(lines)


def narrate_studio_session(
    receipts: Sequence[Mapping[str, Any]],
    *,
    tier_b_events: Sequence[Mapping[str, Any]] = (),
    session_id: str = "studio-session",
) -> SessionNarrationDigestV1:
    """Summarize multi-seat real-computer receipts and Tier B events honestly."""
    clean_session_id = redact_operator_text(session_id) or "studio-session"
    rung_counter: Counter[str] = Counter()
    seat_summaries: list[dict[str, Any]] = []
    receipt_refs: list[str] = []
    blockers: list[str] = []
    canon_violations: list[str] = []
    canon_seen_true = False

    for idx, raw in enumerate(receipts, start=1):
        rung = classify_honesty_rung(raw)
        rung_counter[rung] += 1

        seat_id = redact_operator_text(raw.get("seat_id") or raw.get("seat") or f"seat-{idx}")
        app = redact_operator_text(raw.get("app") or raw.get("surface") or "")
        action_summary = redact_operator_text(raw.get("summary") or raw.get("action") or "no summary")
        label = f"{app}: {action_summary}" if app else action_summary
        ref = redact_operator_text(raw.get("receipt_ref") or raw.get("receipt_id") or raw.get("id") or "")
        if ref and ref not in receipt_refs:
            receipt_refs.append(ref)

        seat_summaries.append(
            {
                "seat_id": seat_id,
                "verification_rung": rung,
                "summary": label,
                "receipt_ref": ref,
            }
        )

        canon_flag = raw.get("canon_law_1_compliant")
        if canon_flag is True:
            canon_seen_true = True
        elif canon_flag is False:
            reason = redact_operator_text(raw.get("canon_law_1_violation") or "non-hardware write or bypass detected")
            canon_violations.append(f"{seat_id}: {reason}")

        raw_blocker = raw.get("blocker") or raw.get("error")
        if raw_blocker:
            blockers.append(f"{seat_id}: {redact_operator_text(raw_blocker)}")

    tier_b_pauses: list[dict[str, Any]] = []
    for raw_ev in tier_b_events:
        category = redact_operator_text(_normalize_tier_b_category(raw_ev))
        status = redact_operator_text(raw_ev.get("status") or "paused").lower()
        reason = redact_operator_text(raw_ev.get("reason") or raw_ev.get("summary") or "human confirmation required")
        ref = redact_operator_text(raw_ev.get("receipt_ref") or raw_ev.get("receipt_id") or raw_ev.get("id") or "")
        if ref and ref not in receipt_refs:
            receipt_refs.append(ref)
        tier_b_pauses.append(
            {
                "category": category,
                "status": status,
                "reason": reason,
                "receipt_ref": ref,
            }
        )

    if canon_violations:
        canon_status = "violation"
    elif canon_seen_true:
        canon_status = "compliant"
    else:
        canon_status = "unverified"

    live_count = rung_counter.get("live_verified", 0)
    total_count = len(receipts)
    non_live_count = total_count - live_count
    active_pauses = sum(1 for p in tier_b_pauses if p["status"] in {"paused", "pending"})
    headline = (
        f"{total_count} receipt(s) narrated: {live_count} live_verified, "
        f"{non_live_count} non-live; Canon Law 1={canon_status}; "
        f"{active_pauses} active Tier B pause(s); {len(blockers)} blocker(s)."
    )

    narrative_lines = [headline]
    for seat in seat_summaries:
        ref_part = f" [{seat['receipt_ref']}]" if seat["receipt_ref"] else ""
        narrative_lines.append(
            f"Seat {seat['seat_id']} ({seat['verification_rung']}): {seat['summary']}{ref_part}"
        )
    for pause in tier_b_pauses:
        ref_part = f" [{pause['receipt_ref']}]" if pause["receipt_ref"] else ""
        narrative_lines.append(
            f"Tier B pause ({pause['category']}, {pause['status']}): {pause['reason']}{ref_part}"
        )
    for blocker in blockers:
        narrative_lines.append(f"Blocker: {blocker}")

    return SessionNarrationDigestV1(
        session_id=clean_session_id,
        headline=headline,
        seat_summaries=seat_summaries,
        rung_counts={rung: rung_counter[rung] for rung in HONESTY_RUNGS if rung_counter.get(rung)},
        canon_law_1_status=canon_status,
        canon_law_1_violations=canon_violations,
        tier_b_pauses=tier_b_pauses,
        blockers=blockers,
        receipt_refs=receipt_refs,
        narrative_lines=narrative_lines,
    )
