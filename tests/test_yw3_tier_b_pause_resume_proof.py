"""Unit tests for YW-3 Tier-B pause/resume proof verifier (#7693)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.ghost_hands.tier_b_consent_journal import (
    TIER_B_CATEGORIES,
    ConsentMismatchError,
    JournalTamperError,
    SeatConsentState,
    TierBConsentJournal,
)
from fractalpus.ghost_hands.tier_b_pause_resume_proof import (
    run_tier_b_pause_resume_proof,
)


def test_full_proof_passes_all_categories(tmp_path: Path) -> None:
    journal_path = tmp_path / "proof.jsonl"
    report = run_tier_b_pause_resume_proof(journal_path)

    assert report.all_passed is True
    assert set(report.categories_checked) == TIER_B_CATEGORIES
    assert report.tamper_rejected is True
    assert report.hash_chain_valid is True
    assert report.stage_b_paused_preserved is True
    assert report.sibling_seats_active is True
    assert report.redaction_clean is True
    assert report.total_entries_verified == len(TIER_B_CATEGORIES) * 4
    assert report.errors == ()

    for cat_res in report.category_results:
        assert cat_res.passed is True
        assert cat_res.sibling_unblocked is True
        assert cat_res.paused_state_verified is True
        assert cat_res.mismatch_rejected is True
        assert cat_res.stage_b_guard_verified is True
        assert cat_res.resume_verified is True
        assert cat_res.deny_verified is True
        assert cat_res.redaction_verified is True
        assert cat_res.chain_verified is True


def test_journal_verify_pause_resume_proof_wiring(tmp_path: Path) -> None:
    journal = TierBConsentJournal(tmp_path / "wired.jsonl")
    payload = journal.verify_pause_resume_proof(approver="reviewer_a")
    assert payload["all_passed"] is True
    assert payload["tamper_rejected"] is True
    assert payload["hash_chain_valid"] is True
    assert set(payload["categories_checked"]) == TIER_B_CATEGORIES


def test_stage_b_non_bypass_and_tamper_rejection(tmp_path: Path) -> None:
    journal_path = tmp_path / "stage_b.jsonl"
    journal = TierBConsentJournal(journal_path)
    pause = journal.record_pause(
        seat_id="seat-pay",
        category="payment",
        pause_id="p-1",
        stage_b_paused=True,
        metadata={"password": "pw_" + "secret", "note": "checkout"},
    )
    with pytest.raises(ConsentMismatchError):
        journal.record_resume("seat-pay", pause.pause_id, "payment", approver="human")

    denied = journal.record_deny("seat-pay", pause.pause_id, "payment", actor="human")
    assert denied.stage_b_paused is True
    rec = journal.get_seat_record("seat-pay")
    assert rec is not None
    assert rec.state == SeatConsentState.ABORTED_DENIED
    assert rec.stage_b_paused is True

    # Reload with intact chain succeeds.
    reloaded = TierBConsentJournal(journal_path)
    assert reloaded.verify_chain() is True

    # Tamper first line and verify JournalTamperError is raised.
    lines = journal_path.read_text(encoding="utf-8").splitlines()
    tampered = lines[0].replace("checkout", "altered")
    journal_path.write_text("\n".join([tampered] + lines[1:]) + "\n", encoding="utf-8")
    with pytest.raises(JournalTamperError):
        TierBConsentJournal(journal_path)
