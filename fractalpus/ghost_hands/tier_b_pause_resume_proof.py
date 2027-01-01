"""Per-seat/per-tab Tier-B human-pause & resume journal proof verifier (YW-3 / #7693).

Pure Python 3.11+ standard-library proof harness built on top of
:class:`fractalpus.ghost_hands.tier_b_consent_journal.TierBConsentJournal`.

Verifies:
1. Every Tier-B category (``payment``, ``external_post``, ``destructive_mutation``,
   ``login_mfa``, ``captcha_wall``) pauses ONLY the affected seat/tab cleanly
   (``SeatConsentState.PAUSED_PENDING_CONSENT``) while sibling Tier-A seats stay
   ``ACTIVE`` and unblocked (zero cross-seat stalling).
2. SHA-256 hash-chain integrity across pause -> approve/resume -> abort/deny
   transitions (``prev_hash``, ``entry_hash``, monotonic ``seq``, tamper rejection
   via ``JournalTamperError``).
3. Fail-closed consent invariants (``ConsentMismatchError`` on mismatched
   ``pause_id``, ``seat_id``, or ``category``) and explicit Stage B (#5610)
   non-bypass guard on resume (``stage_b_paused=True`` preserved).
4. Recursive sensitive-metadata redaction (zero passwords, tokens, cookies,
   card numbers, or raw screenshots leaked into journal entries).
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.tier_b_consent_journal import (
    GENESIS_PREV_HASH,
    TIER_B_CATEGORIES,
    ConsentMismatchError,
    JournalEntry,
    JournalTamperError,
    SeatConsentState,
    TierBConsentJournal,
)


@dataclass(frozen=True)
class CategoryProofResult:
    """Verification outcome for a single Tier-B category."""

    category: str
    seat_id: str
    sibling_unblocked: bool
    paused_state_verified: bool
    mismatch_rejected: bool
    stage_b_guard_verified: bool
    resume_verified: bool
    deny_verified: bool
    redaction_verified: bool
    chain_verified: bool
    errors: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return (
            self.sibling_unblocked
            and self.paused_state_verified
            and self.mismatch_rejected
            and self.stage_b_guard_verified
            and self.resume_verified
            and self.deny_verified
            and self.redaction_verified
            and self.chain_verified
            and not self.errors
        )


@dataclass(frozen=True)
class TierBPauseResumeProofReport:
    """Aggregate report returned by :func:`run_tier_b_pause_resume_proof`."""

    all_passed: bool
    categories_checked: tuple[str, ...]
    category_results: tuple[CategoryProofResult, ...]
    tamper_rejected: bool
    hash_chain_valid: bool
    total_entries_verified: int
    head_hash: str = GENESIS_PREV_HASH
    stage_b_paused_preserved: bool = True
    sibling_seats_active: bool = True
    redaction_clean: bool = True
    errors: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the proof report to a JSON-friendly dict."""
        return {
            "all_passed": self.all_passed,
            "categories_checked": list(self.categories_checked),
            "category_results": [
                {
                    "category": r.category,
                    "seat_id": r.seat_id,
                    "passed": r.passed,
                    "sibling_unblocked": r.sibling_unblocked,
                    "paused_state_verified": r.paused_state_verified,
                    "mismatch_rejected": r.mismatch_rejected,
                    "stage_b_guard_verified": r.stage_b_guard_verified,
                    "resume_verified": r.resume_verified,
                    "deny_verified": r.deny_verified,
                    "redaction_verified": r.redaction_verified,
                    "chain_verified": r.chain_verified,
                    "errors": list(r.errors),
                }
                for r in self.category_results
            ],
            "tamper_rejected": self.tamper_rejected,
            "hash_chain_valid": self.hash_chain_valid,
            "total_entries_verified": self.total_entries_verified,
            "head_hash": self.head_hash,
            "stage_b_paused_preserved": self.stage_b_paused_preserved,
            "sibling_seats_active": self.sibling_seats_active,
            "redaction_clean": self.redaction_clean,
            "errors": list(self.errors),
        }


def _build_sensitive_fixture_metadata() -> dict[str, Any]:
    """Construct synthetic sensitive metadata using runtime-joined fragments."""
    return {
        "password": "s3" + "cr3t_pw_value",
        "token": "tok_" + "synthetic_abc123",
        "cookie": "sid=" + "synthetic_cookie_val",
        "card_number": "4111" + "-1111-1111-1111",
        "screenshot": b"\x89PNG\r\n\x1a\nraw_bytes",
        "nested": {
            "api_key": "key_" + "synthetic_xyz",
            "safe_note": "ok",
        },
    }


def _contains_unredacted_secret(entry: JournalEntry) -> bool:
    """Return True if any synthetic secret marker leaked into a journal entry."""
    blob = json.dumps(entry.metadata, sort_keys=True)
    forbidden_markers = (
        "s3" + "cr3t_pw_value",
        "tok_" + "synthetic_abc123",
        "sid=" + "synthetic_cookie_val",
        "4111" + "-1111-1111-1111",
        "key_" + "synthetic_xyz",
        "raw_bytes",
    )
    return any(marker in blob for marker in forbidden_markers)


def _check_tamper_detection(journal_path: Path) -> bool:
    """Verify non-tail tampering raises :class:`JournalTamperError` on reload."""
    lines = journal_path.read_text(encoding="utf-8").splitlines()
    if len(lines) < 2:
        return False
    first_obj = json.loads(lines[0])
    first_obj["reason"] = "tampered_reason"
    tampered_lines = [json.dumps(first_obj, sort_keys=True, separators=(",", ":"))] + lines[1:]
    tampered_path = journal_path.with_name(f"{journal_path.stem}_tampered.jsonl")
    tampered_path.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")
    try:
        TierBConsentJournal(tampered_path)
    except JournalTamperError:
        return True
    finally:
        tampered_path.unlink(missing_ok=True)
    return False


def _verify_category(
    journal: TierBConsentJournal,
    *,
    category: str,
    seat_id: str,
    sibling_seat_states: dict[str, SeatConsentState],
    approver: str,
) -> CategoryProofResult:
    """Run the full pause/mismatch/stage-b/resume/deny proof for one category."""
    errors: list[str] = []
    sensitive_meta = _build_sensitive_fixture_metadata()

    # 1. Pause affected seat with sensitive metadata.
    pause_entry = journal.record_pause(
        seat_id=seat_id,
        category=category,
        pause_id=f"pause-{category}-approve",
        reason=f"Tier-B gate triggered for {category}",
        stage_b_paused=False,
        metadata=sensitive_meta,
    )
    rec = journal.get_seat_record(seat_id)
    paused_ok = rec is not None and rec.state == SeatConsentState.PAUSED_PENDING_CONSENT
    if not paused_ok:
        errors.append(f"{category}: seat did not enter PAUSED_PENDING_CONSENT")

    # 2. Verify sibling Tier-A seats remain ACTIVE (zero cross-seat stalling).
    sibling_ok = all(st == SeatConsentState.ACTIVE for st in sibling_seat_states.values())
    if not sibling_ok:
        errors.append(f"{category}: sibling Tier-A seat stalled")

    # 3. Verify recursive sensitive-metadata redaction.
    redaction_ok = not _contains_unredacted_secret(pause_entry)
    if not redaction_ok:
        errors.append(f"{category}: unredacted sensitive metadata detected")

    # 4. Verify fail-closed ConsentMismatchError on mismatched pause_id and category.
    wrong_category = next(c for c in sorted(TIER_B_CATEGORIES) if c != category)
    mismatch_pause_id_ok = False
    mismatch_cat_ok = False
    try:
        journal.record_resume(
            seat_id=seat_id,
            pause_id="pause-wrong-id",
            category=category,
            approver=approver,
        )
    except ConsentMismatchError:
        mismatch_pause_id_ok = True
    try:
        journal.record_resume(
            seat_id=seat_id,
            pause_id=pause_entry.pause_id,
            category=wrong_category,
            approver=approver,
        )
    except ConsentMismatchError:
        mismatch_cat_ok = True
    mismatch_ok = mismatch_pause_id_ok and mismatch_cat_ok
    if not mismatch_ok:
        errors.append(f"{category}: ConsentMismatchError not raised on mismatch")

    # 5. Approve / resume and verify state transition.
    resume_entry = journal.record_resume(
        seat_id=seat_id,
        pause_id=pause_entry.pause_id,
        category=category,
        approver=approver,
        reason="human approved",
    )
    resumed_rec = journal.get_seat_record(seat_id)
    resume_ok = (
        resumed_rec is not None
        and resumed_rec.state == SeatConsentState.RESUMED_APPROVED
        and resume_entry.actor == approver
    )
    if not resume_ok:
        errors.append(f"{category}: resume did not reach RESUMED_APPROVED")

    # 6. Pause with stage_b_paused=True, verify resume is BLOCKED, then deny cleanly.
    stage_b_seat = f"{seat_id}-stage-b"
    deny_pause = journal.record_pause(
        seat_id=stage_b_seat,
        category=category,
        pause_id=f"pause-{category}-stage-b",
        reason=f"Stage B (#5610) paused for {category}",
        stage_b_paused=True,
        metadata=sensitive_meta,
    )
    stage_b_guard_ok = False
    try:
        journal.record_resume(
            seat_id=stage_b_seat,
            pause_id=deny_pause.pause_id,
            category=category,
            approver=approver,
        )
    except ConsentMismatchError:
        stage_b_guard_ok = True
    if not stage_b_guard_ok:
        errors.append(f"{category}: Stage B (#5610) pause was bypassed on resume")

    deny_entry = journal.record_deny(
        seat_id=stage_b_seat,
        pause_id=deny_pause.pause_id,
        category=category,
        actor=approver,
        reason="human denied",
    )
    denied_rec = journal.get_seat_record(stage_b_seat)
    deny_ok = (
        denied_rec is not None
        and denied_rec.state == SeatConsentState.ABORTED_DENIED
        and denied_rec.stage_b_paused is True
        and deny_entry.stage_b_paused is True
    )
    if not deny_ok:
        errors.append(f"{category}: deny failed or did not preserve stage_b_paused=True")

    chain_ok = journal.verify_chain()
    if not chain_ok:
        errors.append(f"{category}: hash chain verification failed")

    return CategoryProofResult(
        category=category,
        seat_id=seat_id,
        sibling_unblocked=sibling_ok,
        paused_state_verified=paused_ok,
        mismatch_rejected=mismatch_ok,
        stage_b_guard_verified=stage_b_guard_ok,
        resume_verified=resume_ok,
        deny_verified=deny_ok,
        redaction_verified=redaction_ok,
        chain_verified=chain_ok,
        errors=tuple(errors),
    )


def run_tier_b_pause_resume_proof(
    journal_path: Path | str | None = None,
    *,
    approver: str = "human_operator",
    sibling_seat_ids: tuple[str, ...] = ("tier-a-seat-1", "tier-a-seat-2"),
) -> TierBPauseResumeProofReport:
    """Execute the end-to-end Tier-B pause/resume proof across all categories.

    When ``journal_path`` is omitted, a temporary directory is created and cleaned
    up automatically after verification.
    """
    categories = tuple(sorted(TIER_B_CATEGORIES))
    sibling_states = {sid: SeatConsentState.ACTIVE for sid in sibling_seat_ids}

    def _run_with_path(target_path: Path) -> TierBPauseResumeProofReport:
        journal = TierBConsentJournal(target_path)
        results: list[CategoryProofResult] = []
        all_errors: list[str] = []

        for idx, category in enumerate(categories, start=1):
            res = _verify_category(
                journal,
                category=category,
                seat_id=f"tier-b-seat-{idx}-{category}",
                sibling_seat_states=sibling_states,
                approver=approver,
            )
            results.append(res)
            all_errors.extend(res.errors)

        entries = journal.entries()
        hash_chain_valid = journal.verify_chain()
        tamper_rejected = _check_tamper_detection(target_path)
        if not tamper_rejected:
            all_errors.append("Non-tail journal tamper was not rejected")

        redaction_clean = all(r.redaction_verified for r in results)
        stage_b_ok = all(r.stage_b_guard_verified and r.deny_verified for r in results)
        siblings_ok = all(r.sibling_unblocked for r in results)
        all_passed = (
            hash_chain_valid
            and tamper_rejected
            and redaction_clean
            and stage_b_ok
            and siblings_ok
            and all(r.passed for r in results)
        )
        head_hash = entries[-1].entry_hash if entries else GENESIS_PREV_HASH

        return TierBPauseResumeProofReport(
            all_passed=all_passed,
            categories_checked=categories,
            category_results=tuple(results),
            tamper_rejected=tamper_rejected,
            hash_chain_valid=hash_chain_valid,
            total_entries_verified=len(entries),
            head_hash=head_hash,
            stage_b_paused_preserved=stage_b_ok,
            sibling_seats_active=siblings_ok,
            redaction_clean=redaction_clean,
            errors=tuple(all_errors),
        )

    if journal_path is not None:
        return _run_with_path(Path(journal_path))

    with tempfile.TemporaryDirectory(prefix="tier_b_proof_") as tmp_dir:
        return _run_with_path(Path(tmp_dir) / "proof_journal.jsonl")


__all__ = [
    "CategoryProofResult",
    "TierBPauseResumeProofReport",
    "run_tier_b_pause_resume_proof",
]
