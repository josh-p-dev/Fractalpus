"""Behavioral and high-concurrency tests for ZP-1 directory snapshot cache."""
from __future__ import annotations

import json
import pathlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest

from fractalpus.bus import directory
from fractalpus.bus import directory_snapshot_cache as cache


@pytest.fixture(autouse=True)
def _reset_cache() -> None:
    cache.clear_all()
    yield
    cache.clear_all()


def test_directory_snapshot_hit_miss_and_defensive_copy(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "shift-a.json").write_text('{"cid":"shift-a"}', encoding="utf-8")

    first = directory.list_bus_directory(shifts_dir, binary_path=tmp_path / "missing-bin")
    assert first["ok"] is True
    assert first["entries"] == ["shift-a.json"]

    # Mutating returned payload must not corrupt cached snapshot.
    first["entries"].append("tampered.json")
    first["count"] = 999

    second = directory.list_bus_directory(shifts_dir, binary_path=tmp_path / "missing-bin")
    assert second["entries"] == ["shift-a.json"]
    assert second["count"] == 1

    stats = cache.snapshot_stats()
    assert stats["misses"] == 1
    assert stats["hits"] == 1


def test_shift_card_cache_invalidates_on_update_and_rejects_bad_constants(
    tmp_path: pathlib.Path,
) -> None:
    card = tmp_path / "card-1.json"
    card.write_text(json.dumps({"cid": "card-1", "status": "active"}), encoding="utf-8")

    loaded = directory.read_shift_card_cached(card)
    assert loaded == {"cid": "card-1", "status": "active"}
    loaded["status"] = "mutated"

    cached = directory.read_shift_card_cached(card)
    assert cached == {"cid": "card-1", "status": "active"}
    assert cache.snapshot_stats()["hits"] >= 1

    # Update file with a new size/content to trigger stat invalidation.
    time.sleep(0.01)
    card.write_text(
        json.dumps({"cid": "card-1", "status": "completed", "note": "updated"}),
        encoding="utf-8",
    )
    refreshed = directory.read_shift_card_cached(card)
    assert refreshed is not None
    assert refreshed["status"] == "completed"
    assert refreshed["note"] == "updated"

    # Reject non-standard JSON constants.
    bad_card = tmp_path / "bad.json"
    bad_card.write_text('{"value": NaN}', encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid JSON constant"):
        directory.read_shift_card_cached(bad_card)


def test_forwarding_aliases_register_invalidates_cache(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()

    assert directory.load_forwarding_aliases(shifts_dir) == {}
    directory.register_forwarding_alias(shifts_dir, "old-1", "new-1")
    aliases = directory.load_forwarding_aliases(shifts_dir)
    assert aliases == {"old-1": "new-1"}

    # Strict mode must fail closed on corrupt JSON even after prior valid cache entry.
    alias_file = shifts_dir / directory.FORWARDING_ALIASES_FILENAME
    alias_file.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError, match="Corrupt forwarding aliases"):
        directory.load_forwarding_aliases(shifts_dir, strict=True)


def test_rotate_shift_and_list_returns_fresh_directory(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "cid-old.json").write_text(
        json.dumps({"conversation_id": "cid-old", "status": "active"}),
        encoding="utf-8",
    )

    before = directory.list_bus_directory(shifts_dir)
    assert "cid-old.json" in before["entries"]

    result = directory.rotate_shift_and_list(shifts_dir, "cid-old", "cid-new")
    assert result["ok"] is True
    assert "cid-new.json" in result["directory"]["entries"]


def test_explicit_generation_invalidation(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    calls = 0

    def loader() -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"ok": True, "entries": [f"v{calls}.json"], "count": 1}

    first = cache.get_directory_snapshot(shifts_dir, loader)
    second = cache.get_directory_snapshot(shifts_dir, loader)
    assert first["entries"] == ["v1.json"]
    assert second["entries"] == ["v1.json"]
    assert calls == 1

    cache.invalidate_directory(shifts_dir)
    third = cache.get_directory_snapshot(shifts_dir, loader)
    assert third["entries"] == ["v2.json"]
    assert calls == 2


def test_high_concurrency_readers_and_writers(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    card_path = shifts_dir / "seed.json"
    card_path.write_text(json.dumps({"cid": "seed", "rev": 0}), encoding="utf-8")

    stop = threading.Event()
    errors: list[Exception] = []
    writer_revs: list[int] = []

    def reader_task(worker_id: int) -> int:
        reads = 0
        while not stop.is_set() and reads < 10:
            try:
                listing = directory.list_bus_directory(
                    shifts_dir, binary_path=tmp_path / "missing-bin"
                )
                assert listing.get("ok") is True
                assert isinstance(listing.get("entries"), list)

                card = directory.read_shift_card_cached(card_path)
                assert card is None or isinstance(card.get("rev"), int)

                aliases = directory.load_forwarding_aliases(shifts_dir)
                assert isinstance(aliases, dict)
                reads += 1
                time.sleep(0.001)
            except (AssertionError, OSError, TypeError, ValueError) as exc:
                errors.append(exc)
                break
        return reads + (worker_id * 0)

    def writer_task() -> None:
        for rev in range(1, 15):
            try:
                new_card = shifts_dir / f"w-{rev}.json"
                directory._atomic_write_json(new_card, {"cid": f"w-{rev}", "rev": rev})
                cache.invalidate_directory(shifts_dir)
                writer_revs.append(rev)
                time.sleep(0.005)
            except (AssertionError, OSError, TypeError, ValueError) as exc:
                errors.append(exc)
                break
        stop.set()

    writer = threading.Thread(target=writer_task)
    writer.start()
    with ThreadPoolExecutor(max_workers=104) as pool:
        futures = [pool.submit(reader_task, idx) for idx in range(104)]
        total_reads = sum(f.result() for f in as_completed(futures))
    writer.join(timeout=10.0)

    for rev in range(1, 15):
        directory.register_forwarding_alias(shifts_dir, f"old-{rev}", f"new-{rev}")
    directory._atomic_write_json(card_path, {"cid": "seed", "rev": 14})
    cache.invalidate_path(card_path)

    assert not errors, f"Concurrent errors observed: {errors}"
    assert total_reads >= 104
    assert writer_revs[-1] == 14

    final_card = directory.read_shift_card_cached(card_path, force_refresh=True)
    assert final_card is not None
    assert final_card["rev"] == 14

    final_aliases = directory.load_forwarding_aliases(shifts_dir)
    assert final_aliases["old-14"] == "new-14"
