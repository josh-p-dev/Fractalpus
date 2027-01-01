"""Unit tests for EM-1 (#8777) air-gapped enterprise release mirror failover."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import pytest

from fractalpus.depot.mirror_quorum_resolver import resolve_with_airgap_failover
from fractalpus.enterprise_cells.airgap_mirror_failover import (
    SLSA_STATEMENT_TYPE,
    AirgapIntegrityError,
    AirgapMirrorEndpoint,
    AirgapMirrorResponse,
    compute_sha384_hex,
    parse_retry_after_seconds,
    resolve_airgap_release_mirror,
)

ARTIFACT_NAME = "release-bundle-1.0.0.tar.gz"
ARTIFACT_BYTES = b"offline-release-payload-v1.0.0"
VALID_PREDICATE_TYPE = "https://slsa.dev/provenance/v1"
VALID_BUILDER_ID = "https://example.invalid/builders/airgap-ci/v1"


def _make_provenance(
    *,
    artifact_name: str = ARTIFACT_NAME,
    sha384_hex: str,
    statement_type: str = SLSA_STATEMENT_TYPE,
    predicate_type: str = VALID_PREDICATE_TYPE,
    builder_id: str | None = VALID_BUILDER_ID,
) -> dict[str, Any]:
    predicate: dict[str, Any] = {}
    if builder_id is not None:
        predicate["runDetails"] = {"builder": {"id": builder_id}}
    return {
        "_type": statement_type,
        "predicateType": predicate_type,
        "subject": [
            {
                "name": artifact_name,
                "digest": {"sha384": sha384_hex},
            }
        ],
        "predicate": predicate,
    }


def _write_file_mirror(
    root: Path,
    *,
    artifact_name: str = ARTIFACT_NAME,
    artifact_bytes: bytes = ARTIFACT_BYTES,
    provenance: Mapping[str, Any] | None = None,
    provenance_filename_suffix: str = ".intoto.jsonl",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / artifact_name).write_bytes(artifact_bytes)
    if provenance is not None:
        prov_path = root / f"{artifact_name}{provenance_filename_suffix}"
        prov_path.write_text(json.dumps(provenance), encoding="utf-8")
    return root


def test_429_retry_after_cooldown_failover_to_mirror_2_with_receipt(tmp_path: Path) -> None:
    expected_sha384 = compute_sha384_hex(ARTIFACT_BYTES)
    prov = _make_provenance(sha384_hex=expected_sha384)
    mirror2_root = _write_file_mirror(tmp_path / "mirror_2", provenance=prov)

    mirrors = [
        AirgapMirrorEndpoint(name="mirror_1"),
        AirgapMirrorEndpoint(name="mirror_2", root_path=mirror2_root),
    ]
    sleeps: list[float] = []
    receipt_path = tmp_path / "receipts" / "failover.json"

    def transport(
        mirror: AirgapMirrorEndpoint,
        artifact_name: str,
        headers: Mapping[str, str],
    ) -> AirgapMirrorResponse:
        del headers
        if mirror.name == "mirror_1":
            return AirgapMirrorResponse(
                status_code=429,
                headers={"Retry-After": "2"},
                error="rate_limited",
            )
        assert mirror.root_path is not None
        return AirgapMirrorResponse(
            status_code=200,
            artifact_bytes=(mirror.root_path / artifact_name).read_bytes(),
            provenance=(mirror.root_path / f"{artifact_name}.intoto.jsonl").read_bytes(),
        )

    result = resolve_airgap_release_mirror(
        ARTIFACT_NAME,
        mirrors,
        expected_sha384=expected_sha384,
        transport=transport,
        sleep_fn=sleeps.append,
        receipt_path=receipt_path,
    )

    assert result.mirror_used == "mirror_2"
    assert result.bundle.sha384 == expected_sha384
    assert result.bundle.artifact_bytes == ARTIFACT_BYTES
    assert result.provenance_record.builder_id == VALID_BUILDER_ID
    assert result.cooldown_seconds_applied == {"mirror_1": 2.0}
    assert sleeps == [2.0]
    assert len(result.attempts) == 2
    assert result.attempts[0].mirror_name == "mirror_1"
    assert result.attempts[0].status_code == 429
    assert result.attempts[0].retry_after_seconds == 2.0
    assert result.attempts[1].mirror_name == "mirror_2"
    assert result.attempts[1].status_code == 200

    assert receipt_path.is_file()
    raw_receipt = receipt_path.read_bytes()
    assert not raw_receipt.startswith(b"\xef\xbb\xbf")
    receipt_doc = json.loads(raw_receipt.decode("utf-8"))
    assert receipt_doc["artifact_name"] == ARTIFACT_NAME
    assert receipt_doc["mirror_used"] == "mirror_2"
    assert receipt_doc["sha384"] == expected_sha384
    assert receipt_doc["cooldown_seconds_applied"] == {"mirror_1": 2.0}
    assert len(receipt_doc["attempts"]) == 2


def test_one_byte_tampered_artifact_fails_closed(tmp_path: Path) -> None:
    expected_sha384 = compute_sha384_hex(ARTIFACT_BYTES)
    prov = _make_provenance(sha384_hex=expected_sha384)
    tampered = bytearray(ARTIFACT_BYTES)
    tampered[0] ^= 0x01
    mirror2_root = _write_file_mirror(
        tmp_path / "mirror_2",
        artifact_bytes=bytes(tampered),
        provenance=prov,
    )

    with pytest.raises(AirgapIntegrityError, match="SHA-384 digest mismatch"):
        resolve_airgap_release_mirror(
            ARTIFACT_NAME,
            [AirgapMirrorEndpoint(name="mirror_2", root_path=mirror2_root)],
            expected_sha384=expected_sha384,
        )


def test_missing_slsa_provenance_fails_closed(tmp_path: Path) -> None:
    expected_sha384 = compute_sha384_hex(ARTIFACT_BYTES)
    mirror2_root = _write_file_mirror(tmp_path / "mirror_2", provenance=None)

    with pytest.raises(AirgapIntegrityError, match="Missing SLSA provenance"):
        resolve_airgap_release_mirror(
            ARTIFACT_NAME,
            [AirgapMirrorEndpoint(name="mirror_2", root_path=mirror2_root)],
            expected_sha384=expected_sha384,
        )


@pytest.mark.parametrize(
    ("prov_kwargs", "match_text"),
    [
        ({"statement_type": "https://example.invalid/BadStatement/v0"}, "_type"),
        ({"predicate_type": "https://example.invalid/not-slsa/v1"}, "predicateType"),
        ({"builder_id": None}, "builder.id"),
        ({"sha384_hex": "0" * 96}, "sha384 mismatch"),
    ],
)
def test_invalid_slsa_provenance_predicate_and_builder_fail_closed(
    tmp_path: Path,
    prov_kwargs: dict[str, Any],
    match_text: str,
) -> None:
    expected_sha384 = compute_sha384_hex(ARTIFACT_BYTES)
    kwargs: dict[str, Any] = {"sha384_hex": expected_sha384}
    kwargs.update(prov_kwargs)
    prov = _make_provenance(**kwargs)
    mirror_root = _write_file_mirror(tmp_path / "mirror", provenance=prov)

    with pytest.raises(AirgapIntegrityError, match=match_text):
        resolve_airgap_release_mirror(
            ARTIFACT_NAME,
            [AirgapMirrorEndpoint(name="mirror", root_path=mirror_root)],
            expected_sha384=expected_sha384,
        )


def test_exhausted_mirrors_raises_airgap_integrity_error() -> None:
    expected_sha384 = compute_sha384_hex(ARTIFACT_BYTES)
    mirrors = [
        AirgapMirrorEndpoint(name="mirror_503"),
        AirgapMirrorEndpoint(name="mirror_404"),
    ]

    def transport(
        mirror: AirgapMirrorEndpoint,
        artifact_name: str,
        headers: Mapping[str, str],
    ) -> AirgapMirrorResponse:
        del artifact_name, headers
        if mirror.name == "mirror_503":
            return AirgapMirrorResponse(status_code=503, error="service_unavailable")
        return AirgapMirrorResponse(status_code=404, error="not_found")

    with pytest.raises(AirgapIntegrityError, match="Exhausted all 2 air-gapped mirror"):
        resolve_airgap_release_mirror(
            ARTIFACT_NAME,
            mirrors,
            expected_sha384=expected_sha384,
            transport=transport,
        )


def test_parse_retry_after_seconds_numeric_and_http_date() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    future_date = format_datetime(now + timedelta(seconds=15), usegmt=True)
    past_date = format_datetime(now - timedelta(seconds=10), usegmt=True)

    assert parse_retry_after_seconds({"Retry-After": "3.5"}, now=now) == 3.5
    assert parse_retry_after_seconds({"retry-after": "-4"}, now=now) == 0.0
    assert parse_retry_after_seconds({"Retry-After": future_date}, now=now) == 15.0
    assert parse_retry_after_seconds({"Retry-After": past_date}, now=now) == 0.0
    assert parse_retry_after_seconds({"Retry-After": "not-a-valid-value"}, now=now) is None
    assert parse_retry_after_seconds({}, now=now) is None
    assert parse_retry_after_seconds(None, now=now) is None


def test_mirror_quorum_resolver_wires_airgap_failover(tmp_path: Path) -> None:
    expected_sha384 = compute_sha384_hex(ARTIFACT_BYTES)
    prov = _make_provenance(sha384_hex=expected_sha384)
    mirror_root = _write_file_mirror(
        tmp_path / "offline_mirror",
        provenance=prov,
        provenance_filename_suffix=".slsa.json",
    )

    result = resolve_with_airgap_failover(
        ARTIFACT_NAME,
        [AirgapMirrorEndpoint(name="offline_mirror", root_path=mirror_root)],
        expected_sha384=expected_sha384,
    )

    assert result.mirror_used == "offline_mirror"
    assert result.bundle.sha384 == expected_sha384
    assert result.bundle.artifact_bytes == ARTIFACT_BYTES
    assert result.provenance_record.predicate_type == VALID_PREDICATE_TYPE
    assert result.provenance_record.builder_id == VALID_BUILDER_ID
