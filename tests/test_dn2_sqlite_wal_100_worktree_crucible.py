from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from fractalpus.bus.state_store import BusStateStore, get_state_store
from fractalpus.bus.wal_compactor import (
    AdaptiveWalCompactor,
    WalCompactorConfig,
    compact_wal,
)


def test_heavy_write_burst_triggers_passive_compaction_and_idle_truncate(tmp_path: Path) -> None:
    db_path = tmp_path / ".ops" / "swarm_state.db"
    cfg = WalCompactorConfig(
        wal_threshold_bytes=16_384,
        wal_threshold_pages=4,
        idle_truncate_seconds=0.05,
        check_interval_writes=1,
        min_checkpoint_interval_s=0.0,
    )
    store = get_state_store(db_path=db_path, wal_compactor_config=cfg)

    payload_blob = "x" * 2048
    for i in range(40):
        store.append_event(
            "burst",
            conversation_id=f"cid-burst-{i % 4}",
            slot=f"slot-{i % 4}",
            payload={"seq": i, "blob": payload_blob},
        )

    stats = store.wal_compaction_stats()
    assert stats["compaction_count"] >= 1
    assert stats["total_checkpointed_frames"] > 0
    last_receipt = stats["last_receipt"]
    assert last_receipt is not None
    assert last_receipt["mode"] == "PASSIVE"
    assert last_receipt["mode"] != "FULL"

    time.sleep(0.08)
    truncate_receipt = store.wal_compactor.maybe_compact_idle(db_path=db_path)
    if truncate_receipt is None:
        truncate_receipt = store.compact_wal(mode="TRUNCATE", force=True)
    assert truncate_receipt.mode == "TRUNCATE"
    assert truncate_receipt.triggered is True
    assert truncate_receipt.wal_bytes_after <= cfg.wal_threshold_bytes


def test_mode_selection_and_receipt_contract(tmp_path: Path) -> None:
    db_path = tmp_path / ".ops" / "contract.db"
    cfg = WalCompactorConfig(
        wal_threshold_bytes=4096,
        wal_threshold_pages=1,
        idle_truncate_seconds=10.0,
        check_interval_writes=1,
        min_checkpoint_interval_s=0.0,
    )
    compactor = AdaptiveWalCompactor(db_path, config=cfg)

    assert compactor.choose_mode(idle_seconds=0.5, allow_truncate=True) == "PASSIVE"
    assert compactor.choose_mode(idle_seconds=10.0, allow_truncate=False) == "PASSIVE"
    assert compactor.choose_mode(idle_seconds=10.0, allow_truncate=True, busy_last_attempt=1) == "PASSIVE"
    assert compactor.choose_mode(idle_seconds=10.0, allow_truncate=True, busy_last_attempt=0) == "TRUNCATE"

    store = BusStateStore(db_path=db_path, wal_compactor=compactor)
    store.initialize()
    store.append_event("seed", conversation_id="cid-seed", payload={"ok": True})

    receipt = compact_wal(db_path, mode="PASSIVE", force=True, config=cfg)
    data = receipt.to_dict()
    expected_keys = {
        "db_path",
        "mode",
        "triggered",
        "reason",
        "wal_bytes_before",
        "wal_bytes_after",
        "wal_pages_before",
        "wal_pages_after",
        "page_size",
        "busy",
        "log_frames",
        "checkpointed_frames",
        "duration_ms",
        "bytes_reclaimed",
        "timestamp_utc",
    }
    assert expected_keys.issubset(data.keys())
    assert data["mode"] == "PASSIVE"
    assert data["triggered"] is True

    with pytest.raises(ValueError, match="Unsupported WAL checkpoint mode"):
        store.compact_wal(mode="INVALID", force=True)


def test_100_concurrent_worktrees_read_write_crucible(tmp_path: Path) -> None:
    db_path = tmp_path / ".ops" / "crucible_100.db"
    cfg = WalCompactorConfig(
        wal_threshold_bytes=16_384,
        wal_threshold_pages=4,
        idle_truncate_seconds=0.05,
        check_interval_writes=4,
        min_checkpoint_interval_s=0.0,
    )
    store = get_state_store(
        db_path=db_path,
        busy_timeout_ms=5000,
        max_retries=20,
        wal_compactor_config=cfg,
    )

    worker_count = 100
    barrier = threading.Barrier(worker_count)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def worker(idx: int) -> None:
        wt_id = f"wt-{idx:03d}"
        cid = f"cid-{wt_id}"
        res_key = f"res-{idx % 10}"
        try:
            barrier.wait(timeout=30)
            store.upsert_shift_card(
                {
                    "conversation_id": cid,
                    "slot": wt_id,
                    "level": "L3",
                    "role": "builder",
                    "status": "active",
                    "worktree": wt_id,
                }
            )
            store.append_event(
                "worktree_write",
                conversation_id=cid,
                slot=wt_id,
                payload={"worker_index": idx, "worktree": wt_id, "pad": "p" * 256},
            )
            acquired = store.acquire_lease(res_key, cid, ttl_s=30.0)
            store.upsert_inbox_cursor(cid, idx, last_message_id=f"msg-{idx:03d}")
            card = store.get_shift_card(cid)
            assert card is not None
            assert card["worktree"] == wt_id
            assert card["conversation_id"] == cid
            cursor = store.get_inbox_cursor(cid)
            assert cursor is not None
            assert cursor["cursor_offset"] == idx
            events = store.list_events(conversation_id=cid, event_type="worktree_write", limit=10)
            assert len(events) == 1
            if acquired:
                store.release_lease(res_key, owner_cid=cid)
        except BaseException as exc:  # noqa: BLE001
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(worker_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=90)
        assert not thread.is_alive(), "Worktree stress thread timed out"

    assert errors == [], f"Unexpected errors during 100-worktree crucible: {errors!r}"

    cards = store.list_shift_cards()
    assert len(cards) == worker_count
    events = store.list_events(event_type="worktree_write", limit=worker_count * 2)
    assert len(events) == worker_count

    with sqlite3.connect(db_path) as conn:
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()
    assert integrity is not None and str(integrity[0]).lower() == "ok"

    stats = store.wal_compaction_stats()
    assert stats["compaction_count"] >= 1
    assert stats["last_receipt"] is not None
    assert stats["last_receipt"]["mode"] == "PASSIVE"

    time.sleep(0.08)
    final_receipt = store.wal_compactor.maybe_compact_idle(db_path=db_path)
    if final_receipt is None:
        final_receipt = store.compact_wal(mode="TRUNCATE", force=True)
    assert final_receipt.wal_bytes_after <= cfg.wal_threshold_bytes
