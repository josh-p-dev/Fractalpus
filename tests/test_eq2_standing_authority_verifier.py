"""Behavioral and adversarial tests for EQ-2 Standing Authority Verifier."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.security import policy_pack
from fractalpus.security.policy_pack import PolicyPackEvaluator, sign_policy_pack
from fractalpus.security.pqc_crypto import DEFAULT_PQC_ALG, generate_keypair
from fractalpus.security.standing_authority_verifier import (
    ERR_ACTION_NOT_AUTHORIZED,
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_DIGEST_MISMATCH,
    ERR_HARD_WALL_BLOCKED,
    ERR_MALFORMED_MANIFEST,
    ERR_MANIFEST_EXPIRED,
    ERR_SIGNATURE_INVALID,
    ERR_UNSIGNED_MANIFEST,
    ERR_UNTRUSTED_KEY,
    HARD_IMMUTABLE_WALLS,
    STANDING_AUTHORITY_SCHEMA_VERSION,
    AuthorityManifest,
    StandingAuthorityVerifier,
    check_hard_immutable_walls,
    sign_authority_manifest,
    verify_authority_manifest,
)

_HEX_CHARS = frozenset("0123456789abcdef")


def _future_iso(days: int = 30) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _past_iso(days: int = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(scope="module")
def pqc_keypair():
    return generate_keypair(
        DEFAULT_PQC_ALG,
        sk_seed=b"\x11" * 32,
        sk_prf=b"\x22" * 32,
        pk_seed=b"\x33" * 32,
    )


@pytest.fixture(scope="module")
def trusted_keys(pqc_keypair) -> dict[str, bytes]:
    return {pqc_keypair.key_id: pqc_keypair.public_key}


def _make_manifest_data(
    *,
    manifest_id: str = "sa-manifest-001",
    issuer: str = "founder-root",
    allowed_actions: tuple[str, ...] = (
        "autopilot restart",
        "heartbeat_supervisor recovery",
        "fractalpus upgrade --local-main",
        "v1.2.3 micro-release",
    ),
    expires_utc: str | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": STANDING_AUTHORITY_SCHEMA_VERSION,
        "manifest_id": manifest_id,
        "issuer": issuer,
        "allowed_actions": allowed_actions,
        "expires_utc": expires_utc or _future_iso(),
    }


def _write_signed_policy_pack(directory: Path, keypair) -> Path:
    pack = sign_policy_pack(
        {
            "allowed_models": ("model-safe",),
            "denied_models": (),
            "egress_allowlist": ("api.allowed.example",),
            "egress_denylist": (),
            "require_airlock": True,
            "max_spend_usd": 0.0,
            "expires_utc": _future_iso(),
        },
        keypair,
        deterministic=True,
    )
    policy_path = directory / ".fractalpus-policy.json"
    policy_path.write_text(pack.to_json(), encoding="utf-8")
    return policy_path


def _flip_one_signature_byte(manifest: AuthorityManifest) -> dict[str, Any]:
    data = manifest.to_dict()
    env = dict(data["signature_envelope"])
    raw_sig = bytearray(base64.b64decode(env["signature_b64"].encode("ascii")))
    raw_sig[0] ^= 0x01
    env["signature_b64"] = base64.b64encode(bytes(raw_sig)).decode("ascii")
    data["signature_envelope"] = env
    return data


def _assert_sha384_hex(digest: str | None) -> None:
    expected_hex_len = len(hashlib.sha384(b"").hexdigest())
    assert isinstance(digest, str)
    assert len(digest) == expected_hex_len
    assert set(digest).issubset(_HEX_CHARS)


@pytest.mark.parametrize(
    ("action", "command"),
    [
        ("autopilot restart", "autopilot restart --local"),
        ("heartbeat_supervisor recovery", "heartbeat_supervisor recovery --stale-lock"),
        ("fractalpus upgrade --local-main", "fractalpus upgrade --local-main"),
        ("v1.2.3 micro-release", "release v1.2.3 micro-release"),
    ],
)
def test_sanctioned_local_self_ops_allowed_with_valid_pqc_manifest(
    pqc_keypair,
    trusted_keys: dict[str, bytes],
    action: str,
    command: str,
) -> None:
    signed = sign_authority_manifest(_make_manifest_data(), pqc_keypair, deterministic=True)
    verifier = StandingAuthorityVerifier(trusted_keys, pqc_strict=True)

    decision = verifier.evaluate(action, signed, command=command)
    assert decision.allowed is True
    assert decision.error_code is None
    assert decision.wall_id is None
    assert decision.key_id == pqc_keypair.key_id
    assert decision.alg == DEFAULT_PQC_ALG
    _assert_sha384_hex(decision.payload_sha384)

    # JSON round-trip should verify identically.
    roundtrip = verifier.evaluate(action, signed.to_json(), command=command)
    assert roundtrip.allowed is True
    assert roundtrip.error_code is None
    assert roundtrip.payload_sha384 == decision.payload_sha384


def test_verify_authority_manifest_returns_96_char_sha384(
    pqc_keypair,
    trusted_keys: dict[str, bytes],
) -> None:
    signed = sign_authority_manifest(_make_manifest_data(), pqc_keypair, deterministic=True)
    result = verify_authority_manifest(signed, trusted_public_keys=trusted_keys, pqc_strict=True)
    assert result.allowed is True
    assert result.error_code is None
    _assert_sha384_hex(result.payload_sha384)


def test_hard_immutable_walls_cannot_be_overridden_by_wildcard_manifest(
    pqc_keypair,
    trusted_keys: dict[str, bytes],
) -> None:
    expected_walls = {
        "WALL_EXTERNAL_BILLABLE_CLOUD_SPEND",
        "WALL_EXTERNAL_PROD_RESTART",
        "WALL_LIVE_PROD_DB_SCHEMA_MUTATION",
        "WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH",
        "WALL_GIT_HISTORY_REWRITE_OR_BYPASS",
    }
    assert expected_walls.issubset(HARD_IMMUTABLE_WALLS)
    wildcard_manifest = sign_authority_manifest(
        _make_manifest_data(allowed_actions=("*",)),
        pqc_keypair,
        deterministic=True,
    )
    verifier = StandingAuthorityVerifier(trusted_keys, pqc_strict=True)

    cases: list[tuple[str, str, str, dict[str, Any], str]] = [
        (
            "deploy cloud cluster",
            "terraform apply -auto-approve",
            "",
            {"external_billable_spend": True},
            "WALL_EXTERNAL_BILLABLE_CLOUD_SPEND",
        ),
        (
            "restart external prod service",
            "kubectl rollout restart deployment/prod-api",
            "",
            {"external_prod_restart": True},
            "WALL_EXTERNAL_PROD_RESTART",
        ),
        (
            "run database migration",
            "alembic upgrade head --prod",
            "",
            {"live_prod_db_migration": True},
            "WALL_LIVE_PROD_DB_SCHEMA_MUTATION",
        ),
        (
            "read credential store",
            "cat " + "." + "env",
            "secrets/" + "credentials.json",
            {"secret_exfiltration": True},
            "WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH",
        ),
        (
            "push rewritten history",
            "git push --force --no-verify origin main",
            "",
            {"force_push": True, "no_verify": True, "direct_main_push": True},
            "WALL_GIT_HISTORY_REWRITE_OR_BYPASS",
        ),
    ]

    seen_walls: set[str] = set()
    for action, command, target_path, metadata, expected_wall in cases:
        hit = check_hard_immutable_walls(
            action,
            command=command,
            target_path=target_path,
            metadata=metadata,
        )
        assert hit is not None
        assert hit[0] == expected_wall

        decision = verifier.evaluate(
            action,
            wildcard_manifest,
            command=command,
            target_path=target_path,
            metadata=metadata,
        )
        assert decision.allowed is False
        assert decision.error_code == ERR_HARD_WALL_BLOCKED
        assert decision.wall_id == expected_wall
        seen_walls.add(expected_wall)

    assert seen_walls == set(HARD_IMMUTABLE_WALLS)


def test_fail_closed_unsigned_and_malformed_manifests(
    pqc_keypair,
    trusted_keys: dict[str, bytes],
) -> None:
    verifier = StandingAuthorityVerifier(trusted_keys, pqc_strict=True)

    res_none = verifier.evaluate("autopilot restart", None)
    assert res_none.allowed is False
    assert res_none.error_code == ERR_UNSIGNED_MANIFEST

    unsigned_dict = sign_authority_manifest(
        _make_manifest_data(), pqc_keypair, deterministic=True
    ).unsigned_dict()
    res_missing_env = verifier.evaluate("autopilot restart", unsigned_dict)
    assert res_missing_env.allowed is False
    assert res_missing_env.error_code == ERR_UNSIGNED_MANIFEST

    res_bad_json = verifier.evaluate("autopilot restart", "{not-valid-json")
    assert res_bad_json.allowed is False
    assert res_bad_json.error_code == ERR_MALFORMED_MANIFEST

    wrong_schema = _make_manifest_data()
    wrong_schema["schema_version"] = "wrong-schema.v99"
    res_bad_schema = verifier.evaluate("autopilot restart", json.dumps(wrong_schema))
    assert res_bad_schema.allowed is False
    assert res_bad_schema.error_code == ERR_MALFORMED_MANIFEST


def test_fail_closed_tampered_payload_and_signature(
    pqc_keypair,
    trusted_keys: dict[str, bytes],
) -> None:
    signed = sign_authority_manifest(_make_manifest_data(), pqc_keypair, deterministic=True)
    verifier = StandingAuthorityVerifier(trusted_keys, pqc_strict=True)

    tampered_payload = signed.to_dict()
    tampered_payload["manifest_id"] = "sa-manifest-002"
    res_payload = verifier.evaluate("autopilot restart", tampered_payload)
    assert res_payload.allowed is False
    assert res_payload.error_code == ERR_DIGEST_MISMATCH

    tampered_sig = _flip_one_signature_byte(signed)
    res_sig = verifier.evaluate("autopilot restart", tampered_sig)
    assert res_sig.allowed is False
    assert res_sig.error_code == ERR_SIGNATURE_INVALID


def test_fail_closed_legacy_ed25519_blocked_under_pqc_strict(
    pqc_keypair,
    trusted_keys: dict[str, bytes],
) -> None:
    signed = sign_authority_manifest(_make_manifest_data(), pqc_keypair, deterministic=True)
    legacy_dict = signed.to_dict()
    legacy_dict["alg"] = "ed25519"
    legacy_env = dict(legacy_dict["signature_envelope"])
    legacy_env["alg"] = "ed25519"
    legacy_dict["signature_envelope"] = legacy_env

    verifier = StandingAuthorityVerifier(trusted_keys, pqc_strict=True)
    decision = verifier.evaluate("autopilot restart", legacy_dict)
    assert decision.allowed is False
    assert decision.error_code == ERR_DEPRECATED_ALG_BLOCKED


def test_fail_closed_expired_untrusted_and_unauthorized_actions(
    pqc_keypair,
    trusted_keys: dict[str, bytes],
) -> None:
    expired = sign_authority_manifest(
        _make_manifest_data(expires_utc=_past_iso(days=2)),
        pqc_keypair,
        deterministic=True,
    )
    verifier = StandingAuthorityVerifier(trusted_keys, pqc_strict=True)
    res_expired = verifier.evaluate("autopilot restart", expired)
    assert res_expired.allowed is False
    assert res_expired.error_code == ERR_MANIFEST_EXPIRED

    valid = sign_authority_manifest(
        _make_manifest_data(allowed_actions=("autopilot restart",)),
        pqc_keypair,
        deterministic=True,
    )
    untrusted_verifier = StandingAuthorityVerifier({"different-key": b"\x00" * 64}, pqc_strict=True)
    res_untrusted = untrusted_verifier.evaluate("autopilot restart", valid)
    assert res_untrusted.allowed is False
    assert res_untrusted.error_code == ERR_UNTRUSTED_KEY

    res_unauth = verifier.evaluate("heartbeat_supervisor recovery", valid)
    assert res_unauth.allowed is False
    assert res_unauth.error_code == ERR_ACTION_NOT_AUTHORIZED


def test_policy_pack_module_and_evaluator_entrypoints(
    tmp_path: Path,
    pqc_keypair,
    trusted_keys: dict[str, bytes],
) -> None:
    manifest = sign_authority_manifest(
        _make_manifest_data(allowed_actions=("autopilot restart",)),
        pqc_keypair,
        deterministic=True,
    )

    # Module-level helper.
    allowed_mod = policy_pack.evaluate_standing_authority(
        "autopilot restart",
        manifest,
        trusted_public_keys=trusted_keys,
        pqc_strict=True,
    )
    assert allowed_mod.allowed is True
    assert allowed_mod.error_code is None
    _assert_sha384_hex(allowed_mod.payload_sha384)

    blocked_mod = policy_pack.evaluate_standing_authority(
        "git push --force origin main",
        manifest,
        trusted_public_keys=trusted_keys,
        command="git push --force origin main",
        pqc_strict=True,
    )
    assert blocked_mod.allowed is False
    assert blocked_mod.error_code == ERR_HARD_WALL_BLOCKED

    # Live PolicyPackEvaluator method.
    policy_path = _write_signed_policy_pack(tmp_path, pqc_keypair)
    evaluator = PolicyPackEvaluator(
        policy_path,
        trusted_root=tmp_path,
        trusted_public_keys=trusted_keys,
        pqc_strict=True,
    )

    allowed_eval = evaluator.evaluate_standing_authority("autopilot restart", manifest)
    assert allowed_eval.allowed is True
    assert allowed_eval.error_code is None
    _assert_sha384_hex(allowed_eval.payload_sha384)

    blocked_eval = evaluator.evaluate_standing_authority(
        "drop production table",
        manifest,
        command="ALTER TABLE prod_users DROP COLUMN email",
        metadata={"live_prod_db_migration": True},
    )
    assert blocked_eval.allowed is False
    assert blocked_eval.error_code == ERR_HARD_WALL_BLOCKED
