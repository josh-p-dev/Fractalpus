"""Behavioral and adversarial tests for GD-3 slot-store SHA-384 integrity verifier."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.upgrade_cells.rollback_journal import RollbackJournal
from fractalpus.upgrade_cells.slot_store import SlotStore
from fractalpus.upgrade_cells.slot_store_integrity_verifier import (
    INTEGRITY_ALGORITHM,
    INTEGRITY_SCHEMA,
    MANIFEST_FILENAME,
    QUARANTINE_DIR_NAME,
    REASON_OK,
    REASON_SLOT_CORRUPTED,
    gc_superseded_slots,
    quarantine_slot,
    verify_slot,
)


def _make_release_source(root: Path, version: str, marker: str, size_pad: int = 0) -> Path:
    src = root / f"src-{version}"
    src.mkdir(parents=True, exist_ok=True)
    (src / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (src / "marker.txt").write_text(marker, encoding="utf-8")
    if size_pad > 0:
        (src / "payload.bin").write_bytes(b"X" * size_pad)
    return src


def _tamper_one_byte(path: Path) -> None:
    data = bytearray(path.read_bytes())
    assert data
    data[0] ^= 0x01
    path.write_bytes(bytes(data))


def test_intact_active_and_rollback_slots_pass_verify_all(tmp_path: Path) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")
    store.stage_release("1.0.0", _make_release_source(tmp_path, "1.0.0", "alpha"))
    store.activate_release("1.0.0", canary_check=lambda _p: True, verify_integrity=True)

    store.stage_release("1.1.0", _make_release_source(tmp_path, "1.1.0", "beta"))
    store.activate_release("1.1.0", canary_check=lambda _p: True, verify_integrity=True)

    report = store.verify_all_slots(quarantine_corrupted=True)
    assert report.ok is True
    assert report.active_version == "1.1.0"
    assert report.rollback_version == "1.0.0"
    assert report.quarantined == []
    assert report.reason_codes == [REASON_OK]
    assert len(report.results) == 2
    assert all(r.ok and r.reason_code == REASON_OK for r in report.results)
    assert all(len(r.expected_digest or "") == 96 for r in report.results)


def test_one_byte_tampered_candidate_detected_and_quarantined(tmp_path: Path) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")
    store.stage_release("1.0.0", _make_release_source(tmp_path, "1.0.0", "v1"))
    store.activate_release("1.0.0", canary_check=lambda _p: True)

    store.stage_release("1.1.0", _make_release_source(tmp_path, "1.1.0", "v2"))
    store.activate_release("1.1.0", canary_check=lambda _p: True)

    candidate = store.stage_release("2.0.0", _make_release_source(tmp_path, "2.0.0", "v3"))
    _tamper_one_byte(candidate / "marker.txt")

    report = store.verify_all_slots(quarantine_corrupted=True)
    assert report.ok is False
    assert report.quarantined == ["2.0.0"]
    assert REASON_SLOT_CORRUPTED in report.reason_codes
    assert not candidate.exists()
    assert store.current_release() == "1.1.0"
    assert store.previous_release() == "1.0.0"
    assert (store.base_dir / "1.1.0").is_dir()
    assert (store.base_dir / "1.0.0").is_dir()

    quarantine_root = store.base_dir / QUARANTINE_DIR_NAME
    assert quarantine_root.is_dir()
    receipts = list(quarantine_root.glob("*.receipt.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert receipt["version"] == "2.0.0"
    assert receipt["reason"] == REASON_SLOT_CORRUPTED


def test_activate_release_on_tampered_candidate_fails_closed(tmp_path: Path) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")
    store.stage_release("1.0.0", _make_release_source(tmp_path, "1.0.0", "v1"))
    store.activate_release("1.0.0", canary_check=lambda _p: True)
    store.stage_release("1.1.0", _make_release_source(tmp_path, "1.1.0", "v2"))
    store.activate_release("1.1.0", canary_check=lambda _p: True)

    bad_slot = store.stage_release("2.0.0", _make_release_source(tmp_path, "2.0.0", "v3"))
    _tamper_one_byte(bad_slot / "VERSION")

    with pytest.raises(RuntimeError, match=REASON_SLOT_CORRUPTED):
        store.activate_release("2.0.0", canary_check=lambda _p: True, verify_integrity=True)

    assert not bad_slot.exists()
    assert store.current_release() == "1.1.0"
    assert store.previous_release() == "1.0.0"


def test_corrupt_missing_extra_downgraded_and_empty_slots_fail_closed(tmp_path: Path) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")

    # 1. Missing payload file
    s_missing = store.stage_release("1.0.1", _make_release_source(tmp_path, "1.0.1", "a"))
    (s_missing / "marker.txt").unlink()
    res_missing = verify_slot(s_missing)
    assert not res_missing.ok
    assert res_missing.reason_code == REASON_SLOT_CORRUPTED
    assert res_missing.missing_files == ["marker.txt"]

    # 2. Unexpected extra file
    s_extra = store.stage_release("1.0.2", _make_release_source(tmp_path, "1.0.2", "b"))
    (s_extra / "injected.bin").write_bytes(b"oops")
    res_extra = verify_slot(s_extra)
    assert not res_extra.ok
    assert res_extra.reason_code == REASON_SLOT_CORRUPTED
    assert res_extra.unexpected_files == ["injected.bin"]

    # 3. Corrupt JSON manifest
    s_json = store.stage_release("1.0.3", _make_release_source(tmp_path, "1.0.3", "c"))
    (s_json / MANIFEST_FILENAME).write_text("{not-valid-json", encoding="utf-8")
    res_json = verify_slot(s_json)
    assert not res_json.ok
    assert res_json.reason_code == REASON_SLOT_CORRUPTED

    # 4. Downgraded algorithm (sha256 instead of sha384)
    s_downgrade = store.stage_release("1.0.4", _make_release_source(tmp_path, "1.0.4", "d"))
    manifest = json.loads((s_downgrade / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    manifest["schema"] = INTEGRITY_SCHEMA
    manifest["algorithm"] = "sha256"
    (s_downgrade / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    res_downgrade = verify_slot(s_downgrade)
    assert not res_downgrade.ok
    assert res_downgrade.reason_code == REASON_SLOT_CORRUPTED
    assert INTEGRITY_ALGORITHM == "sha384"

    # 5. Missing manifest when required
    s_nomanifest = store.stage_release("1.0.5", _make_release_source(tmp_path, "1.0.5", "e"))
    (s_nomanifest / MANIFEST_FILENAME).unlink()
    res_nomanifest = verify_slot(s_nomanifest, require_manifest=True)
    assert not res_nomanifest.ok
    assert res_nomanifest.reason_code == REASON_SLOT_CORRUPTED

    # 6. Empty slot
    s_empty = store.base_dir / "1.0.6"
    s_empty.mkdir(parents=True, exist_ok=True)
    res_empty = verify_slot(s_empty, require_manifest=False)
    assert not res_empty.ok
    assert res_empty.reason_code == REASON_SLOT_CORRUPTED


def test_active_and_rollback_slots_never_quarantined_even_if_corrupted(tmp_path: Path) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")
    s1 = store.stage_release("1.0.0", _make_release_source(tmp_path, "1.0.0", "old"))
    store.activate_release("1.0.0", canary_check=lambda _p: True)

    s2 = store.stage_release("2.0.0", _make_release_source(tmp_path, "2.0.0", "cur"))
    store.activate_release("2.0.0", canary_check=lambda _p: True)

    _tamper_one_byte(s1 / "marker.txt")
    _tamper_one_byte(s2 / "marker.txt")

    assert store.quarantine_slot("1.0.0") is None
    assert store.quarantine_slot("2.0.0") is None

    report = store.verify_all_slots(quarantine_corrupted=True)
    assert report.ok is False
    assert report.quarantined == []
    assert s1.is_dir()
    assert s2.is_dir()


def test_gc_prunes_five_superseded_slots_and_preserves_fast_rollback(tmp_path: Path) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")
    versions = ["1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0", "1.6.0"]
    for ver in versions:
        store.stage_release(ver, _make_release_source(tmp_path, ver, f"v-{ver}", size_pad=1024))
        store.activate_release(ver, canary_check=lambda _p: True)

    assert store.current_release() == "1.6.0"
    assert store.previous_release() == "1.5.0"

    gc_res = store.gc_superseded_slots(keep_rollback=1, dry_run=False)
    assert gc_res.ok is True
    assert gc_res.kept == ["1.5.0", "1.6.0"]
    assert gc_res.pruned == ["1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0"]
    assert gc_res.skipped_protected == ["1.5.0", "1.6.0"]
    assert gc_res.bytes_reclaimed >= 5 * 1024
    assert store.list_releases() == ["1.5.0", "1.6.0"]

    t0 = time.perf_counter()
    reverted = store.rollback(reason="post_gc_rollback")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 200.0
    assert reverted.is_dir()
    assert store.current_release() == "1.5.0"


def test_gc_dry_run_reports_exact_pruned_and_bytes_without_deleting(tmp_path: Path) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")
    for ver in ["1.0.0", "1.1.0", "1.2.0", "1.3.0"]:
        store.stage_release(ver, _make_release_source(tmp_path, ver, ver, size_pad=512))
        store.activate_release(ver, canary_check=lambda _p: True)

    dry = store.gc_superseded_slots(keep_rollback=1, dry_run=True)
    assert dry.ok is True
    assert dry.pruned == ["1.0.0", "1.1.0"]
    assert dry.kept == ["1.2.0", "1.3.0"]
    assert dry.bytes_reclaimed >= 1024
    assert store.list_releases() == ["1.0.0", "1.1.0", "1.2.0", "1.3.0"]

    real = gc_superseded_slots(
        store.base_dir,
        active_version=store.current_release(),
        rollback_version=store.previous_release(),
        keep_rollback=1,
        dry_run=False,
    )
    assert real.pruned == dry.pruned
    assert real.bytes_reclaimed == dry.bytes_reclaimed
    assert store.list_releases() == ["1.2.0", "1.3.0"]


@pytest.mark.parametrize(
    "bad_version",
    ["../escape", "a/b", "a\\b", "", "  ", ".hidden", "1.0..0", "1.0\x00"],
)
def test_path_traversal_versions_fail_closed(tmp_path: Path, bad_version: str) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")
    with pytest.raises(ValueError):
        quarantine_slot(store.base_dir, bad_version)
    with pytest.raises(ValueError):
        store.verify_slot(bad_version)
    with pytest.raises(ValueError):
        store.quarantine_slot(bad_version)


def test_timestamps_are_utc_iso_strings(tmp_path: Path) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")
    slot = store.stage_release("1.0.0", _make_release_source(tmp_path, "1.0.0", "utc"))
    manifest = json.loads((slot / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    created_dt = datetime.fromisoformat(manifest["created_at"])
    assert created_dt.tzinfo is not None
    assert created_dt.utcoffset().total_seconds() == 0

    res = store.verify_slot("1.0.0")
    verified_dt = datetime.fromisoformat(res.verified_at)
    assert verified_dt.tzinfo is not None
    assert verified_dt.utcoffset().total_seconds() == 0

    gc_res = store.gc_superseded_slots(dry_run=True)
    gc_dt = datetime.fromisoformat(gc_res.executed_at)
    assert gc_dt.tzinfo is not None
    assert gc_dt.utcoffset().total_seconds() == 0


def test_rollback_journal_consistent_after_corrupted_candidate_rejection(tmp_path: Path) -> None:
    journal = RollbackJournal(tmp_path / "upgrade_journal.json")
    store = SlotStore(base_dir=tmp_path / "releases")

    store.stage_release("1.0.0", _make_release_source(tmp_path, "1.0.0", "good-1"))
    store.activate_release("1.0.0", canary_check=lambda _p: True, journal=journal)

    bad_slot = store.stage_release("1.1.0", _make_release_source(tmp_path, "1.1.0", "bad"))
    _tamper_one_byte(bad_slot / "marker.txt")
    with pytest.raises(RuntimeError, match=REASON_SLOT_CORRUPTED):
        store.activate_release(
            "1.1.0",
            canary_check=lambda _p: True,
            journal=journal,
            verify_integrity=True,
        )

    assert not bad_slot.exists()
    assert store.current_release() == "1.0.0"

    store.stage_release("1.2.0", _make_release_source(tmp_path, "1.2.0", "good-2"))
    store.activate_release(
        "1.2.0",
        canary_check=lambda _p: True,
        journal=journal,
        verify_integrity=True,
    )
    assert store.current_release() == "1.2.0"
    assert store.previous_release() == "1.0.0"
    latest = journal.read_latest()
    assert latest is not None
    assert latest["state"] == "COMMITTED"
    assert latest["to_version"] == "1.2.0"
