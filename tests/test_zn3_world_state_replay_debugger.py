"""Tests for the deterministic world-state replay debugger (ZN-3 #7825)."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import json

import pytest

from fractalpus.world_fabric.multi_seat_coherence_broker import MultiSeatCoherenceBroker
from fractalpus.world_fabric.perceptual_dedup_broker import (
    DEFAULT_HOSTED_JEV_MODEL,
    FrameTileDigest,
)
from fractalpus.world_fabric.world_state_replay_debugger import (
    GENESIS_DIGEST,
    TransitionRecord,
    WorldStateReplayDebugger,
    apply_transition,
    canonical_json,
    sha256_hex,
)


def _make_clock(start: float = 100.0, step: float = 1.0):
    current = [start]

    def _tick() -> float:
        val = current[0]
        current[0] += step
        return val

    return _tick


def test_monotonic_sequence_ids_and_hash_chain_sealing() -> None:
    dbg = WorldStateReplayDebugger(clock=_make_clock(10.0, 0.5))

    assert dbg.head_digest == GENESIS_DIGEST
    assert dbg.transition_count == 0
    assert dbg.jev_model == DEFAULT_HOSTED_JEV_MODEL

    r0 = dbg.record(
        "tile_invalidated",
        surface_id="surf-1",
        tile_key="0,0",
        epoch=1,
        payload={"reason": "dirty"},
    )
    r1 = dbg.record(
        "fanout_write_accepted",
        surface_id="surf-1",
        tile_key="0,0",
        epoch=1,
        payload={"content_hash": "abc"},
    )
    r2 = dbg.record(
        "custom_event",
        surface_id="surf-1",
        payload={"note": "ok"},
    )

    assert [r0.sequence_id, r1.sequence_id, r2.sequence_id] == [0, 1, 2]
    assert r0.prev_digest == GENESIS_DIGEST
    assert r1.prev_digest == r0.digest
    assert r2.prev_digest == r1.digest
    assert dbg.head_digest == r2.digest
    assert dbg.transition_count == 3

    expected_r0_digest = sha256_hex(
        canonical_json(
            {
                "sequence_id": 0,
                "kind": "tile_invalidated",
                "surface_id": "surf-1",
                "tile_key": "0,0",
                "seat_id": None,
                "epoch": 1,
                "payload": {"reason": "dirty"},
                "prev_digest": GENESIS_DIGEST,
                "jev_model": DEFAULT_HOSTED_JEV_MODEL,
                "timestamp": 10.0,
            }
        )
    )
    assert r0.digest == expected_r0_digest


def test_verify_chain_detects_tampering_and_gaps() -> None:
    dbg = WorldStateReplayDebugger(clock=_make_clock(1.0, 1.0))
    dbg.record("tile_invalidated", surface_id="s1", tile_key="t1", epoch=1, payload={"n": 1})
    dbg.record("fanout_write_accepted", surface_id="s1", tile_key="t1", epoch=1, payload={"n": 2})
    dbg.record("fanout_stale_dropped", surface_id="s1", tile_key="t1", epoch=1, payload={"n": 3})

    clean = dbg.verify_chain()
    assert clean.valid is True
    assert clean.checked_count == 3
    assert clean.broken_at_sequence_id is None

    records = list(dbg.transitions())

    # Tampered payload
    bad_payload = list(records)
    bad_payload[1] = dataclasses.replace(records[1], payload={"n": 999})
    res_payload = dbg.verify_chain(bad_payload)
    assert res_payload.valid is False
    assert res_payload.broken_at_sequence_id == 1
    assert res_payload.reason == "record_digest_mismatch"

    # Altered digest
    bad_digest = list(records)
    bad_digest[0] = dataclasses.replace(records[0], digest="f" * 64)
    res_digest = dbg.verify_chain(bad_digest)
    assert res_digest.valid is False
    assert res_digest.broken_at_sequence_id == 0
    assert res_digest.reason == "record_digest_mismatch"

    # Broken prev_digest link
    bad_prev = list(records)
    bad_prev[2] = dataclasses.replace(records[2], prev_digest="a" * 64)
    res_prev = dbg.verify_chain(bad_prev)
    assert res_prev.valid is False
    assert res_prev.broken_at_sequence_id == 2
    assert res_prev.reason == "prev_digest_mismatch"

    # Non-monotonic / gap sequence ID
    gap = [records[0], dataclasses.replace(records[2], sequence_id=2)]
    res_gap = dbg.verify_chain(gap)
    assert res_gap.valid is False
    assert res_gap.broken_at_sequence_id == 2
    assert "non_monotonic_sequence_id" in (res_gap.reason or "")


def test_snapshot_checkpoint_replay_matches_full_genesis_replay() -> None:
    dbg = WorldStateReplayDebugger(clock=_make_clock(5.0, 1.0))
    dbg.record("tile_invalidated", surface_id="s1", tile_key="0,0", epoch=1)
    dbg.record(
        "fanout_resolved",
        surface_id="s1",
        tile_key="0,0",
        seat_id="seat-a",
        epoch=1,
        payload={"fanout_hits": 2, "fanout_misses": 1, "avoided_hosted_jev_calls": 2},
    )
    cp = dbg.create_checkpoint("mid-state")
    assert dbg.checkpoint_count == 1
    assert cp.checkpoint_id == "mid-state"
    assert cp.sequence_id == 1

    dbg.record("surface_invalidated", surface_id="s1", epoch=2)
    dbg.record("fanout_write_accepted", surface_id="s1", tile_key="0,1", epoch=2)
    dbg.record("fanout_write_stale_dropped", surface_id="s1", tile_key="0,1", epoch=1)
    dbg.record("unknown_probe_event", surface_id="s1", payload={"x": 42})

    full_replay = dbg.replay()
    cp_replay = dbg.replay(checkpoint=cp)

    assert full_replay.matched is True
    assert cp_replay.matched is True
    assert full_replay.final_sequence_id == 5
    assert cp_replay.final_sequence_id == 5
    assert cp_replay.replayed_count == 4
    assert cp_replay.final_state_digest == full_replay.final_state_digest
    assert cp_replay.final_state == full_replay.final_state
    assert cp_replay.final_state["event_counts"]["unknown_probe_event"] == 1


def test_export_import_json_round_trip_and_invalid_payload_rejection() -> None:
    dbg = WorldStateReplayDebugger(clock=_make_clock(10.0, 0.25))
    dbg.record("tile_invalidated", surface_id="s1", tile_key="1,1", epoch=1, payload={"r": "a"})
    dbg.create_checkpoint("cp-a")
    dbg.record("fanout_write_accepted", surface_id="s1", tile_key="1,1", epoch=1)

    raw_json = dbg.export_json()
    restored = WorldStateReplayDebugger.from_json(raw_json)

    assert restored.jev_model == dbg.jev_model
    assert restored.head_digest == dbg.head_digest
    assert restored.transition_count == dbg.transition_count
    assert restored.checkpoint_count == dbg.checkpoint_count
    assert restored.current_state() == dbg.current_state()
    assert restored.verify_chain().valid is True

    # Malformed JSON
    with pytest.raises(ValueError):
        WorldStateReplayDebugger.from_json("{not-json")

    # Wrong schema version
    parsed = json.loads(raw_json)
    parsed["schema_version"] = "99.0"
    with pytest.raises(ValueError):
        WorldStateReplayDebugger.from_dict(parsed)

    # Corrupted head_digest
    parsed_bad_head = json.loads(raw_json)
    parsed_bad_head["head_digest"] = "0" * 64
    with pytest.raises(ValueError):
        WorldStateReplayDebugger.from_dict(parsed_bad_head)

    # Corrupted checkpoint digest
    parsed_bad_cp = json.loads(raw_json)
    parsed_bad_cp["checkpoints"][0]["state_digest"] = "e" * 64
    with pytest.raises(ValueError):
        WorldStateReplayDebugger.from_dict(parsed_bad_cp)


def test_replay_match_and_divergence_detection() -> None:
    dbg = WorldStateReplayDebugger(clock=_make_clock(0.0, 1.0))
    dbg.record("fanout_write_accepted", surface_id="s1", tile_key="a", epoch=1)
    dbg.record("fanout_write_accepted", surface_id="s1", tile_key="b", epoch=1)
    expected_digest = dbg.current_state_digest()
    clean_records = dbg.transitions()

    # Exact match
    ok = dbg.replay(expected_final_digest=expected_digest, expected_records=clean_records)
    assert ok.matched is True
    assert ok.divergence is None

    # Mismatched expected_final_digest
    bad_final = dbg.replay(expected_final_digest="d" * 64)
    assert bad_final.matched is False
    assert bad_final.divergence is not None
    assert bad_final.divergence.reason == "expected_final_digest_mismatch"

    # Divergence against expected_records (different event kind / digest)
    other = WorldStateReplayDebugger(clock=_make_clock(0.0, 1.0))
    other.record("fanout_write_accepted", surface_id="s1", tile_key="a", epoch=1)
    other.record("fanout_stale_dropped", surface_id="s1", tile_key="b", epoch=1)
    diverged = dbg.replay(expected_records=other.transitions())
    assert diverged.matched is False
    assert diverged.divergence is not None
    assert diverged.divergence.sequence_id == 1
    assert diverged.divergence.expected_digest == other.transitions()[1].digest
    assert diverged.divergence.actual_digest == clean_records[1].digest

    # Custom reducer producing state divergence
    def _bad_reducer(state: dict[str, object], record: TransitionRecord) -> dict[str, object]:
        out = apply_transition(state, record)
        if record.sequence_id == 0:
            out["fanout_writes"] = int(out["fanout_writes"]) + 5
        return out

    reduced_div = dbg.replay(expected_records=clean_records, reducer=_bad_reducer)
    assert reduced_div.matched is False
    assert reduced_div.divergence is not None
    assert reduced_div.divergence.sequence_id == 0
    assert reduced_div.divergence.reason == "state_divergence"


def test_thread_safety_under_concurrent_recording_and_checkpointing() -> None:
    dbg = WorldStateReplayDebugger()
    threads = 8
    per_thread = 25

    def _worker(worker_id: int) -> None:
        for i in range(per_thread):
            dbg.record(
                "fanout_write_accepted",
                surface_id=f"surf-{worker_id}",
                tile_key=f"tile-{i}",
                seat_id=f"seat-{worker_id}",
                epoch=i,
            )
            if i % 10 == 0:
                dbg.create_checkpoint()

    with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as pool:
        futures = [pool.submit(_worker, wid) for wid in range(threads)]
        for fut in futures:
            fut.result()

    expected_total = threads * per_thread
    assert dbg.transition_count == expected_total
    assert dbg.checkpoint_count == threads * 3
    verification = dbg.verify_chain()
    assert verification.valid is True
    assert verification.checked_count == expected_total
    replay = dbg.replay()
    assert replay.matched is True
    assert replay.final_state["fanout_writes"] == expected_total


def test_multi_seat_coherence_broker_wiring_and_honest_replay_parity() -> None:
    clock = _make_clock(50.0, 0.1)
    custom_debugger = WorldStateReplayDebugger(clock=clock)
    broker = MultiSeatCoherenceBroker(replay_debugger=custom_debugger, clock=clock)
    assert broker.replay_debugger is custom_debugger

    # Default debugger also works automatically
    default_broker = MultiSeatCoherenceBroker(clock=_make_clock(1.0, 1.0))
    assert isinstance(default_broker.replay_debugger, WorldStateReplayDebugger)
    assert default_broker.replay_debugger.jev_model == DEFAULT_HOSTED_JEV_MODEL

    broker.subscribe("seat-1", "desk-1")
    broker.subscribe("seat-2", "desk-1")
    broker.subscribe("seat-3", "desk-1")

    # Resolve miss + hit
    d1 = FrameTileDigest(surface_id="desk-1", tile_key="0,0", content_hash="h1", seat_id="seat-1")
    res_miss = broker.resolve_and_fanout(d1, lambda: {"ok": True})
    assert res_miss.fanout_receipt.fanout_misses == 1
    assert res_miss.fanout_receipt.fanout_hits == 2

    res_hit = broker.resolve_and_fanout(d1, lambda: {"ok": False})
    assert res_hit.fanout_receipt.fanout_misses == 0
    assert res_hit.fanout_receipt.fanout_hits == 3

    # Invalidate tile and verify notified seats recorded
    tile_evt = broker.invalidate_tile("desk-1", "0,0", reason="cursor_move")
    assert tile_evt.notified_seats == ("seat-1", "seat-2", "seat-3")

    # Fanout write accepted + stale drop
    assert broker.record_fanout_write("desk-1", "0,0", 1, "h2", {"v": 2}) is True
    assert broker.record_fanout_write("desk-1", "0,0", 0, "h0", {"v": 0}) is False

    # Pre-check stale drop in resolve_and_fanout
    d_stale = FrameTileDigest(
        surface_id="desk-1", tile_key="0,0", content_hash="h-old", seat_id="seat-2"
    )
    res_stale = broker.resolve_and_fanout(d_stale, lambda: {"bad": True}, expected_epoch=0)
    assert res_stale.stale_dropped is True

    # Surface invalidation
    surf_evt = broker.invalidate_surface("desk-1", reason="window_resize")
    assert surf_evt.epoch == 2

    replay = broker.replay_debugger.replay()
    snap = broker.snapshot()

    assert replay.matched is True
    assert replay.chain_verification.valid is True
    assert replay.final_state["fanout_hits"] == snap.fanout_hits
    assert replay.final_state["fanout_misses"] == snap.fanout_misses
    assert replay.final_state["avoided_hosted_jev_calls"] == snap.avoided_hosted_jev_calls
    assert replay.final_state["invalidations"] == snap.coherence_invalidations
    assert replay.final_state["dirty_events_emitted"] == snap.dirty_tile_events_emitted
    assert replay.final_state["stale_epoch_drops"] == snap.stale_epoch_drops
    assert replay.final_state["fanout_writes"] == 1
    assert replay.final_state["tile_epochs"]["desk-1::0,0"] == 1
    assert replay.final_state["surface_epochs"]["desk-1"] == 2

    tile_records = [r for r in broker.replay_debugger.transitions() if r.kind == "tile_invalidated"]
    assert len(tile_records) == 1
    assert tile_records[0].payload["notified_seats"] == ["seat-1", "seat-2", "seat-3"]
    assert tile_records[0].jev_model == DEFAULT_HOSTED_JEV_MODEL

    # Type check on invalid replay_debugger
    with pytest.raises(TypeError):
        MultiSeatCoherenceBroker(replay_debugger="not-a-debugger")  # type: ignore[arg-type]
