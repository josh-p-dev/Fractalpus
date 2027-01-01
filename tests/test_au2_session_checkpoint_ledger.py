"""Behavioral and integration tests for deterministic multi-seat session checkpointing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.desktop_pool.multi_seat_lease_reaper import (
    SeatLeaseRecord,
    reap_multi_seat_leases,
)
from fractalpus.desktop_pool.session_checkpoint_ledger import (
    SESSION_CHECKPOINT_LEDGER_SCHEMA,
    SESSION_CHECKPOINT_SCHEMA,
    SessionCheckpointLedger,
    canonical_json_bytes,
    compute_sha256_hex,
)


def test_deterministic_hashing_and_checkpoint_ids() -> None:
    ledger_a = SessionCheckpointLedger()
    ledger_b = SessionCheckpointLedger()

    rec_a = ledger_a.record(
        seat_id="seat-1",
        lease_id="lease-a",
        holder_cid="cid-1",
        resource_kind="desktop",
        epoch=1,
        recorded_at_ms=1000,
        status="active",
        state={"b": 2, "a": 1},
    )
    rec_b = ledger_b.record(
        seat_id="seat-1",
        lease_id="lease-a",
        holder_cid="cid-1",
        resource_kind="desktop",
        epoch=1,
        recorded_at_ms=1000,
        status="active",
        state={"a": 1, "b": 2},
    )

    assert canonical_json_bytes({"b": 2, "a": 1}) == canonical_json_bytes({"a": 1, "b": 2})
    assert rec_a.schema == SESSION_CHECKPOINT_SCHEMA
    assert rec_a.state_hash == rec_b.state_hash
    assert rec_a.entry_hash == rec_b.entry_hash
    assert rec_a.checkpoint_id == rec_b.checkpoint_id
    assert rec_a.prev_hash == ""


def test_chain_integrity_and_tamper_detection(tmp_path: Path) -> None:
    ledger_path = tmp_path / "checkpoints.json"
    ledger = SessionCheckpointLedger(ledger_path)

    first = ledger.record(
        seat_id="seat-1",
        lease_id="lease-1",
        holder_cid="cid-1",
        epoch=1,
        recorded_at_ms=1000,
        state={"step": 1},
    )
    second = ledger.record(
        seat_id="seat-1",
        lease_id="lease-2",
        holder_cid="cid-1",
        epoch=2,
        recorded_at_ms=2000,
        state={"step": 2},
    )
    assert second.prev_hash == first.entry_hash

    report = ledger.verify()
    assert report.ok is True
    assert report.checked == 2
    assert report.valid == 2
    assert report.invalid == 0

    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert raw["schema"] == SESSION_CHECKPOINT_LEDGER_SCHEMA
    raw["entries"][1]["state"]["step"] = 999
    ledger_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    tampered = SessionCheckpointLedger.load(ledger_path)
    tampered_report = tampered.verify()
    assert tampered_report.ok is False
    assert tampered_report.valid == 1
    assert tampered_report.invalid == 1
    assert tampered_report.errors[0]["error"] == "state_hash_mismatch"


def test_prev_hash_mismatch_detected(tmp_path: Path) -> None:
    ledger_path = tmp_path / "chain.json"
    ledger = SessionCheckpointLedger(ledger_path)
    ledger.record(
        seat_id="seat-a",
        lease_id="lease-a",
        holder_cid="cid-a",
        epoch=1,
        recorded_at_ms=100,
        state={"ok": True},
    )
    ledger.record(
        seat_id="seat-a",
        lease_id="lease-b",
        holder_cid="cid-a",
        epoch=2,
        recorded_at_ms=200,
        state={"ok": False},
    )
    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    raw["entries"][1]["prev_hash"] = "0" * 64
    ledger_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    reloaded = SessionCheckpointLedger.load(ledger_path)
    report = reloaded.verify()
    assert report.ok is False
    assert report.errors[0]["error"] == "prev_hash_mismatch"


def test_entry_hash_mismatch_detected(tmp_path: Path) -> None:
    ledger_path = tmp_path / "entry_hash.json"
    ledger = SessionCheckpointLedger(ledger_path)
    ledger.record(
        seat_id="seat-x",
        lease_id="lease-x",
        holder_cid="cid-x",
        epoch=1,
        recorded_at_ms=500,
        state={"value": "alpha"},
    )
    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    raw["entries"][0]["reason"] = "tampered_reason"
    ledger_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    reloaded = SessionCheckpointLedger.load(ledger_path)
    report = reloaded.verify()
    assert report.ok is False
    assert report.errors[0]["error"] == "entry_hash_mismatch"


def test_list_latest_valid_and_replay() -> None:
    ledger = SessionCheckpointLedger()
    ledger.record(
        seat_id="seat-1",
        lease_id="l1",
        holder_cid="c1",
        epoch=1,
        recorded_at_ms=10,
        status="active",
        state={"k": 1},
    )
    ledger.record(
        seat_id="seat-2",
        lease_id="l2",
        holder_cid="c2",
        epoch=1,
        recorded_at_ms=20,
        status="reaped",
        state={"k": 2},
    )
    ledger.record(
        seat_id="seat-1",
        lease_id="l3",
        holder_cid="c1",
        epoch=2,
        recorded_at_ms=30,
        status="reaped",
        state={"k": 3},
    )
    ledger.record(
        seat_id="seat-1",
        lease_id="l4",
        holder_cid="c1",
        epoch=3,
        recorded_at_ms=40,
        status="active",
        state={"k": 4},
    )

    assert len(ledger.list_checkpoints(seat_id="seat-1")) == 3
    assert len(ledger.list_checkpoints(status="reaped")) == 2
    assert len(ledger.list_checkpoints(epoch=1)) == 2
    assert len(ledger.list_checkpoints(lease_id="l2")) == 1

    latest = ledger.latest_valid("seat-1")
    assert latest is not None
    assert latest.lease_id == "l4"

    latest_e2 = ledger.latest_valid("seat-1", epoch=2)
    assert latest_e2 is not None
    assert latest_e2.lease_id == "l3"

    replayed = ledger.replay("seat-1", from_epoch=2, to_epoch=3)
    assert [entry.lease_id for entry in replayed] == ["l3", "l4"]


def test_save_requires_path() -> None:
    ledger = SessionCheckpointLedger()
    with pytest.raises(ValueError, match="ledger_path is required"):
        ledger.save()


def test_reap_multi_seat_leases_records_checkpoints(tmp_path: Path) -> None:
    ledger_path = tmp_path / "reap_ledger.json"
    lock_root = tmp_path / "locks"
    lock_root.mkdir()
    stale_lock = lock_root / "stale.lock"
    stale_lock.write_text("locked", encoding="utf-8")

    ledger = SessionCheckpointLedger(ledger_path)

    def failing_desktop_reaper(_rec: SeatLeaseRecord, _reason: str) -> None:
        raise RuntimeError("desktop unavailable")

    leases = [
        SeatLeaseRecord(
            lease_id="lease-ok-lock",
            holder_cid="cid-1",
            pid=999999,
            expires_at_ms=100,
            status="active",
            resource_kind="lock",
            seat_id="seat-lock",
            lock_path=str(stale_lock),
            pid_alive=False,
            metadata={"epoch": 5},
        ),
        SeatLeaseRecord(
            lease_id="lease-fail-desktop",
            holder_cid="cid-2",
            pid=999998,
            expires_at_ms=100,
            status="active",
            resource_kind="desktop",
            seat_id="seat-desk",
            pid_alive=False,
            metadata={"epoch": 6},
        ),
        SeatLeaseRecord(
            lease_id="lease-keep",
            holder_cid="cid-3",
            pid=1234,
            expires_at_ms=999999,
            status="active",
            resource_kind="chrome",
            seat_id="seat-chrome",
            pid_alive=True,
            metadata={"epoch": 7},
        ),
    ]

    report = reap_multi_seat_leases(
        leases,
        now_ms=5000,
        lock_root=lock_root,
        desktop_reaper=failing_desktop_reaper,
        force_python=True,
        checkpoint_ledger=ledger,
    )
    assert report.reaped == 1
    assert report.failed == 1
    assert report.remaining_active == 1
    assert not stale_lock.exists()

    reloaded = SessionCheckpointLedger.load(ledger_path)
    integrity = reloaded.verify()
    assert integrity.ok is True
    assert integrity.checked == 2

    lock_ckpt = reloaded.latest_valid("seat-lock", epoch=5)
    assert lock_ckpt is not None
    assert lock_ckpt.status == "reaped"
    assert lock_ckpt.state["ok"] is True
    assert lock_ckpt.state_hash == compute_sha256_hex(lock_ckpt.state)

    desk_ckpt = reloaded.latest_valid("seat-desk", epoch=6)
    assert desk_ckpt is not None
    assert desk_ckpt.status == "failed"
    assert desk_ckpt.state["ok"] is False
    assert "RuntimeError" in desk_ckpt.state["error"]


def test_reap_dry_run_skips_checkpoint_recording(tmp_path: Path) -> None:
    ledger = SessionCheckpointLedger(tmp_path / "dry_run.json")
    report = reap_multi_seat_leases(
        [
            SeatLeaseRecord(
                lease_id="lease-dry",
                holder_cid="cid-1",
                pid=999999,
                expires_at_ms=10,
                status="active",
                resource_kind="lock",
                seat_id="seat-dry",
                pid_alive=False,
            )
        ],
        now_ms=1000,
        dry_run=True,
        force_python=True,
        checkpoint_ledger=ledger,
    )
    assert report.dry_run is True
    assert report.reaped == 1
    assert len(ledger) == 0
