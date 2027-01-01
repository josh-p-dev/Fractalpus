"""Behavioral tests for AF-3 Founder Executive Briefing Generator (#7960)."""

from __future__ import annotations

import re

from fractalpus.humanizer.dyadic_showrunner import (
    DyadicShowrunnerReceiptV1,
    run_founder_briefing_act,
)
from fractalpus.humanizer.founder_briefing_generator import (
    FounderExecutiveBriefingV1,
    generate_founder_briefing,
)

_UUID_RE = re.compile(
    r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
)


def _synth_win_path() -> str:
    return "C" + ":" + "\\Users\\" + "alice" + "\\project\\secret.txt"


def _synth_token() -> str:
    return "ghp_" + ("A1b2C3d4" * 3)


def _synth_uuid() -> str:
    return "12345678-1234-1234-1234-123456789abc"


def test_generate_briefing_full_sections_and_clickable_receipts() -> None:
    briefing = generate_founder_briefing(
        merged_epics=[
            {
                "title": "Mission Control Narration",
                "status": "merged",
                "pr_count": 3,
                "ref": "PR #7958",
                "url": "https://github.com/josh-p-dev/Fractalpus/pull/7958",
            },
            {
                "title": "Studio Session Digest",
                "status": "merged",
                "pr_count": 2,
                "ref": "#7959",
                "url": "https://github.com/josh-p-dev/Fractalpus/issues/7959",
            },
        ],
        velocity={
            "prs_merged": 5,
            "epics_closed": 2,
            "merge_trains": 2,
            "window_label": "last 24h",
        },
        release_info={
            "tag": "v5.21.43",
            "status": "healthy",
            "url": "https://github.com/josh-p-dev/Fractalpus/releases/tag/v5.21.43",
            "notes": "Wheel and checksums published.",
        },
        doctor_info={
            "status": "green",
            "checks_passed": 12,
            "checks_total": 12,
            "warnings": 0,
            "failures": 0,
        },
        next_priorities=[
            {
                "title": "Wire live release digest",
                "ref": "#7961",
                "url": "https://github.com/josh-p-dev/Fractalpus/issues/7961",
                "reason": "Completes founder executive loop.",
            }
        ],
    )

    assert isinstance(briefing, FounderExecutiveBriefingV1)
    assert briefing.schema_version == "FounderExecutiveBriefingV1"
    md = briefing.render_markdown()
    assert "## What Shipped" in md
    assert "## Pace & Health" in md
    assert "## Next Priorities" in md
    assert "## Receipts" in md
    assert "[PR #7958](https://github.com/josh-p-dev/Fractalpus/pull/7958)" in md
    assert "5 PR(s) merged, 2 epic(s) closed, 2 merge train(s) active (last 24h)." in md
    assert "[v5.21.43](https://github.com/josh-p-dev/Fractalpus/releases/tag/v5.21.43): healthy." in md
    assert "12/12 checks passed" in md
    assert "Wire live release digest" in md
    payload = briefing.to_dict()
    assert payload["schema_version"] == "FounderExecutiveBriefingV1"
    assert len(payload["receipt_refs"]) == 4


def test_empty_telemetry_reports_honest_unknown_states() -> None:
    briefing = generate_founder_briefing()
    md = briefing.render_markdown()

    assert "no merged epics recorded yet" in briefing.headline.lower()
    assert "No merged epics recorded yet." in md
    assert "Velocity not reported yet." in md
    assert "Release status not reported." in md
    assert "Doctor check status not reported." in md
    assert "No next priorities listed yet." in md
    assert "No receipt links recorded yet." in md
    assert "healthy" not in md.lower()
    assert "green" not in md.lower()


def test_bucket_a_redaction_strips_sensitive_values_and_counts() -> None:
    win_path = _synth_win_path()
    token = _synth_token()
    uid = _synth_uuid()

    briefing = generate_founder_briefing(
        merged_epics=[
            {
                "title": f"Fix {uid} for alice@example.com",
                "status": f"merged from {win_path}",
                "pr_count": 1,
            }
        ],
        release_info={
            "tag": "v5.21.44",
            "status": "published",
            "notes": f"Owner alice rotated {token}",
        },
        next_priorities=[
            {
                "title": f"Audit {win_path}",
                "reason": f"Requested by alice for {uid}",
            }
        ],
        known_usernames=("alice",),
    )

    md = briefing.render_markdown()
    assert uid not in md
    assert win_path not in md
    assert token not in md
    assert "alice@example.com" not in md
    assert "alice" not in md
    assert _UUID_RE.search(md) is None

    assert briefing.redaction_counts["uuids"] >= 2
    assert briefing.redaction_counts["paths"] >= 2
    assert briefing.redaction_counts["secrets"] >= 1
    assert briefing.redaction_counts["usernames"] >= 2


def test_run_founder_briefing_act_wires_dyadic_showrunner() -> None:
    win_path = _synth_win_path()
    uid = _synth_uuid()

    briefing, turns, receipt = run_founder_briefing_act(
        merged_epics=[
            {
                "title": f"Close lane {uid}",
                "status": "merged",
                "pr_count": 2,
                "ref": "#7960",
                "url": "https://github.com/josh-p-dev/Fractalpus/issues/7960",
            }
        ],
        velocity={"prs_merged": 4, "window_label": "today"},
        release_info={"tag": "v5.21.43", "status": "ok"},
        doctor_info={"status": "green", "checks_passed": 10, "checks_total": 10},
        next_priorities=[{"title": f"Review {win_path}", "reason": "Next check"}],
    )

    assert isinstance(briefing, FounderExecutiveBriefingV1)
    assert isinstance(receipt, DyadicShowrunnerReceiptV1)
    assert receipt.turn_sequence == ["a_1", "a_2"]
    assert receipt.final_responder == "a_2"
    assert len(turns) == 2
    assert turns[0]["seat"] == "a_1"
    assert turns[1]["seat"] == "a_2"
    assert len(receipt.claim_lock_receipts) == 1

    combined = "\n".join(t["text"] for t in turns)
    assert uid not in combined
    assert win_path not in combined
    assert _UUID_RE.search(combined) is None
