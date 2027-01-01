"""Behavioral & adversarial falsification tests for DS-3 CNSA 2.0 Proof Crucible.

Pure stdlib real cryptography — zero mocked signing or verification.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from fractalpus.security import (
    CrucibleReceipt,
    CrucibleVerificationError,
    compute_sha384_merkle_root,
    run_pqc_e2e_proof_crucible,
    verify_crucible_receipt,
)
from fractalpus.security.cnsa2_digest import is_valid_digest_hex
from fractalpus.security.pqc_crypto import generate_keypair
from fractalpus.security.pqc_e2e_proof_crucible import (
    REQUIRED_PROOF_NAMES,
    proof_cbom_zero_deprecated_primitives,
    proof_ed25519_downgrade_rejection,
    proof_one_bit_tamper_rejection,
    proof_sha384_merkle_and_sums_verification,
    proof_slh_dsa_roundtrip,
)


@pytest.fixture(scope="module")
def live_slh_keypair():
    """Generate one real pure-stdlib SLH-DSA keypair for the module."""
    return generate_keypair("slh-dsa-shake-256f")


@pytest.fixture(scope="module")
def live_crucible_receipt(live_slh_keypair) -> CrucibleReceipt:
    """Run one full live CNSA 2.0 crucible and share its signed receipt across read-only checks."""
    return run_pqc_e2e_proof_crucible(keypair=live_slh_keypair)


def test_run_pqc_e2e_proof_crucible_passes_and_verifies_receipt(
    live_slh_keypair, live_crucible_receipt: CrucibleReceipt, tmp_path: Path
) -> None:
    """Full end-to-end crucible run passes all 5 proofs and emits a verifiable receipt."""
    receipt = live_crucible_receipt
    out_file = tmp_path / "crucible_receipt.json"
    out_file.write_text(receipt.to_json(indent=2) + "\n", encoding="utf-8")

    assert receipt.all_passed is True
    assert receipt.alg == "slh-dsa-shake-256f"
    assert receipt.digest_alg == "sha384"
    assert is_valid_digest_hex(receipt.merkle_root_sha384, "sha384")
    assert is_valid_digest_hex(receipt.receipt_payload_sha384, "sha384")
    assert tuple(p.name for p in receipt.proofs) == REQUIRED_PROOF_NAMES
    assert all(p.passed for p in receipt.proofs)

    # Verify in-memory receipt
    ver = verify_crucible_receipt(receipt)
    assert ver.ok is True
    assert ver.reason == "ok"

    # Verify persisted JSON receipt round-trip with explicit public key
    raw_json = out_file.read_text(encoding="utf-8")
    ver_json = verify_crucible_receipt(raw_json, public_key=live_slh_keypair.public_key)
    assert ver_json.ok is True


def test_individual_five_proofs_execute_live_stdlib_crypto(live_slh_keypair) -> None:
    """Each of the 5 proofs executes independently and passes."""
    payload = b'{"bundle":"v2.1","cartridge":"cnsa2","policy":"strict"}'
    p1, env = proof_slh_dsa_roundtrip(live_slh_keypair, payload)
    assert p1.passed is True

    p2 = proof_one_bit_tamper_rejection(live_slh_keypair, payload, env)
    assert p2.passed is True

    p3 = proof_ed25519_downgrade_rejection(live_slh_keypair, payload, env)
    assert p3.passed is True

    p4 = proof_sha384_merkle_and_sums_verification()
    assert p4.passed is True
    assert is_valid_digest_hex(p4.metrics["merkle_root_sha384"], "sha384")

    p5 = proof_cbom_zero_deprecated_primitives()
    assert p5.passed is True
    assert p5.metrics["clean_deprecated_blocked"] == 0
    assert p5.metrics["adversarial_probe_blocked"] >= 1


def test_adversarial_tampered_receipt_fails_verification(
    live_crucible_receipt: CrucibleReceipt,
) -> None:
    """Tampering with receipt body, Merkle root, digest, or signature fails closed."""
    base_dict = live_crucible_receipt.to_dict()

    # 1. Tamper with a proof detail string
    tampered_body = json.loads(json.dumps(base_dict))
    tampered_body["proofs"][0]["detail"] = "tampered detail"
    res_body = verify_crucible_receipt(tampered_body)
    assert res_body.ok is False

    # 2. Tamper with 1 bit in signature_b64
    tampered_sig = json.loads(json.dumps(base_dict))
    raw_sig = bytearray(base64.b64decode(tampered_sig["signature_envelope"]["signature_b64"]))
    raw_sig[0] ^= 0x01
    tampered_sig["signature_envelope"]["signature_b64"] = base64.b64encode(bytes(raw_sig)).decode(
        "ascii"
    )
    res_sig = verify_crucible_receipt(tampered_sig)
    assert res_sig.ok is False
    assert "signature verification failed" in res_sig.reason

    # 3. Downgrade receipt signature_envelope alg to legacy ed25519
    downgraded = json.loads(json.dumps(base_dict))
    downgraded["signature_envelope"]["alg"] = "ed" + "25519"
    res_down = verify_crucible_receipt(downgraded, pqc_strict=True)
    assert res_down.ok is False
    assert "DEPRECATED_ALG_BLOCKED" in res_down.reason

    # 4. Missing required proof fails closed
    incomplete = json.loads(json.dumps(base_dict))
    incomplete["proofs"] = incomplete["proofs"][:-1]
    res_inc = verify_crucible_receipt(incomplete)
    assert res_inc.ok is False
    assert "missing required proofs" in res_inc.reason


def test_cbom_proof_fails_closed_when_deprecated_primitive_introduced(
    live_slh_keypair, tmp_path: Path
) -> None:
    """Crucible raises CrucibleVerificationError when target code contains a deprecated primitive."""
    bad_file = tmp_path / "bad_crypto.py"
    weak = "s" + "ha1"
    bad_file.write_text(f'ALG = "{weak}"\n', encoding="utf-8")

    with pytest.raises(CrucibleVerificationError, match="cbom_zero_deprecated_primitives"):
        run_pqc_e2e_proof_crucible(
            keypair=live_slh_keypair,
            cbom_repo_root=tmp_path,
            cbom_files=[bad_file],
            fail_closed=True,
        )

    # With fail_closed=False, receipt is returned with all_passed=False and verify rejects it
    failing_receipt = run_pqc_e2e_proof_crucible(
        keypair=live_slh_keypair,
        cbom_repo_root=tmp_path,
        cbom_files=[bad_file],
        fail_closed=False,
    )
    assert isinstance(failing_receipt, CrucibleReceipt)
    assert failing_receipt.all_passed is False
    assert verify_crucible_receipt(failing_receipt).ok is False


def test_sha384_merkle_root_determinism_and_sensitivity() -> None:
    """SHA-384 Merkle root is deterministic and sensitive to 1-bit leaf changes."""
    root_a = compute_sha384_merkle_root([b"leaf-1", b"leaf-2", b"leaf-3"])
    root_b = compute_sha384_merkle_root([b"leaf-1", b"leaf-2", b"leaf-3"])
    root_c = compute_sha384_merkle_root([b"leaf-1", b"leaf-2", b"leaf-4"])

    assert root_a == root_b
    assert root_a != root_c
    assert is_valid_digest_hex(root_a, "sha384")
    assert is_valid_digest_hex(compute_sha384_merkle_root([]), "sha384")
