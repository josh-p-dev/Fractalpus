# wiring-exempt: reason=Dedicated HZ-1 (#9406) organism HUD telemetry freshness & no-ETA verifier; delegated from organism_hud.verify_hud_snapshot expiry=2027-06-30
"""Pure-stdlib verifier for Living Organism HUD telemetry freshness & no-ETA rules.

Checks:
1. ``generated_utc`` timestamp presence, validity, future skew (>60s warning),
   and staleness (age > ``max_age_seconds`` error).
2. Absence of speculative ``#8277`` ETA tokens across all 7 HUD section
   summaries and optional rendered HUD text.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

DEFAULT_MAX_AGE_SECONDS = 300.0
_FUTURE_SKEW_TOLERANCE_SECONDS = 60.0

_HUD_SECTIONS = (
    "organ_activation_audit",
    "orphan_sweep_audit",
    "degraded_organs",
    "compounding_scorecard",
    "depot_parity",
    "multiseat",
    "release_version",
)

_HEADER_UTC_RE = re.compile(r"\bUTC:\s*([^\s|]+)")

_ETA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bETA\b", re.IGNORECASE),
    re.compile(
        r"\bestimated\s+(?:completion|time\s+remaining|duration|finish|arrival)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:est|approx)\.\s*completion\b", re.IGNORECASE),
    re.compile(r"\btime\s+remaining\s*:", re.IGNORECASE),
    re.compile(r"\b(?:done|finish|complete)\s+in\s+\d+\s*[smh]\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class HudVerificationFinding:
    """Single verification finding for an organism HUD snapshot or rendering."""

    code: str
    severity: str
    section: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "section": self.section,
            "message": self.message,
        }


@dataclass(frozen=True)
class HudVerificationReport:
    """Aggregate result of organism HUD freshness and no-ETA verification."""

    ok: bool
    stale: bool
    has_eta_tokens: bool
    age_seconds: float | None
    findings: tuple[HudVerificationFinding, ...]
    eta_matches: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stale": self.stale,
            "has_eta_tokens": self.has_eta_tokens,
            "age_seconds": self.age_seconds,
            "findings": [f.to_dict() for f in self.findings],
            "eta_matches": list(self.eta_matches),
        }


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _validate_max_age_seconds(max_age_seconds: float) -> float:
    val = float(max_age_seconds)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"max_age_seconds must be a finite non-negative number, got {max_age_seconds!r}")
    return val


def parse_utc_timestamp(raw: Any) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string (or datetime) into an aware UTC datetime."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def verify_timestamp_freshness(
    generated_utc: Any,
    *,
    now_utc: datetime | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
) -> tuple[bool, float | None, list[HudVerificationFinding]]:
    """Verify freshness of a HUD ``generated_utc`` timestamp.

    Returns ``(stale, age_seconds, findings)``.
    """
    max_age = _validate_max_age_seconds(max_age_seconds)
    parsed = parse_utc_timestamp(generated_utc)
    if parsed is None:
        return (
            True,
            None,
            [
                HudVerificationFinding(
                    code="missing_or_invalid_timestamp",
                    severity="error",
                    section="header",
                    message=f"HUD generated_utc timestamp is missing or invalid: {generated_utc!r}",
                )
            ],
        )

    now = _utc_now(now_utc)
    age_seconds = round((now - parsed).total_seconds(), 3)
    findings: list[HudVerificationFinding] = []
    stale = False

    if age_seconds < -_FUTURE_SKEW_TOLERANCE_SECONDS:
        findings.append(
            HudVerificationFinding(
                code="future_timestamp",
                severity="warning",
                section="header",
                message=f"HUD generated_utc timestamp is {abs(age_seconds):.1f}s in the future.",
            )
        )
    elif age_seconds > max_age:
        stale = True
        findings.append(
            HudVerificationFinding(
                code="stale_telemetry",
                severity="error",
                section="header",
                message=f"HUD telemetry is stale: age {age_seconds:.1f}s exceeds max {max_age:.1f}s.",
            )
        )

    return stale, age_seconds, findings


def scan_eta_tokens(text: str) -> list[str]:
    """Return matched ``#8277`` speculative ETA tokens found in ``text``."""
    if not text:
        return []
    matches: list[str] = []
    for pattern in _ETA_PATTERNS:
        for match in pattern.finditer(text):
            matches.append(match.group(0))
    return matches


def _extract_snapshot_mapping(snapshot: Any) -> tuple[Any, dict[str, str]]:
    if isinstance(snapshot, Mapping):
        generated_utc = snapshot.get("generated_utc")
        summaries: dict[str, str] = {}
        for section in _HUD_SECTIONS:
            sec_data = snapshot.get(section)
            if isinstance(sec_data, Mapping) and isinstance(sec_data.get("summary"), str):
                summaries[section] = sec_data["summary"]
        return generated_utc, summaries

    generated_utc = getattr(snapshot, "generated_utc", None)
    summaries = {}
    for section in _HUD_SECTIONS:
        sec_data = getattr(snapshot, section, None)
        if isinstance(sec_data, Mapping) and isinstance(sec_data.get("summary"), str):
            summaries[section] = sec_data["summary"]
    return generated_utc, summaries


def verify_organism_hud_snapshot(
    snapshot: Any,
    *,
    now_utc: datetime | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    rendered_text: str | None = None,
) -> HudVerificationReport:
    """Verify freshness and absence of ETA tokens in an organism HUD snapshot."""
    generated_utc, summaries = _extract_snapshot_mapping(snapshot)
    stale, age_seconds, findings = verify_timestamp_freshness(
        generated_utc,
        now_utc=now_utc,
        max_age_seconds=max_age_seconds,
    )

    eta_matches: list[str] = []
    for section, summary in summaries.items():
        hits = scan_eta_tokens(summary)
        if hits:
            eta_matches.extend(hits)
            findings.append(
                HudVerificationFinding(
                    code="eta_token_detected",
                    severity="error",
                    section=section,
                    message=f"Speculative ETA token(s) found in {section}.summary: {', '.join(hits)}",
                )
            )

    if rendered_text:
        hits = scan_eta_tokens(rendered_text)
        if hits:
            eta_matches.extend(hits)
            findings.append(
                HudVerificationFinding(
                    code="eta_token_detected",
                    severity="error",
                    section="rendered_text",
                    message=f"Speculative ETA token(s) found in rendered HUD text: {', '.join(hits)}",
                )
            )

    has_eta_tokens = bool(eta_matches)
    ok = not any(f.severity == "error" for f in findings)
    return HudVerificationReport(
        ok=ok,
        stale=stale,
        has_eta_tokens=has_eta_tokens,
        age_seconds=age_seconds,
        findings=tuple(findings),
        eta_matches=tuple(eta_matches),
    )


def verify_rendered_hud_text(
    rendered_text: str,
    *,
    now_utc: datetime | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
) -> HudVerificationReport:
    """Extract ``UTC: <ts>`` from rendered HUD text and verify freshness + no-ETA rules."""
    match = _HEADER_UTC_RE.search(rendered_text or "")
    raw_ts = match.group(1) if match else None
    stale, age_seconds, findings = verify_timestamp_freshness(
        raw_ts,
        now_utc=now_utc,
        max_age_seconds=max_age_seconds,
    )

    eta_matches = scan_eta_tokens(rendered_text or "")
    if eta_matches:
        findings.append(
            HudVerificationFinding(
                code="eta_token_detected",
                severity="error",
                section="rendered_text",
                message=f"Speculative ETA token(s) found in rendered HUD text: {', '.join(eta_matches)}",
            )
        )

    has_eta_tokens = bool(eta_matches)
    ok = not any(f.severity == "error" for f in findings)
    return HudVerificationReport(
        ok=ok,
        stale=stale,
        has_eta_tokens=has_eta_tokens,
        age_seconds=age_seconds,
        findings=tuple(findings),
        eta_matches=tuple(eta_matches),
    )
