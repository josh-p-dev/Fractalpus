"""Behavioral tests for SmartScripts v2.1 pack loader validation & pin-safe store GC."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.smartscripts.pack_loader import (
    dispatch_replay_envelope,
    seal_pack_manifest,
    validate_pack_manifest,
    verify_pack_manifest,
)
from fractalpus.smartscripts.store_gc import is_noise_skill_id, run_store_gc


def _sample_v21_pack(pack_id: str = "demo-v21-pack") -> dict:
    return {
        "schema_version": "smartscript.v2.1",
        "id": pack_id,
        "name": "Demo v2.1 Pack",
        "steps": [
            {"id": "step-1", "action": "run_check", "params": {"target": "repo"}},
        ],
    }


def _old_iso(days: int = 30) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# --- pack_loader v2.1 schema/version/seal tests ---


def test_valid_v21_pack_seal_verify_and_replay() -> None:
    manifest = _sample_v21_pack()
    assert validate_pack_manifest(manifest)["ok"] is True

    sealed = seal_pack_manifest(manifest, prefer_native=False)
    assert sealed["ok"] is True
    sha = sealed["sha256"]
    assert len(sha) == 64

    manifest["seal_sha256"] = sha
    verified = verify_pack_manifest(manifest, expected_sha256=sha, prefer_native=False)
    assert verified["ok"] is True
    assert verified["verified"] is True
    assert verified["error_code"] == ""

    replay = dispatch_replay_envelope(
        manifest, expected_sha256=sha, replay_nonce="n-1", prefer_native=False
    )
    assert replay["ok"] is True
    assert replay["verified"] is True
    assert len(replay["replay_digest"]) == 64


def test_v21_rejects_unsupported_schema_version() -> None:
    manifest = _sample_v21_pack()
    manifest["schema_version"] = "smartscript.v99"

    check = validate_pack_manifest(manifest)
    assert check["ok"] is False
    assert check["error_code"] == "UNSUPPORTED_SCHEMA_VERSION"

    verified = verify_pack_manifest(manifest, expected_sha256="a" * 64, prefer_native=False)
    assert verified["ok"] is False
    assert verified["verified"] is False
    assert verified["error_code"] == "UNSUPPORTED_SCHEMA_VERSION"


def test_v21_rejects_missing_required_fields_and_malformed_steps() -> None:
    no_id = _sample_v21_pack()
    no_id.pop("id")
    res_no_id = verify_pack_manifest(no_id, expected_sha256="a" * 64, prefer_native=False)
    assert res_no_id["ok"] is False
    assert res_no_id["error_code"] == "MISSING_REQUIRED_FIELD"

    empty_steps = _sample_v21_pack()
    empty_steps["steps"] = []
    res_empty = verify_pack_manifest(empty_steps, expected_sha256="a" * 64, prefer_native=False)
    assert res_empty["ok"] is False
    assert res_empty["error_code"] == "MISSING_REQUIRED_FIELD"

    bad_step = _sample_v21_pack()
    bad_step["steps"] = [{}]
    res_bad_step = verify_pack_manifest(bad_step, expected_sha256="a" * 64, prefer_native=False)
    assert res_bad_step["ok"] is False
    assert res_bad_step["error_code"] == "INVALID_SCHEMA"


def test_v21_rejects_tampered_manifest_and_bad_digest() -> None:
    manifest = _sample_v21_pack()
    sealed = seal_pack_manifest(manifest, prefer_native=False)
    sha = sealed["sha256"]

    tampered = copy.deepcopy(manifest)
    tampered["name"] = "Tampered Name"
    res = verify_pack_manifest(tampered, expected_sha256=sha, prefer_native=False)
    assert res["ok"] is False
    assert res["verified"] is False
    assert res["error_code"] == "DIGEST_MISMATCH"

    missing = verify_pack_manifest(manifest, expected_sha256="", prefer_native=False)
    assert missing["ok"] is False
    assert missing["error_code"] == "MISSING_DIGEST"

    malformed = verify_pack_manifest(manifest, expected_sha256="NOT-HEX", prefer_native=False)
    assert malformed["ok"] is False
    assert malformed["error_code"] == "MALFORMED_DIGEST"


# --- store_gc pin-safe & idempotent tests ---


def test_store_gc_preserves_pinned_and_receipts_while_pruning_noise_and_stale(
    tmp_path: Path,
) -> None:
    store = tmp_path / "smartscripts"
    old_ts = _old_iso(30)

    # 1. Pinned jit-* dir past TTL -> MUST survive.
    pinned_dir = store / "jit-set-location-abcdef"
    _write_json(
        pinned_dir / "v1.manifest.json",
        {
            "skill_id": "jit-set-location-abcdef",
            "workflow_name": "pinned_jit",
            "version": 1,
            "pinned": True,
            "provenance": "jit",
            "verified_run_count": 0,
            "created_at_utc": old_ts,
            "steps": [],
        },
    )
    _write_json(pinned_dir / "active.json", {"active_version": 1, "pinned": True})

    # 2. Expired ephemeral dir with receipt -> MUST survive.
    receipt_dir = store / "jit-ephemeral-with-receipt"
    _write_json(
        receipt_dir / "v1.manifest.json",
        {
            "skill_id": "jit-ephemeral-with-receipt",
            "workflow_name": "receipted",
            "version": 1,
            "provenance": "jit",
            "verified_run_count": 0,
            "created_at_utc": old_ts,
            "steps": [],
        },
    )
    _write_json(receipt_dir / "receipts" / "run-1.json", {"ok": True})

    # 3. Store-level receipts/ dir -> MUST survive.
    _write_json(store / "receipts" / "global-receipt.json", {"ok": True})

    # 4. Unpinned noise dir -> MUST be removed.
    noise_dir = store / "jit-write-host-123456"
    _write_json(
        noise_dir / "v1.manifest.json",
        {
            "skill_id": "jit-write-host-123456",
            "workflow_name": "noise",
            "version": 1,
            "provenance": "jit",
            "verified_run_count": 0,
            "created_at_utc": old_ts,
            "steps": [],
        },
    )
    is_noise, _ = is_noise_skill_id("jit-write-host-123456")
    assert is_noise is True

    # 5. Unpinned expired ephemeral dir -> MUST be removed.
    stale_dir = store / "stale-ephemeral-skill"
    _write_json(
        stale_dir / "v1.manifest.json",
        {
            "skill_id": "stale-ephemeral-skill",
            "workflow_name": "stale",
            "version": 1,
            "provenance": "ephemeral",
            "verified_run_count": 0,
            "created_at_utc": old_ts,
            "steps": [],
        },
    )

    report = run_store_gc(store, ttl_days=14, repair_hashes=False, rebuild_index=False)
    assert report["ok"] is True
    assert pinned_dir.exists()
    assert receipt_dir.exists()
    assert (store / "receipts").exists()
    assert not noise_dir.exists()
    assert not stale_dir.exists()
    assert "receipts" in report["skipped_non_skill"]
    assert {item["skill_id"] for item in report["noise_removed"]} == {"jit-write-host-123456"}
    assert {item["skill_id"] for item in report["ttl_removed"]} == {"stale-ephemeral-skill"}

    # Idempotent second run.
    second = run_store_gc(store, ttl_days=14, repair_hashes=False, rebuild_index=False)
    assert second["ok"] is True
    assert second["noise_removed"] == []
    assert second["ttl_removed"] == []
    assert second["hashes_repaired"] == []
