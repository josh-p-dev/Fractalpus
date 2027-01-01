"""Behavioral tests for ET-2 (#8844): Bus DLQ & idempotent handoff replay engine."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus import send as bus_send
from fractalpus.scale_ops.bus_dlq_replay import (
    BusDLQReplayEngine,
    compute_envelope_digest,
    enqueue_dead_letter,
    load_pending,
    replay_dlq,
)


def _sample_envelope(index: int) -> dict[str, Any]:
    return {
        "to": f"@worker-{index}",
        "kind": "handoff",
        "message": f"dispatch task {index}",
        "payload": {"task_id": index, "nested": {"b": 2, "a": 1}},
        "sender_cid": "cid-parent-001",
        "sender_slot": "slot-0",
        "correlation_id": f"corr-{index}",
        "idempotency_key": f"idem-{index}",
    }


def test_crash_mid_replay_resumes_exact_once_for_100_handoffs(tmp_path: Path) -> None:
    dlq_path = tmp_path / "bus" / "dlq.jsonl"
    engine = BusDLQReplayEngine(dlq_path=dlq_path)
    total_handoffs = 100
    crash_after = 40
    expected_remaining = total_handoffs - crash_after

    expected_digests: list[str] = []
    for idx in range(total_handoffs):
        receipt = engine.enqueue(_sample_envelope(idx), error=f"timeout-{idx}")
        assert receipt["ok"] is True
        assert receipt["enqueued"] is True
        assert receipt["deduplicated"] is False
        expected_digests.append(receipt["digest"])

    assert len(engine.load_pending()) == len(expected_digests)
    assert engine.verify_integrity()["ok"] is True

    delivered: list[str] = []

    def _deliver_then_crash(entry: dict[str, Any]) -> dict[str, Any]:
        if len(delivered) == crash_after:
            raise RuntimeError("simulated crash after 40 deliveries")
        delivered.append(entry["digest"])
        return {"ok": True}

    first_report = engine.replay(_deliver_then_crash, stop_on_error=True)
    assert first_report["ok"] is False
    assert first_report["stopped_on_error"] is True
    assert first_report["acked"] == crash_after
    assert first_report["failed"] == 1
    assert first_report["remaining"] == expected_remaining
    assert len(delivered) == crash_after

    # Instantiate a completely fresh engine from disk to verify crash durability.
    recovered_engine = BusDLQReplayEngine(dlq_path=dlq_path)
    pending_after_crash = recovered_engine.load_pending()
    assert len(pending_after_crash) == expected_remaining
    # Entry 41 recorded retry_count == 1 and last_error before stopping.
    assert pending_after_crash[0]["retry_count"] == 1
    assert "simulated crash" in pending_after_crash[0]["last_error"]
    assert pending_after_crash[0]["last_attempt_at"] != ""

    second_report = replay_dlq(
        lambda entry: (delivered.append(entry["digest"]) or {"ok": True}),
        dlq_path=dlq_path,
    )
    assert second_report["ok"] is True
    assert second_report["acked"] == expected_remaining
    assert second_report["failed"] == 0
    assert second_report["remaining"] == 0

    assert len(delivered) == len(expected_digests)
    assert len(set(delivered)) == len(expected_digests)
    assert delivered == expected_digests
    assert load_pending(dlq_path=dlq_path) == []

    # Re-running replay on an already-acked queue delivers nothing.
    extra_calls: list[str] = []
    third_report = replay_dlq(
        lambda entry: (extra_calls.append(entry["digest"]) or True),
        dlq_path=dlq_path,
    )
    assert third_report["ok"] is True
    assert third_report["attempted"] == 0
    assert extra_calls == []


def test_duplicate_enqueue_deduplicates_by_sha384_digest(tmp_path: Path) -> None:
    dlq_path = tmp_path / "bus" / "dlq.jsonl"
    env_a = _sample_envelope(7)
    # Reordered nested dict keys must produce the exact same SHA-384 digest.
    env_b = {
        **env_a,
        "payload": {"nested": {"a": 1, "b": 2}, "task_id": 7},
    }

    digest_a = compute_envelope_digest(env_a)
    digest_b = compute_envelope_digest(env_b)
    expected_sha384_hex_len = 96
    assert len(digest_a) == expected_sha384_hex_len
    assert digest_a == digest_b

    first = enqueue_dead_letter(env_a, error="initial failure", dlq_path=dlq_path)
    assert first["ok"] is True
    assert first["enqueued"] is True
    assert first["deduplicated"] is False
    assert first["digest"] == digest_a

    engine = BusDLQReplayEngine(dlq_path=dlq_path)
    engine.record_failure(digest_a, "retry failure 1")

    duplicate = enqueue_dead_letter(env_b, error="duplicate failure", dlq_path=dlq_path)
    assert duplicate["ok"] is True
    assert duplicate["enqueued"] is False
    assert duplicate["deduplicated"] is True
    assert duplicate["digest"] == digest_a
    # Existing retry metadata is preserved across duplicate enqueues.
    assert duplicate["entry"]["retry_count"] == 1
    assert duplicate["entry"]["last_error"] == "retry failure 1"

    pending = load_pending(dlq_path=dlq_path)
    assert len(pending) == 1
    assert pending[0]["digest"] == digest_a


def test_corrupt_trailing_jsonl_line_recovers_without_losing_entries(tmp_path: Path) -> None:
    dlq_path = tmp_path / "bus" / "dlq.jsonl"
    engine = BusDLQReplayEngine(dlq_path=dlq_path)

    r1 = engine.enqueue(_sample_envelope(1), error="err-1")
    r2 = engine.enqueue(_sample_envelope(2), error="err-2")

    # Simulate a torn/truncated trailing write during a crash.
    with dlq_path.open("ab") as handle:
        handle.write(b'{"schema_version":"1.0","digest":"trunc')

    integrity_before = engine.verify_integrity()
    assert integrity_before["ok"] is False
    assert integrity_before["skipped_corrupt_lines"] == 1
    assert integrity_before["entry_count"] == 2

    pending = engine.load_pending()
    assert [e["digest"] for e in pending] == [r1["digest"], r2["digest"]]

    # Enqueuing a new entry heals the corrupt tail while preserving prior entries.
    r3 = engine.enqueue(_sample_envelope(3), error="err-3")
    assert r3["enqueued"] is True

    integrity_after = engine.verify_integrity()
    assert integrity_after["ok"] is True
    assert integrity_after["skipped_corrupt_lines"] == 0
    assert integrity_after["entry_count"] == 3
    assert [e["digest"] for e in engine.load_pending()] == [
        r1["digest"],
        r2["digest"],
        r3["digest"],
    ]


def test_bomless_utf8_persistence_for_dlq_and_state(tmp_path: Path) -> None:
    dlq_path = tmp_path / "bus" / "dlq.jsonl"
    engine = BusDLQReplayEngine(dlq_path=dlq_path)
    receipt = engine.enqueue(_sample_envelope(42), error="utf8 check \u2014 ok")
    engine.ack(receipt["digest"])

    dlq_bytes = dlq_path.read_bytes()
    state_bytes = engine.state_path.read_bytes()
    assert not dlq_bytes.startswith(b"\xef\xbb\xbf")
    assert not state_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in dlq_bytes
    assert b"\r\n" not in state_bytes

    dlq_entry = json.loads(dlq_bytes.decode("utf-8").splitlines()[0])
    state_obj = json.loads(state_bytes.decode("utf-8"))
    assert dlq_entry["digest"] == receipt["digest"]
    assert receipt["digest"] in state_obj["acked"]
    assert state_obj["entries"][receipt["digest"]]["acked_at"] != ""


def test_bus_send_failed_handoff_enqueues_and_replays(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setattr(
        "fractalpus.comms.router.send_comms_message",
        lambda **_kw: {"ok": False, "error": "recipient_offline"},
    )

    args = argparse.Namespace(
        to="@l1",
        kind="status",
        ops_dir=str(ops_dir),
        payload_json='{"wave": "et2"}',
        priority="normal",
        message="handoff payload",
        msg="",
        from_cid="cid-sender",
        from_slot="slot-1",
        from_role="worker",
        correlation_id="corr-live-1",
        idempotency_key="idem-live-1",
        ttl_s=60,
        wave_complete=False,
    )
    rc = bus_send._handle_send(args)
    assert rc == 1
    out = json.loads(capsys.readouterr().out.strip())
    expected_sha384_hex_len = 96
    assert out["ok"] is False
    assert out["dlq_enqueued"] is True
    assert len(out["dlq_digest"]) == expected_sha384_hex_len

    pending = load_pending(ops_dir=ops_dir)
    assert len(pending) == 1
    assert pending[0]["digest"] == out["dlq_digest"]
    assert pending[0]["envelope"]["to"] == "@l1"

    replayed: list[str] = []
    report = bus_send.replay_failed_handoffs(
        deliver_fn=lambda entry: (replayed.append(entry["digest"]) or {"ok": True}),
        ops_dir=ops_dir,
    )
    assert report["ok"] is True
    assert report["acked"] == 1
    assert report["remaining"] == 0
    assert replayed == [out["dlq_digest"]]
    assert load_pending(ops_dir=ops_dir) == []
