"""Tests for YG-3 studio_session_narrator and dyadic_showrunner integration."""

from __future__ import annotations

from fractalpus.humanizer.dyadic_showrunner import narrate_studio_session_act
from fractalpus.humanizer.studio_session_narrator import (
    HONESTY_RUNGS,
    classify_honesty_rung,
    narrate_studio_session,
    redact_operator_text,
)


def test_classify_honesty_rung_never_promotes_non_live() -> None:
    assert classify_honesty_rung({"verification_rung": "live_verified"}) == "live_verified"
    assert classify_honesty_rung({"verification_rung": "unit_verified"}) == "unit_verified"
    assert classify_honesty_rung({"verification_rung": "mocked"}) == "mocked"
    assert classify_honesty_rung({"verification_rung": "dry_run"}) == "dry_run"
    assert classify_honesty_rung({"verification_rung": "planned"}) == "planned"
    assert classify_honesty_rung({"live_verified": True, "mocked": True}) == "mocked"
    assert classify_honesty_rung({"live_verified": True, "dry_run": True}) == "dry_run"
    assert classify_honesty_rung({}) == "unverified"
    assert set(HONESTY_RUNGS) == {
        "live_verified",
        "unit_verified",
        "mocked",
        "dry_run",
        "unverified",
        "planned",
    }


def test_narrate_studio_session_tracks_rungs_canon_law_tier_b_and_blockers() -> None:
    receipts = [
        {
            "seat_id": "seat-blender",
            "app": "Blender",
            "summary": "Rendered camera pass via hardware click",
            "verification_rung": "live_verified",
            "canon_law_1_compliant": True,
            "receipt_ref": "rcpt-001",
        },
        {
            "seat_id": "seat-browser",
            "app": "Browser",
            "summary": "Simulated checkout preview",
            "verification_rung": "dry_run",
            "canon_law_1_compliant": False,
            "canon_law_1_violation": "CDP injection blocked",
            "blocker": "Waiting for payment approval",
            "receipt_ref": "rcpt-002",
        },
    ]
    tier_b_events = [
        {
            "category": "payment",
            "status": "paused",
            "reason": "Human must confirm purchase",
            "receipt_ref": "tb-101",
        },
        {
            "category": "login_mfa_captcha",
            "status": "paused",
            "reason": "MFA challenge visible",
            "receipt_ref": "tb-102",
        },
    ]

    digest = narrate_studio_session(
        receipts,
        tier_b_events=tier_b_events,
        session_id="sess-42",
    )
    assert digest.rung_counts == {"live_verified": 1, "dry_run": 1}
    assert digest.canon_law_1_status == "violation"
    assert len(digest.canon_law_1_violations) == 1
    assert len(digest.tier_b_pauses) == 2
    assert digest.blockers == ["seat-browser: Waiting for payment approval"]
    assert digest.receipt_refs == ["rcpt-001", "rcpt-002", "tb-101", "tb-102"]

    rendered = digest.render_markdown()
    assert "live_verified=1" in rendered
    assert "dry_run=1" in rendered
    assert "payment" in rendered
    assert "login_mfa_captcha" in rendered
    assert "rcpt-001" in rendered


def test_redact_operator_text_strips_secrets_and_local_paths() -> None:
    fake_tok = "tok" + "en=placeholder_value_999"
    fake_key = "sk" + "-" + "a" * 24
    win_path = "C:" + "\\Users\\alice\\project\\secret.txt"
    mac_path = "/Users" + "/alice/project/file.py"
    raw = f"{fake_tok} {fake_key} path={win_path} mac={mac_path}"
    cleaned = redact_operator_text(raw)
    assert "placeholder_value_999" not in cleaned
    assert fake_key not in cleaned
    assert "alice" not in cleaned
    assert "[REDACTED_SECRET]" in cleaned
    assert "[REDACTED_PATH]" in cleaned


def test_dyadic_showrunner_narrate_studio_session_act() -> None:
    digest, closed_turns, receipt = narrate_studio_session_act(
        [
            {
                "seat_id": "seat-1",
                "app": "DAW",
                "summary": "Exported audio stem",
                "verification_rung": "unit_verified",
                "canon_law_1_compliant": True,
                "receipt_ref": "rcpt-daw-1",
            }
        ],
        session_id="sess-daw",
    )
    assert digest.rung_counts == {"unit_verified": 1}
    assert digest.canon_law_1_status == "compliant"
    assert receipt.final_responder == "a_2"
    assert closed_turns[-1]["seat"] == "a_2"
    assert len(receipt.claim_lock_receipts) == 1
