"""Behavioral tests for XJ-3 (#7414) crash-safe per-seat Tier B consent journal."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.ghost_hands.safety_walls import SafetyWallGate, TierPolicy
from fractalpus.ghost_hands.tier_b_consent_journal import (
    TIER_B_CATEGORIES,
    ConsentJournalError,
    ConsentMismatchError,
    JournalEntry,
    JournalRecoveryReport,
    JournalTamperError,
    SeatConsentState,
    SeatRecord,
    TierBConsentJournal,
    sanitize_metadata,
)

EXPECTED_CATEGORIES = frozenset(
    {
        "payment",
        "external_post",
        "destructive_mutation",
        "login_mfa",
        "captcha_wall",
    }
)


def test_tier_b_categories_exact() -> None:
    assert TIER_B_CATEGORIES == EXPECTED_CATEGORIES


@pytest.mark.parametrize("category", sorted(EXPECTED_CATEGORIES))
def test_pause_resume_lifecycle_all_categories(tmp_path: Path, category: str) -> None:
    journal_path = tmp_path / f"consent_{category}.jsonl"
    journal = TierBConsentJournal(journal_path)
    seat_id = f"seat-{category}"

    pause_entry = journal.record_pause(
        seat_id=seat_id,
        category=category,
        reason=f"awaiting approval for {category}",
        metadata={"step": "checkout"},
    )
    assert isinstance(pause_entry, JournalEntry)
    assert pause_entry.seq == 1
    assert pause_entry.pause_id

    rec = journal.get_seat_record(seat_id)
    assert isinstance(rec, SeatRecord)
    assert rec.state == SeatConsentState.PAUSED_PENDING_CONSENT
    assert rec.pause_id == pause_entry.pause_id
    assert rec.category == category

    resume_entry = journal.record_resume(
        seat_id=seat_id,
        pause_id=pause_entry.pause_id,
        category=category,
        approver="operator-1",
        reason="approved by human",
    )
    assert isinstance(resume_entry, JournalEntry)
    assert resume_entry.seq == 2
    assert resume_entry.prev_hash == pause_entry.entry_hash

    rec_after = journal.get_seat_record(seat_id)
    assert rec_after.state == SeatConsentState.RESUMED_APPROVED
    assert len(journal.entries()) == 2
    assert journal.verify_chain() is True


@pytest.mark.parametrize("category", sorted(EXPECTED_CATEGORIES))
def test_pause_deny_lifecycle_all_categories(tmp_path: Path, category: str) -> None:
    journal_path = tmp_path / f"deny_{category}.jsonl"
    journal = TierBConsentJournal(journal_path)
    seat_id = f"seat-deny-{category}"

    pause_entry = journal.record_pause(
        seat_id=seat_id,
        category=category,
        pause_id=f"pause-{category}",
        reason="needs consent",
    )
    deny_entry = journal.record_deny(
        seat_id=seat_id,
        pause_id=pause_entry.pause_id,
        category=category,
        actor="human",
        reason="rejected by operator",
    )
    assert deny_entry.seq == 2
    assert deny_entry.prev_hash == pause_entry.entry_hash

    rec = journal.get_seat_record(seat_id)
    assert rec.state == SeatConsentState.ABORTED_DENIED
    assert len(journal.list_seat_records()) == 1
    assert journal.verify_chain() is True


def test_invalid_category_rejected(tmp_path: Path) -> None:
    journal = TierBConsentJournal(tmp_path / "consent.jsonl")
    with pytest.raises((ConsentJournalError, ValueError)):
        journal.record_pause(seat_id="seat-1", category="not_a_tier_b_category")


def test_crash_recovery_truncated_trailing_line(tmp_path: Path) -> None:
    journal_path = tmp_path / "consent.jsonl"
    quarantine_dir = tmp_path / "quarantine"
    journal = TierBConsentJournal(journal_path, quarantine_dir=quarantine_dir)

    e1 = journal.record_pause(seat_id="seat-a", category="payment", pause_id="p-1")
    e2 = journal.record_resume(
        seat_id="seat-a",
        pause_id=e1.pause_id,
        category="payment",
        approver="human-a",
    )
    assert e2.seq == 2

    # Simulate crash mid-write leaving a truncated JSON tail.
    corrupt_tail = '{"seq": 3, "seat_id": "seat-b", "trunc'
    with journal_path.open("a", encoding="utf-8") as fh:
        fh.write(corrupt_tail)

    reloaded = TierBConsentJournal(journal_path, quarantine_dir=quarantine_dir)
    report = reloaded.last_recovery_report
    assert isinstance(report, JournalRecoveryReport)
    assert report.had_truncated_tail is True
    assert len(reloaded.entries()) == 2
    assert reloaded.get_seat_record("seat-a").state == SeatConsentState.RESUMED_APPROVED
    assert reloaded.verify_chain() is True

    # Confirm the corrupt tail was quarantined and no longer corrupts the live file.
    quarantined_files = list(quarantine_dir.iterdir())
    assert quarantined_files
    assert corrupt_tail in quarantined_files[0].read_text(encoding="utf-8")
    assert corrupt_tail not in journal_path.read_text(encoding="utf-8")


def test_non_tail_hash_chain_tamper_raises(tmp_path: Path) -> None:
    journal_path = tmp_path / "consent.jsonl"
    journal = TierBConsentJournal(journal_path)

    e1 = journal.record_pause(seat_id="seat-1", category="login_mfa", pause_id="p-1")
    journal.record_resume(
        seat_id="seat-1",
        pause_id=e1.pause_id,
        category="login_mfa",
        approver="human-1",
    )

    lines = journal_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    first["reason"] = "tampered reason"
    lines[0] = json.dumps(first)
    journal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(JournalTamperError):
        TierBConsentJournal(journal_path)


def test_cross_seat_and_mismatch_replay_rejected(tmp_path: Path) -> None:
    journal = TierBConsentJournal(tmp_path / "consent.jsonl")

    p1 = journal.record_pause(seat_id="seat-1", category="payment", pause_id="p-1")
    journal.record_pause(seat_id="seat-2", category="external_post", pause_id="p-2")

    # Cross-seat replay: seat-1's pause_id used for seat-2.
    with pytest.raises(ConsentMismatchError):
        journal.record_resume(
            seat_id="seat-2",
            pause_id=p1.pause_id,
            category="external_post",
            approver="human-1",
        )

    # Wrong pause_id on same seat.
    with pytest.raises(ConsentMismatchError):
        journal.record_resume(
            seat_id="seat-1",
            pause_id="wrong-pause-id",
            category="payment",
            approver="human-1",
        )

    # Wrong category on same seat.
    with pytest.raises(ConsentMismatchError):
        journal.record_resume(
            seat_id="seat-1",
            pause_id=p1.pause_id,
            category="captcha_wall",
            approver="human-1",
        )

    # Deny with wrong category also rejected.
    with pytest.raises(ConsentMismatchError):
        journal.record_deny(
            seat_id="seat-1",
            pause_id=p1.pause_id,
            category="destructive_mutation",
        )


def test_stage_b_paused_fail_closed_non_bypass(tmp_path: Path) -> None:
    journal = TierBConsentJournal(tmp_path / "consent.jsonl")

    p = journal.record_pause(
        seat_id="seat-stage-b",
        category="destructive_mutation",
        pause_id="p-stage-b",
        stage_b_paused=True,
        reason="Stage B hard pause",
    )

    with pytest.raises(ConsentMismatchError, match=r"(?i)stage\s*b"):
        journal.record_resume(
            seat_id="seat-stage-b",
            pause_id=p.pause_id,
            category="destructive_mutation",
            approver="human-1",
        )

    # Seat must remain paused pending consent after rejected bypass attempt.
    rec = journal.get_seat_record("seat-stage-b")
    assert rec.state == SeatConsentState.PAUSED_PENDING_CONSENT


def test_empty_approver_rejected(tmp_path: Path) -> None:
    journal = TierBConsentJournal(tmp_path / "consent.jsonl")

    p = journal.record_pause(seat_id="seat-1", category="captcha_wall", pause_id="p-1")

    for bad_approver in ("", "   "):
        with pytest.raises(ConsentMismatchError):
            journal.record_resume(
                seat_id="seat-1",
                pause_id=p.pause_id,
                category="captcha_wall",
                approver=bad_approver,
            )


def test_sensitive_metadata_redacted_and_not_persisted(tmp_path: Path) -> None:
    raw_metadata = {
        "password": "s3cr3t-password",
        "token": "tok-abc-123",
        "cookie": "sid=xyz-987",
        "card": "4111-1111-1111-1111",
        "private_key": "-----BEGIN KEY-----",
        "screenshot": "base64-screenshot-payload",
        "raw_blob": b"\x89PNG\r\n\x1a\nsecretbytes",
        "nested": {
            "api_key": "nested-api-key",
            "safe_note": "visible-context",
        },
    }

    sanitized = sanitize_metadata(raw_metadata)
    assert sanitized["password"] == "[REDACTED]"
    assert sanitized["token"] == "[REDACTED]"
    assert sanitized["cookie"] == "[REDACTED]"
    assert sanitized["card"] == "[REDACTED]"
    assert sanitized["private_key"] == "[REDACTED]"
    assert sanitized["screenshot"] == "[REDACTED]"
    assert sanitized["raw_blob"] == "[REDACTED_BYTES]"
    assert sanitized["nested"]["api_key"] == "[REDACTED]"
    assert sanitized["nested"]["safe_note"] == "visible-context"

    journal_path = tmp_path / "consent.jsonl"
    journal = TierBConsentJournal(journal_path)
    journal.record_pause(
        seat_id="seat-sec",
        category="payment",
        pause_id="p-sec",
        metadata=raw_metadata,
    )

    persisted = journal_path.read_text(encoding="utf-8")
    for secret_value in (
        "s3cr3t-password",
        "tok-abc-123",
        "sid=xyz-987",
        "4111-1111-1111-1111",
        "-----BEGIN KEY-----",
        "base64-screenshot-payload",
        "nested-api-key",
        "secretbytes",
    ):
        assert secret_value not in persisted
    assert "visible-context" in persisted


def test_safety_walls_integration(tmp_path: Path) -> None:
    gate_journal_path = tmp_path / "gate_consent.jsonl"
    gate = SafetyWallGate(consent_journal_path=gate_journal_path)
    assert isinstance(gate.consent_journal, TierBConsentJournal)

    pause = gate.consent_journal.record_pause(
        seat_id="seat-gate",
        category="external_post",
        pause_id="p-gate",
    )
    assert gate.consent_journal.get_seat_record("seat-gate").pause_id == pause.pause_id

    policy_journal_path = tmp_path / "policy_consent.jsonl"
    policy = TierPolicy()
    assert policy.consent_journal is None
    opened = policy.open_consent_journal(policy_journal_path)
    assert isinstance(opened, TierBConsentJournal)
    assert policy.consent_journal is opened
    opened.record_pause(seat_id="seat-policy", category="payment", pause_id="p-policy")
    assert opened.verify_chain() is True
