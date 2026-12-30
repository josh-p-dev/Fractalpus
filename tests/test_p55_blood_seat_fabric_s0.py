"""Tests for Pure-Blood S0 seat fabric bridge and temporal event ordering."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.seat_lease_bridge import (
    SeatFabricS0Client,
    check_seat_conflict,
    discover_seat_fabric_s0_binary,
    expire_stale_leases,
)
from fractalpus.ghost_hands.temporal_ring import (
    TemporalAVRingBuffer,
    order_temporal_events,
)


def _run_seat_lifecycle(client: SeatFabricS0Client, expected_backend: str) -> None:
    base_now = 1_700_000_000_000
    seat_count = 28
    tokens: list[tuple[str, str]] = []

    for i in range(seat_count):
        agent_id = f"agent-{i}"
        seat_id = f"seat-{i}"
        res = client.acquire_lease(
            agent_id=agent_id,
            seat_id=seat_id,
            hwnd=f"0x{i + 1:x}",
            profile_dir=f"/profiles/seat-{i}",
            ttl_ms=5_000,
            now_ms=base_now,
        )
        assert res["ok"] is True
        assert res["status"] == "GRANTED"
        assert res["backend"] == expected_backend
        tokens.append((res["lease"]["lease_token"], agent_id))

    # Conflict detection on occupied seat.
    conflict = client.check_conflict(seat_id="seat-10", now_ms=base_now + 100)
    assert conflict["ok"] is True
    assert conflict["conflict"] is True
    assert conflict["holder_agent_id"] == "agent-10"
    assert conflict["backend"] == expected_backend

    clear = client.check_conflict(seat_id="seat-unoccupied", now_ms=base_now + 100)
    assert clear["ok"] is True
    assert clear["conflict"] is False

    # Conflicting acquire must be rejected.
    denied = client.acquire_lease(
        agent_id="intruder",
        seat_id="seat-10",
        ttl_ms=5_000,
        now_ms=base_now + 100,
    )
    assert denied["ok"] is False
    assert denied["status"] == "LEASE_CONFLICT"

    # Renew one lease so it outlives the expiration sweep.
    keep_token, keep_agent = tokens[0]
    renewed = client.renew_lease(
        lease_token=keep_token,
        agent_id=keep_agent,
        ttl_ms=20_000,
        now_ms=base_now + 1_000,
    )
    assert renewed["ok"] is True
    assert renewed["status"] == "RENEWED"

    # Expire all stale leases (all except seat-0).
    exp = client.expire_stale_leases(now_ms=base_now + 10_000)
    assert exp["ok"] is True
    assert exp["expired_count"] == seat_count - 1
    assert exp["active_count"] == 1
    assert exp["backend"] == expected_backend

    # Release the surviving lease.
    released = client.release_lease(lease_token=keep_token, agent_id=keep_agent)
    assert released["ok"] is True
    assert released["status"] == "RELEASED"


def test_seat_fabric_s0_python_fallback_lifecycle() -> None:
    with SeatFabricS0Client(force_fallback=True) as client:
        _run_seat_lifecycle(client, "python_fallback")


def test_seat_fabric_s0_top_level_helpers_fallback() -> None:
    with SeatFabricS0Client(force_fallback=True) as client:
        acq = client.acquire_lease(
            agent_id="helper-agent",
            seat_id="helper-seat",
            ttl_ms=1_000,
            now_ms=10_000,
        )
        assert acq["ok"] is True
        conflict = check_seat_conflict(seat_id="helper-seat", now_ms=10_500, client=client)
        assert conflict["conflict"] is True
        exp = expire_stale_leases(now_ms=12_000, client=client)
        assert exp["expired_count"] == 1
        clear = check_seat_conflict(seat_id="helper-seat", now_ms=12_000, client=client)
        assert clear["conflict"] is False


def test_seat_fabric_s0_native_binary_lifecycle_if_present() -> None:
    binary = discover_seat_fabric_s0_binary()
    if binary is None:
        pytest.skip("seat_fabric_s0 native binary not built in this environment")
    with SeatFabricS0Client() as client:
        assert client.binary_path is not None
        _run_seat_lifecycle(client, "blood_s0")


def _sample_events() -> list[dict[str, object]]:
    return [
        {"timestamp_us": 300, "seq": 1, "seat_id": "s1", "event_id": "e4"},
        {"timestamp_us": 100, "seq": 2, "seat_id": "s1", "event_id": "e2"},
        {"timestamp_us": 100, "seq": 1, "seat_id": "s2", "event_id": "e3"},
        {"timestamp_us": 100, "seq": 1, "seat_id": "s1", "event_id": "e1b"},
        {"timestamp_us": 100, "seq": 1, "seat_id": "s1", "event_id": "e1a"},
        {"timestamp_us": 50, "seq": 0, "seat_id": "s0", "event_id": "old"},
    ]


def test_order_temporal_events_python_fallback() -> None:
    res = order_temporal_events(_sample_events(), cutoff_us=100, force_fallback=True)
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    ids = [ev["event_id"] for ev in res["events"]]
    assert ids == ["e1a", "e1b", "e3", "e2", "e4"]


def test_order_temporal_events_native_parity_if_present() -> None:
    binary = discover_seat_fabric_s0_binary()
    if binary is None:
        pytest.skip("seat_fabric_s0 native binary not built in this environment")
    fb = order_temporal_events(_sample_events(), cutoff_us=100, force_fallback=True)
    native = order_temporal_events(_sample_events(), cutoff_us=100, force_fallback=False)
    assert native["ok"] is True
    assert native["backend"] == "blood_s0"
    assert [ev["event_id"] for ev in native["events"]] == [
        ev["event_id"] for ev in fb["events"]
    ]


def test_temporal_av_ring_buffer_push_and_stats() -> None:
    ring = TemporalAVRingBuffer(max_ram_bytes=1024 * 1024, window_seconds=5.0)
    ring.push_video_frame(b"\x00" * (4 * 4 * 4), width=4, height=4, timestamp_us=1_000_000)
    ring.push_audio_chunk([0.0] * 16, sample_rate_hz=48000, channels=2, timestamp_us=1_000_000)
    stats = ring.stats()
    assert stats["video_frames"] == 1
    assert stats["audio_chunks"] == 1
    assert stats["ram_bytes_used"] > 0
