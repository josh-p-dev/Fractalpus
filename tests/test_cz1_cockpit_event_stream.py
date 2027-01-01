"""Tests for L3 CZ-1 (#8457) Mission Control SSE event stream bridge."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from fractalpus.mission_control.event_stream_bridge import EventStreamBridge


def _init_swarm_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "kind TEXT NOT NULL, "
        "payload TEXT NOT NULL)"
    )
    conn.commit()
    return conn


def test_sqlite_wal_push_latency_under_100ms(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    db_path = ops_dir / "swarm_state.db"
    writer = _init_swarm_db(db_path)

    bridge = EventStreamBridge(ops_dir, poll_interval_s=0.01)
    bridge.start()
    sub = bridge.subscribe()
    try:
        assert bridge.mode == "sqlite_wal"
        t0 = time.monotonic()
        writer.execute(
            "INSERT INTO events (kind, payload) VALUES (?, ?)",
            ("shift_update", json.dumps({"lane": "cz-1", "status": "ok"})),
        )
        writer.commit()

        frame = sub.pop(timeout=0.5)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert frame is not None
        assert elapsed_ms < 100.0, f"Push latency {elapsed_ms:.1f}ms exceeded 100ms"

        sse = bridge.format_sse(frame)
        assert f"id: {frame.seq}\n" in sse
        assert sse.endswith("\n\n")
        assert frame.data["table"] == "events"
        assert frame.data["source"] == "sqlite_wal"
        assert frame.data["row"]["kind"] == "shift_update"
    finally:
        bridge.unsubscribe(sub)
        bridge.stop()
        writer.close()


def test_reconnect_replay_exact_order_no_duplicates(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    bridge = EventStreamBridge(ops_dir, replay_buffer_size=100)

    emitted = [bridge.emit("lane.tick", {"n": i}) for i in range(1, 11)]
    assert [f.seq for f in emitted] == list(range(1, 11))

    replayed = bridge.replay_since(4)
    assert [f.seq for f in replayed] == [5, 6, 7, 8, 9, 10]
    assert len(replayed) == len({f.seq for f in replayed})

    # Reconnect via subscribe(last_event_id="6")
    sub = bridge.subscribe(last_event_id="6")
    try:
        missed = sub.drain()
        assert [f.seq for f in missed] == [7, 8, 9, 10]
        assert len(missed) == len({f.seq for f in missed})
    finally:
        bridge.unsubscribe(sub)


def test_adversarial_slow_consumer_does_not_block_producer(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    bridge = EventStreamBridge(ops_dir, replay_buffer_size=1000, subscriber_queue_size=16)
    stalled = bridge.subscribe()
    healthy = bridge.subscribe()
    try:
        t0 = time.monotonic()
        for i in range(500):
            frame = bridge.emit("burst", {"i": i})
            # Healthy consumer keeps up continuously
            got = healthy.pop(timeout=0.1)
            assert got is not None
            assert got.seq == frame.seq
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 2000.0
        assert stalled.dropped_count == 500 - 16
        assert stalled.queue.maxlen is not None and len(stalled.queue) <= stalled.queue.maxlen
        assert healthy.dropped_count == 0
    finally:
        bridge.unsubscribe(stalled)
        bridge.unsubscribe(healthy)


def test_data_facade_size_and_mtime_fallback(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    data_py = repo_root / "fractalpus" / "mission_control" / "data.py"
    loc = len(data_py.read_text(encoding="utf-8").splitlines())
    assert loc < 900, f"data.py expected < 900 LOC, got {loc}"

    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    bridge = EventStreamBridge(ops_dir, poll_interval_s=0.01)
    bridge.start()
    sub = bridge.subscribe()
    try:
        assert bridge.mode == "mtime_fallback"
        shift_file = shifts_dir / "shift-001.json"
        shift_file.write_text('{"state": "running"}', encoding="utf-8")

        frame = sub.pop(timeout=0.5)
        assert frame is not None
        assert frame.event == "file.delta"
        assert frame.data["source"] == "mtime_fallback"
        assert frame.data["name"] == "shift-001.json"
        assert frame.data["kind"] == "created"
    finally:
        bridge.unsubscribe(sub)
        bridge.stop()


def test_data_facade_reexports_and_snapshot(tmp_path: Path) -> None:
    from fractalpus.mission_control import data as mc_data

    assert mc_data.EventStreamBridge is EventStreamBridge
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    snap = mc_data.collect_snapshot(tmp_path, include_prs=False)
    assert snap["schema_version"] == mc_data.SCHEMA_VERSION
    assert "swarm" in snap
    assert "substrates" in snap
    assert "backlog_runway" in snap
    assert "live_feed" in snap
    assert "world_state" in snap
