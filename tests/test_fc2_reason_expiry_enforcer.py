"""Behavioral and adversarial tests for FC-2 #8904 Reason+Expiry Enforcer (Epic #8900)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from fractalpus.commute_copilot import IMMUTABLE_HARD_WALLS
from fractalpus.memory_cells.pcp_fidelity_auditor import (
    PcpFidelityAuditError,
    audit_pcp_fidelity,
)
from fractalpus.memory_cells.reason_expiry_enforcer import (
    EXORCISM_RECEIPT_SCHEMA,
    EXPIRED_TTL,
    EXPIRING_SOON,
    MISSING_EXPIRY,
    MISSING_REASON,
    SCHEMA_VERSION,
    UNPARSEABLE_EXPIRY,
    ExpiryAuditReport,
    ReasonExpiryAuditError,
    RuleExpiryRecord,
    audit_reason_and_expiry,
    build_exorcism_receipt,
    parse_reason_expiry_entries,
)

FIXED_NOW = datetime(2027, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _build_complete_pcp() -> str:
    return "\n".join(
        [
            "# Post-Compaction Prompt",
            "## Hard Safety Walls",
            *[f"- {wall}" for wall in IMMUTABLE_HARD_WALLS],
            "## Directives",
            "- Preserve all human rulings verbatim.",
        ]
    )


def test_valid_structured_and_markdown_rules_pass() -> None:
    structured = [
        {
            "rule_id": "RULE-ALPHA",
            "reason": "Temporary safeguard during migration.",
            "expiry": "2027-07-01T00:00:00Z",
        },
        RuleExpiryRecord(
            rule_id="RULE-BETA",
            reason="Wait for upstream API stabilization.",
            expiry="2027-08-15",
        ),
    ]
    report = audit_reason_and_expiry(structured, now=FIXED_NOW)

    assert isinstance(report, ExpiryAuditReport)
    assert report.schema_version == SCHEMA_VERSION
    assert report.compliant is True
    assert report.total_rules == 2
    assert report.valid_rule_ids == ["RULE-ALPHA", "RULE-BETA"]
    assert report.non_compliant_rule_ids == []
    assert report.violations == []
    assert report.warnings == []

    roundtrip = json.loads(report.to_json())
    assert roundtrip == report.to_dict()

    markdown = """
## RULE-MD-1
Reason: Keep legacy fallback until v6 cutover.
Expiry: 2027-09-01T00:00:00+00:00

- **RULE-MD-2**: Enforce extra check. Reason: active rollout. Expires: 2027-10-01
"""
    md_report = audit_reason_and_expiry(markdown, now=FIXED_NOW)
    assert md_report.compliant is True
    assert md_report.total_rules == 2
    assert md_report.valid_rule_ids == ["RULE-MD-1", "RULE-MD-2"]
    assert md_report.violations == []


def test_expired_rule_fails_closed_with_recommendation() -> None:
    entries = [
        {
            "rule_id": "RULE-STALE",
            "reason": "Old workaround from previous quarter.",
            "expiry": "2027-05-31T23:59:59Z",
        }
    ]
    report = audit_reason_and_expiry(entries, now=FIXED_NOW)

    assert report.compliant is False
    assert report.non_compliant_rule_ids == ["RULE-STALE"]
    assert len(report.violations) == 1
    violation = report.violations[0]
    assert violation.rule_id == "RULE-STALE"
    assert violation.violation_code == EXPIRED_TTL
    assert violation.severity == "error"
    assert violation.exorcism_recommendation.strip()
    assert report.exorcism_recommendations == [violation.exorcism_recommendation]


@pytest.mark.parametrize("bad_reason", [None, "", "   \t\n  "])
def test_missing_or_blank_reason_fails_closed(bad_reason: str | None) -> None:
    entries = [
        {
            "rule_id": "RULE-NO-REASON",
            "reason": bad_reason,
            "expiry": "2027-12-01T00:00:00Z",
        }
    ]
    report = audit_reason_and_expiry(entries, now=FIXED_NOW)

    assert report.compliant is False
    assert report.non_compliant_rule_ids == ["RULE-NO-REASON"]
    assert [v.violation_code for v in report.violations] == [MISSING_REASON]


@pytest.mark.parametrize("bad_expiry", [None, "", "   "])
def test_missing_expiry_fails_closed(bad_expiry: str | None) -> None:
    entries = [
        {
            "rule_id": "RULE-NO-EXPIRY",
            "reason": "Valid justification.",
            "expiry": bad_expiry,
        }
    ]
    report = audit_reason_and_expiry(entries, now=FIXED_NOW)

    assert report.compliant is False
    assert report.non_compliant_rule_ids == ["RULE-NO-EXPIRY"]
    assert [v.violation_code for v in report.violations] == [MISSING_EXPIRY]


@pytest.mark.parametrize(
    "malformed_expiry",
    ["tomorrow", "2027-13-45", "not-a-date", "20270101", "next-shift"],
)
def test_unparseable_expiry_fails_closed(malformed_expiry: str) -> None:
    entries = [
        {
            "rule_id": "RULE-BAD-DATE",
            "reason": "Valid justification.",
            "expiry": malformed_expiry,
        }
    ]
    report = audit_reason_and_expiry(entries, now=FIXED_NOW)

    assert report.compliant is False
    assert report.non_compliant_rule_ids == ["RULE-BAD-DATE"]
    assert [v.violation_code for v in report.violations] == [UNPARSEABLE_EXPIRY]


def test_deterministic_now_boundary_semantics() -> None:
    past = (FIXED_NOW - timedelta(seconds=1)).isoformat()
    exact = FIXED_NOW.isoformat()
    future = (FIXED_NOW + timedelta(seconds=1)).isoformat()

    report_past = audit_reason_and_expiry(
        [{"rule_id": "R-PAST", "reason": "ok", "expiry": past}], now=FIXED_NOW
    )
    assert report_past.compliant is False
    assert [v.violation_code for v in report_past.violations] == [EXPIRED_TTL]

    report_exact = audit_reason_and_expiry(
        [{"rule_id": "R-EXACT", "reason": "ok", "expiry": exact}], now=FIXED_NOW
    )
    assert report_exact.compliant is False
    assert [v.violation_code for v in report_exact.violations] == [EXPIRED_TTL]

    report_future = audit_reason_and_expiry(
        [{"rule_id": "R-FUTURE", "reason": "ok", "expiry": future}], now=FIXED_NOW
    )
    assert report_future.compliant is True
    assert report_future.violations == []


def test_markdown_multi_rule_isolation() -> None:
    doc = """
## RULE-VALID
Reason: Active freeze until sign-off.
Expiry: 2027-07-10

## RULE-EXPIRED
Reason: Previous sprint override.
Expiry: 2027-05-01

## RULE-MISSING-REASON
Reason:
Expiry: 2027-08-01
"""
    parsed = parse_reason_expiry_entries(doc)
    assert [r.rule_id for r in parsed] == [
        "RULE-VALID",
        "RULE-EXPIRED",
        "RULE-MISSING-REASON",
    ]
    assert parsed[0].reason == "Active freeze until sign-off."
    assert parsed[1].reason == "Previous sprint override."
    assert parsed[2].reason == ""

    report = audit_reason_and_expiry(doc, now=FIXED_NOW)
    assert report.compliant is False
    assert report.valid_rule_ids == ["RULE-VALID"]
    assert report.non_compliant_rule_ids == ["RULE-EXPIRED", "RULE-MISSING-REASON"]
    codes_by_rule = {v.rule_id: v.violation_code for v in report.violations}
    assert codes_by_rule == {
        "RULE-EXPIRED": EXPIRED_TTL,
        "RULE-MISSING-REASON": MISSING_REASON,
    }


def test_expiring_soon_warning_keeps_compliance() -> None:
    soon_expiry = (FIXED_NOW + timedelta(days=3)).isoformat()
    later_expiry = (FIXED_NOW + timedelta(days=30)).isoformat()

    report = audit_reason_and_expiry(
        [
            {"rule_id": "R-SOON", "reason": "Active.", "expiry": soon_expiry},
            {"rule_id": "R-LATER", "reason": "Active.", "expiry": later_expiry},
        ],
        now=FIXED_NOW,
        warn_within_days=7,
    )

    assert report.compliant is True
    assert report.violations == []
    assert report.valid_rule_ids == ["R-SOON", "R-LATER"]
    assert report.expiring_soon_rule_ids == ["R-SOON"]
    assert len(report.warnings) == 1
    assert report.warnings[0].violation_code == EXPIRING_SOON
    assert report.warnings[0].severity == "warning"


def test_exorcism_receipt_payload_structure() -> None:
    report = audit_reason_and_expiry(
        [
            {"rule_id": "R-BAD-BOTH", "reason": "", "expiry": "2027-01-01"},
            {"rule_id": "R-OK", "reason": "Still needed.", "expiry": "2027-12-31"},
        ],
        now=FIXED_NOW,
    )

    receipt = report.to_exorcism_receipt()
    assert receipt == build_exorcism_receipt(report)
    assert receipt["schema_version"] == EXORCISM_RECEIPT_SCHEMA
    assert receipt["compliant"] is False
    assert receipt["non_compliant_rule_ids"] == ["R-BAD-BOTH"]
    assert receipt["violation_codes"] == [EXPIRED_TTL, MISSING_REASON]
    assert len(receipt["exorcism_actions"]) == 2


def test_strict_mode_raises_error_with_report() -> None:
    with pytest.raises(ReasonExpiryAuditError) as exc_info:
        audit_reason_and_expiry(
            [{"rule_id": "R-EXP", "reason": "old", "expiry": "2027-01-01"}],
            now=FIXED_NOW,
            strict=True,
        )

    assert exc_info.value.report.compliant is False
    assert exc_info.value.report.non_compliant_rule_ids == ["R-EXP"]


def test_pcp_fidelity_auditor_wired_path() -> None:
    pcp = _build_complete_pcp()

    ok_report = audit_pcp_fidelity(
        pcp,
        required_directives=("Preserve all human rulings verbatim.",),
        reason_expiry_entries=[
            {"rule_id": "R-OK", "reason": "Required invariant.", "expiry": "2027-12-01"}
        ],
        now=FIXED_NOW,
        strict=True,
    )
    assert ok_report.passed is True
    assert ok_report.reason_expiry_report is not None
    assert ok_report.reason_expiry_report.compliant is True
    assert ok_report.to_dict()["reason_expiry_report"]["compliant"] is True

    with pytest.raises(PcpFidelityAuditError) as exc_info:
        audit_pcp_fidelity(
            pcp,
            required_directives=("Preserve all human rulings verbatim.",),
            reason_expiry_entries=[
                {"rule_id": "R-STALE", "reason": "Expired.", "expiry": "2027-01-01"}
            ],
            now=FIXED_NOW,
            strict=True,
        )
    assert exc_info.value.report.passed is False
    assert exc_info.value.report.reason_expiry_report is not None
    assert exc_info.value.report.reason_expiry_report.non_compliant_rule_ids == ["R-STALE"]
    assert any("R-STALE" in r for r in exc_info.value.report.failure_reasons)

    # check_reason_expiry_text scans rules embedded directly in pcp_text
    pcp_with_expired_rule = (
        pcp
        + "\n\n## RULE-INLINE-EXP\n"
        + "Reason: Temporary debug guard.\n"
        + "Expiry: 2027-02-01\n"
    )
    text_report = audit_pcp_fidelity(
        pcp_with_expired_rule,
        required_directives=("Preserve all human rulings verbatim.",),
        check_reason_expiry_text=True,
        now=FIXED_NOW,
    )
    assert text_report.passed is False
    assert text_report.reason_expiry_report is not None
    assert text_report.reason_expiry_report.non_compliant_rule_ids == ["RULE-INLINE-EXP"]
