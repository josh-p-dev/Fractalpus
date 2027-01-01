from __future__ import annotations

import inspect
import json
import sqlite3
import threading
from pathlib import Path

from fractalpus.bus import launch, retire, send
from fractalpus.bus.state_store import (
    BusStateStore,
    default_state_db_path,
    migrate_legacy_json_to_store,
    project_card_json,
    record_bus_event_safe,
)


def _find_double_lock_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*.lock.lock") if p.is_file()]


def test_wal_mode_and_idempotent_migrations(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    db_path = default_state_db_path(ops_dir)
    store = BusStateStore(db_path)

    first = store.initialize()
    second = store.initialize()

    assert db_path.exists()
    assert store.journal_mode().lower() == "wal"
    assert isinstance(first, dict)
    assert isinstance(second, dict)

    expected_tables = {
        "schema_migrations",
        "shift_cards",
        "forwarding_aliases",
        "leases",
        "inbox_cursors",
        "bus_events",
    }
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        table_names = {row[0] for row in rows}
        migration_count = conn.execute(
            "SELECT COUNT(*) FROM schema_migrations"
        ).fetchone()[0]

    assert expected_tables.issubset(table_names)
    assert migration_count >= 1


def test_crud_cards_aliases_leases_cursors_events(tmp_path: Path) -> None:
    db_path = default_state_db_path(tmp_path / ".ops")
    store = BusStateStore(db_path)
    store.initialize()

    # Shift cards CRUD
    card = {
        "conversation_id": "cid-alpha",
        "slot": "slot-1",
        "level": "L1",
        "role": "worker",
        "status": "active",
        "parent_cid": "cid-parent",
        "epic": "epic-1",
        "issue": "issue-1",
        "branch": "feat/alpha",
        "worktree": "wt-alpha",
    }
    saved = store.upsert_shift_card(card)
    assert saved["conversation_id"] == "cid-alpha"

    fetched = store.get_shift_card("cid-alpha")
    assert fetched is not None
    assert fetched["slot"] == "slot-1"
    assert fetched["status"] == "active"

    listed = store.list_shift_cards(status="active", parent_cid="cid-parent")
    assert [c["conversation_id"] for c in listed] == ["cid-alpha"]
    assert store.list_shift_cards(status="retired") == []

    # Forwarding aliases CRUD
    store.upsert_forwarding_alias("alias-1", "cid-alpha")
    assert store.resolve_forwarding_alias("alias-1") == "cid-alpha"
    assert store.resolve_forwarding_alias("missing-alias") is None

    # Leases CRUD + contention
    assert store.acquire_lease("res-1", "cid-alpha", ttl_s=60.0, metadata={"k": "v"}) is True
    assert store.acquire_lease("res-1", "cid-beta", ttl_s=60.0) is False

    lease = store.get_lease("res-1")
    assert lease is not None
    assert lease["owner_cid"] == "cid-alpha"

    assert store.release_lease("res-1", owner_cid="cid-beta") is False
    assert store.release_lease("res-1", owner_cid="cid-alpha") is True
    assert store.get_lease("res-1") is None
    assert store.acquire_lease("res-1", "cid-beta", ttl_s=60.0) is True

    # Inbox cursors CRUD
    store.upsert_inbox_cursor("cid-alpha", 42, last_message_id="msg-42")
    cursor = store.get_inbox_cursor("cid-alpha")
    assert cursor is not None
    assert cursor["cursor_offset"] == 42
    assert cursor["last_message_id"] == "msg-42"

    # Bus events CRUD
    event_id = store.append_event(
        "send",
        conversation_id="cid-alpha",
        slot="slot-1",
        payload={"seq": 1},
    )
    assert isinstance(event_id, int)
    assert event_id > 0

    events = store.list_events(conversation_id="cid-alpha", event_type="send", limit=10)
    assert len(events) == 1
    assert events[0]["event_type"] == "send"
    assert events[0]["conversation_id"] == "cid-alpha"


def test_legacy_json_migration_and_projection(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    inbox_dir = ops_dir / "bus_inbox"
    shifts_dir.mkdir(parents=True)
    inbox_dir.mkdir(parents=True)

    card_payload = {
        "conversation_id": "cid-legacy-1",
        "slot": "slot-9",
        "level": "L2",
        "role": "author",
        "status": "active",
        "parent_cid": "cid-root",
    }
    (shifts_dir / "cid-legacy-1.json").write_text(
        json.dumps(card_payload),
        encoding="utf-8",
    )
    (inbox_dir / "cid-legacy-1.cursor.json").write_text(
        json.dumps(
            {
                "consumer_cid": "cid-legacy-1",
                "cursor_offset": 7,
                "last_message_id": "msg-7",
            }
        ),
        encoding="utf-8",
    )

    first = migrate_legacy_json_to_store(ops_dir=ops_dir)
    second = migrate_legacy_json_to_store(ops_dir=ops_dir)
    assert isinstance(first, dict)
    assert isinstance(second, dict)

    store = BusStateStore(ops_dir=ops_dir)
    migrated_card = store.get_shift_card("cid-legacy-1")
    assert migrated_card is not None
    assert migrated_card["slot"] == "slot-9"

    migrated_cursor = store.get_inbox_cursor("cid-legacy-1")
    assert migrated_cursor is not None
    assert migrated_cursor["cursor_offset"] == 7

    out_dir = tmp_path / "projected_shifts"
    projected_path = project_card_json("cid-legacy-1", shifts_dir=out_dir, ops_dir=ops_dir)
    assert projected_path is not None
    assert projected_path.exists()
    projected_data = json.loads(projected_path.read_text(encoding="utf-8"))
    assert projected_data["conversation_id"] == "cid-legacy-1"

    assert _find_double_lock_files(tmp_path) == []


def test_64_worker_concurrency_stress(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    db_path = ops_dir / "swarm_state.db"
    store = BusStateStore(db_path)
    store.initialize()

    worker_count = 64
    barrier = threading.Barrier(worker_count)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def worker(idx: int) -> None:
        cid = f"cid-w-{idx}"
        res_key = f"res-w-{idx % 8}"
        try:
            barrier.wait(timeout=15)
            store.upsert_shift_card(
                {
                    "conversation_id": cid,
                    "slot": f"slot-{idx}",
                    "status": "active",
                }
            )
            store.acquire_lease(res_key, cid, ttl_s=30.0)
            store.upsert_inbox_cursor(cid, idx, last_message_id=f"msg-{idx}")
            store.append_event(
                "stress",
                conversation_id=cid,
                slot=f"slot-{idx}",
                payload={"worker": idx},
            )
            fetched = store.get_shift_card(cid)
            assert fetched is not None
            assert fetched["conversation_id"] == cid
            store.release_lease(res_key, owner_cid=cid)
        except BaseException as exc:  # noqa: BLE001
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(worker_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
        assert not t.is_alive(), "Worker thread timed out"

    assert errors == [], f"Unexpected concurrency errors: {errors!r}"

    events = store.list_events(event_type="stress", limit=worker_count * 2)
    assert len(events) == worker_count
    assert _find_double_lock_files(tmp_path) == []


def test_entrypoint_wiring_smoke(tmp_path: Path) -> None:
    for mod in (send, launch, retire):
        src = inspect.getsource(mod)
        assert "record_bus_event_safe" in src or "state_store" in src

    ops_dir = tmp_path / ".ops"
    event_id = record_bus_event_safe(
        "smoke",
        conversation_id="cid-smoke",
        slot="slot-0",
        payload={"ok": True},
        ops_dir=ops_dir,
    )
    assert isinstance(event_id, int)
    assert event_id > 0

    store = BusStateStore(ops_dir=ops_dir)
    events = store.list_events(conversation_id="cid-smoke", event_type="smoke", limit=5)
    assert len(events) == 1
    assert events[0]["event_type"] == "smoke"


def test_live_retire_entrypoint_records_wal_event(tmp_path: Path, capsys) -> None:
    import argparse

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(
        repo_root=str(tmp_path),
        repo=None,
        ops_dir=str(ops_dir),
        conversation_id="cid-live-retire",
        slot="slot-live-retire",
        handoff="",
        message="",
        dry_run=True,
        archive=False,
        json=True,
        preserve_daemons=True,
        kill_daemons=False,
    )
    rc = retire.cmd_retire(args)
    assert isinstance(rc, int)

    captured = capsys.readouterr()
    meta_lines = [line.strip() for line in captured.err.splitlines() if line.strip()]
    assert meta_lines, "Expected JSON metadata on stderr when --json is set"
    meta = json.loads(meta_lines[-1])
    assert isinstance(meta.get("state_store_event_id"), int)
    assert meta["state_store_event_id"] > 0

    store = BusStateStore(ops_dir=ops_dir)
    events = store.list_events(
        conversation_id="cid-live-retire",
        event_type="retire",
        limit=5,
    )
    assert len(events) == 1
    assert events[0]["slot"] == "slot-live-retire"
    assert events[0]["event_type"] == "retire"
