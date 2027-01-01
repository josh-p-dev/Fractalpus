"""End-to-end tests for SSDepot v0.9.0 Round-Trip Crucible (DZ-2 #8686)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.crucibles.ssdepot_v090_roundtrip_crucible import (
    DEPOT_INDEX_SCHEMA_VERSION,
    DEPOT_VERSION,
    ENVELOPE_ALG,
    ENVELOPE_DIGEST_ALG,
    ENVELOPE_SCHEMA_VERSION,
    RECEIPT_SCHEMA_VERSION,
    build_pqc_envelope_v2,
    build_sharded_depot_index_v2,
    main,
    run_ssdepot_v090_roundtrip_crucible,
    verify_pqc_envelope_v2,
)


def test_run_ssdepot_v090_roundtrip_crucible_all_gates_green(tmp_path: Path) -> None:
    receipt_file = tmp_path / "ssdepot_v090_receipt.json"
    receipt = run_ssdepot_v090_roundtrip_crucible(receipt_path=receipt_file)

    assert receipt["schema_version"] == RECEIPT_SCHEMA_VERSION
    assert receipt["ok"] is True
    assert receipt["airlock_secret_blocked"] is True
    assert receipt["pqc_signed_installed"] is True
    assert receipt["tamper_rejected"] is True
    assert receipt["consent_hash_verified"] is True
    assert receipt["krl_revoked_blocked"] is True
    assert receipt["sharded_index_verified"] is True
    assert receipt["envelope_alg"] == ENVELOPE_ALG
    assert receipt["envelope_digest_alg"] == ENVELOPE_DIGEST_ALG
    assert receipt["krl_reason"] == "revoked_key_id"

    assert receipt_file.is_file()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == RECEIPT_SCHEMA_VERSION
    assert persisted["ok"] is True


def test_pqc_envelope_v2_roundtrip_and_tamper_rejection() -> None:
    payload = {"pack_id": "core/demo", "version": DEPOT_VERSION}
    secret = b"test-ephemeral-secret"
    envelope = build_pqc_envelope_v2(
        payload,
        key_id="key-active-1",
        signing_secret=secret,
        created_utc="2027-01-01T00:00:00+00:00",
    )

    assert envelope["schema_version"] == ENVELOPE_SCHEMA_VERSION
    assert envelope["alg"] == ENVELOPE_ALG
    assert envelope["digest_alg"] == ENVELOPE_DIGEST_ALG
    expected_digest = hashlib.sha384(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    assert envelope["payload_digest"] == expected_digest
    assert verify_pqc_envelope_v2(payload, envelope, signing_secret=secret) is True

    tampered = {"pack_id": "core/demo", "version": "0.9.1"}
    with pytest.raises(ValueError, match="payload_digest mismatch"):
        verify_pqc_envelope_v2(tampered, envelope, signing_secret=secret)


def test_sharded_depot_index_v2_partitions_by_first_segment(tmp_path: Path) -> None:
    index_doc = build_sharded_depot_index_v2(
        [
            {"pack_id": "core/alpha", "version": DEPOT_VERSION},
            {"pack_id": "standalone", "version": DEPOT_VERSION},
        ],
        mirror_dir=tmp_path,
        generated_utc="2027-01-01T00:00:00+00:00",
    )

    assert index_doc["schema_version"] == DEPOT_INDEX_SCHEMA_VERSION
    assert sorted(index_doc["shards"]) == ["core", "root"]
    assert (tmp_path / "depot_index.json").is_file()
    assert (tmp_path / "shards" / "core.json").is_file()
    assert (tmp_path / "shards" / "root.json").is_file()


def test_cli_main_writes_receipt_and_exits_zero(tmp_path: Path) -> None:
    receipt_file = tmp_path / "cli_receipt.json"
    exit_code = main(["--receipt-path", str(receipt_file)])
    assert exit_code == 0
    assert receipt_file.is_file()
    data = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert data["ok"] is True


def test_pack_sync_v21_binds_roundtrip_crucible(tmp_path: Path) -> None:
    from fractalpus.depot.pack_sync_v21 import run_v090_roundtrip_crucible

    receipt_file = tmp_path / "bound_receipt.json"
    receipt = run_v090_roundtrip_crucible(receipt_path=receipt_file)
    assert receipt["ok"] is True
    assert receipt_file.is_file()
