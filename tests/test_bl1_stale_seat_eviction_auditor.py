"""Behavioral tests for stale-seat snapshot eviction audit ledger."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.world_fabric.freshness_decay import (
    CachedGroundingEntry,
    FreshnessSignals,
)
from fractalpus.world_fabric.seat_freshness_reaper import SeatFreshnessReaper
from fractalpus.world_fabric.stale_seat_eviction_auditor import (
    AUDIT_LEDGER_SCHEMA_VERSION,
    EXECUTION_MODE_HOSTED_API,
    audit_eviction_snapshot,
    load_audit_receipt,
    persist_audit_receipt,
)


def _make_entry(entry_id: str, created_at_ts: float = 100.0) -> CachedGroundingEntry:
    return CachedGroundingEntry(
        entry_id=entry_id,
        label=f"label-{entry_id}",
        base_confidence=0.95,
        source="jev",
        cached_at=created_at_ts,
    )


def test_clean_eviction_audit_zero_dangling_refs() -> None:
    receipt = audit_eviction_snapshot(
        evicted_by_seat={"seat-blender": ["entry-old-1", "entry-old-2"]},
        live_entries_by_seat={
            "seat-blender": {
                "entry-live-1": {"tile_refs": ["tile-a", "tile-b"]},
            },
            "seat-chrome": {
                "entry-live-2": SimpleNamespace(tile_refs=("tile-c",)),
            },
        },
        total_evaluated=4,
        reap_timestamp=200.0,
        audited_at_utc="2027-01-01T00:00:00+00:00",
    )
    assert receipt.is_clean is True
    assert receipt.dangling_refs == ()
    assert receipt.evicted_count == 2
    assert receipt.live_entry_count == 2
    assert receipt.total_evaluated == 4
    assert receipt.schema_version == AUDIT_LEDGER_SCHEMA_VERSION
    assert receipt.execution_mode == EXECUTION_MODE_HOSTED_API
    assert receipt.is_local is False
    assert receipt.integrity_sha256
    assert all(ch in "0123456789abcdef" for ch in receipt.integrity_sha256)
    assert len(bytes.fromhex(receipt.integrity_sha256)) > 0


def test_dangling_tile_ref_and_still_live_entry_detected() -> None:
    receipt = audit_eviction_snapshot(
        evicted_by_seat={"seat-a": ["e-stale"]},
        live_entries_by_seat={
            "seat-a": {
                "e-stale": {"tile_refs": []},
            },
            "seat-b": {
                "e-live": SimpleNamespace(
                    tile_refs=["tile-ok", "e-stale"],
                    metadata={"parent_entry_id": "e-stale"},
                ),
            },
        },
        total_evaluated=3,
        reap_timestamp=150.0,
    )
    assert receipt.is_clean is False
    reasons = {(r.seat_id, r.entry_id, r.tile_ref, r.reason) for r in receipt.dangling_refs}
    assert ("seat-a", "e-stale", "e-stale", "evicted_entry_still_live") in reasons
    assert ("seat-b", "e-live", "e-stale", "evicted_entry_reference") in reasons


def test_atomic_receipt_persistence_and_integrity_round_trip(tmp_path: Path) -> None:
    receipt = audit_eviction_snapshot(
        evicted_by_seat={"seat-reaper": ["r-old"]},
        live_entries_by_seat={"seat-reaper": {"r-live": {"tile_id": "tile-1"}}},
        total_evaluated=2,
        reap_timestamp=500.0,
    )
    out_path = tmp_path / "ledger" / "audit_receipt.json"
    written = persist_audit_receipt(receipt, out_path)
    assert written == out_path
    assert out_path.is_file()

    loaded = load_audit_receipt(out_path)
    assert loaded == receipt.to_dict()

    tampered = dict(loaded)
    tampered["evicted_count"] = 999
    out_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="integrity_sha256 mismatch"):
        load_audit_receipt(out_path)


def test_fail_closed_validation_and_is_local_rejection() -> None:
    with pytest.raises(ValueError, match="is_local=True is forbidden"):
        audit_eviction_snapshot(
            evicted_by_seat={},
            live_entries_by_seat={},
            is_local=True,
        )

    with pytest.raises(ValueError, match="execution_mode"):
        audit_eviction_snapshot(
            evicted_by_seat={},
            live_entries_by_seat={},
            execution_mode="local_cpu",
        )

    with pytest.raises(ValueError, match="reap_timestamp must be finite"):
        audit_eviction_snapshot(
            evicted_by_seat={},
            live_entries_by_seat={},
            reap_timestamp=math.nan,
        )

    with pytest.raises(ValueError, match="seat_id must be a non-empty string"):
        audit_eviction_snapshot(
            evicted_by_seat={"   ": ["e1"]},
            live_entries_by_seat={},
        )

    with pytest.raises(ValueError, match="entry_id must be a non-empty string"):
        audit_eviction_snapshot(
            evicted_by_seat={"seat-1": [""]},
            live_entries_by_seat={},
        )

    with pytest.raises(TypeError, match="total_evaluated must be an int"):
        audit_eviction_snapshot(
            evicted_by_seat={},
            live_entries_by_seat={},
            total_evaluated=True,  # type: ignore[arg-type]
        )


def test_end_to_end_reap_stale_invokes_auditor(tmp_path: Path) -> None:
    reaper = SeatFreshnessReaper()
    reaper.register(
        "seat-blender",
        _make_entry("stale-1", created_at_ts=0.0),
        app_kind="blender",
        signals=FreshnessSignals(pixel_delta_magnitude=0.95),
    )
    reaper.register(
        "seat-chrome",
        _make_entry("fresh-1", created_at_ts=100.0),
        app_kind="chrome",
        signals=FreshnessSignals(pixel_delta_magnitude=0.0),
    )

    audit_path = tmp_path / "reap_audit.json"
    receipt = reaper.reap_stale(now_ts=100.0, audit_log_path=audit_path)

    assert receipt.evicted_count == 1
    assert receipt.fresh_count == 1
    assert receipt.audit_receipt is not None
    assert receipt.audit_receipt.is_clean is True
    assert receipt.audit_receipt.evicted_entry_ids == ("stale-1",)
    assert receipt.audit_receipt.live_entry_count == 1
    assert "audit_receipt" in receipt.to_dict()

    persisted = load_audit_receipt(audit_path)
    assert persisted["integrity_sha256"] == receipt.audit_receipt.integrity_sha256
    assert persisted["evicted_entry_ids"] == ["stale-1"]
