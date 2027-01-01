"""Deterministic Reason+Expiry freshness gate for cross-shift antibodies.

Evaluates ``AntibodyRecord`` instances (or compatible mappings) against a
Reason+Expiry contract:

- Superseded antibodies are always disarmed.
- Safety-wall antibodies (explicit flag, critical/safety severity, or
  safety/security/privacy/hard-rail tags) stay armed when missing a reason,
  missing/invalid expiry, or expired, but are flagged ``requires_renewal=True``.
- Non-wall antibodies are disarmed if they lack a reason, lack a valid expiry,
  or have expired.
- Valid, unexpired antibodies with a non-empty reason are ``armed_fresh``.

Pure Python 3.10+ stdlib plus ``fractalpus.rsi._io.sha256_canonical_json``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.rsi._io import sha256_canonical_json

_SAFETY_WALL_SEVERITIES: frozenset[str] = frozenset(
    {"critical", "safety", "safety_wall", "blocker"}
)
_SAFETY_WALL_TAGS: frozenset[str] = frozenset(
    {
        "safety",
        "safety_wall",
        "safety-wall",
        "hard_rail",
        "hard-rail",
        "security",
        "privacy",
    }
)
_MISSING_CONTRACT_STATUSES: frozenset[str] = frozenset(
    {"missing_reason", "missing_expiry", "invalid_expiry"}
)
_MISSING_CONTRACT_WALL_DETAILS: frozenset[str] = frozenset(
    {
        "safety_wall_missing_reason",
        "safety_wall_missing_expiry",
        "safety_wall_invalid_expiry",
    }
)

__all__ = [
    "AntibodyFreshnessReportV1",
    "AntibodyFreshnessVerdict",
    "evaluate_antibody_freshness",
    "evaluate_antibody_freshness_gate",
    "filter_armed_antibodies",
    "is_safety_wall_antibody",
]


def _get_field(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_iso_utc(ts: str | datetime | None) -> datetime | None:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        parsed = ts
    else:
        raw = str(ts).strip()
        if not raw:
            return None
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resolve_now_utc(now_utc: str | datetime | None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    parsed = _parse_iso_utc(now_utc)
    if parsed is None:
        raise ValueError(f"Unparseable now_utc timestamp: {now_utc!r}")
    return parsed


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_reason(record: Any) -> str:
    reason = _clean_text(_get_field(record, "reason"))
    if reason:
        return reason
    return _clean_text(_get_field(record, "rationale"))


def _extract_expires_raw(record: Any) -> str | None:
    val = _get_field(record, "expires_utc")
    if isinstance(val, datetime):
        return _format_utc_iso(val)
    text = _clean_text(val)
    if text:
        return text
    alt = _get_field(record, "expires_at_utc")
    if isinstance(alt, datetime):
        return _format_utc_iso(alt)
    alt_text = _clean_text(alt)
    return alt_text or None


def is_safety_wall_antibody(record: Any) -> bool:
    """Return True if ``record`` represents a safety-wall antibody."""
    if _get_field(record, "is_safety_wall") is True:
        return True
    severity = _clean_text(_get_field(record, "severity")).lower()
    if severity in _SAFETY_WALL_SEVERITIES:
        return True
    raw_tags = _get_field(record, "tags")
    if raw_tags is not None and not isinstance(raw_tags, (str, bytes)):
        for tag in raw_tags:
            if _clean_text(tag).lower() in _SAFETY_WALL_TAGS:
                return True
    return False


@dataclass(frozen=True)
class AntibodyFreshnessVerdict:
    """Freshness-gate verdict for a single antibody record."""

    antibody_id: str
    status: str
    armed: bool
    is_safety_wall: bool
    requires_renewal: bool
    reason: str
    expires_at_utc: str | None
    age_days: float | None
    details: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "antibody_id": self.antibody_id,
            "status": self.status,
            "armed": self.armed,
            "is_safety_wall": self.is_safety_wall,
            "requires_renewal": self.requires_renewal,
            "reason": self.reason,
            "expires_at_utc": self.expires_at_utc,
            "age_days": self.age_days,
            "details": self.details,
        }


@dataclass(frozen=True)
class AntibodyFreshnessReportV1:
    """Aggregate report from evaluating antibodies through the freshness gate."""

    evaluated_at_utc: str
    total_count: int
    armed_count: int
    renewal_required_count: int
    stale_count: int
    superseded_count: int
    missing_contract_count: int
    verdicts: tuple[AntibodyFreshnessVerdict, ...]
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_at_utc": self.evaluated_at_utc,
            "total_count": self.total_count,
            "armed_count": self.armed_count,
            "renewal_required_count": self.renewal_required_count,
            "stale_count": self.stale_count,
            "superseded_count": self.superseded_count,
            "missing_contract_count": self.missing_contract_count,
            "verdicts": [v.to_dict() for v in self.verdicts],
            "receipt_digest": self.receipt_digest,
        }


def _evaluate_with_now(record: Any, now_dt: datetime) -> AntibodyFreshnessVerdict:
    antibody_id = _clean_text(_get_field(record, "antibody_id"))
    safety_wall = is_safety_wall_antibody(record)
    reason = _extract_reason(record)
    expires_raw = _extract_expires_raw(record)
    superseded_by = _clean_text(_get_field(record, "superseded_by"))

    first_seen_dt = _parse_iso_utc(_get_field(record, "first_seen_utc"))
    age_days: float | None = None
    if first_seen_dt is not None:
        age_days = round((now_dt - first_seen_dt).total_seconds() / 86400.0, 3)

    if superseded_by:
        return AntibodyFreshnessVerdict(
            antibody_id=antibody_id,
            status="superseded",
            armed=False,
            is_safety_wall=safety_wall,
            requires_renewal=False,
            reason=reason,
            expires_at_utc=expires_raw,
            age_days=age_days,
            details=f"superseded_by={superseded_by}",
        )

    if not reason:
        if safety_wall:
            return AntibodyFreshnessVerdict(
                antibody_id=antibody_id,
                status="armed_renewal_required",
                armed=True,
                is_safety_wall=True,
                requires_renewal=True,
                reason="",
                expires_at_utc=expires_raw,
                age_days=age_days,
                details="safety_wall_missing_reason",
            )
        return AntibodyFreshnessVerdict(
            antibody_id=antibody_id,
            status="missing_reason",
            armed=False,
            is_safety_wall=False,
            requires_renewal=True,
            reason="",
            expires_at_utc=expires_raw,
            age_days=age_days,
            details="missing_reason",
        )

    if not expires_raw:
        if safety_wall:
            return AntibodyFreshnessVerdict(
                antibody_id=antibody_id,
                status="armed_renewal_required",
                armed=True,
                is_safety_wall=True,
                requires_renewal=True,
                reason=reason,
                expires_at_utc=None,
                age_days=age_days,
                details="safety_wall_missing_expiry",
            )
        return AntibodyFreshnessVerdict(
            antibody_id=antibody_id,
            status="missing_expiry",
            armed=False,
            is_safety_wall=False,
            requires_renewal=True,
            reason=reason,
            expires_at_utc=None,
            age_days=age_days,
            details="missing_expiry",
        )

    exp_dt = _parse_iso_utc(expires_raw)
    if exp_dt is None:
        if safety_wall:
            return AntibodyFreshnessVerdict(
                antibody_id=antibody_id,
                status="armed_renewal_required",
                armed=True,
                is_safety_wall=True,
                requires_renewal=True,
                reason=reason,
                expires_at_utc=expires_raw,
                age_days=age_days,
                details="safety_wall_invalid_expiry",
            )
        return AntibodyFreshnessVerdict(
            antibody_id=antibody_id,
            status="invalid_expiry",
            armed=False,
            is_safety_wall=False,
            requires_renewal=True,
            reason=reason,
            expires_at_utc=expires_raw,
            age_days=age_days,
            details="invalid_expiry",
        )

    if exp_dt <= now_dt:
        if safety_wall:
            return AntibodyFreshnessVerdict(
                antibody_id=antibody_id,
                status="armed_renewal_required",
                armed=True,
                is_safety_wall=True,
                requires_renewal=True,
                reason=reason,
                expires_at_utc=expires_raw,
                age_days=age_days,
                details="safety_wall_expired_kept_armed",
            )
        return AntibodyFreshnessVerdict(
            antibody_id=antibody_id,
            status="stale_expired",
            armed=False,
            is_safety_wall=False,
            requires_renewal=True,
            reason=reason,
            expires_at_utc=expires_raw,
            age_days=age_days,
            details="expired",
        )

    return AntibodyFreshnessVerdict(
        antibody_id=antibody_id,
        status="armed_fresh",
        armed=True,
        is_safety_wall=safety_wall,
        requires_renewal=False,
        reason=reason,
        expires_at_utc=expires_raw,
        age_days=age_days,
        details="fresh",
    )


def evaluate_antibody_freshness(
    record: Any,
    *,
    now_utc: str | datetime | None = None,
) -> AntibodyFreshnessVerdict:
    """Evaluate a single antibody record against the Reason+Expiry gate."""
    now_dt = _resolve_now_utc(now_utc)
    return _evaluate_with_now(record, now_dt)


def evaluate_antibody_freshness_gate(
    records: Sequence[Any],
    *,
    now_utc: str | datetime | None = None,
) -> AntibodyFreshnessReportV1:
    """Evaluate a sequence of antibody records and emit a digested report."""
    now_dt = _resolve_now_utc(now_utc)
    evaluated_at_utc = _format_utc_iso(now_dt)
    verdicts = tuple(_evaluate_with_now(rec, now_dt) for rec in records)

    armed_count = sum(1 for v in verdicts if v.armed)
    renewal_required_count = sum(1 for v in verdicts if v.requires_renewal)
    stale_count = sum(
        1
        for v in verdicts
        if v.status == "stale_expired" or v.details == "safety_wall_expired_kept_armed"
    )
    superseded_count = sum(1 for v in verdicts if v.status == "superseded")
    missing_contract_count = sum(
        1
        for v in verdicts
        if v.status in _MISSING_CONTRACT_STATUSES
        or v.details in _MISSING_CONTRACT_WALL_DETAILS
    )

    payload_without_digest: dict[str, Any] = {
        "evaluated_at_utc": evaluated_at_utc,
        "total_count": len(verdicts),
        "armed_count": armed_count,
        "renewal_required_count": renewal_required_count,
        "stale_count": stale_count,
        "superseded_count": superseded_count,
        "missing_contract_count": missing_contract_count,
        "verdicts": [v.to_dict() for v in verdicts],
    }
    receipt_digest = sha256_canonical_json(payload_without_digest)

    return AntibodyFreshnessReportV1(
        evaluated_at_utc=evaluated_at_utc,
        total_count=len(verdicts),
        armed_count=armed_count,
        renewal_required_count=renewal_required_count,
        stale_count=stale_count,
        superseded_count=superseded_count,
        missing_contract_count=missing_contract_count,
        verdicts=verdicts,
        receipt_digest=receipt_digest,
    )


def filter_armed_antibodies(
    records: Sequence[Any],
    *,
    now_utc: str | datetime | None = None,
) -> tuple[list[Any], AntibodyFreshnessReportV1]:
    """Return ``(armed_records, report)`` from evaluating ``records``."""
    report = evaluate_antibody_freshness_gate(records, now_utc=now_utc)
    armed = [rec for rec, verdict in zip(records, report.verdicts) if verdict.armed]
    return armed, report
