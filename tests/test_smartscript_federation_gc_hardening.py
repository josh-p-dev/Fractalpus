"""Behavioral hardening tests for SmartScripts federation_sync and store_gc."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.federation_sync import (
    FEDERATION_BUNDLE_SCHEMA,
    SMARTSCRIPT_V2_SCHEMA,
    FederationIntegrityError,
    _compute_bundle_payload_sha256,
    compute_sha256_digest,
    import_federation_bundle,
    verify_federation_bundle,
)
from fractalpus.smartscripts.store_gc import run_store_gc


def _make_valid_pack(
    pack_id: str = "demo-pack",
    *,
    skill_id: str | None = None,
    version: str = "1.0.0",
) -> dict[str, Any]:
    return {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "pack_id": pack_id,
        "skill_id": skill_id or pack_id,
        "version": version,
        "steps": [],
    }


def _make_valid_bundle(
    *,
    pack_id: str = "demo-pack",
    version: str = "1.0.0",
    source_repo_id: str = "source-repo",
) -> dict[str, Any]:
    pack = _make_valid_pack(pack_id=pack_id, version=version)
    bundle: dict[str, Any] = {
        "schema_version": FEDERATION_BUNDLE_SCHEMA,
        "source_repo_id": source_repo_id,
        "exported_utc": "2026-01-01T00:00:00+00:00",
        "pack_count": 1,
        "packs": [
            {
                "pack_id": pack_id,
                "skill_id": pack["skill_id"],
                "version": version,
                "relative_path": f"{pack_id}.json",
                "pack_sha256": compute_sha256_digest(pack),
                "pack": pack,
            }
        ],
    }
    bundle["bundle_sha256"] = _compute_bundle_payload_sha256(bundle)
    return bundle


def _age_dir(path: Path, *, days_old: int = 30) -> None:
    old_ts = time.time() - (days_old * 86400)
    os.utime(path, (old_ts, old_ts))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# federation_sync tests
# ---------------------------------------------------------------------------


def test_verify_federation_bundle_rejects_corrupt_utf8_file(tmp_path: Path) -> None:
    bundle_path = tmp_path / "corrupt_utf8.json"
    bundle_path.write_bytes(b"\xff\xfe\x00\x80invalid-utf8")

    receipt = verify_federation_bundle(
        bundle_path,
        require_signature=False,
        raise_on_error=False,
    )
    assert receipt.ok is False
    assert receipt.errors

    with pytest.raises(FederationIntegrityError):
        verify_federation_bundle(
            bundle_path,
            require_signature=False,
            raise_on_error=True,
        )


@pytest.mark.parametrize(
    ("target", "field", "bad_value"),
    [
        ("bundle", "schema_version", 123),
        ("bundle", "bundle_sha256", ["not-a-string"]),
        ("entry", "pack_id", 42),
        ("entry", "relative_path", {"path": "x.json"}),
        ("entry", "pack_sha256", True),
    ],
)
def test_verify_federation_bundle_rejects_non_string_fields(
    target: str,
    field: str,
    bad_value: Any,
) -> None:
    bundle = _make_valid_bundle()
    if target == "bundle":
        bundle[field] = bad_value
    else:
        bundle["packs"][0][field] = bad_value
        bundle["bundle_sha256"] = _compute_bundle_payload_sha256(bundle)

    receipt = verify_federation_bundle(
        bundle,
        require_signature=False,
        raise_on_error=False,
    )
    assert receipt.ok is False
    assert receipt.errors


def test_import_federation_bundle_fails_closed_on_corrupt_dest_pack(
    tmp_path: Path,
) -> None:
    dest_repo = tmp_path / "dest_repo"
    store_dir = dest_repo / ".ops" / "smartscripts"
    store_dir.mkdir(parents=True, exist_ok=True)
    corrupt_pack = store_dir / "broken.json"
    corrupt_pack.write_text("{not valid json", encoding="utf-8")

    bundle = _make_valid_bundle(pack_id="incoming-pack")
    receipt = import_federation_bundle(
        bundle,
        dest_repo,
        store_dir=store_dir,
        require_signature=False,
        raise_on_error=False,
    )

    assert receipt.ok is False
    assert receipt.verified is False
    assert receipt.imported_count == 0
    assert not (store_dir / "incoming-pack.json").exists()
    assert corrupt_pack.read_text(encoding="utf-8") == "{not valid json"


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_pack_sha256",
        "mismatched_pack_sha256",
        "missing_bundle_sha256",
        "mismatched_bundle_sha256",
    ],
)
def test_import_federation_bundle_fails_closed_on_bad_digests(
    tmp_path: Path,
    mutation: str,
) -> None:
    dest_repo = tmp_path / "dest_repo"
    store_dir = dest_repo / ".ops" / "smartscripts"
    store_dir.mkdir(parents=True, exist_ok=True)

    bundle = _make_valid_bundle(pack_id="digest-pack")
    if mutation == "missing_pack_sha256":
        bundle["packs"][0].pop("pack_sha256")
        bundle["bundle_sha256"] = _compute_bundle_payload_sha256(bundle)
    elif mutation == "mismatched_pack_sha256":
        bundle["packs"][0]["pack_sha256"] = "0" * 64
        bundle["bundle_sha256"] = _compute_bundle_payload_sha256(bundle)
    elif mutation == "missing_bundle_sha256":
        bundle.pop("bundle_sha256")
    elif mutation == "mismatched_bundle_sha256":
        bundle["bundle_sha256"] = "f" * 64

    receipt = import_federation_bundle(
        bundle,
        dest_repo,
        store_dir=store_dir,
        require_signature=False,
        raise_on_error=False,
    )

    assert receipt.ok is False
    assert receipt.verified is False
    assert receipt.imported_count == 0
    assert not (store_dir / "digest-pack.json").exists()


# ---------------------------------------------------------------------------
# store_gc tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("skill_name", "active_payload"),
    [
        ("jit-write-host-abcdef", {"active": True}),
        ("jit-write-host-123456", {"status": "active"}),
    ],
)
def test_run_store_gc_protects_active_jit_pack(
    tmp_path: Path,
    skill_name: str,
    active_payload: dict[str, Any],
) -> None:
    store_dir = tmp_path / "store"
    skill_dir = store_dir / skill_name
    _write_json(store_dir / "capability_index.json", {"skills": {}})
    _write_json(skill_dir / "active.json", active_payload)
    _write_json(
        skill_dir / "manifest.json",
        {
            "skill_id": skill_name,
            "provenance": "jit",
            "verified_run_count": 0,
            "created_at_utc": "2020-01-01T00:00:00+00:00",
        },
    )
    _age_dir(skill_dir, days_old=30)

    report = run_store_gc(store_dir, ttl_days=1, rebuild_index=False, repair_hashes=False)

    assert report["ok"] is True
    assert skill_dir.is_dir()
    assert report["noise_removed"] == []
    assert report["ttl_removed"] == []


def test_run_store_gc_protects_pack_referenced_in_capability_index(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "store"
    skill_name = "jit-set-location-a1b2c3"
    skill_dir = store_dir / skill_name
    _write_json(
        store_dir / "capability_index.json",
        {"skills": {skill_name: {"path": skill_name, "pinned": True}}},
    )
    _write_json(
        skill_dir / "manifest.json",
        {
            "skill_id": skill_name,
            "provenance": "jit",
            "verified_run_count": 0,
            "created_at_utc": "2020-01-01T00:00:00+00:00",
        },
    )
    _age_dir(skill_dir, days_old=30)

    report = run_store_gc(store_dir, ttl_days=1, rebuild_index=False, repair_hashes=False)

    assert report["ok"] is True
    assert skill_dir.is_dir()
    assert report["noise_removed"] == []
    assert report["ttl_removed"] == []


def test_run_store_gc_fails_closed_on_corrupt_capability_index(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "store"
    noise_dir = store_dir / "jit-write-host-deadbe"
    _write_json(
        noise_dir / "manifest.json",
        {
            "skill_id": "jit-write-host-deadbe",
            "provenance": "jit",
            "verified_run_count": 0,
            "created_at_utc": "2020-01-01T00:00:00+00:00",
        },
    )
    _age_dir(noise_dir, days_old=30)
    (store_dir / "capability_index.json").write_text("{corrupt-json", encoding="utf-8")

    report = run_store_gc(store_dir, ttl_days=1, rebuild_index=False, repair_hashes=False)

    assert report["ok"] is False
    assert any(
        err.get("reason") == "fail_closed_corrupt_index"
        for err in report["errors"]
        if isinstance(err, dict)
    )
    assert noise_dir.is_dir()
    assert report["noise_removed"] == []
    assert report["ttl_removed"] == []


def test_run_store_gc_evicts_unreferenced_inactive_unpinned_jit_noise(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "store"
    noise_name = "jit-write-host-f00ba1"
    noise_dir = store_dir / noise_name
    _write_json(store_dir / "capability_index.json", {"skills": {}})
    _write_json(
        noise_dir / "manifest.json",
        {
            "skill_id": noise_name,
            "provenance": "jit",
            "verified_run_count": 0,
            "created_at_utc": "2020-01-01T00:00:00+00:00",
        },
    )
    _age_dir(noise_dir, days_old=30)

    report = run_store_gc(store_dir, ttl_days=1, rebuild_index=False, repair_hashes=False)

    assert report["ok"] is True
    assert not noise_dir.exists()
    assert any(item["skill_id"] == noise_name for item in report["noise_removed"])
