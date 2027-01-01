"""Tests for BQ-2 Founder Executive Briefing evidence-receipt grounding verifier."""

from __future__ import annotations

from fractalpus.humanizer.briefing_receipt_grounder import (
    BriefingGroundingReport,
    verify_briefing_receipt_grounding,
)
from fractalpus.humanizer.founder_briefing_generator import generate_founder_briefing


def test_ungrounded_claim_catch() -> None:
    briefing = "Shipped PR #9999 and v9.9.9"
    receipts = [
        {"pr": 1234, "tag": "v1.2.3", "sha": "abc1234def5678"},
    ]
    report = verify_briefing_receipt_grounding(briefing, receipts)

    assert isinstance(report, BriefingGroundingReport)
    assert report.ok is False
    assert report.grounding_ratio == 0.0
    assert report.grounded_claims == []
    assert report.ungrounded_claims == ["Shipped PR #9999 and v9.9.9"]


def test_verified_claim_pass() -> None:
    briefing = (
        "## What Shipped\n"
        "- Landed receipt grounder in PR #4201.\n"
        "- Verified merge commit abc1234 on main.\n"
        "- Cut release v5.22.0.\n"
        "\n"
        "## Next Priorities\n"
        "- Follow up on issue #99999.\n"
    )
    receipts = [
        {"pr_number": 4201, "sha": "abc1234deadbeef0123456789abcdef012345678"},
        {"tag": "v5.22.0"},
    ]
    report = verify_briefing_receipt_grounding(briefing, receipts)

    assert report.ok is True
    assert report.grounding_ratio == 1.0
    assert report.ungrounded_claims == []
    assert len(report.grounded_claims) == 3


def test_adversarial_empty_ledger() -> None:
    briefing = (
        "## What Shipped\n"
        "- Shipped PR #1010 with hardening.\n"
        "- Released v2.0.0.\n"
    )
    report = verify_briefing_receipt_grounding(briefing, [])

    assert report.ok is False
    assert report.grounding_ratio == 0.0
    assert report.grounded_claims == []
    assert len(report.ungrounded_claims) == 2


def test_founder_briefing_generator_wiring_fail_closed() -> None:
    briefing = generate_founder_briefing(
        merged_epics=[
            {
                "title": "Grounded Briefing Wave",
                "status": "merged",
                "ref": "PR #8210",
                "url": "https://github.com/josh-p-dev/Fractalpus/pull/8210",
                "pr_count": 1,
            }
        ],
        release_info={"tag": "v9.9.9", "status": "published"},
        receipts=[],
    )

    assert briefing.grounding_report is not None
    assert briefing.grounding_report.ok is False
    assert briefing.grounding_report.grounding_ratio == 0.0
    assert len(briefing.grounding_report.ungrounded_claims) >= 1

    payload = briefing.to_dict()
    assert "grounding_report" in payload
    assert payload["grounding_report"]["ok"] is False
    assert payload["grounding_report"]["ungrounded_claims"]

    markdown = briefing.render_markdown()
    assert "## Grounding Verification Warning" in markdown
    assert "UNVERIFIED:" in markdown


def test_founder_briefing_generator_wiring_grounded_pass() -> None:
    briefing = generate_founder_briefing(
        merged_epics=[
            {
                "title": "Grounded Briefing Wave",
                "status": "merged",
                "ref": "PR #8210",
                "url": "https://github.com/josh-p-dev/Fractalpus/pull/8210",
                "pr_count": 1,
            }
        ],
        release_info={"tag": "v5.22.0", "status": "published"},
        receipts=[
            {"pr": 8210, "tag": "v5.22.0"},
        ],
    )

    assert briefing.grounding_report is not None
    assert briefing.grounding_report.ok is True
    assert briefing.grounding_report.grounding_ratio == 1.0
    assert briefing.grounding_report.ungrounded_claims == []
    assert "## Grounding Verification Warning" not in briefing.render_markdown()
