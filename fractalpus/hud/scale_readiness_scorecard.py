"""Plain-English Goose 1M-User Scale Readiness Scorecard Aggregator.

FE-3 (#8920): Aggregates verified receipts across the 5 required scale
readiness pillars and produces an honest, zero-UUID, zero-ETA, zero-host-path
plain-English scorecard.

Fail-closed invariants:
- ``ready`` is ``True`` ONLY when ALL 5 required pillars are present, have
  ``status == "pass"``, have a non-empty plain-English ``detail``, and carry a
  parseable timezone-aware ISO-8601 UTC ``verified_at`` timestamp that is neither
  stale (``age > max_age_hours``) nor future-skewed beyond tolerance.
- Exact unverified pillar names are recorded in ``unverified_pillars`` and
  explicitly named in both ``summary`` and ``render_markdown()``.
- Grade ``"A"`` is awarded ONLY when ``ready`` is ``True``.
- Defense-in-depth scrubbing delegates to ``sanitize_zero_uuid_eta`` from
  ``goose_release_digest.py`` (imported lazily to avoid circular imports).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

__all__ = [
    "ALLOWED_STATUSES",
    "DEFAULT_FUTURE_SKEW_SECONDS",
    "DEFAULT_MAX_AGE_HOURS",
    "PILLAR_LABELS",
    "REQUIRED_PILLARS",
    "SCHEMA_VERSION",
    "ScaleReadinessScorecardV1",
    "build_scale_readiness_scorecard",
]

SCHEMA_VERSION = "scale_readiness_scorecard.v1"

REQUIRED_PILLARS: tuple[str, ...] = (
    "runtime_truth",
    "pqc_security",
    "native_speed",
    "autonomy_soak",
    "cross_harness",
)

PILLAR_LABELS: Mapping[str, str] = {
    "runtime_truth": "Runtime truth",
    "pqc_security": "Post-quantum security",
    "native_speed": "Native speed",
    "autonomy_soak": "Autonomy soak",
    "cross_harness": "Cross-harness compatibility",
}

ALLOWED_STATUSES: frozenset[str] = frozenset({"pass", "fail", "warn", "unobserved"})

_STATUS_PLAIN: Mapping[str, str] = {
    "pass": "verified and healthy",
    "fail": "needs attention",
    "warn": "worth a quick look",
    "unobserved": "not checked yet",
}

DEFAULT_MAX_AGE_HOURS: float = 24.0
DEFAULT_FUTURE_SKEW_SECONDS: float = 300.0


def _sanitize(text: str, *, known_usernames: Sequence[str] = ()) -> str:
    """Delegate scrubbing to goose_release_digest.sanitize_zero_uuid_eta."""
    from fractalpus.hud.goose_release_digest import sanitize_zero_uuid_eta

    return sanitize_zero_uuid_eta(text, known_usernames=known_usernames)


def _scrub_value(value: Any, *, known_usernames: Sequence[str] = ()) -> Any:
    """Defense-in-depth recursive scrub for serialized dict string fields."""
    if isinstance(value, str):
        return _sanitize(value, known_usernames=known_usernames)
    if isinstance(value, list):
        return [_scrub_value(item, known_usernames=known_usernames) for item in value]
    if isinstance(value, tuple):
        return [_scrub_value(item, known_usernames=known_usernames) for item in value]
    if isinstance(value, dict):
        return {
            k: _scrub_value(v, known_usernames=known_usernames)
            for k, v in value.items()
        }
    return value


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime):
        raise TypeError("now must be a datetime instance or None")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    return now.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_and_check_timestamp(
    raw_value: Any,
    *,
    now_utc: datetime,
    max_age_hours: float,
    future_skew_seconds: float,
) -> tuple[str, str | None]:
    """Return ``(normalized_iso_utc, error_reason_or_none)``."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        return "", "missing verification timestamp"
    text = raw_value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return "", "unparseable verification timestamp"
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return "", "verification timestamp is missing timezone"

    parsed_utc = parsed.astimezone(timezone.utc)
    delta = now_utc - parsed_utc
    if delta < -timedelta(seconds=future_skew_seconds):
        return _format_utc(parsed_utc), "verification timestamp is skewed into the future"
    if delta > timedelta(hours=max_age_hours):
        age_hours = delta.total_seconds() / 3600.0
        return (
            _format_utc(parsed_utc),
            f"receipt is stale ({age_hours:.1f}h old, limit {max_age_hours:g}h)",
        )
    return _format_utc(parsed_utc), None


def _compute_grade(*, ready: bool, verified_count: int, fail_count: int) -> str:
    """Compute an honest readiness grade; ``A`` ONLY when ``ready`` is True."""
    if ready:
        return "A"
    if verified_count == len(REQUIRED_PILLARS) - 1 and fail_count == 0:
        return "B"
    if verified_count >= 3 and fail_count == 0:
        return "C"
    if verified_count >= 1 and fail_count <= 1:
        return "D"
    return "F"


@dataclass(frozen=True)
class ScaleReadinessScorecardV1:
    """Honest plain-English scorecard for Goose 1M-user scale readiness."""

    schema_version: str
    ready: bool
    grade: str
    summary: str
    verified_count: int
    total_required: int
    max_age_hours: float
    evaluated_at: str
    pillars: tuple[dict[str, Any], ...]
    unverified_pillars: tuple[str, ...]
    bandit_leaderboard: Any = None

    def render_markdown(self) -> str:
        """Return the scrubbed plain-English markdown scorecard."""
        status_line = (
            f"**Readiness Grade:** {self.grade} — {self.summary}"
            f" ({self.verified_count}/{self.total_required} pillars verified,"
            f" checked at {self.evaluated_at})"
        )
        lines: list[str] = [
            "## Scale Readiness Scorecard",
            "",
            status_line,
        ]
        if self.unverified_pillars:
            lines.append("")
            lines.append(
                "**Unverified Pillars:** " + ", ".join(self.unverified_pillars)
            )
        lines.append("")
        for pillar in self.pillars:
            label = str(pillar.get("label", pillar.get("name", "")))
            name = str(pillar.get("name", ""))
            status_plain = str(pillar.get("status_plain", "not checked yet"))
            detail = str(pillar.get("detail", ""))
            reason = str(pillar.get("reason", ""))
            verified = bool(pillar.get("verified", False))
            if verified:
                lines.append(f"- **{label}** (`{name}`, {status_plain}): {detail}")
            elif reason:
                lines.append(
                    f"- **{label}** (`{name}`, {status_plain} — {reason}): {detail}"
                )
            else:
                lines.append(f"- **{label}** (`{name}`, {status_plain}): {detail}")

        if self.bandit_leaderboard is not None:
            lines.append("")
            lines.append(self.bandit_leaderboard.render_markdown())

        return "\n".join(
            _sanitize(line) if line.strip() else ""
            for line in lines
        ).strip()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict with defense-in-depth scrubbing."""
        raw: dict[str, Any] = {
            "schema_version": self.schema_version,
            "ready": self.ready,
            "grade": self.grade,
            "summary": self.summary,
            "verified_count": self.verified_count,
            "total_required": self.total_required,
            "max_age_hours": self.max_age_hours,
            "evaluated_at": self.evaluated_at,
            "pillars": [dict(pillar) for pillar in self.pillars],
            "unverified_pillars": list(self.unverified_pillars),
            "scorecard_markdown": self.render_markdown(),
        }
        if self.bandit_leaderboard is not None:
            raw["bandit_leaderboard"] = self.bandit_leaderboard.to_dict()
        return _scrub_value(raw)


def _evaluate_pillar(
    name: str,
    entry: Any,
    *,
    now_utc: datetime,
    max_age_hours: float,
    future_skew_seconds: float,
    known_usernames: Sequence[str],
) -> dict[str, Any]:
    label = PILLAR_LABELS[name]

    if entry is None:
        return {
            "name": name,
            "label": label,
            "status": "unobserved",
            "status_plain": _STATUS_PLAIN["unobserved"],
            "verified": False,
            "verified_at": "",
            "detail": "No receipt was provided yet.",
            "reason": "missing receipt",
        }

    if not isinstance(entry, Mapping):
        return {
            "name": name,
            "label": label,
            "status": "unobserved",
            "status_plain": _STATUS_PLAIN["unobserved"],
            "verified": False,
            "verified_at": "",
            "detail": "Receipt entry could not be read.",
            "reason": "invalid receipt format",
        }

    raw_status = entry.get("status")
    if isinstance(raw_status, str) and raw_status.strip().lower() in ALLOWED_STATUSES:
        status = raw_status.strip().lower()
        status_reason: str | None = None
    else:
        status = "unobserved"
        status_reason = "invalid or missing status"

    raw_detail = entry.get("detail")
    if isinstance(raw_detail, str) and raw_detail.strip():
        detail = _sanitize(raw_detail.strip(), known_usernames=known_usernames)
        if not detail:
            detail = "Receipt summary was empty after redaction."
            detail_reason: str | None = "missing plain-English detail"
        else:
            detail_reason = None
    else:
        detail = "No plain-English summary was provided."
        detail_reason = "missing plain-English detail"

    verified_at, ts_reason = _parse_and_check_timestamp(
        entry.get("verified_at"),
        now_utc=now_utc,
        max_age_hours=max_age_hours,
        future_skew_seconds=future_skew_seconds,
    )

    reasons: list[str] = []
    if status_reason:
        reasons.append(status_reason)
    elif status != "pass":
        reasons.append(f"status is {status}")
    if ts_reason:
        reasons.append(ts_reason)
    if detail_reason:
        reasons.append(detail_reason)

    verified = not reasons
    return {
        "name": name,
        "label": label,
        "status": status,
        "status_plain": _STATUS_PLAIN[status],
        "verified": verified,
        "verified_at": verified_at,
        "detail": detail,
        "reason": "; ".join(reasons),
    }


def build_scale_readiness_scorecard(
    pillar_receipts: Mapping[str, Any],
    *,
    now: datetime | None = None,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    future_skew_seconds: float = DEFAULT_FUTURE_SKEW_SECONDS,
    known_usernames: Sequence[str] = (),
    routing_outcomes: Sequence[Mapping[str, Any]] | None = None,
    bandit_leaderboard: Any = None,
) -> ScaleReadinessScorecardV1:
    """Validate pillar receipts and build a fail-closed scale readiness scorecard."""
    if not isinstance(pillar_receipts, Mapping):
        raise TypeError("pillar_receipts must be a mapping")
    if isinstance(max_age_hours, bool) or not isinstance(max_age_hours, (int, float)):
        raise TypeError("max_age_hours must be a positive number")
    if not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise ValueError("max_age_hours must be a finite positive number")
    if isinstance(future_skew_seconds, bool) or not isinstance(
        future_skew_seconds, (int, float)
    ):
        raise TypeError("future_skew_seconds must be a non-negative number")
    if not math.isfinite(future_skew_seconds) or future_skew_seconds < 0:
        raise ValueError("future_skew_seconds must be a finite non-negative number")

    now_utc = _normalize_now(now)
    evaluated_at = _format_utc(now_utc)

    pillars: list[dict[str, Any]] = []
    unverified_pillars: list[str] = []
    verified_count = 0
    fail_count = 0

    for name in REQUIRED_PILLARS:
        entry = pillar_receipts.get(name) if name in pillar_receipts else None
        result = _evaluate_pillar(
            name,
            entry,
            now_utc=now_utc,
            max_age_hours=float(max_age_hours),
            future_skew_seconds=float(future_skew_seconds),
            known_usernames=known_usernames,
        )
        pillars.append(result)
        if result["verified"]:
            verified_count += 1
        else:
            unverified_pillars.append(name)
            if result["status"] == "fail":
                fail_count += 1

    ready = len(unverified_pillars) == 0
    grade = _compute_grade(
        ready=ready,
        verified_count=verified_count,
        fail_count=fail_count,
    )

    if ready:
        summary = "All 5 scale readiness pillars are freshly verified and healthy."
    else:
        missing_list = ", ".join(unverified_pillars)
        summary = (
            "Not ready for full scale yet. Unverified pillars: "
            f"{missing_list}."
        )
    summary = _sanitize(summary, known_usernames=known_usernames)

    resolved_leaderboard = bandit_leaderboard
    if resolved_leaderboard is None and routing_outcomes is not None:
        from fractalpus.hud.bandit_efficiency_leaderboard import (
            synthesize_bandit_efficiency_leaderboard,
        )

        resolved_leaderboard = synthesize_bandit_efficiency_leaderboard(
            routing_outcomes,
            now=now_utc,
            known_usernames=known_usernames,
        )

    return ScaleReadinessScorecardV1(
        schema_version=SCHEMA_VERSION,
        ready=ready,
        grade=grade,
        summary=summary,
        verified_count=verified_count,
        total_required=len(REQUIRED_PILLARS),
        max_age_hours=float(max_age_hours),
        evaluated_at=evaluated_at,
        pillars=tuple(pillars),
        unverified_pillars=tuple(unverified_pillars),
        bandit_leaderboard=resolved_leaderboard,
    )
