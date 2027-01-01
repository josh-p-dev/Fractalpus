"""Tests for FQ-3 (#9004) shadow verification orchestrator."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.depot.cross_org_discovery_sync import promote_synced_pack
from fractalpus.depot.shadow_verify_orchestrator import (
    PROMOTION_BLOCKED,
    STATE_ACTIVE,
    STATE_CANDIDATE,
    STATE_SHADOW_VERIFIED,
    PromotionBlockedError,
    PromotionCandidate,
    PromotionReceipt,
    ShadowRunResult,
    compute_sha384,
    promote_pack,
    validate_transition,
)
from fractalpus.security.pqc_crypto import generate_keypair, sign_envelope


def _make_keypair(seed_byte: int = 0x11):
    seed = bytes([seed_byte]) * 32
    return generate_keypair(
        sk_seed=seed,
        sk_prf=bytes([seed_byte ^ 0x22]) * 32,
        pk_seed=bytes([seed_byte ^ 0x33]) * 32,
    )


def _make_signed_candidate(
    pack_id: str = "demo-pack",
    payload: bytes = b"smartscript-pack-v1",
    *,
    keypair=None,
    expected_sha384: str | None = None,
    signature_envelope=None,
    public_key: bytes | None = None,
) -> PromotionCandidate:
    kp = keypair or _make_keypair()
    env = (
        sign_envelope(payload, kp, deterministic=True)
        if signature_envelope is None
        else signature_envelope
    )
    return PromotionCandidate(
        pack_id=pack_id,
        payload=payload,
        expected_sha384=compute_sha384(payload) if expected_sha384 is None else expected_sha384,
        signature_envelope=env,
        public_key=kp.public_key if public_key is None else public_key,
    )


def test_valid_signed_pack_promotes_cleanly() -> None:
    candidate = _make_signed_candidate()
    receipt = promote_pack(
        candidate,
        runner=lambda c: ShadowRunResult(ok=True, summary="passed", mode="runner"),
    )

    assert isinstance(receipt, PromotionReceipt)
    assert receipt.ok is True
    assert receipt.reason == "ok"
    assert receipt.integrity_ok is True
    assert receipt.initial_state == STATE_CANDIDATE
    assert receipt.final_state == STATE_ACTIVE
    assert receipt.transitions == (
        f"{STATE_CANDIDATE}->{STATE_SHADOW_VERIFIED}",
        f"{STATE_SHADOW_VERIFIED}->{STATE_ACTIVE}",
    )
    assert receipt.sha384 == compute_sha384(candidate.payload)
    assert receipt.shadow_result is not None
    assert receipt.shadow_result.ok is True


def test_tampered_payload_mismatched_sha384_fails_closed() -> None:
    kp = _make_keypair(0x21)
    original = b"original-pack-bytes"
    env = sign_envelope(original, kp, deterministic=True)
    tampered = PromotionCandidate(
        pack_id="tampered-pack",
        payload=b"tampered-pack-bytes",
        expected_sha384=compute_sha384(original),
        signature_envelope=env,
        public_key=kp.public_key,
    )

    receipt = promote_pack(tampered)

    assert receipt.ok is False
    assert receipt.integrity_ok is False
    assert receipt.final_state == STATE_CANDIDATE
    assert receipt.reason == "SHA384_MISMATCH"
    assert receipt.transitions == ()


def test_missing_and_invalid_pqc_signature_fail_closed() -> None:
    kp = _make_keypair(0x31)
    other_kp = _make_keypair(0x41)
    payload = b"signed-pack-bytes"
    sha = compute_sha384(payload)

    missing_sig = PromotionCandidate(
        pack_id="missing-sig",
        payload=payload,
        expected_sha384=sha,
        signature_envelope=None,
        public_key=kp.public_key,
    )
    missing_receipt = promote_pack(missing_sig)
    assert missing_receipt.ok is False
    assert missing_receipt.integrity_ok is False
    assert missing_receipt.final_state == STATE_CANDIDATE
    assert missing_receipt.reason == "MISSING_SIGNATURE"

    wrong_key = PromotionCandidate(
        pack_id="wrong-key",
        payload=payload,
        expected_sha384=sha,
        signature_envelope=sign_envelope(payload, kp, deterministic=True),
        public_key=other_kp.public_key,
    )
    invalid_receipt = promote_pack(wrong_key)
    assert invalid_receipt.ok is False
    assert invalid_receipt.integrity_ok is False
    assert invalid_receipt.final_state == STATE_CANDIDATE
    assert invalid_receipt.reason == "SIGNATURE_INVALID"


def test_failing_shadow_run_and_runner_exception_fail_closed() -> None:
    candidate = _make_signed_candidate(pack_id="shadow-fail", keypair=_make_keypair(0x51))

    fail_receipt = promote_pack(
        candidate,
        runner=lambda c: ShadowRunResult(ok=False, summary="exit_code=1", detail="sandbox failed"),
    )
    assert fail_receipt.ok is False
    assert fail_receipt.integrity_ok is True
    assert fail_receipt.reason == PROMOTION_BLOCKED
    assert fail_receipt.final_state == STATE_CANDIDATE
    assert fail_receipt.transitions == ()

    def _boom(_candidate: PromotionCandidate) -> ShadowRunResult:
        raise RuntimeError("runner crashed")

    exc_receipt = promote_pack(candidate, runner=_boom)
    assert exc_receipt.ok is False
    assert exc_receipt.integrity_ok is True
    assert exc_receipt.reason == PROMOTION_BLOCKED
    assert exc_receipt.final_state == STATE_CANDIDATE
    assert exc_receipt.shadow_result is not None
    assert exc_receipt.shadow_result.ok is False
    assert "RuntimeError" in exc_receipt.shadow_result.detail


def test_direct_candidate_to_active_bypass_is_blocked() -> None:
    with pytest.raises(PromotionBlockedError) as exc_info:
        validate_transition(STATE_CANDIDATE, STATE_ACTIVE)
    assert exc_info.value.reason == PROMOTION_BLOCKED

    candidate = _make_signed_candidate(pack_id="bypass-pack", keypair=_make_keypair(0x61))
    receipt = promote_pack(candidate, skip_shadow=True)
    assert receipt.ok is False
    assert receipt.reason == PROMOTION_BLOCKED
    assert receipt.final_state == STATE_CANDIDATE
    assert receipt.transitions == ()


def test_atomic_receipt_written_with_expected_fields(tmp_path: Path) -> None:
    candidate = _make_signed_candidate(pack_id="receipt-pack", keypair=_make_keypair(0x71))
    receipt_path = tmp_path / "promotion_receipt.json"

    receipt = promote_pack(candidate, receipt_path=receipt_path)

    assert receipt.ok is True
    assert receipt_path.is_file()
    raw_text = receipt_path.read_text(encoding="utf-8")
    data = json.loads(raw_text)

    assert data["pack_id"] == "receipt-pack"
    assert data["ok"] is True
    assert data["initial_state"] == STATE_CANDIDATE
    assert data["final_state"] == STATE_ACTIVE
    assert data["sha384"] == compute_sha384(candidate.payload)
    assert data["transitions"] == [
        f"{STATE_CANDIDATE}->{STATE_SHADOW_VERIFIED}",
        f"{STATE_SHADOW_VERIFIED}->{STATE_ACTIVE}",
    ]
    recorded_at = data["recorded_at"]
    assert isinstance(recorded_at, str)
    assert recorded_at.endswith(("+00:00", "Z"))
    assert "secret_key" not in raw_text


def test_promote_synced_pack_integration(tmp_path: Path) -> None:
    candidate = _make_signed_candidate(pack_id="synced-pack", keypair=_make_keypair(0x81))
    receipt_path = tmp_path / "synced_receipt.json"

    receipt = promote_synced_pack(candidate, receipt_path=receipt_path)

    assert receipt.ok is True
    assert receipt.final_state == STATE_ACTIVE
    assert receipt.integrity_ok is True
    assert receipt_path.is_file()
