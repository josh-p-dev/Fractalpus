"""Behavioral fail-closed edge tests for cross_project_compounding and federation_sync."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.cross_project_compounding import (
    TRANSFER_SCHEMA_VERSION,
    BundleIntegrityError,
    CompoundingError,
    compute_sha256_digest,
    execute_transferred_packs,
    measure_compounding_delta,
    verify_bundle_integrity,
)
from fractalpus.smartscripts.federation_sync import (
    FEDERATION_BUNDLE_SCHEMA,
    SIGNATURE_ALG_HMAC_SHA256,
    FederationIntegrityError,
    _compute_bundle_payload_sha256,
    _compute_hmac_hex,
    export_federation_bundle,
    verify_federation_bundle,
)


def _valid_compounding_bundle(pack_obj: dict[str, Any] | None = None) -> dict[str, Any]:
    pack = pack_obj or {"schema_version": "smartscript.v2", "pack_id": "alpha", "status": "graduated"}
    pack_sha = compute_sha256_digest(pack)
    bundle: dict[str, Any] = {
        "schema_version": TRANSFER_SCHEMA_VERSION,
        "created_at": "2026-12-31T00:00:00+00:00",
        "source_label": "repo-a",
        "pack_count": 1,
        "sanitization_summary": {"secrets_redacted": 0, "paths_normalized": 0},
        "packs": [{"pack_id": "alpha", "sha256": pack_sha, "pack": pack}],
    }
    bundle["manifest_sha256"] = compute_sha256_digest(bundle)
    return bundle


def _valid_federation_bundle(
    *,
    signing_key: str = "test-key",
    key_id: str = "k1",
    source_repo_id: str = "org/repo-a",
) -> dict[str, Any]:
    pack = {
        "schema_version": "smartscript.v2",
        "pack_id": "alpha",
        "skill_id": "alpha",
        "version": "1.0.0",
    }
    bundle: dict[str, Any] = {
        "schema_version": FEDERATION_BUNDLE_SCHEMA,
        "source_repo_id": source_repo_id,
        "exported_utc": "2026-12-31T00:00:00+00:00",
        "pack_count": 1,
        "packs": [
            {
                "pack_id": "alpha",
                "skill_id": "alpha",
                "version": "1.0.0",
                "relative_path": "alpha.json",
                "pack_sha256": compute_sha256_digest(pack),
                "pack": pack,
            }
        ],
    }
    bundle_sha = _compute_bundle_payload_sha256(bundle)
    bundle["bundle_sha256"] = bundle_sha
    bundle["signature"] = {
        "signature_alg": SIGNATURE_ALG_HMAC_SHA256,
        "key_id": key_id,
        "signature_hex": _compute_hmac_hex(bundle_sha, signing_key),
    }
    return bundle


def test_verify_bundle_integrity_rejects_non_string_digest_and_ids() -> None:
    bundle = _valid_compounding_bundle()
    bundle["manifest_sha256"] = 12345
    res = verify_bundle_integrity(bundle)
    assert res["ok"] is False
    assert any(err.startswith("invalid_manifest_sha256:") for err in res["errors"])

    bundle2 = _valid_compounding_bundle()
    bundle2["packs"][0]["pack_id"] = 999
    res2 = verify_bundle_integrity(bundle2)
    assert res2["ok"] is False
    assert any(err.startswith("invalid_pack_id:non_string:") for err in res2["errors"])

    bundle3 = _valid_compounding_bundle()
    bundle3["packs"][0]["sha256"] = ["not-a-digest"]
    res3 = verify_bundle_integrity(bundle3)
    assert res3["ok"] is False
    assert any(err.startswith("invalid_pack_sha256:") for err in res3["errors"])


def test_verify_bundle_integrity_fails_closed_on_non_finite_pack_payload() -> None:
    bundle = _valid_compounding_bundle()
    bundle["packs"][0]["pack"]["metric"] = float("nan")
    res = verify_bundle_integrity(bundle)
    assert res["ok"] is False
    assert any("unserializable" in err for err in res["errors"])

    with pytest.raises(BundleIntegrityError):
        verify_bundle_integrity(bundle, strict=True)


def test_verify_bundle_integrity_rejects_malformed_json_file(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{bad json", encoding="utf-8")
    with pytest.raises(BundleIntegrityError):
        verify_bundle_integrity(corrupt)

    non_obj = tmp_path / "list.json"
    non_obj.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    with pytest.raises(BundleIntegrityError):
        verify_bundle_integrity(non_obj)


def test_execute_transferred_packs_fails_closed_on_corrupt_store_json(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    store.mkdir(parents=True)
    (store / "broken.json").write_text("{not valid json", encoding="utf-8")
    with pytest.raises(CompoundingError, match="Failed to read SmartScript pack"):
        execute_transferred_packs(tmp_path)


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, True, False, "abc"])
def test_measure_compounding_delta_rejects_non_finite_and_invalid_metrics(bad_value: Any) -> None:
    with pytest.raises(CompoundingError):
        measure_compounding_delta(
            {"total_count": 1, "wall_ms": bad_value, "tokens": 100},
            {"executed_count": 1, "zero_dollar_hits": 1, "total_wall_ms": 10.0, "total_tokens": 0},
        )
    with pytest.raises(CompoundingError):
        measure_compounding_delta(
            {"total_count": 1, "wall_ms": 100.0, "tokens": 100},
            {"executed_count": 1, "zero_dollar_hits": 1, "total_wall_ms": 10.0, "total_tokens": 0},
            usd_per_1k_tokens=bad_value,
        )


def test_measure_compounding_delta_rejects_non_mapping_inputs() -> None:
    with pytest.raises(CompoundingError, match="baseline must be a mapping"):
        measure_compounding_delta(["bad"], {})  # type: ignore[arg-type]
    with pytest.raises(CompoundingError, match="execution_result must be a mapping"):
        measure_compounding_delta({}, "bad")  # type: ignore[arg-type]


def test_measure_compounding_delta_valid_baseline() -> None:
    delta = measure_compounding_delta(
        {"total_count": 2, "zero_dollar_hits": 0, "wall_ms": 2000.0, "tokens": 5000},
        {"executed_count": 2, "zero_dollar_hits": 2, "total_wall_ms": 100.0, "total_tokens": 0},
    )
    assert delta["zero_dollar_hit_ratio_before"] == 0.0
    assert delta["zero_dollar_hit_ratio_after"] == 1.0
    assert delta["wall_ms_saved"] == 1900.0
    assert delta["speedup_factor"] == 20.0
    assert delta["tokens_saved"] == 5000


@pytest.mark.parametrize("bad_repo_id", ["", "   "])
def test_export_federation_bundle_rejects_blank_source_repo_id(
    tmp_path: Path, bad_repo_id: str
) -> None:
    with pytest.raises(FederationIntegrityError, match="source_repo_id must be a non-empty string"):
        export_federation_bundle(tmp_path, source_repo_id=bad_repo_id)


def test_verify_federation_bundle_fails_closed_on_non_finite_pack_payload() -> None:
    bundle = _valid_federation_bundle()
    bundle["packs"][0]["pack"]["score"] = float("inf")
    receipt = verify_federation_bundle(bundle, signing_key="test-key")
    assert receipt.ok is False
    assert any("unserializable" in err for err in receipt.errors)

    with pytest.raises(FederationIntegrityError):
        verify_federation_bundle(bundle, signing_key="test-key", raise_on_error=True)


def test_verify_federation_bundle_rejects_invalid_signature_fields() -> None:
    bundle = _valid_federation_bundle()
    bundle["signature"]["signature_hex"] = "not-valid-hex"
    receipt = verify_federation_bundle(bundle, signing_key="test-key")
    assert receipt.ok is False
    assert any(err.startswith("invalid_signature_hex:") for err in receipt.errors)

    bundle2 = _valid_federation_bundle()
    bundle2["signature"]["key_id"] = 123
    receipt2 = verify_federation_bundle(bundle2, signing_key="test-key")
    assert receipt2.ok is False
    assert any(err.startswith("invalid_signature_key_id:") for err in receipt2.errors)

    bundle3 = _valid_federation_bundle()
    bundle3["signature"]["signature_alg"] = 42
    receipt3 = verify_federation_bundle(bundle3, signing_key="test-key")
    assert receipt3.ok is False
    assert any(err.startswith("unsupported_signature_alg:") for err in receipt3.errors)
