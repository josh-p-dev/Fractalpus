"""Behavioral & adversarial tests for DB-1 #8463 Enterprise Policy Pack."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from fractalpus.security.egress_redactor import enforce_egress_host_policy
from fractalpus.security.policy_pack import (
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_POLICY_EXPIRED,
    ERR_POLICY_PACK_DENIED,
    ERR_POLICY_PATH_OUTSIDE_ROOT,
    ERR_POLICY_SIGNATURE_INVALID,
    ERR_POLICY_SYMLINK_ESCAPE,
    PolicyPackError,
    PolicyPackEvaluator,
    load_policy_pack,
    sign_policy_pack,
)
from fractalpus.security.pqc_crypto import DEFAULT_PQC_ALG, generate_keypair


def _future_iso(days: int = 30) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _past_iso(days: int = 1) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(scope="module")
def pqc_keypair():
    return generate_keypair(
        DEFAULT_PQC_ALG,
        sk_seed=b"\x01" * 32,
        sk_prf=b"\x02" * 32,
        pk_seed=b"\x03" * 32,
    )


def _write_signed_policy(
    directory: Path,
    keypair,
    *,
    allowed_models: tuple[str, ...] = ("model-safe",),
    denied_models: tuple[str, ...] = ("model-x",),
    egress_allowlist: tuple[str, ...] = ("api.allowed.example",),
    egress_denylist: tuple[str, ...] = ("evil.example",),
    expires_utc: str | None = None,
) -> Path:
    pack = sign_policy_pack(
        {
            "allowed_models": allowed_models,
            "denied_models": denied_models,
            "egress_allowlist": egress_allowlist,
            "egress_denylist": egress_denylist,
            "require_airlock": True,
            "max_spend_usd": 25.0,
            "expires_utc": expires_utc or _future_iso(),
        },
        keypair,
        deterministic=True,
    )
    policy_path = directory / ".fractalpus-policy.json"
    policy_path.write_text(pack.to_json(), encoding="utf-8")
    return policy_path


def test_pqc_signed_policy_blocks_model_and_host_under_5ms(tmp_path: Path, pqc_keypair) -> None:
    policy_path = _write_signed_policy(tmp_path, pqc_keypair)
    evaluator = PolicyPackEvaluator(
        policy_path,
        trusted_root=tmp_path,
        trusted_public_keys={pqc_keypair.key_id: pqc_keypair.public_key},
    )

    # First call populates cache (verifies PQC signature once).
    first = evaluator.evaluate_model("model-safe")
    assert first.allowed is True
    assert first.error_code is None
    assert first.cached is False

    # Cached model denial < 5ms.
    t0 = time.perf_counter()
    denied_model = evaluator.evaluate_model("model-x")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert denied_model.allowed is False
    assert denied_model.error_code == ERR_POLICY_PACK_DENIED
    assert denied_model.cached is True
    assert elapsed_ms < 5.0

    # Cached egress denial < 5ms.
    t1 = time.perf_counter()
    denied_host = evaluator.evaluate_egress_host("https://evil.example/exfil")
    host_ms = (time.perf_counter() - t1) * 1000.0
    assert denied_host.allowed is False
    assert denied_host.error_code == ERR_POLICY_PACK_DENIED
    assert denied_host.cached is True
    assert host_ms < 5.0

    allowed_host = evaluator.evaluate_egress_host("api.allowed.example")
    assert allowed_host.allowed is True
    assert allowed_host.error_code is None
    assert allowed_host.cached is True


def test_tampered_allowed_models_fails_closed(tmp_path: Path, pqc_keypair) -> None:
    policy_path = _write_signed_policy(tmp_path, pqc_keypair)
    data = json.loads(policy_path.read_text(encoding="utf-8"))
    data["allowed_models"] = ["model-safe", "model-unapproved"]
    policy_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(PolicyPackError) as exc_info:
        load_policy_pack(
            policy_path,
            trusted_root=tmp_path,
            trusted_public_keys={pqc_keypair.key_id: pqc_keypair.public_key},
        )
    assert exc_info.value.error_code == ERR_POLICY_SIGNATURE_INVALID


def test_expired_policy_fails_closed(tmp_path: Path, pqc_keypair) -> None:
    policy_path = _write_signed_policy(tmp_path, pqc_keypair, expires_utc=_past_iso(2))
    with pytest.raises(PolicyPackError) as exc_info:
        load_policy_pack(
            policy_path,
            trusted_root=tmp_path,
            trusted_public_keys={pqc_keypair.key_id: pqc_keypair.public_key},
        )
    assert exc_info.value.error_code == ERR_POLICY_EXPIRED


def test_cached_evaluator_rechecks_expiry(tmp_path: Path, pqc_keypair) -> None:
    exp = datetime.now(UTC) + timedelta(minutes=5)
    policy_path = _write_signed_policy(
        tmp_path, pqc_keypair, expires_utc=exp.strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    evaluator = PolicyPackEvaluator(
        policy_path,
        trusted_root=tmp_path,
        trusted_public_keys={pqc_keypair.key_id: pqc_keypair.public_key},
    )
    ok = evaluator.evaluate_model("model-safe", now_utc=exp - timedelta(seconds=10))
    assert ok.allowed is True

    expired = evaluator.evaluate_model("model-safe", now_utc=exp + timedelta(seconds=10))
    assert expired.allowed is False
    assert expired.error_code == ERR_POLICY_EXPIRED


def test_legacy_ed25519_blocked_under_pqc_strict(tmp_path: Path, pqc_keypair) -> None:
    policy_path = _write_signed_policy(tmp_path, pqc_keypair)
    data = json.loads(policy_path.read_text(encoding="utf-8"))
    data["alg"] = "ed25519"
    data["signature_envelope"]["alg"] = "ed25519"
    policy_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(PolicyPackError) as exc_info:
        load_policy_pack(
            policy_path,
            trusted_root=tmp_path,
            trusted_public_keys={pqc_keypair.key_id: pqc_keypair.public_key},
            pqc_strict=True,
        )
    assert exc_info.value.error_code == ERR_DEPRECATED_ALG_BLOCKED


def test_symlink_escape_rejected(tmp_path: Path, pqc_keypair) -> None:
    trusted_root = tmp_path / "trusted"
    outside_root = tmp_path / "outside"
    trusted_root.mkdir()
    outside_root.mkdir()
    outside_policy = _write_signed_policy(outside_root, pqc_keypair)

    link_path = trusted_root / ".fractalpus-policy.json"
    try:
        os.symlink(outside_policy, link_path)
    except OSError:
        pytest.skip("OS does not permit symlink creation without elevated privilege")

    with pytest.raises(PolicyPackError) as exc_info:
        load_policy_pack(
            link_path,
            trusted_root=trusted_root,
            trusted_public_keys={pqc_keypair.key_id: pqc_keypair.public_key},
        )
    assert exc_info.value.error_code in {ERR_POLICY_SYMLINK_ESCAPE, ERR_POLICY_PATH_OUTSIDE_ROOT}


def test_egress_redactor_host_policy_integration(tmp_path: Path, pqc_keypair) -> None:
    # Backward compatible when no policy pack is configured.
    no_policy = enforce_egress_host_policy("any.host.example")
    assert no_policy.allowed is True
    assert no_policy.error_code is None

    policy_path = _write_signed_policy(tmp_path, pqc_keypair)
    evaluator = PolicyPackEvaluator(
        policy_path,
        trusted_root=tmp_path,
        trusted_public_keys={pqc_keypair.key_id: pqc_keypair.public_key},
    )

    allowed = enforce_egress_host_policy("api.allowed.example", evaluator=evaluator)
    assert allowed.allowed is True

    blocked = enforce_egress_host_policy("evil.example", evaluator=evaluator)
    assert blocked.allowed is False
    assert blocked.error_code == ERR_POLICY_PACK_DENIED

    # Tampered policy fails closed through egress_redactor.
    data = json.loads(policy_path.read_text(encoding="utf-8"))
    data["egress_denylist"] = []
    policy_path.write_text(json.dumps(data), encoding="utf-8")

    tampered = enforce_egress_host_policy(
        "evil.example",
        policy_path=policy_path,
        trusted_root=tmp_path,
        trusted_public_keys={pqc_keypair.key_id: pqc_keypair.public_key},
    )
    assert tampered.allowed is False
    assert tampered.error_code == ERR_POLICY_SIGNATURE_INVALID
