"""Behavioral hardening tests for SmartScript drift recompiler and store GC (#6237)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.smartscripts.drift_recompiler import (
    DRIFT_SCHEMA_OR_SHA_DRIFT,
    detect_pack_drift,
    recompile_drifted_pack,
    scan_drifted_packs,
)
from fractalpus.smartscripts.store_gc import repair_manifest_integrity, run_store_gc


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def test_drift_recompiler_rejects_script_filename_traversal(tmp_path: Path) -> None:
    store = tmp_path / "store"
    pack = store / "evil-pack"
    pack.mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("print('escaped')\n", encoding="utf-8")

    _write_json(
        pack / "v1.manifest.json",
        {
            "skill_id": "evil-pack",
            "workflow_name": "evil-pack",
            "version": 1,
            "schema_version": "2.1",
            "script_filename": "../../outside.py",
            "steps": [],
        },
    )

    report = detect_pack_drift(pack)
    assert report.drifted is True
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds
    assert any("escapes pack_dir" in f.detail for f in report.findings)


@pytest.mark.parametrize(
    "bad_skill_id",
    ["../escape", "..", ".", "a/b", r"a\b"],
)
def test_recompile_drifted_pack_rejects_path_traversal_skill_id(
    tmp_path: Path, bad_skill_id: str
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    with pytest.raises(ValueError, match="path traversal|escapes store_dir"):
        recompile_drifted_pack(store, bad_skill_id)


def test_scan_drifted_packs_skips_symlinked_pack_dir(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    external = tmp_path / "external_pack"
    external.mkdir()
    _write_json(
        external / "v1.manifest.json",
        {"skill_id": "external", "workflow_name": "external", "version": 1, "steps": []},
    )
    link = store / "linked_pack"
    try:
        link.symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")

    assert scan_drifted_packs(store) == []


def test_store_gc_preserves_pinned_and_receipt_backed_packs(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    old_ts = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()

    pinned = store / "jit-set-location-deadbe"
    pinned.mkdir()
    _write_json(
        pinned / "v1.manifest.json",
        {
            "skill_id": "jit-set-location-deadbe",
            "workflow_name": "pinned",
            "version": 1,
            "pinned": True,
            "provenance": "jit",
            "compiled_at_utc": old_ts,
            "steps": [],
        },
    )

    with_receipt = store / "jit-write-host-cafe12"
    with_receipt.mkdir()
    _write_json(
        with_receipt / "v1.manifest.json",
        {
            "skill_id": "jit-write-host-cafe12",
            "workflow_name": "receipted",
            "version": 1,
            "provenance": "jit",
            "compiled_at_utc": old_ts,
            "steps": [],
        },
    )
    _write_json(with_receipt / "receipt.json", {"ok": True})

    orphan = store / "jit-set-location-123456"
    orphan.mkdir()
    _write_json(
        orphan / "v1.manifest.json",
        {
            "skill_id": "jit-set-location-123456",
            "workflow_name": "orphan",
            "version": 1,
            "provenance": "jit",
            "compiled_at_utc": old_ts,
            "steps": [],
        },
    )

    result = run_store_gc(store, ttl_days=14, dry_run=False, rebuild_index=False)
    assert result["ok"] is True
    assert pinned.exists()
    assert with_receipt.exists()
    assert not orphan.exists()
    removed_ids = {item["skill_id"] for item in result["noise_removed"]}
    assert "jit-set-location-123456" in removed_ids
    assert "jit-set-location-deadbe" not in removed_ids
    assert "jit-write-host-cafe12" not in removed_ids


def test_store_gc_refuses_symlinked_skill_dir(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    external = tmp_path / "external_skill"
    external.mkdir()
    link = store / "symlink_skill"
    try:
        link.symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")

    res = repair_manifest_integrity(link)
    assert res["errors"]
    assert "symlinked skill directory" in res["errors"][0]["error"]

    gc_res = run_store_gc(store, rebuild_index=False)
    assert "symlink_skill" in gc_res["skipped_non_skill"]
    assert external.exists()


def test_store_gc_fails_closed_on_corrupt_active_json(tmp_path: Path) -> None:
    store = tmp_path / "store"
    pack = store / "jit-set-location-abcdef"
    pack.mkdir(parents=True)
    (pack / "active.json").write_text("{not valid json", encoding="utf-8")

    gc_res = run_store_gc(store, ttl_days=0, rebuild_index=False)
    assert gc_res["ok"] is False
    assert pack.exists()
    assert any(err.get("skill_id") == pack.name for err in gc_res["errors"])


def test_store_gc_removes_expired_ephemeral_unverified_pack(tmp_path: Path) -> None:
    store = tmp_path / "store"
    expired = store / "temp-ephemeral-pack"
    expired.mkdir(parents=True)
    old_ts = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    _write_json(
        expired / "v1.manifest.json",
        {
            "skill_id": "temp-ephemeral-pack",
            "workflow_name": "temp-ephemeral-pack",
            "version": 1,
            "provenance": "ephemeral",
            "verified_run_count": 0,
            "compiled_at_utc": old_ts,
            "steps": [],
        },
    )
    os.utime(expired, (0, 0))

    gc_res = run_store_gc(store, ttl_days=14, dry_run=False, rebuild_index=False)
    assert gc_res["ok"] is True
    assert not expired.exists()
    assert any(item["skill_id"] == "temp-ephemeral-pack" for item in gc_res["ttl_removed"])
