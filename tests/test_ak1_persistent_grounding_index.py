"""Behavioral tests for AK-1 (#7996) PersistentGroundingIndex."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fractalpus.world_fabric.persistent_grounding_index import (
    SCHEMA_VERSION,
    PersistentGroundingEntry,
    PersistentGroundingIndex,
)
from fractalpus.world_fabric.shared_grounding_cache import (
    SharedGroundingCache,
    create_persistent_grounding_index,
)


def _canonical_sha256(entries: list[dict[str, object]]) -> str:
    payload = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def test_round_trip_persistence_across_instances(tmp_path: Path) -> None:
    index_path = tmp_path / "grounding_index.json"
    now = 1_700_000_000.0
    writer = PersistentGroundingIndex(index_path, default_ttl_seconds=300.0, clock=lambda: now)
    entry = PersistentGroundingEntry(
        surface_id="desktop-1",
        box_id="btn-save",
        bbox=(10, 20, 100, 40),
        source="uia",
        label="Save",
        confidence=0.95,
        agent_id="seat-a",
        frame_version=7,
        tile_digest="a" * 64,
        cached_at=now - 5.0,
        ttl_seconds=120.0,
        metadata={"role": "button", "tab": "editor"},
    )
    writer.put(entry)
    digest = writer.save()

    assert len(digest) == 64
    assert index_path.exists()
    # Atomic write leaves no stray .tmp files behind.
    assert [p.name for p in tmp_path.iterdir()] == ["grounding_index.json"]

    ok, reason = writer.verify_file()
    assert ok is True
    assert reason == "ok"

    reader = PersistentGroundingIndex(index_path, default_ttl_seconds=300.0, clock=lambda: now)
    result = reader.load(now_ts=now)
    assert result.integrity_ok is True
    assert result.loaded_entries == 1
    assert result.rejected_expired == 0
    assert result.rejected_corrupt == 0

    loaded = reader.get("desktop-1", "btn-save", now_ts=now)
    assert loaded == entry


def test_missing_file_loads_empty(tmp_path: Path) -> None:
    index_path = tmp_path / "does_not_exist.json"
    idx = PersistentGroundingIndex(index_path)
    ok, reason = idx.verify_file()
    assert ok is True
    assert reason == "missing"

    result = idx.load()
    assert result.integrity_ok is True
    assert result.loaded_entries == 0
    assert result.rejected_expired == 0
    assert result.rejected_corrupt == 0
    assert result.reason == "missing"


def test_tamper_and_corruption_fail_closed(tmp_path: Path) -> None:
    index_path = tmp_path / "index.json"
    now = 1_700_000_000.0
    idx = PersistentGroundingIndex(index_path, clock=lambda: now)
    idx.put(
        PersistentGroundingEntry(
            surface_id="s1",
            box_id="b1",
            bbox=(1, 2, 3, 4),
            source="uia",
            label="OK",
            confidence=0.9,
            agent_id="seat-a",
            frame_version=1,
            cached_at=now,
            ttl_seconds=60.0,
        )
    )
    idx.save()

    # 1. Tamper with entry payload without updating sha256.
    envelope = json.loads(index_path.read_text(encoding="utf-8"))
    envelope["entries"][0]["label"] = "TAMPERED"
    index_path.write_text(json.dumps(envelope), encoding="utf-8")

    res = idx.load(now_ts=now)
    assert res.integrity_ok is False
    assert res.loaded_entries == 0
    assert res.reason == "sha256_mismatch"

    # 2. Malformed JSON.
    index_path.write_text("{not-json", encoding="utf-8")
    res = idx.load(now_ts=now)
    assert res.integrity_ok is False
    assert res.loaded_entries == 0
    assert res.reason == "malformed_json"

    # 3. Missing sha256.
    index_path.write_text(
        json.dumps({"schema_version": SCHEMA_VERSION, "entries": []}),
        encoding="utf-8",
    )
    res = idx.load(now_ts=now)
    assert res.integrity_ok is False
    assert res.loaded_entries == 0
    assert res.reason == "missing_sha256"

    # 4. Wrong schema_version.
    index_path.write_text(
        json.dumps({"schema_version": 999, "entries": [], "sha256": _canonical_sha256([])}),
        encoding="utf-8",
    )
    res = idx.load(now_ts=now)
    assert res.integrity_ok is False
    assert res.loaded_entries == 0
    assert res.reason == "schema_version_mismatch"


def test_invalid_entry_shape_rejected_even_with_valid_sha256(tmp_path: Path) -> None:
    index_path = tmp_path / "bad_entry.json"
    now = 1_700_000_000.0
    entries = [
        {
            "surface_id": "",
            "box_id": "b-bad",
            "bbox": [1, 2, 3],  # wrong length
            "source": "uia",
            "label": "bad",
            "confidence": 0.5,
            "agent_id": "seat-a",
            "frame_version": 1,
            "cached_at": now,
            "ttl_seconds": 60.0,
        },
        {
            "surface_id": "s1",
            "box_id": "b-good",
            "bbox": [10, 10, 50, 20],
            "source": "uia",
            "label": "good",
            "confidence": 0.88,
            "agent_id": "seat-a",
            "frame_version": 2,
            "cached_at": now,
            "ttl_seconds": 60.0,
        },
    ]
    index_path.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "entries": entries,
                "sha256": _canonical_sha256(entries),
            }
        ),
        encoding="utf-8",
    )

    idx = PersistentGroundingIndex(index_path, clock=lambda: now)
    res = idx.load(now_ts=now)
    assert res.integrity_ok is True
    assert res.loaded_entries == 1
    assert res.rejected_corrupt == 1
    assert idx.get("s1", "b-good", now_ts=now) is not None


def test_ttl_invalidation_drops_expired_entries(tmp_path: Path) -> None:
    index_path = tmp_path / "ttl.json"
    now = 1_700_000_000.0
    idx = PersistentGroundingIndex(index_path, clock=lambda: now)
    idx.put(
        PersistentGroundingEntry(
            surface_id="s1",
            box_id="fresh",
            bbox=(0, 0, 10, 10),
            source="uia",
            label="Fresh",
            confidence=0.9,
            agent_id="seat-a",
            frame_version=1,
            cached_at=now - 10.0,
            ttl_seconds=60.0,
        )
    )
    idx.put(
        PersistentGroundingEntry(
            surface_id="s1",
            box_id="expired",
            bbox=(20, 20, 10, 10),
            source="uia",
            label="Expired",
            confidence=0.9,
            agent_id="seat-a",
            frame_version=1,
            cached_at=now - 120.0,
            ttl_seconds=60.0,
        )
    )
    idx.save()

    reloaded = PersistentGroundingIndex(index_path, clock=lambda: now)
    res = reloaded.load(now_ts=now)
    assert res.integrity_ok is True
    assert res.loaded_entries == 1
    assert res.rejected_expired == 1
    assert reloaded.get("s1", "fresh", now_ts=now) is not None
    assert reloaded.get("s1", "expired", now_ts=now) is None


def test_shared_grounding_cache_warm_start_and_corrupt_startup(tmp_path: Path) -> None:
    index_path = tmp_path / "shared.json"
    idx_a = create_persistent_grounding_index(index_path, default_ttl_seconds=120.0)
    cache_a = SharedGroundingCache(persistent_index=idx_a, auto_hydrate=False)
    cache_a.put(
        "studio-win",
        "render-btn",
        (100, 200, 80, 32),
        agent_id="seat-a",
        source="uia",
        label="Render",
        confidence=0.97,
        metadata={"tile_digest": "b" * 64},
    )
    digest = cache_a.persist_to_index()
    assert len(digest) == 64

    # Simulate a fresh process with a new SharedGroundingCache instance.
    idx_b = create_persistent_grounding_index(index_path, default_ttl_seconds=120.0)
    cache_b = SharedGroundingCache(persistent_index=idx_b, auto_hydrate=True)

    lookup = cache_b.get("studio-win", "render-btn", agent_id="seat-b")
    assert lookup.hit is True
    assert lookup.populator_agent_id == "seat-a"
    assert lookup.cross_agent_reuse is True
    assert lookup.entry is not None
    assert lookup.entry.label == "Render"

    snap = cache_b.snapshot()
    assert snap.hits == 1
    assert snap.misses == 0

    # Corrupt index on startup must fail closed without crashing.
    index_path.write_text("{corrupt", encoding="utf-8")
    idx_c = create_persistent_grounding_index(index_path, default_ttl_seconds=120.0)
    cache_c = SharedGroundingCache(persistent_index=idx_c, auto_hydrate=True)
    miss = cache_c.get("studio-win", "render-btn", agent_id="seat-c")
    assert miss.hit is False
    assert cache_c.snapshot().total_cached_boxes == 0
