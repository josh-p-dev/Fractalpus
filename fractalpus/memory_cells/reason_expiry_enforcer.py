"""Fail-closed cross-shift Reason+Expiry TTL & stale-rule enforcer (`FC-2 #8904`).

Audits rule annotations (structured mappings, :class:`RuleExpiryRecord` objects,
or Markdown/text blocks) to ensure every rule carries:
1. A non-empty ``Reason:`` explaining why the rule exists.
2. A valid ISO-8601 ``Expiry:`` timestamp that has not lapsed.

Date-only ISO-8601 strings (``YYYY-MM-DD``) are interpreted as
``00:00:00+00:00`` UTC so exact boundary checks (``expiry == now``) are
deterministic. Naive ``datetime`` values are also treated as UTC.

All missing, blank, unparseable, or expired entries fail closed
(``compliant=False``), including the exact boundary ``expiry <= now``.

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "EXORCISM_RECEIPT_SCHEMA",
    "EXPIRED_TTL",
    "EXPIRING_SOON",
    "MISSING_EXPIRY",
    "MISSING_REASON",
    "SCHEMA_VERSION",
    "UNPARSEABLE_EXPIRY",
    "ExpiryAuditReport",
    "ReasonExpiryAuditError",
    "RuleExpiryRecord",
    "RuleViolation",
    "audit_reason_and_expiry",
    "build_exorcism_receipt",
    "parse_reason_expiry_entries",
]

SCHEMA_VERSION = "ExpiryAuditReportV1"
EXORCISM_RECEIPT_SCHEMA = "ReasonExpiryExorcismReceiptV1"

MISSING_REASON = "MISSING_REASON"
MISSING_EXPIRY = "MISSING_EXPIRY"
UNPARSEABLE_EXPIRY = "UNPARSEABLE_EXPIRY"
EXPIRED_TTL = "EXPIRED_TTL"
EXPIRING_SOON = "EXPIRING_SOON"

_SECONDS_PER_DAY = 86400

_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(?P<title>.+?)\s*$")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(?P<body>.+?)\s*$")
_BRACKET_ID_RE = re.compile(r"^\s*\[(?P<id>[A-Za-z0-9_.:/#-]+)\]\s*(?P<rest>.*)$")
_BOLD_ID_RE = re.compile(r"^\s*\*\*(?P<id>[^*]+?)\*\*\s*(?::|\u2014|-)?\s*(?P<rest>.*)$")
_PLAIN_ID_PREFIX_RE = re.compile(r"^\s*(?:rule[_\s-]*id|id)\s*:\s*(?P<id>[A-Za-z0-9_.:/#-]+)\s*(?P<rest>.*)$", re.IGNORECASE)
_FIELD_MARKER_RE = re.compile(
    r"(?:^|(?<=[\s.;|]))(?P<key>reason|expires_at|expires|expiry|rule_id|id)\s*:\s*",
    re.IGNORECASE,
)
_ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?$",
    re.IGNORECASE,
)


@dataclass
class RuleExpiryRecord:
    """Normalized rule entry carrying optional Reason and Expiry metadata."""

    rule_id: str
    reason: str | None = None
    expiry: str | None = None
    source: str = ""
    text: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "rule_id": self.rule_id,
            "reason": self.reason,
            "expiry": self.expiry,
            "source": self.source,
            "text": self.text,
        }


@dataclass
class RuleViolation:
    """Single audit finding (hard error or expiring-soon warning) for a rule."""

    rule_id: str
    violation_code: str
    message: str
    exorcism_recommendation: str
    severity: str
    expiry_utc: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "rule_id": self.rule_id,
            "violation_code": self.violation_code,
            "message": self.message,
            "exorcism_recommendation": self.exorcism_recommendation,
            "severity": self.severity,
            "expiry_utc": self.expiry_utc,
            "reason": self.reason,
        }


@dataclass
class ExpiryAuditReport:
    """Structured result of auditing rule entries for Reason+Expiry compliance."""

    schema_version: str = SCHEMA_VERSION
    compliant: bool = False
    total_rules: int = 0
    valid_rule_ids: list[str] = field(default_factory=list)
    non_compliant_rule_ids: list[str] = field(default_factory=list)
    expiring_soon_rule_ids: list[str] = field(default_factory=list)
    violations: list[RuleViolation] = field(default_factory=list)
    warnings: list[RuleViolation] = field(default_factory=list)
    checked_utc: str = ""
    exorcism_recommendations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "compliant": self.compliant,
            "total_rules": self.total_rules,
            "valid_rule_ids": list(self.valid_rule_ids),
            "non_compliant_rule_ids": list(self.non_compliant_rule_ids),
            "expiring_soon_rule_ids": list(self.expiring_soon_rule_ids),
            "violations": [item.to_dict() for item in self.violations],
            "warnings": [item.to_dict() for item in self.warnings],
            "checked_utc": self.checked_utc,
            "exorcism_recommendations": list(self.exorcism_recommendations),
        }

    def to_json(self, *, indent: int | None = None) -> str:
        """Serialize the audit report as JSON."""
        return json.dumps(self.to_dict(), indent=indent)

    def to_exorcism_receipt(self) -> dict[str, Any]:
        """Build a structured exorcism receipt payload for this report."""
        return build_exorcism_receipt(self)


class ReasonExpiryAuditError(ValueError):
    """Raised when ``audit_reason_and_expiry(..., strict=True)`` fails closed."""

    def __init__(self, message: str, *, report: ExpiryAuditReport) -> None:
        super().__init__(message)
        self.report: ExpiryAuditReport = report


def build_exorcism_receipt(report: ExpiryAuditReport) -> dict[str, Any]:
    """Build a structured ``ReasonExpiryExorcismReceiptV1`` payload."""
    violation_codes = sorted({v.violation_code for v in report.violations})
    exorcism_actions = [
        {
            "rule_id": v.rule_id,
            "violation_code": v.violation_code,
            "action": v.exorcism_recommendation,
            "severity": v.severity,
            "expiry_utc": v.expiry_utc,
        }
        for v in report.violations
    ]
    return {
        "schema_version": EXORCISM_RECEIPT_SCHEMA,
        "audit_schema_version": report.schema_version,
        "compliant": report.compliant,
        "checked_utc": report.checked_utc,
        "total_rules": report.total_rules,
        "valid_rule_ids": list(report.valid_rule_ids),
        "non_compliant_rule_ids": list(report.non_compliant_rule_ids),
        "expiring_soon_rule_ids": list(report.expiring_soon_rule_ids),
        "violation_codes": violation_codes,
        "exorcism_actions": exorcism_actions,
        "exorcism_recommendations": list(report.exorcism_recommendations),
    }


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _clean_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, str):
        return value
    return str(value)


def _parse_iso_expiry(raw: str) -> datetime | None:
    """Parse an ISO-8601 expiry timestamp into a timezone-aware UTC datetime.

    Date-only values (``YYYY-MM-DD``) are interpreted as ``00:00:00+00:00`` UTC.
    Naive datetimes are treated as UTC. Returns ``None`` on malformed input.
    """
    cleaned = raw.strip().strip("`\"'")
    if not cleaned:
        return None

    if _ISO_DATE_ONLY_RE.match(cleaned):
        try:
            dt = datetime.fromisoformat(cleaned)
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc)

    if not _ISO_DATETIME_RE.match(cleaned):
        return None

    normalized = cleaned[:-1] + "+00:00" if cleaned[-1] in {"Z", "z"} else cleaned
    # Support compact timezone offsets like +0000 for Python 3.10 compatibility.
    if re.search(r"[+-]\d{4}$", normalized):
        normalized = f"{normalized[:-2]}:{normalized[-2:]}"

    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _strip_field_value(raw: str, *, is_expiry: bool) -> str:
    value = raw.strip()
    if is_expiry:
        value = value.rstrip(".,;|").strip().strip("`\"'")
    else:
        value = value.rstrip(";|").strip()
    return value


def _extract_inline_fields(line: str) -> dict[str, str]:
    matches = list(_FIELD_MARKER_RE.finditer(line))
    if not matches:
        return {}

    fields: dict[str, str] = {}
    for idx, match in enumerate(matches):
        key = match.group("key").lower()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
        raw_value = line[start:end]
        if key in {"expiry", "expires", "expires_at"}:
            fields["expiry"] = _strip_field_value(raw_value, is_expiry=True)
        elif key == "reason":
            fields["reason"] = _strip_field_value(raw_value, is_expiry=False)
        elif key in {"id", "rule_id"}:
            fields["rule_id"] = _strip_field_value(raw_value, is_expiry=True)
    return fields


def _extract_rule_id_from_line(line: str) -> tuple[str | None, str]:
    heading_match = _HEADING_RE.match(line)
    if heading_match:
        title = heading_match.group("title").strip()
        bracket = _BRACKET_ID_RE.match(title)
        if bracket:
            return bracket.group("id").strip(), bracket.group("rest").strip()
        bold = _BOLD_ID_RE.match(title)
        if bold:
            return bold.group("id").strip(), bold.group("rest").strip()
        return title, ""

    candidate = line
    bullet_match = _BULLET_RE.match(line)
    if bullet_match:
        candidate = bullet_match.group("body").strip()

    bracket = _BRACKET_ID_RE.match(candidate)
    if bracket:
        return bracket.group("id").strip(), bracket.group("rest").strip()

    bold = _BOLD_ID_RE.match(candidate)
    if bold:
        return bold.group("id").strip(), bold.group("rest").strip()

    plain = _PLAIN_ID_PREFIX_RE.match(candidate)
    if plain:
        return plain.group("id").strip(), plain.group("rest").strip()

    return None, candidate


def _split_markdown_blocks(text: str) -> list[list[str]]:
    """Split a Markdown/text document into isolated rule line blocks."""
    blocks: list[list[str]] = []
    current: list[str] = []

    for line in text.splitlines():
        if not line.strip():
            if current:
                blocks.append(current)
                current = []
            continue

        is_heading = _HEADING_RE.match(line) is not None
        is_top_level_bullet = _BULLET_RE.match(line) is not None and not line.startswith((" ", "\t"))
        if current and (is_heading or is_top_level_bullet):
            blocks.append(current)
            current = [line]
        else:
            current.append(line)

    if current:
        blocks.append(current)

    return blocks


def _parse_block_to_record(lines: list[str], index: int, *, source: str = "markdown") -> RuleExpiryRecord | None:
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return None

    rule_id: str | None = None
    reason: str | None = None
    expiry: str | None = None
    has_annotation = False

    first_id, first_rest = _extract_rule_id_from_line(non_empty[0])
    if first_id:
        rule_id = first_id

    for line_idx, line in enumerate(non_empty):
        target_line = first_rest if line_idx == 0 and first_id else line
        extracted = _extract_inline_fields(target_line)
        if not extracted:
            continue
        if "rule_id" in extracted and not rule_id:
            rule_id = extracted["rule_id"]
        if "reason" in extracted:
            reason = extracted["reason"]
            has_annotation = True
        if "expiry" in extracted:
            expiry = extracted["expiry"]
            has_annotation = True

    if not has_annotation and rule_id is None:
        return None

    # Ignore bare section headings with no annotation fields if followed by nothing.
    if not has_annotation and len(non_empty) == 1 and _HEADING_RE.match(non_empty[0]):
        return None

    return RuleExpiryRecord(
        rule_id=rule_id or f"rule-{index}",
        reason=reason,
        expiry=expiry,
        source=source,
        text="\n".join(non_empty),
    )


def _record_from_mapping(entry: Mapping[str, Any], index: int) -> RuleExpiryRecord:
    raw_id = entry.get("rule_id")
    if raw_id is None:
        raw_id = entry.get("id")
    rule_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else f"rule-{index}"

    raw_expiry = entry.get("expiry")
    if raw_expiry is None:
        raw_expiry = entry.get("expires_at")
    if raw_expiry is None:
        raw_expiry = entry.get("expires")

    return RuleExpiryRecord(
        rule_id=rule_id,
        reason=_clean_optional_str(entry.get("reason")),
        expiry=_clean_optional_str(raw_expiry),
        source=str(entry.get("source") or "mapping"),
        text=str(entry.get("text") or ""),
    )


def parse_reason_expiry_entries(
    source: str | Sequence[RuleExpiryRecord | Mapping[str, Any] | str],
) -> list[RuleExpiryRecord]:
    """Parse structured records, mappings, or Markdown/text blocks into records."""
    if isinstance(source, str):
        blocks = _split_markdown_blocks(source)
        records: list[RuleExpiryRecord] = []
        for idx, block in enumerate(blocks, start=1):
            record = _parse_block_to_record(block, idx)
            if record is not None:
                records.append(record)
        return records

    records = []
    next_index = 1
    for item in source:
        if isinstance(item, RuleExpiryRecord):
            records.append(item)
            next_index += 1
        elif isinstance(item, Mapping):
            records.append(_record_from_mapping(item, next_index))
            next_index += 1
        elif isinstance(item, str):
            parsed = parse_reason_expiry_entries(item)
            if parsed:
                for rec in parsed:
                    if rec.rule_id.startswith("rule-"):
                        rec = RuleExpiryRecord(
                            rule_id=f"rule-{next_index}",
                            reason=rec.reason,
                            expiry=rec.expiry,
                            source=rec.source,
                            text=rec.text,
                        )
                    records.append(rec)
                    next_index += 1
            elif item.strip():
                records.append(
                    RuleExpiryRecord(
                        rule_id=f"rule-{next_index}",
                        reason=None,
                        expiry=None,
                        source="text",
                        text=item.strip(),
                    )
                )
                next_index += 1
        else:
            raise TypeError(
                f"Unsupported rule entry type: {type(item).__name__!r}"
            )
    return records


def audit_reason_and_expiry(
    entries: str | Sequence[RuleExpiryRecord | Mapping[str, Any] | str],
    *,
    now: datetime | None = None,
    warn_within_days: int | None = None,
    strict: bool = False,
) -> ExpiryAuditReport:
    """Audit rule entries for non-empty Reason and valid unexpired Expiry TTL.

    Fails closed (``compliant=False``) when any rule is missing a reason,
    missing an expiry, has an unparseable expiry, or has ``expiry <= now``.
    When ``warn_within_days`` is provided, active rules expiring within that
    window emit an ``EXPIRING_SOON`` warning without breaking compliance.
    When ``strict=True`` and ``not report.compliant``, raises
    :class:`ReasonExpiryAuditError` carrying the generated report.
    """
    now_utc = _normalize_now(now)
    records = parse_reason_expiry_entries(entries)

    valid_rule_ids: list[str] = []
    non_compliant_rule_ids: list[str] = []
    expiring_soon_rule_ids: list[str] = []
    violations: list[RuleViolation] = []
    warnings: list[RuleViolation] = []
    exorcism_recommendations: list[str] = []

    for record in records:
        rule_errors: list[RuleViolation] = []
        reason_clean = record.reason.strip() if isinstance(record.reason, str) else ""
        if not reason_clean:
            rec_text = (
                f"Add a concise, verifiable Reason: to rule '{record.rule_id}' or exorcise it."
            )
            rule_errors.append(
                RuleViolation(
                    rule_id=record.rule_id,
                    violation_code=MISSING_REASON,
                    message=f"Rule '{record.rule_id}' is missing a non-empty reason.",
                    exorcism_recommendation=rec_text,
                    severity="error",
                    expiry_utc=None,
                    reason=record.reason,
                )
            )

        expiry_clean = record.expiry.strip() if isinstance(record.expiry, str) else ""
        expiry_dt: datetime | None = None
        if not expiry_clean:
            rec_text = (
                f"Add an ISO-8601 Expiry: timestamp to rule '{record.rule_id}' or exorcise it."
            )
            rule_errors.append(
                RuleViolation(
                    rule_id=record.rule_id,
                    violation_code=MISSING_EXPIRY,
                    message=f"Rule '{record.rule_id}' is missing an expiry TTL timestamp.",
                    exorcism_recommendation=rec_text,
                    severity="error",
                    expiry_utc=None,
                    reason=reason_clean or None,
                )
            )
        else:
            expiry_dt = _parse_iso_expiry(expiry_clean)
            if expiry_dt is None:
                rec_text = (
                    f"Replace malformed Expiry: '{expiry_clean}' on rule "
                    f"'{record.rule_id}' with a valid ISO-8601 timestamp or exorcise it."
                )
                rule_errors.append(
                    RuleViolation(
                        rule_id=record.rule_id,
                        violation_code=UNPARSEABLE_EXPIRY,
                        message=(
                            f"Rule '{record.rule_id}' has unparseable expiry value "
                            f"'{expiry_clean}'."
                        ),
                        exorcism_recommendation=rec_text,
                        severity="error",
                        expiry_utc=None,
                        reason=reason_clean or None,
                    )
                )
            elif expiry_dt <= now_utc:
                expiry_iso = expiry_dt.isoformat()
                rec_text = (
                    f"Exorcise expired rule '{record.rule_id}' (expired {expiry_iso}) "
                    "or renew it with a fresh Reason and future Expiry TTL."
                )
                rule_errors.append(
                    RuleViolation(
                        rule_id=record.rule_id,
                        violation_code=EXPIRED_TTL,
                        message=(
                            f"Rule '{record.rule_id}' expired at {expiry_iso} "
                            f"(checked at {now_utc.isoformat()})."
                        ),
                        exorcism_recommendation=rec_text,
                        severity="error",
                        expiry_utc=expiry_iso,
                        reason=reason_clean or None,
                    )
                )

        if rule_errors:
            non_compliant_rule_ids.append(record.rule_id)
            violations.extend(rule_errors)
            for err in rule_errors:
                exorcism_recommendations.append(err.exorcism_recommendation)
        else:
            valid_rule_ids.append(record.rule_id)
            if (
                warn_within_days is not None
                and expiry_dt is not None
                and 0 < (expiry_dt - now_utc).total_seconds() <= warn_within_days * _SECONDS_PER_DAY
            ):
                expiry_iso = expiry_dt.isoformat()
                rec_text = (
                    f"Review rule '{record.rule_id}' before expiry at {expiry_iso} "
                    "to renew or exorcise it."
                )
                expiring_soon_rule_ids.append(record.rule_id)
                warnings.append(
                    RuleViolation(
                        rule_id=record.rule_id,
                        violation_code=EXPIRING_SOON,
                        message=(
                            f"Rule '{record.rule_id}' expires soon at {expiry_iso} "
                            f"(within {warn_within_days} day(s))."
                        ),
                        exorcism_recommendation=rec_text,
                        severity="warning",
                        expiry_utc=expiry_iso,
                        reason=reason_clean or None,
                    )
                )

    report = ExpiryAuditReport(
        schema_version=SCHEMA_VERSION,
        compliant=not violations,
        total_rules=len(records),
        valid_rule_ids=valid_rule_ids,
        non_compliant_rule_ids=non_compliant_rule_ids,
        expiring_soon_rule_ids=expiring_soon_rule_ids,
        violations=violations,
        warnings=warnings,
        checked_utc=now_utc.isoformat(),
        exorcism_recommendations=exorcism_recommendations,
    )

    if strict and not report.compliant:
        codes = ", ".join(sorted({v.violation_code for v in report.violations}))
        raise ReasonExpiryAuditError(
            f"Reason+Expiry audit failed for rule(s) "
            f"{', '.join(report.non_compliant_rule_ids)} ({codes})",
            report=report,
        )

    return report
