"""Behavioral tests for humanizer anti-slop prose gate and mobile-scannable profile UX."""

from __future__ import annotations

from fractalpus.humanizer.anti_slop_prose_gate import audit_mobile_scannable_prose
from fractalpus.humanizer.communication_profile import (
    CommunicationProfile,
    format_mobile_scannable,
    humanize_with_profile,
    load_communication_profile,
    verify_locked_receipts,
)


def test_jargon_leak_positive_and_negative() -> None:
    leaked = audit_mobile_scannable_prose(
        "The stigmergic orchestrator updated the worktree and triggered a circuit breaker."
    )
    assert leaked["ok"] is False
    assert leaked["jargon_leak_count"] >= 3
    assert any(f["kind"] == "jargon_leak" for f in leaked["findings"])

    explained = audit_mobile_scannable_prose(
        "The stigmergic layer (shared board signals) keeps workers coordinated."
    )
    assert explained["ok"] is True
    assert explained["jargon_leak_count"] == 0


def test_wall_of_text_bloat_detection() -> None:
    dense = " ".join(["Shipping clean code matters for fast iteration."] * 20)
    bloat = audit_mobile_scannable_prose(dense)
    assert bloat["ok"] is False
    assert bloat["wall_of_text_count"] == 1
    assert bloat["findings"][0]["kind"] == "wall_of_text_bloat"

    scannable = "- Shipped the fix.\n- Verified tests pass.\n- Opened PR #5811."
    clean = audit_mobile_scannable_prose(scannable)
    assert clean["ok"] is True
    assert clean["wall_of_text_count"] == 0


def test_unanchored_hedging_detection() -> None:
    vague = audit_mobile_scannable_prose(
        "Maybe this probably fixes it and seems like a good change."
    )
    assert vague["ok"] is False
    assert vague["unanchored_hedge_count"] >= 1
    assert any(f["kind"] == "unanchored_hedging" for f in vague["findings"])

    anchored = audit_mobile_scannable_prose(
        "Hypothesis (low confidence): retry jitter might cause 2% flake."
    )
    assert anchored["ok"] is True
    assert anchored["unanchored_hedge_count"] == 0


def test_founder_voice_with_concrete_receipts_passes() -> None:
    text = (
        "## Status\n"
        "- Shipped PR #5811 (abc1234).\n"
        "- 12 passed, 0 failed, exit_code=0.\n"
        "- Ready for merge."
    )
    res = audit_mobile_scannable_prose(text)
    assert res["ok"] is True
    assert res["total_findings"] == 0


def test_communication_profile_mobile_scannable_backward_compat() -> None:
    default_profile = CommunicationProfile()
    assert default_profile.mobile_scannable is False
    assert "mobile_scannable" in default_profile.to_dict()

    loaded = load_communication_profile(overrides={"mobile_scannable": True})
    assert loaded.mobile_scannable is True


def test_format_mobile_scannable_preserves_receipts_and_breaks_lines() -> None:
    raw = "Shipped fix | PR #5811 abc1234 | 12 passed | exit_code=0 | fractalpus/humanizer/communication_profile.py"
    formatted = format_mobile_scannable(raw, lead_in="TL;DR:")
    assert formatted.startswith("TL;DR:\n- ")
    assert formatted.count("\n- ") >= 4
    check = verify_locked_receipts(raw, formatted)
    assert check["preserved"] is True


def test_humanize_with_profile_mobile_scannable_mode() -> None:
    profile = CommunicationProfile(
        humanize_reports=True,
        metaphor="kitchen",
        style="executive_plain",
        mobile_scannable=True,
    )
    source = "Orchestrator finished #5811 | commit abc1234 | 8 passed | exit_code=0"
    res = humanize_with_profile(source, profile=profile, deterministic=True)
    assert res["humanized"] is True
    assert res["mobile_scannable"] is True
    assert res["claims_preserved"] is True
    assert "\n- " in res["text"] or res["text"].startswith("- ")
