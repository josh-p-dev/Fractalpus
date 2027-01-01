"""Behavioral tests for AQ-3 (#8051) grounding cache warm-start & cold-boot amortization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.world_fabric.grounding_cache_warmer import (
    DEFAULT_SOURCE_MODEL,
    WarmStartReceipt,
    load_warm_start_receipt,
    warm_seat_grounding_cache,
)
from fractalpus.world_fabric.persistent_grounding_index import (
    SCHEMA_VERSION,
    PersistentGroundingEntry,
    PersistentGroundingIndex,
)


def _make_entry(
    surface_id: str,
    box_id: str,
    *,
    cached_at: float,
    ttl_seconds: float = 300.0,
    agent_id: str = "seat-seed",
    label: str = "Button",
) -> PersistentGroundingEntry:
    return PersistentGroundingEntry(
        surface_id=surface_id,
        box_id=box_id,
        bbox=(10, 20, 80, 32),
        source="uia",
        label=label,
        confidence=0.96,
        agent_id=agent_id,
        frame_version=3,
        cached_at=cached_at,
        ttl_seconds=ttl_seconds,
    )


def test_warm_start_hydrates_verified_entries_and_amortizes_cold_boot(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    index_path = tmp_path / "grounding_index.json"
    receipt_path = tmp_path / "warm_receipt.json"

    seed_index = PersistentGroundingIndex(index_path, clock=lambda: now)
    seed_index.put(_make_entry("studio-win", "btn-save", cached_at=now - 5.0, label="Save"))
    seed_index.put(_make_entry("studio-win", "btn-run", cached_at=now - 10.0, label="Run"))
    seed_index.put(_make_entry("other-win", "btn-close", cached_at=now - 2.0, label="Close"))
    seed_index.save()

    seat_index = PersistentGroundingIndex(index_path, clock=lambda: now)
    hydrated, receipt = warm_seat_grounding_cache(
        seat_index,
        seat_id="seat-new-1",
        receipt_path=receipt_path,
        now_ts=now,
        estimated_call_latency_ms=400.0,
    )

    assert len(hydrated) == 3
    assert ("studio-win", "btn-save") in hydrated
    assert receipt.integrity_ok is True
    assert receipt.requested_entries == 3
    assert receipt.hydrated_entries == 3
    assert receipt.rejected_expired == 0
    assert receipt.rejected_corrupt == 0
    assert receipt.rejected_integrity == 0
    assert receipt.hit_rate == pytest.approx(1.0)
    assert receipt.avoided_cold_boot_calls == 3
    assert receipt.estimated_latency_saved_ms == pytest.approx(1200.0)
    assert receipt.source_model == DEFAULT_SOURCE_MODEL
    assert receipt.seat_id == "seat-new-1"
    assert receipt.receipt_path == str(receipt_path)

    # Atomic persistence leaves no stray temp files and round-trips cleanly.
    assert receipt_path.exists()
    assert not any(p.name.endswith(".tmp") for p in tmp_path.iterdir())
    reloaded = load_warm_start_receipt(receipt_path)
    assert reloaded == receipt


def test_expired_entries_rejected_and_honest_zero_when_all_expired(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    index_path = tmp_path / "ttl_index.json"

    idx = PersistentGroundingIndex(index_path, clock=lambda: now)
    idx.put(_make_entry("s1", "fresh", cached_at=now - 5.0, ttl_seconds=60.0))
    idx.put(_make_entry("s1", "stale", cached_at=now - 120.0, ttl_seconds=60.0))
    idx.save()

    seat_index = PersistentGroundingIndex(index_path, clock=lambda: now)
    hydrated, receipt = warm_seat_grounding_cache(seat_index, seat_id="seat-ttl", now_ts=now)

    assert len(hydrated) == 1
    assert ("s1", "fresh") in hydrated
    assert ("s1", "stale") not in hydrated
    assert receipt.integrity_ok is True
    assert receipt.requested_entries == 2
    assert receipt.hydrated_entries == 1
    assert receipt.rejected_expired == 1
    assert receipt.hit_rate == pytest.approx(0.5)
    assert receipt.avoided_cold_boot_calls == 1

    # Advance clock past TTL of both entries -> honest 0 avoided calls.
    hydrated_empty, empty_receipt = warm_seat_grounding_cache(
        seat_index,
        seat_id="seat-expired",
        now_ts=now + 500.0,
    )
    assert hydrated_empty == {}
    assert empty_receipt.hydrated_entries == 0
    assert empty_receipt.avoided_cold_boot_calls == 0
    assert empty_receipt.estimated_latency_saved_ms == 0.0
    assert empty_receipt.hit_rate == 0.0
    assert empty_receipt.reason == "all_expired"


def test_tampered_and_missing_integrity_envelopes_fail_closed(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    index_path = tmp_path / "tampered.json"

    idx = PersistentGroundingIndex(index_path, clock=lambda: now)
    idx.put(_make_entry("s1", "btn-ok", cached_at=now))
    idx.save()

    # Tamper payload without updating sha256.
    envelope = json.loads(index_path.read_text(encoding="utf-8"))
    envelope["entries"][0]["label"] = "TAMPERED"
    index_path.write_text(json.dumps(envelope), encoding="utf-8")

    seat_index = PersistentGroundingIndex(index_path, clock=lambda: now)
    hydrated, receipt = warm_seat_grounding_cache(seat_index, seat_id="seat-tamper", now_ts=now)

    assert hydrated == {}
    assert receipt.integrity_ok is False
    assert receipt.hydrated_entries == 0
    assert receipt.rejected_integrity == 1
    assert receipt.avoided_cold_boot_calls == 0
    assert receipt.estimated_latency_saved_ms == 0.0
    assert receipt.reason == "sha256_mismatch"

    # Missing sha256 envelope also fails closed.
    index_path.write_text(
        json.dumps({"schema_version": SCHEMA_VERSION, "entries": []}),
        encoding="utf-8",
    )
    hydrated_missing, receipt_missing = warm_seat_grounding_cache(
        seat_index,
        seat_id="seat-missing-sha",
        now_ts=now,
    )
    assert hydrated_missing == {}
    assert receipt_missing.integrity_ok is False
    assert receipt_missing.rejected_integrity == 1
    assert receipt_missing.reason == "missing_sha256"


def test_persistent_grounding_index_warm_seat_integration(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    index_path = tmp_path / "integration.json"
    receipt_path = tmp_path / "integration_receipt.json"

    idx = PersistentGroundingIndex(index_path, clock=lambda: now)
    idx.put(_make_entry("app-a", "ok-btn", cached_at=now))
    idx.put(_make_entry("app-b", "cancel-btn", cached_at=now))
    idx.save()

    seat_idx = PersistentGroundingIndex(index_path, clock=lambda: now)
    hydrated, receipt = seat_idx.warm_seat(
        "seat-integrated",
        surface_ids=["app-a"],
        receipt_path=receipt_path,
        now_ts=now,
    )

    assert isinstance(receipt, WarmStartReceipt)
    assert len(hydrated) == 1
    assert ("app-a", "ok-btn") in hydrated
    assert ("app-b", "cancel-btn") not in hydrated
    assert receipt.hydrated_entries == 1
    assert receipt.avoided_cold_boot_calls == 1
    assert receipt.source_model == "jev-1.16.0"
    assert receipt_path.exists()
    assert load_warm_start_receipt(receipt_path).seat_id == "seat-integrated"
