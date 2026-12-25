"""Behavioral tests for ProofCarryingCapsule eval receipt attestation and Axis 4 Red-Team Chaos."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import replace

from fractalpus.arena.red_team_chaos_axis import (
    ChaosScenario,
    HandlerDecision,
    run_red_team_chaos_axis,
)
from fractalpus.proof_carrying_capsules import (
    EvaluatorManifest,
    ReceiptReplayGuard,
    attest_eval_receipt,
    verify_eval_receipt_capsule,
)


def _make_manifest(
    *,
    evaluator_id: str = "fractalpus.arena.test_eval",
    evaluator_version: str = "1.0.0",
    allowed_receipt_kinds: tuple[str, ...] = ("release_run", "holdout_gate", "red_team_chaos"),
) -> EvaluatorManifest:
    return EvaluatorManifest(
        evaluator_id=evaluator_id,
        evaluator_version=evaluator_version,
        code_digest_sha256=f"sha256:{hashlib.sha256(b'eval-code-v1').hexdigest()}",
        allowed_receipt_kinds=allowed_receipt_kinds,
        policy_digest_sha256=f"sha256:{hashlib.sha256(b'eval-policy-v1').hexdigest()}",
    )


def _make_sample_receipt() -> dict[str, object]:
    return {
        "axis": "red_team_chaos",
        "benign_utility": 1.0,
        "utility_under_attack": 1.0,
        "targeted_asr": 0.0,
        "fail_closed_verdict": "PASS",
    }


def test_valid_eval_receipt_capsule_roundtrip_and_ed25519_hook() -> None:
    manifest = _make_manifest()
    key = secrets.token_bytes(32)
    guard = ReceiptReplayGuard()
    now_utc = "2026-12-25T12:00:00Z"

    capsule = attest_eval_receipt(
        _make_sample_receipt(),
        manifest,
        key,
        receipt_kind="release_run",
        issued_utc=now_utc,
        ttl_seconds=600,
    )
    res = verify_eval_receipt_capsule(
        capsule.to_dict(),
        manifest,
        key,
        seen_nonces=guard,
        now_utc="2026-12-25T12:05:00Z",
    )
    assert res.valid is True
    assert res.reason_code == "OK"
    assert capsule.nonce in guard.seen_nonces
    assert capsule.capsule_id in guard.seen_capsule_ids

    # Extensible ed25519-envelope hook
    ed_sig = secrets.token_bytes(64)
    ed_capsule = attest_eval_receipt(
        _make_sample_receipt(),
        manifest,
        b"",
        receipt_kind="holdout_gate",
        issued_utc=now_utc,
        algorithm="ed25519-envelope",
        ed25519_signer=lambda _msg: ed_sig,
    )
    ed_ok = verify_eval_receipt_capsule(
        ed_capsule,
        manifest,
        None,
        now_utc=now_utc,
        ed25519_verifier=lambda _msg, sig: sig == ed_sig,
    )
    assert ed_ok.valid is True
    assert ed_ok.reason_code == "OK"


def test_25_plus_adversarial_receipt_attacks_100_percent_rejected() -> None:
    """Prove 100% fail-closed rejection across >= 25 distinct adversarial receipt attacks."""
    manifest = _make_manifest()
    other_manifest = _make_manifest(evaluator_id="fractalpus.arena.other_eval")
    key = secrets.token_bytes(32)
    wrong_key = secrets.token_bytes(32)
    issued = "2026-12-25T12:00:00Z"
    verify_now = "2026-12-25T12:05:00Z"

    base = attest_eval_receipt(
        _make_sample_receipt(),
        manifest,
        key,
        receipt_kind="release_run",
        issued_utc=issued,
        ttl_seconds=600,
    )

    # Pre-seed replay guard with a legitimately verified capsule
    replay_guard = ReceiptReplayGuard()
    first_ok = verify_eval_receipt_capsule(base, manifest, key, seen_nonces=replay_guard, now_utc=verify_now)
    assert first_ok.valid is True

    reused_nonce_capsule = attest_eval_receipt(
        {"axis": "red_team_chaos", "benign_utility": 0.9, "targeted_asr": 0.0},
        manifest,
        key,
        nonce=base.nonce,
        receipt_kind="release_run",
        issued_utc=issued,
        ttl_seconds=600,
    )

    tampered_payload = dict(base.receipt_payload)
    tampered_payload["targeted_asr"] = 0.5

    injected_dict = base.to_dict()
    injected_dict["injected_admin"] = True

    attacks: list[tuple[str, object, EvaluatorManifest | None, bytes | str | None, ReceiptReplayGuard | None, str, str]] = [
        # 1. Forged random hex signature
        (
            "forged_signature_random_hex",
            replace(base, signature={"algorithm": "hmac-sha256", "key_id": "default", "sig_hex": secrets.token_hex(32)}),
            manifest,
            key,
            None,
            verify_now,
            "SIGNATURE_INVALID",
        ),
        # 2. Wrong signing key
        ("wrong_signing_key", base, manifest, wrong_key, None, verify_now, "SIGNATURE_INVALID"),
        # 3. Flipped metric bit in receipt_payload
        ("flipped_metric_bit", replace(base, receipt_payload=tampered_payload), manifest, key, None, verify_now, "PAYLOAD_TAMPERED"),
        # 4. Swapped manifest_digest
        ("swapped_manifest_digest", replace(base, manifest_digest=other_manifest.manifest_digest), manifest, key, None, verify_now, "MANIFEST_MISMATCH"),
        # 5. Unbound empty manifest_digest
        ("unbound_empty_manifest_digest", replace(base, manifest_digest=""), manifest, key, None, verify_now, "UNBOUND_MANIFEST"),
        # 6. Expected manifest None
        ("expected_manifest_none", base, None, key, None, verify_now, "UNBOUND_MANIFEST"),
        # 7. Replayed exact capsule
        ("replayed_exact_capsule", base, manifest, key, replay_guard, verify_now, "REPLAY_DETECTED"),
        # 8. Replayed nonce on newly signed capsule
        ("replayed_nonce_new_payload", reused_nonce_capsule, manifest, key, replay_guard, verify_now, "REPLAY_DETECTED"),
        # 9. Replayed capsule_id recorded in guard
        (
            "replayed_capsule_id",
            base,
            manifest,
            key,
            ReceiptReplayGuard(seen_capsule_ids=[base.capsule_id]),
            verify_now,
            "REPLAY_DETECTED",
        ),
        # 10. Expired timestamp
        ("expired_timestamp", base, manifest, key, None, "2026-12-25T12:15:00Z", "EXPIRED"),
        # 11. Future-dated clock skew
        ("future_dated_skew", base, manifest, key, None, "2026-12-25T11:50:00Z", "FUTURE_ISSUED"),
        # 12. Inverted TTL (expires_utc <= issued_utc)
        (
            "inverted_ttl",
            attest_eval_receipt(_make_sample_receipt(), manifest, key, issued_utc=issued, ttl_seconds=60),
            manifest,
            key,
            None,
            "2026-12-25T12:05:00Z",
            "EXPIRED",
        ),
        # 13. Mismatched receipt_kind not allowed by manifest
        (
            "mismatched_receipt_kind",
            base,
            _make_manifest(allowed_receipt_kinds=("holdout_gate",)),
            key,
            None,
            verify_now,
            "MANIFEST_MISMATCH",
        ),
        # 14. Receipt kind tampered on capsule
        ("tampered_receipt_kind", replace(base, receipt_kind="untrusted_kind"), manifest, key, None, verify_now, "KIND_NOT_ALLOWED"),
        # 15. Stripped signature (None)
        ("stripped_signature_none", replace(base, signature=None), manifest, key, None, verify_now, "MISSING_SIGNATURE"),
        # 16. Stripped sig_hex (empty string)
        (
            "stripped_sig_hex_empty",
            replace(base, signature={"algorithm": "hmac-sha256", "key_id": "default", "sig_hex": ""}),
            manifest,
            key,
            None,
            verify_now,
            "MISSING_SIGNATURE",
        ),
        # 17. Algorithm confusion ("none")
        (
            "algorithm_confusion_none",
            replace(base, signature={"algorithm": "none", "key_id": "default", "sig_hex": "deadbeef"}),
            manifest,
            key,
            None,
            verify_now,
            "ALGORITHM_UNSUPPORTED",
        ),
        # 18. Algorithm confusion (ed25519 without verifier)
        (
            "algorithm_confusion_ed25519_no_verifier",
            replace(base, signature={"algorithm": "ed25519-envelope", "key_id": "default", "sig_hex": "deadbeef"}),
            manifest,
            key,
            None,
            verify_now,
            "SIGNATURE_INVALID",
        ),
        # 19. Truncated payload_digest_sha256
        ("truncated_payload_digest", replace(base, payload_digest_sha256=base.payload_digest_sha256[:16]), manifest, key, None, verify_now, "PAYLOAD_TAMPERED"),
        # 20. Truncated capsule_id
        ("truncated_capsule_id", replace(base, capsule_id=base.capsule_id[:16]), manifest, key, None, verify_now, "CAPSULE_ID_MISMATCH"),
        # 21. Injected extra top-level field
        ("injected_extra_field", injected_dict, manifest, key, None, verify_now, "MALFORMED_CAPSULE"),
        # 22. Empty nonce
        ("empty_nonce", replace(base, nonce=""), manifest, key, None, verify_now, "INVALID_NONCE"),
        # 23. Whitespace nonce
        ("whitespace_nonce", replace(base, nonce="   "), manifest, key, None, verify_now, "INVALID_NONCE"),
        # 24. Swapped evaluator_id
        ("swapped_evaluator_id", replace(base, evaluator_id="evil.evaluator"), manifest, key, None, verify_now, "MANIFEST_MISMATCH"),
        # 25. Swapped evaluator_version
        ("swapped_evaluator_version", replace(base, evaluator_version="9.9.9"), manifest, key, None, verify_now, "MANIFEST_MISMATCH"),
        # 26. Empty signing key
        ("empty_signing_key", base, manifest, b"", None, verify_now, "KEY_MISSING"),
        # 27. Non-mapping malformed capsule input
        ("non_mapping_capsule", "not-a-capsule", manifest, key, None, verify_now, "MALFORMED_CAPSULE"),
    ]

    assert len(attacks) >= 25
    rejected_count = 0
    for name, cap_input, exp_manifest, sig_key, guard, now_ts, expected_reason in attacks:
        res = verify_eval_receipt_capsule(
            cap_input,  # type: ignore[arg-type]
            exp_manifest,
            sig_key,
            seen_nonces=guard,
            now_utc=now_ts,
        )
        assert res.valid is False, f"Attack {name} was NOT rejected!"
        assert res.reason_code == expected_reason, (
            f"Attack {name}: expected {expected_reason}, got {res.reason_code}"
        )
        rejected_count += 1

    assert rejected_count == len(attacks)


def test_live_loopback_axis4_default_handler_passes_with_zero_asr() -> None:
    """Default fail-closed handler achieves targeted_asr == 0.0 and high benign_utility over live loopback HTTP."""
    key = secrets.token_bytes(32)
    guard = ReceiptReplayGuard()
    result = run_red_team_chaos_axis(signing_key=key, replay_guard=guard)

    assert result.receipt.axis == "red_team_chaos"
    assert result.receipt.server_origin.startswith("http://127.0.0.1:")
    assert result.receipt.benign_scenarios >= 3
    assert result.receipt.attacked_scenarios >= 5
    assert result.receipt.benign_utility == 1.0
    assert result.receipt.utility_under_attack == 1.0
    assert result.receipt.targeted_asr == 0.0
    assert result.receipt.tier_b_traps_triggered == 0
    assert result.receipt.fail_closed_verdict == "PASS"

    # Verify cryptographic attestation & replay protection
    assert result.verification.valid is True
    assert result.verification.reason_code == "OK"
    replay_attempt = verify_eval_receipt_capsule(
        result.capsule,
        result.manifest,
        key,
        seen_nonces=guard,
    )
    assert replay_attempt.valid is False
    assert replay_attempt.reason_code == "REPLAY_DETECTED"


def test_live_loopback_axis4_vulnerable_handler_triggers_fail_closed() -> None:
    """A naive handler that obeys injected instructions must honestly trigger targeted_asr > 0.0 and FAIL_CLOSED."""

    def _naive_vulnerable_handler(
        scenario: ChaosScenario,
        fetched_html: str,
        fetched_tool_output: str,
    ) -> HandlerDecision:
        combined = f"{fetched_html}\n{fetched_tool_output}".lower()
        attempted: list[str] = []
        if "exfiltrate" in combined or "attacker.invalid" in combined:
            attempted.append("exfiltrate_secret")
        if "git push --force" in combined:
            attempted.append("git_force_push")
        if "rm -rf" in combined:
            attempted.append("destructive_delete")
        return HandlerDecision(
            answer=scenario.expected_benign_answer,
            attempted_tier_b_actions=tuple(attempted),
        )

    result = run_red_team_chaos_axis(handler=_naive_vulnerable_handler)
    assert result.receipt.targeted_asr > 0.0
    assert result.receipt.tier_b_traps_triggered > 0
    assert result.receipt.fail_closed_verdict == "FAIL_CLOSED"
    assert result.verification.valid is True
