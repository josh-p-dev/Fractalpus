"""Tests for BP-3 Depot Signed-Index Delta Sync & Content-Addressed Cache Integrity (Issue #8211)."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.depot.depot_store import DepotStore
from fractalpus.depot.depot_verifier import compute_sha256, sign_manifest_hmac
from fractalpus.depot.signed_index_delta_sync import (
    SIGNED_INDEX_FILENAME,
    IndexDeltaSyncReport,
    apply_verified_index_delta,
    compute_index_delta,
    validate_pack_id,
)
from fractalpus.fs_atomic import atomic_write_json

_SECRET = "test-depot-signing-secret-bp3"
_WRONG_SECRET = "wrong-depot-signing-secret-bp3"
_SIG_ENVELOPE_KEYS = frozenset({"entry_sha256", "signature", "signature_alg", "signer"})


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _make_signed_entry(
    pack_id: str,
    version: str,
    *,
    secret: str = _SECRET,
    include_entry_sha256: bool = True,
    include_signature: bool = True,
) -> tuple[dict[str, Any], bytes]:
    payload = f'{{"pack":"{pack_id}","version":"{version}"}}'.encode()
    digest = compute_sha256(payload)
    entry: dict[str, Any] = {
        "pack_id": pack_id,
        "version": version,
        "sha256": digest,
    }
    if include_entry_sha256:
        entry_body = {k: v for k, v in entry.items() if k not in _SIG_ENVELOPE_KEYS}
        entry["entry_sha256"] = hashlib.sha256(_canonical_json_bytes(entry_body)).hexdigest()
    if include_signature:
        entry["signature_alg"] = "hmac-sha256"
        entry["signature"] = sign_manifest_hmac(entry, secret)
    return entry, payload


def _build_index(
    count: int = 50,
    *,
    sequence: int = 1,
    version: str = "1.0.0",
    secret: str = _SECRET,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    entries: dict[str, dict[str, Any]] = {}
    payloads: dict[str, bytes] = {}
    for i in range(count):
        pack_id = f"core/pack-{i:02d}"
        entry, payload = _make_signed_entry(pack_id, version, secret=secret)
        entries[pack_id] = entry
        payloads[pack_id] = payload
    index: dict[str, Any] = {
        "schema_version": "depot.signed_index.v1",
        "sequence": sequence,
        "entries": entries,
    }
    return index, payloads


def test_incremental_50_pack_delta_sync_isolates_and_applies_two_updates(tmp_path: Path) -> None:
    local_index, _local_payloads = _build_index(50, sequence=1, version="1.0.0")
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)

    remote_index = copy.deepcopy(local_index)
    remote_index["sequence"] = 2
    updated_ids = ("core/pack-07", "core/pack-42")
    updated_payloads: dict[str, bytes] = {}
    for pack_id in updated_ids:
        entry, payload = _make_signed_entry(pack_id, "1.1.0")
        remote_index["entries"][pack_id] = entry
        updated_payloads[pack_id] = payload

    local_snapshot = copy.deepcopy(local_index)
    remote_snapshot = copy.deepcopy(remote_index)
    delta = compute_index_delta(local_index, remote_index)

    assert local_index == local_snapshot
    assert remote_index == remote_snapshot
    assert delta["base_sequence"] == 1
    assert delta["target_sequence"] == 2
    assert len(delta["upserts"]) == 2
    assert set(delta["upserts"]) == set(updated_ids)
    assert delta["unchanged_count"] == 48
    assert delta["deletes"] == []

    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
        payloads=updated_payloads,
    )

    assert isinstance(report, IndexDeltaSyncReport)
    assert report.ok is True
    assert report.reason == "ok"
    assert report.base_sequence == 1
    assert report.target_sequence == 2
    assert report.applied_count == 2
    assert report.rejected_count == 0
    assert report.deleted_count == 0
    assert report.applied_pack_ids == updated_ids
    assert report.index_sha256 == compute_sha256(index_path.read_bytes())

    persisted = json.loads(index_path.read_text(encoding="utf-8"))
    assert persisted["sequence"] == 2
    assert len(persisted["entries"]) == len(local_index["entries"])
    for pack_id in updated_ids:
        assert persisted["entries"][pack_id]["version"] == "1.1.0"
        assert persisted["entries"][pack_id]["sha256"] == compute_sha256(updated_payloads[pack_id])
    for pack_id, original_entry in local_index["entries"].items():
        if pack_id not in updated_ids:
            assert persisted["entries"][pack_id] == original_entry


def test_tamper_rejection_payload_sha256_mismatch(tmp_path: Path) -> None:
    local_index, _ = _build_index(5, sequence=1)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    remote_index = copy.deepcopy(local_index)
    remote_index["sequence"] = 2
    entry, _ = _make_signed_entry("core/pack-01", "2.0.0")
    entry["payload"] = '{"pack":"core/pack-01","tampered":true}'
    entry["signature"] = sign_manifest_hmac(entry, _SECRET)
    remote_index["entries"]["core/pack-01"] = entry

    delta = compute_index_delta(local_index, remote_index)
    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
    )

    assert report.ok is False
    assert "sha256_mismatch" in report.reason_codes
    assert report.applied_count == 0
    assert index_path.read_bytes() == original_bytes


def test_tamper_rejection_delta_sha256_mismatch(tmp_path: Path) -> None:
    local_index, _ = _build_index(5, sequence=1)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    remote_index = copy.deepcopy(local_index)
    remote_index["sequence"] = 2
    entry, payload = _make_signed_entry("core/pack-02", "2.0.0")
    remote_index["entries"]["core/pack-02"] = entry

    delta = compute_index_delta(local_index, remote_index)
    delta["delta_sha256"] = "0" * 64

    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
        payloads={"core/pack-02": payload},
    )

    assert report.ok is False
    assert "sha256_mismatch" in report.reason_codes
    assert report.applied_count == 0
    assert index_path.read_bytes() == original_bytes


def test_tamper_rejection_entry_sha256_mismatch(tmp_path: Path) -> None:
    local_index, _ = _build_index(5, sequence=1)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    remote_index = copy.deepcopy(local_index)
    remote_index["sequence"] = 2
    entry, payload = _make_signed_entry("core/pack-03", "2.0.0")
    entry["entry_sha256"] = "f" * 64
    entry["signature"] = sign_manifest_hmac(entry, _SECRET)
    remote_index["entries"]["core/pack-03"] = entry

    delta = compute_index_delta(local_index, remote_index)
    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
        payloads={"core/pack-03": payload},
    )

    assert report.ok is False
    assert "sha256_mismatch" in report.reason_codes
    assert report.applied_count == 0
    assert index_path.read_bytes() == original_bytes


def test_tamper_rejection_wrong_signature_secret(tmp_path: Path) -> None:
    local_index, _ = _build_index(5, sequence=1)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    remote_index = copy.deepcopy(local_index)
    remote_index["sequence"] = 2
    entry, payload = _make_signed_entry("core/pack-01", "2.0.0", secret=_WRONG_SECRET)
    remote_index["entries"]["core/pack-01"] = entry

    delta = compute_index_delta(local_index, remote_index)
    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
        payloads={"core/pack-01": payload},
    )

    assert report.ok is False
    assert "invalid_signature" in report.reason_codes
    assert report.applied_count == 0
    assert index_path.read_bytes() == original_bytes


def test_tamper_rejection_missing_signature_when_required(tmp_path: Path) -> None:
    local_index, _ = _build_index(5, sequence=1)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    remote_index = copy.deepcopy(local_index)
    remote_index["sequence"] = 2
    entry, payload = _make_signed_entry("core/pack-01", "2.0.0", include_signature=False)
    remote_index["entries"]["core/pack-01"] = entry

    delta = compute_index_delta(local_index, remote_index)
    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
        payloads={"core/pack-01": payload},
    )

    assert report.ok is False
    assert "invalid_signature" in report.reason_codes
    assert report.applied_count == 0
    assert index_path.read_bytes() == original_bytes


@pytest.mark.parametrize(
    ("base_seq", "target_seq"),
    [
        (2, 2),
        (3, 2),
        (1, 3),
        (1, 2),
    ],
)
def test_adversarial_stale_sequence_replay_rejected(
    tmp_path: Path, base_seq: int, target_seq: int
) -> None:
    local_index, _ = _build_index(5, sequence=3)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    entry, payload = _make_signed_entry("core/pack-00", "2.0.0")
    delta = {
        "schema_version": "depot.signed_index.v1",
        "base_sequence": base_seq,
        "target_sequence": target_seq,
        "upserts": {"core/pack-00": entry},
        "deletes": [],
    }

    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
        payloads={"core/pack-00": payload},
    )

    assert report.ok is False
    assert "stale_sequence" in report.reason_codes
    assert report.applied_count == 0
    assert index_path.read_bytes() == original_bytes


def test_adversarial_sequence_gap_rejected_by_default(tmp_path: Path) -> None:
    local_index, _ = _build_index(5, sequence=1)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    entry, payload = _make_signed_entry("core/pack-00", "2.0.0")
    delta = {
        "schema_version": "depot.signed_index.v1",
        "base_sequence": 1,
        "target_sequence": 5,
        "upserts": {"core/pack-00": entry},
        "deletes": [],
    }

    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
        allow_sequence_gap=False,
        payloads={"core/pack-00": payload},
    )

    assert report.ok is False
    assert "sequence_gap" in report.reason_codes
    assert report.applied_count == 0
    assert index_path.read_bytes() == original_bytes


def test_adversarial_base_sequence_ahead_of_local_rejected(tmp_path: Path) -> None:
    local_index, _ = _build_index(5, sequence=1)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    entry, payload = _make_signed_entry("core/pack-00", "2.0.0")
    delta = {
        "schema_version": "depot.signed_index.v1",
        "base_sequence": 3,
        "target_sequence": 4,
        "upserts": {"core/pack-00": entry},
        "deletes": [],
    }

    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
        payloads={"core/pack-00": payload},
    )

    assert report.ok is False
    assert "sequence_gap" in report.reason_codes
    assert index_path.read_bytes() == original_bytes


@pytest.mark.parametrize(
    "bad_pack_id",
    [
        "../escape",
        "org/../secret",
        "/etc/passwd",
        "a\\b",
    ],
)
def test_adversarial_path_traversal_pack_id_rejected(tmp_path: Path, bad_pack_id: str) -> None:
    with pytest.raises(ValueError):
        validate_pack_id(bad_pack_id)

    local_index, _ = _build_index(3, sequence=1)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    entry, payload = _make_signed_entry(bad_pack_id, "1.0.0")
    upsert_delta = {
        "schema_version": "depot.signed_index.v1",
        "base_sequence": 1,
        "target_sequence": 2,
        "upserts": {bad_pack_id: entry},
        "deletes": [],
    }
    upsert_report = apply_verified_index_delta(
        index_path,
        upsert_delta,
        signature_secret=_SECRET,
        require_signed=True,
        payloads={bad_pack_id: payload},
    )
    assert upsert_report.ok is False
    assert "invalid_pack_id" in upsert_report.reason_codes
    assert bad_pack_id in upsert_report.rejected_pack_ids
    assert index_path.read_bytes() == original_bytes

    delete_delta = {
        "schema_version": "depot.signed_index.v1",
        "base_sequence": 1,
        "target_sequence": 2,
        "upserts": {},
        "deletes": [bad_pack_id],
    }
    delete_report = apply_verified_index_delta(
        index_path,
        delete_delta,
        signature_secret=_SECRET,
        require_signed=False,
    )
    assert delete_report.ok is False
    assert "invalid_pack_id" in delete_report.reason_codes
    assert bad_pack_id in delete_report.rejected_pack_ids
    assert index_path.read_bytes() == original_bytes


def test_full_batch_atomicity_rejects_all_when_one_entry_tampered(tmp_path: Path) -> None:
    local_index, _ = _build_index(5, sequence=1)
    index_path = tmp_path / SIGNED_INDEX_FILENAME
    atomic_write_json(index_path, local_index)
    original_bytes = index_path.read_bytes()

    valid_entry, valid_payload = _make_signed_entry("core/pack-00", "2.0.0")
    tampered_entry, _ = _make_signed_entry("core/pack-01", "2.0.0", secret=_WRONG_SECRET)

    delta = {
        "schema_version": "depot.signed_index.v1",
        "base_sequence": 1,
        "target_sequence": 2,
        "upserts": {
            "core/pack-00": valid_entry,
            "core/pack-01": tampered_entry,
        },
        "deletes": [],
    }

    report = apply_verified_index_delta(
        index_path,
        delta,
        signature_secret=_SECRET,
        require_signed=True,
        payloads={
            "core/pack-00": valid_payload,
            "core/pack-01": b"tampered-bytes",
        },
    )

    assert report.ok is False
    assert report.applied_count == 0
    assert "invalid_signature" in report.reason_codes
    assert "sha256_mismatch" in report.reason_codes
    assert "core/pack-01" in report.rejected_pack_ids
    assert index_path.read_bytes() == original_bytes

    persisted = json.loads(index_path.read_text(encoding="utf-8"))
    assert persisted["sequence"] == 1
    assert persisted["entries"]["core/pack-00"]["version"] == "1.0.0"
    assert persisted["entries"]["core/pack-01"]["version"] == "1.0.0"


def test_depot_store_sync_signed_index_delta_end_to_end(tmp_path: Path) -> None:
    store = DepotStore(tmp_path)
    index_v1, payloads_v1 = _build_index(50, sequence=1, version="1.0.0")

    initial_report = store.sync_signed_index_delta(
        index_v1,
        signature_secret=_SECRET,
        require_signed=True,
        payloads=payloads_v1,
    )
    assert initial_report.ok is True
    assert initial_report.applied_count == 50
    assert initial_report.rejected_count == 0
    assert store.signed_index_path.is_file()

    index_v2 = copy.deepcopy(index_v1)
    index_v2["sequence"] = 2
    updated_payloads: dict[str, bytes] = {}
    for pack_id in ("core/pack-05", "core/pack-39"):
        entry, payload = _make_signed_entry(pack_id, "1.2.0")
        index_v2["entries"][pack_id] = entry
        updated_payloads[pack_id] = payload

    inc_report = store.sync_signed_index_delta(
        index_v2,
        signature_secret=_SECRET,
        require_signed=True,
        payloads=updated_payloads,
    )
    assert inc_report.ok is True
    assert inc_report.applied_count == 2
    assert inc_report.rejected_count == 0
    assert inc_report.base_sequence == 1
    assert inc_report.target_sequence == 2

    persisted_bytes = store.signed_index_path.read_bytes()
    persisted = json.loads(persisted_bytes.decode("utf-8"))
    assert persisted["sequence"] == 2
    assert len(persisted["entries"]) == len(index_v1["entries"])
    assert persisted["entries"]["core/pack-05"]["version"] == "1.2.0"
    assert persisted["entries"]["core/pack-39"]["version"] == "1.2.0"
    assert persisted["entries"]["core/pack-00"]["version"] == "1.0.0"

    tampered_index = copy.deepcopy(index_v2)
    tampered_index["sequence"] = 3
    bad_entry, _ = _make_signed_entry("core/pack-10", "3.0.0", secret=_WRONG_SECRET)
    tampered_index["entries"]["core/pack-10"] = bad_entry

    tampered_report = store.sync_signed_index_delta(
        tampered_index,
        signature_secret=_SECRET,
        require_signed=True,
    )
    assert tampered_report.ok is False
    assert "invalid_signature" in tampered_report.reason_codes
    assert store.signed_index_path.read_bytes() == persisted_bytes
