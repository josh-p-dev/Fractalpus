"""Tests for DP-2 #8581: Crypto-Agile smartscript.v2.1 Trust-Chain Policy & Fail-Closed KRL Gate."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.depot.depot_verifier import verify_pack
from fractalpus.depot.trust_chain_krl import (
    TRUST_CHAIN_SCHEMA_VERSION,
    TrustChainPolicy,
    check_trust_chain_and_krl,
    parse_krl_snapshot,
    verify_krl_snapshot,
)


def _sign_krl(payload: dict[str, object], secret: str, signer: str = "krl-root") -> dict[str, object]:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return {
        **payload,
        "signer": signer,
        "signature_alg": "hmac-sha256",
        "signature": sig,
    }


def _pack_bytes(data: dict[str, object]) -> tuple[bytes, str]:
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return raw, hashlib.sha256(raw).hexdigest()


def test_revoked_key_id_fails_closed_in_verify_pack() -> None:
    payload = {"name": "demo-pack", "version": "1.0.0", "signer": "key-revoked-1"}
    raw, digest = _pack_bytes(payload)
    krl = {
        "schema_version": TRUST_CHAIN_SCHEMA_VERSION,
        "generated_at": "2026-01-01T00:00:00Z",
        "revoked_key_ids": ["key-revoked-1"],
        "key_epochs": {},
    }
    res = verify_pack(raw, expected_sha256=digest, pack_id="demo-pack", krl=krl)
    assert not res.ok
    assert res.verdict == "BLOCK"
    assert res.reason == "revoked_key_id"


def test_require_hybrid_pqc_rejects_ed25519_only_and_accepts_hybrid() -> None:
    policy = TrustChainPolicy(allow_ed25519=True, require_hybrid_pqc=True)

    ed_only = {"name": "ed-only", "signer": "k1", "signature_alg": "ed25519"}
    raw_ed, digest_ed = _pack_bytes(ed_only)
    res_ed = verify_pack(raw_ed, expected_sha256=digest_ed, pack_id="ed-only", trust_policy=policy)
    assert not res_ed.ok
    assert res_ed.reason == "hybrid_pqc_required"

    hybrid = {
        "name": "hybrid-pack",
        "signer": "k1",
        "signature_alg": "ed25519",
        "pqc_algorithm": "slh-dsa-sha2-128s",
        "pqc_signature": "deadbeef" * 16,
    }
    raw_hy, digest_hy = _pack_bytes(hybrid)
    res_hy = verify_pack(raw_hy, expected_sha256=digest_hy, pack_id="hybrid-pack", trust_policy=policy)
    assert res_hy.ok
    assert res_hy.reason == "ok"


def test_allow_ed25519_false_rejects_ed25519() -> None:
    policy = TrustChainPolicy(allow_ed25519=False)
    res = check_trust_chain_and_krl(
        {"signer": "k1", "signature_alg": "ed25519"},
        policy=policy,
    )
    assert not res.ok
    assert res.reason == "ed25519_disallowed"


def test_key_epoch_expired_and_not_yet_valid() -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    krl = {
        "schema_version": TRUST_CHAIN_SCHEMA_VERSION,
        "revoked_key_ids": [],
        "key_epochs": {
            "expired-key": {"not_before": "2025-01-01T00:00:00Z", "not_after": "2026-01-01T00:00:00Z"},
            "future-key": {"not_before": "2027-01-01T00:00:00Z", "not_after": "2028-01-01T00:00:00Z"},
            "active-key": {"not_before": "2026-01-01T00:00:00Z", "not_after": "2027-01-01T00:00:00Z"},
        },
    }
    res_exp = check_trust_chain_and_krl(key_id="expired-key", krl=krl, now=now)
    assert not res_exp.ok
    assert res_exp.reason == "key_epoch_expired"

    res_fut = check_trust_chain_and_krl(key_id="future-key", krl=krl, now=now)
    assert not res_fut.ok
    assert res_fut.reason == "key_epoch_not_yet_valid"

    res_ok = check_trust_chain_and_krl(key_id="active-key", krl=krl, now=now)
    assert res_ok.ok
    assert res_ok.reason == "ok"


def test_corrupt_and_tampered_krl_fail_closed() -> None:
    res_corrupt = check_trust_chain_and_krl(key_id="k1", krl="{not-valid-json")
    assert not res_corrupt.ok
    assert res_corrupt.reason == "krl_invalid"

    secret = "offline-root-secret"
    signed = _sign_krl(
        {"schema_version": TRUST_CHAIN_SCHEMA_VERSION, "revoked_key_ids": []},
        secret=secret,
    )
    tampered = {**signed, "revoked_key_ids": ["other-key"]}
    policy = TrustChainPolicy(krl_secret=secret, require_signed_krl=True)
    res_tampered = check_trust_chain_and_krl(key_id="k1", krl=tampered, policy=policy)
    assert not res_tampered.ok
    assert res_tampered.reason == "krl_signature_invalid"

    expired_krl = {
        "schema_version": TRUST_CHAIN_SCHEMA_VERSION,
        "expires_at": "2020-01-01T00:00:00Z",
        "revoked_key_ids": [],
    }
    res_exp = check_trust_chain_and_krl(
        key_id="k1",
        krl=expired_krl,
        now=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    assert not res_exp.ok
    assert res_exp.reason == "krl_expired"


def test_offline_krl_snapshot_file_and_atomic_receipt(tmp_path: Path) -> None:
    secret = "airgapped-krl-key"
    krl_data = _sign_krl(
        {
            "schema_version": TRUST_CHAIN_SCHEMA_VERSION,
            "generated_at": "2026-01-01T00:00:00Z",
            "expires_at": "2028-01-01T00:00:00Z",
            "revoked_key_ids": ["revoked-offline"],
            "key_epochs": {},
        },
        secret=secret,
        signer="airgap-root",
    )
    krl_file = tmp_path / "cached_krl.json"
    krl_file.write_text(json.dumps(krl_data), encoding="utf-8")

    snap = parse_krl_snapshot(krl_file)
    ok, reason = verify_krl_snapshot(
        snap,
        trusted_keys={"airgap-root": secret},
        now=datetime(2026, 6, 1, tzinfo=timezone.utc),
        require_signature=True,
    )
    assert ok
    assert reason == "ok"

    receipt_file = tmp_path / "receipts" / "krl_receipt.json"
    policy = TrustChainPolicy(
        krl_trusted_keys={"airgap-root": secret},
        require_signed_krl=True,
        receipt_path=receipt_file,
    )
    res = check_trust_chain_and_krl(
        key_id="good-offline-key",
        krl=krl_file,
        policy=policy,
        now=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )
    assert res.ok
    assert receipt_file.is_file()
    saved = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert saved["reason"] == "ok"
    assert saved["krl_sha256"] == snap.sha256
