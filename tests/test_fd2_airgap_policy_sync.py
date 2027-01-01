"""Behavioral and adversarial falsification tests for FD-2 #8915: Air-Gap PQC Policy & KRL Sync."""

from __future__ import annotations

import json
import socket
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.depot.airgap_policy_sync import (
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_KRL_ROLLBACK_BLOCKED,
    ERR_SIGNATURE_INVALID,
    AirGapPolicyBundle,
    build_airgap_policy_bundle,
    load_airgap_sync_state,
    load_synced_krl_snapshot_dict,
    sync_airgap_policy_bundle,
    verify_airgap_policy_bundle,
)
from fractalpus.depot.trust_chain_krl import TrustChainPolicy, check_trust_chain_and_krl
from fractalpus.security.pqc_crypto import KeyPair, generate_keypair

_UTF8_BOM = b"\xef\xbb\xbf"
_FIXED_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
_GENERATED_AT = "2026-06-01T11:00:00Z"
_EXPIRES_AT = "2026-06-30T11:00:00Z"


@pytest.fixture(scope="module")
def org_keypair() -> KeyPair:
    """Deterministic SLH-DSA-SHAKE-256f keypair (n=32 bytes per seed)."""
    return generate_keypair(
        "slh-dsa-shake-256f",
        sk_seed=bytes(range(32)),
        sk_prf=bytes(range(32, 64)),
        pk_seed=bytes(range(64, 96)),
    )


def test_valid_pqc_bundle_syncs_offline_and_revokes_in_trust_chain_krl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    org_keypair: KeyPair,
) -> None:
    def _no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network call forbidden")

    monkeypatch.setattr(socket, "socket", _no_network)

    bundle = build_airgap_policy_bundle(
        org_id="org-alpha",
        epoch=1,
        krl={"revoked_key_ids": ["revoked-key-1"], "key_epochs": {}},
        policy={"mode": "strict"},
        keypair=org_keypair,
        bundle_id="bundle-alpha-1",
        generated_at=_GENERATED_AT,
        expires_at=_EXPIRES_AT,
        deterministic=True,
    )
    assert isinstance(bundle, AirGapPolicyBundle)

    verified, verify_res = verify_airgap_policy_bundle(
        bundle.to_json(),
        org_keypair.public_key,
        pqc_strict=True,
        now=_FIXED_NOW,
    )
    assert verify_res.ok is True
    assert verified is not None

    state_path = tmp_path / "airgap_state.json"
    res = sync_airgap_policy_bundle(
        bundle.to_json(),
        org_keypair.public_key,
        state_path=state_path,
        pqc_strict=True,
        now=_FIXED_NOW,
    )
    assert res.ok is True
    assert state_path.is_file()
    raw_state = state_path.read_bytes()
    assert not raw_state.startswith(_UTF8_BOM)

    synced_krl = load_synced_krl_snapshot_dict(state_path)
    assert "revoked-key-1" in synced_krl["revoked_key_ids"]

    revoked_res = check_trust_chain_and_krl(
        key_id="revoked-key-1",
        airgap_state_path=state_path,
        now=_FIXED_NOW,
    )
    assert revoked_res.ok is False
    assert revoked_res.reason == "revoked_key_id"

    active_res = check_trust_chain_and_krl(
        key_id="active-key-1",
        policy=TrustChainPolicy(airgap_state_path=state_path),
        now=_FIXED_NOW,
    )
    assert active_res.ok is True

    override_res = check_trust_chain_and_krl(
        key_id="revoked-key-1",
        krl={"revoked_key_ids": []},
        airgap_state_path=state_path,
        now=_FIXED_NOW,
    )
    assert override_res.ok is False
    assert override_res.reason == "revoked_key_id"


def test_stale_lower_and_equal_epoch_krl_replay_blocked(
    tmp_path: Path,
    org_keypair: KeyPair,
) -> None:
    state_path = tmp_path / "airgap_state.json"

    bundle_v5 = build_airgap_policy_bundle(
        org_id="org-alpha",
        epoch=5,
        krl={"revoked_key_ids": ["k-v5"], "key_epochs": {}},
        policy={"mode": "strict"},
        keypair=org_keypair,
        bundle_id="bundle-v5",
        generated_at=_GENERATED_AT,
        expires_at=_EXPIRES_AT,
        deterministic=True,
    )
    res_v5 = sync_airgap_policy_bundle(
        bundle_v5,
        org_keypair.public_key,
        state_path=state_path,
        now=_FIXED_NOW,
    )
    assert res_v5.ok is True

    bundle_v4 = build_airgap_policy_bundle(
        org_id="org-alpha",
        epoch=4,
        krl={"revoked_key_ids": [], "key_epochs": {}},
        policy={"mode": "strict"},
        keypair=org_keypair,
        bundle_id="bundle-v4",
        generated_at=_GENERATED_AT,
        expires_at=_EXPIRES_AT,
        deterministic=True,
    )
    res_v4 = sync_airgap_policy_bundle(
        bundle_v4,
        org_keypair.public_key,
        state_path=state_path,
        now=_FIXED_NOW,
    )
    assert res_v4.ok is False
    assert res_v4.error_code == ERR_KRL_ROLLBACK_BLOCKED

    bundle_v5_replay = build_airgap_policy_bundle(
        org_id="org-alpha",
        epoch=5,
        krl={"revoked_key_ids": [], "key_epochs": {}},
        policy={"mode": "strict"},
        keypair=org_keypair,
        bundle_id="bundle-v5-replay",
        generated_at=_GENERATED_AT,
        expires_at=_EXPIRES_AT,
        deterministic=True,
    )
    res_v5_replay = sync_airgap_policy_bundle(
        bundle_v5_replay,
        org_keypair.public_key,
        state_path=state_path,
        now=_FIXED_NOW,
    )
    assert res_v5_replay.ok is False
    assert res_v5_replay.error_code == ERR_KRL_ROLLBACK_BLOCKED

    state = load_airgap_sync_state(state_path)
    assert state.max_epoch == 5
    assert "k-v5" in state.revoked_key_ids


def test_one_byte_tampered_bundle_fails_closed(
    tmp_path: Path,
    org_keypair: KeyPair,
) -> None:
    bundle = build_airgap_policy_bundle(
        org_id="org-alpha",
        epoch=1,
        krl={"revoked_key_ids": ["revoked-key-1"], "key_epochs": {}},
        policy={"mode": "strict"},
        keypair=org_keypair,
        bundle_id="bundle-tamper",
        generated_at=_GENERATED_AT,
        expires_at=_EXPIRES_AT,
        deterministic=True,
    )
    raw = bytearray(bundle.to_json().encode("utf-8"))
    target_idx = raw.index(b"strict")
    raw[target_idx] = ord("S")  # single-byte flip inside valid JSON policy value
    tampered_bytes = bytes(raw)

    # Confirm the tampered payload is still syntactically valid JSON
    parsed = json.loads(tampered_bytes.decode("utf-8"))
    assert parsed["policy"]["mode"] == "Strict"

    state_path = tmp_path / "airgap_state.json"
    res = sync_airgap_policy_bundle(
        tampered_bytes,
        org_keypair.public_key,
        state_path=state_path,
        now=_FIXED_NOW,
    )
    assert res.ok is False
    assert res.error_code == ERR_SIGNATURE_INVALID
    assert not state_path.exists()


def test_legacy_ed25519_bundle_blocked_under_pqc_strict(
    tmp_path: Path,
    org_keypair: KeyPair,
) -> None:
    bundle = build_airgap_policy_bundle(
        org_id="org-alpha",
        epoch=1,
        krl={"revoked_key_ids": [], "key_epochs": {}},
        policy={"mode": "strict"},
        keypair=org_keypair,
        bundle_id="bundle-legacy",
        generated_at=_GENERATED_AT,
        expires_at=_EXPIRES_AT,
        deterministic=True,
    )
    data = bundle.to_dict()
    env = dict(data["signature_envelope"])
    env["alg"] = "ed25519"
    data["signature_envelope"] = env

    verified, verify_res = verify_airgap_policy_bundle(
        data,
        org_keypair.public_key,
        pqc_strict=True,
        now=_FIXED_NOW,
    )
    assert verified is None
    assert verify_res.ok is False
    assert verify_res.error_code == ERR_DEPRECATED_ALG_BLOCKED

    state_path = tmp_path / "airgap_state.json"
    sync_res = sync_airgap_policy_bundle(
        data,
        org_keypair.public_key,
        state_path=state_path,
        pqc_strict=True,
        now=_FIXED_NOW,
    )
    assert sync_res.ok is False
    assert sync_res.error_code == ERR_DEPRECATED_ALG_BLOCKED
    assert not state_path.exists()


def test_multi_org_epochs_independent_and_revocations_unioned(
    tmp_path: Path,
    org_keypair: KeyPair,
) -> None:
    state_path = tmp_path / "airgap_state.json"

    bundle_a = build_airgap_policy_bundle(
        org_id="org-a",
        epoch=2,
        krl={"revoked_key_ids": ["rev-a"], "key_epochs": {}},
        policy={"org": "a"},
        keypair=org_keypair,
        bundle_id="bundle-a-2",
        generated_at=_GENERATED_AT,
        expires_at=_EXPIRES_AT,
        deterministic=True,
    )
    bundle_b = build_airgap_policy_bundle(
        org_id="org-b",
        epoch=1,
        krl={"revoked_key_ids": ["rev-b"], "key_epochs": {}},
        policy={"org": "b"},
        keypair=org_keypair,
        bundle_id="bundle-b-1",
        generated_at=_GENERATED_AT,
        expires_at=_EXPIRES_AT,
        deterministic=True,
    )

    res_a = sync_airgap_policy_bundle(
        bundle_a,
        org_keypair.public_key,
        state_path=state_path,
        now=_FIXED_NOW,
    )
    res_b = sync_airgap_policy_bundle(
        bundle_b,
        org_keypair.public_key,
        state_path=state_path,
        now=_FIXED_NOW,
    )
    assert res_a.ok is True
    assert res_b.ok is True

    state = load_airgap_sync_state(state_path)
    assert state.last_epoch_by_org == {"org-a": 2, "org-b": 1}
    assert "rev-a" in state.revoked_key_ids
    assert "rev-b" in state.revoked_key_ids

    for revoked_key in ("rev-a", "rev-b"):
        check_res = check_trust_chain_and_krl(
            key_id=revoked_key,
            airgap_state_path=state_path,
            now=_FIXED_NOW,
        )
        assert check_res.ok is False
        assert check_res.reason == "revoked_key_id"


def test_corrupt_airgap_state_file_fails_closed_in_trust_chain_krl(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "airgap_state.json"
    state_path.write_text("{corrupt", encoding="utf-8")

    res = check_trust_chain_and_krl(
        key_id="any",
        airgap_state_path=state_path,
    )
    assert res.ok is False
    assert res.reason == "krl_invalid"
