"""Tests for GR-3 (#9192) zero-downtime A/B slot cutover and healing crucible."""

from __future__ import annotations

from pathlib import Path

from fractalpus.upgrade_cells.slot_store_integrity_verifier import (
    CURRENT_POINTER_FILENAME,
    CUTOVER_JOURNAL_FILENAME,
    MANIFEST_FILENAME,
    PREVIOUS_POINTER_FILENAME,
    REASON_OK,
    REASON_SLOT_CORRUPTED,
    _is_hex_sha384,
    gc_superseded_slots,
    verify_all_slots,
    verify_slot,
    write_slot_manifest,
)
from fractalpus.upgrade_cells.zero_downtime_slot_cutover_crucible import (
    REASON_CUTOVER_HEALED,
    REASON_CUTOVER_OK,
    REASON_NO_VALID_SLOT,
    atomic_cutover_slot,
    heal_slot_store,
    read_pointer,
    run_zero_downtime_slot_cutover_crucible,
)


def _make_slot(base: Path, version: str, data: bytes) -> str:
    slot = base / version
    slot.mkdir(parents=True, exist_ok=True)
    (slot / "payload.bin").write_bytes(data)
    manifest = write_slot_manifest(slot, version=version)
    return str(manifest["slot_digest"])


def test_clean_atomic_ab_cutover(tmp_path: Path) -> None:
    _make_slot(tmp_path, "v1.0.0", b"release-one")
    v2_digest = _make_slot(tmp_path, "v2.0.0", b"release-two")

    r1 = atomic_cutover_slot(tmp_path, "v1.0.0")
    assert r1.ok is True
    assert r1.reason_code == REASON_CUTOVER_OK
    assert read_pointer(tmp_path, CURRENT_POINTER_FILENAME) == "v1.0.0"

    r2 = atomic_cutover_slot(tmp_path, "v2.0.0")
    assert r2.ok is True
    assert r2.from_version == "v1.0.0"
    assert r2.to_version == "v2.0.0"
    assert r2.slot_digest == v2_digest
    assert _is_hex_sha384(r2.receipt_sha384)
    assert read_pointer(tmp_path, CURRENT_POINTER_FILENAME) == "v2.0.0"
    assert read_pointer(tmp_path, PREVIOUS_POINTER_FILENAME) == "v1.0.0"


def test_heal_mid_staging_write(tmp_path: Path) -> None:
    _make_slot(tmp_path, "v1.0.0", b"release-one")
    atomic_cutover_slot(tmp_path, "v1.0.0")
    partial = tmp_path / "v2.0.0"
    partial.mkdir()
    (partial / "incomplete.bin").write_bytes(b"partial")

    report = heal_slot_store(tmp_path, quarantine_incomplete=True)
    assert report.ok is True
    assert report.reason_code == REASON_CUTOVER_HEALED
    assert report.active_version == "v1.0.0"
    assert "v2.0.0" in report.quarantined_slots
    assert not partial.exists()


def test_heal_leftover_tmp_files(tmp_path: Path) -> None:
    _make_slot(tmp_path, "v1.0.0", b"release-one")
    atomic_cutover_slot(tmp_path, "v1.0.0")
    leftover_cur = tmp_path / f".{CURRENT_POINTER_FILENAME}.abc.tmp"
    leftover_prev = tmp_path / f".{PREVIOUS_POINTER_FILENAME}.def.tmp"
    leftover_jrn = tmp_path / f".{CUTOVER_JOURNAL_FILENAME}.ghi.tmp"
    for p in (leftover_cur, leftover_prev, leftover_jrn):
        p.write_text("stale\n", encoding="utf-8")

    report = heal_slot_store(tmp_path)
    assert report.ok is True
    assert report.reason_code == REASON_CUTOVER_HEALED
    expected_tmp = {leftover_cur.name, leftover_prev.name, leftover_jrn.name}
    assert set(report.removed_tmp_files) == expected_tmp
    for p in (leftover_cur, leftover_prev, leftover_jrn):
        assert not p.exists()


def test_heal_missing_or_corrupt_current_ptr_restores_previous(tmp_path: Path) -> None:
    _make_slot(tmp_path, "v1.0.0", b"release-one")
    _make_slot(tmp_path, "v2.0.0", b"release-two")
    atomic_cutover_slot(tmp_path, "v1.0.0")
    atomic_cutover_slot(tmp_path, "v2.0.0")

    (tmp_path / CURRENT_POINTER_FILENAME).unlink()
    report = heal_slot_store(tmp_path)
    assert report.ok is True
    assert report.active_version == "v1.0.0"
    assert read_pointer(tmp_path, CURRENT_POINTER_FILENAME) == "v1.0.0"


def test_heal_corrupt_journal(tmp_path: Path) -> None:
    _make_slot(tmp_path, "v1.0.0", b"release-one")
    atomic_cutover_slot(tmp_path, "v1.0.0")
    (tmp_path / CUTOVER_JOURNAL_FILENAME).write_text("{corrupt", encoding="utf-8")

    report = heal_slot_store(tmp_path)
    assert report.ok is True
    assert report.journal_recovered is True
    assert report.active_version == "v1.0.0"


def test_heal_no_valid_slot_fails_closed(tmp_path: Path) -> None:
    report = heal_slot_store(tmp_path)
    assert report.ok is False
    assert report.reason_code == REASON_NO_VALID_SLOT


def test_reject_tampered_bitflip_missing_manifest_and_unexpected_file(tmp_path: Path) -> None:
    _make_slot(tmp_path, "v1.0.0", b"release-one")
    atomic_cutover_slot(tmp_path, "v1.0.0")

    # 1-bit flip
    _make_slot(tmp_path, "v2.0.0", b"release-two")
    p2 = tmp_path / "v2.0.0" / "payload.bin"
    raw = bytearray(p2.read_bytes())
    raw[0] ^= 0x01
    p2.write_bytes(bytes(raw))
    r2 = atomic_cutover_slot(tmp_path, "v2.0.0", quarantine_invalid=True)
    assert r2.ok is False
    assert r2.reason_code == REASON_SLOT_CORRUPTED
    assert r2.quarantined_to is not None
    assert read_pointer(tmp_path, CURRENT_POINTER_FILENAME) == "v1.0.0"

    # Missing manifest
    _make_slot(tmp_path, "v3.0.0", b"release-three")
    (tmp_path / "v3.0.0" / MANIFEST_FILENAME).unlink()
    r3 = atomic_cutover_slot(tmp_path, "v3.0.0", quarantine_invalid=True)
    assert r3.ok is False
    assert r3.reason_code == REASON_SLOT_CORRUPTED
    assert read_pointer(tmp_path, CURRENT_POINTER_FILENAME) == "v1.0.0"

    # Unexpected file
    _make_slot(tmp_path, "v4.0.0", b"release-four")
    (tmp_path / "v4.0.0" / "extra.bin").write_bytes(b"unexpected")
    r4 = atomic_cutover_slot(tmp_path, "v4.0.0", quarantine_invalid=True)
    assert r4.ok is False
    assert r4.reason_code == REASON_SLOT_CORRUPTED
    assert read_pointer(tmp_path, CURRENT_POINTER_FILENAME) == "v1.0.0"


def test_end_to_end_crucible_runner(tmp_path: Path) -> None:
    report = run_zero_downtime_slot_cutover_crucible(tmp_path)
    assert report.ok is True
    assert _is_hex_sha384(report.receipt_sha384)
    scenario_names = {s.name for s in report.scenarios}
    assert "clean_ab_cutover" in scenario_names
    assert "heal_mid_staging_write" in scenario_names
    assert "reject_tampered_bitflip" in scenario_names
    assert len(scenario_names) == len(report.scenarios)
    assert all(s.ok for s in report.scenarios)


def test_slot_store_integrity_verifier_backward_compat(tmp_path: Path) -> None:
    _make_slot(tmp_path, "v1.0.0", b"one")
    _make_slot(tmp_path, "v2.0.0", b"two")
    _make_slot(tmp_path, "v3.0.0", b"three")

    single = verify_slot(tmp_path / "v1.0.0", version="v1.0.0", require_manifest=True)
    assert single.ok is True
    assert single.reason_code == REASON_OK

    multi = verify_all_slots(tmp_path, active_version="v3.0.0", rollback_version="v2.0.0")
    assert multi.ok is True

    gc = gc_superseded_slots(tmp_path, active_version="v3.0.0", rollback_version="v2.0.0")
    assert gc.ok is True
    assert gc.pruned == ["v1.0.0"]
