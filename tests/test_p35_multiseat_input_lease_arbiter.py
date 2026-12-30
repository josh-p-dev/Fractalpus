"""P35-1 Multi-Seat Input Lease Arbiter stress & parity tests."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.ghost_hands.pool_scheduler import PoolScheduler
from fractalpus.ghost_hands.seat_lease_bridge import (
    BACKEND_PYTHON_FALLBACK,
    InputLeaseArbiterClient,
    acquire_input_lease,
    discover_input_lease_arbiter_binary,
    release_input_lease,
    renew_input_lease,
)

SEAT_COUNT = 256


def test_discover_input_lease_arbiter_binary_search_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Binary discovery locates expected build artifacts under fractalpus-native."""
    monkeypatch.setattr("fractalpus.ghost_hands.seat_lease_bridge.shutil.which", lambda _exe: None)
    assert discover_input_lease_arbiter_binary(repo_root=tmp_path) is None

    rel_dir = tmp_path / "fractalpus-native" / "input_lease_arbiter" / "target" / "release"
    rel_dir.mkdir(parents=True)
    exe_name = "input_lease_arbiter.exe" if os.name == "nt" else "input_lease_arbiter"
    exe = rel_dir / exe_name
    exe.write_bytes(b"stub")

    found = discover_input_lease_arbiter_binary(repo_root=tmp_path)
    assert found is not None
    assert found.name in ("input_lease_arbiter.exe", "input_lease_arbiter")


def test_atomic_all_or_nothing_conflict_rejection() -> None:
    """A conflict on any single resource rejects the entire lease without partial reservation."""
    with InputLeaseArbiterClient(force_fallback=True) as client:
        assert client.backend == BACKEND_PYTHON_FALLBACK
        base_ms = 1_000_000

        granted = client.acquire_lease(
            agent_id="agent-alpha",
            seat_id="seat-0",
            desktop_id="desk-0",
            hwnd="0x100",
            profile_dir="/profiles/0",
            input_channel="in-0",
            clipboard_slot="clip-0",
            ttl_ms=10_000,
            now_ms=base_ms,
        )
        assert granted["ok"] is True
        assert granted["status"] == "GRANTED"
        assert granted["backend"] == BACKEND_PYTHON_FALLBACK
        gen1 = granted["lease"]["generation"]
        token1 = granted["lease"]["lease_token"]

        for field, value, expected_kind in (
            ("desktop_id", "desk-0", "desktop"),
            ("hwnd", "0x100", "hwnd"),
            ("input_channel", "in-0", "input_channel"),
            ("clipboard_slot", "clip-0", "clipboard_slot"),
        ):
            kwargs = {
                "seat_id": f"seat-conflict-{field}",
                "desktop_id": f"desk-conflict-{field}",
                "hwnd": f"0x9{expected_kind[0]}",
                "profile_dir": f"/profiles/conflict-{field}",
                "input_channel": f"in-conflict-{field}",
                "clipboard_slot": f"clip-conflict-{field}",
                field: value,
            }
            denied = client.acquire_lease(
                agent_id="agent-beta",
                ttl_ms=10_000,
                now_ms=base_ms + 1,
                **kwargs,
            )
            assert denied["ok"] is False
            assert denied["status"] == "LEASE_CONFLICT"
            assert denied["conflict_resource_kind"] == expected_kind
            assert denied["conflict_resource_id"] == value
            assert denied["holder_agent_id"] == "agent-alpha"

        # Non-conflicting resources from the rejected attempts must remain free.
        reclaim = client.acquire_lease(
            agent_id="agent-gamma",
            seat_id="seat-conflict-desktop_id",
            desktop_id="desk-conflict-hwnd",
            hwnd="0x9c",
            profile_dir="/profiles/conflict-input_channel",
            input_channel="in-conflict-clipboard_slot",
            clipboard_slot="clip-conflict-desktop_id",
            ttl_ms=10_000,
            now_ms=base_ms + 2,
        )
        assert reclaim["ok"] is True
        assert reclaim["lease"]["generation"] > gen1

        assert client.release_lease(token1, "agent-alpha")["ok"] is True
        assert client.release_lease(reclaim["lease"]["lease_token"], "agent-gamma")["ok"] is True


def test_monotonic_fencing_renewal_and_ttl_expiry() -> None:
    """Generations strictly increase; expired leases are cleanly re-acquired."""
    with InputLeaseArbiterClient(force_fallback=True) as client:
        t0 = 2_000_000
        acq = acquire_input_lease(
            agent_id="agent-1",
            seat_id="seat-ttl",
            desktop_id="desk-ttl",
            hwnd="0x200",
            input_channel="in-ttl",
            clipboard_slot="clip-ttl",
            ttl_ms=500,
            now_ms=t0,
            client=client,
        )
        assert acq["ok"] is True
        token = acq["lease"]["lease_token"]
        gen1 = acq["lease"]["generation"]

        # Wrong agent cannot renew or release.
        assert renew_input_lease(token, "wrong-agent", ttl_ms=1000, now_ms=t0 + 100, client=client)["status"] == "TOKEN_MISMATCH"
        assert release_input_lease(token, "wrong-agent", client=client)["status"] == "TOKEN_MISMATCH"

        # Valid owner renewal extends expiry.
        ren = renew_input_lease(token, "agent-1", ttl_ms=1000, now_ms=t0 + 400, client=client)
        assert ren["ok"] is True
        assert ren["status"] == "RENEWED"
        assert ren["lease"]["expires_at_ms"] == t0 + 1400

        # Still locked before renewed expiry.
        blocked = acquire_input_lease(
            agent_id="agent-2",
            input_channel="in-ttl",
            ttl_ms=500,
            now_ms=t0 + 1000,
            client=client,
        )
        assert blocked["ok"] is False
        assert blocked["status"] == "LEASE_CONFLICT"

        # Cleanly re-acquired after expiry with strictly higher generation.
        reacq = acquire_input_lease(
            agent_id="agent-2",
            seat_id="seat-ttl",
            desktop_id="desk-ttl",
            hwnd="0x200",
            input_channel="in-ttl",
            clipboard_slot="clip-ttl",
            ttl_ms=500,
            now_ms=t0 + 1400,
            client=client,
        )
        assert reacq["ok"] is True
        assert reacq["lease"]["generation"] > gen1


def test_256_concurrent_seats_zero_bleed_via_pool_scheduler() -> None:
    """256 concurrent seats through PoolScheduler exhibit zero input/clipboard/focus bleed."""
    arbiter = InputLeaseArbiterClient(force_fallback=True)
    scheduler = PoolScheduler(":memory:", input_lease_arbiter=arbiter)
    try:
        barrier = threading.Barrier(SEAT_COUNT)
        base_ms = 3_000_000
        seen_generations: set[int] = set()
        seen_tokens: set[str] = set()
        lock = threading.Lock()
        active_resources: dict[str, str] = {}

        def _seat_worker(idx: int) -> dict[str, object]:
            agent_id = f"worker-{idx}"
            resources = {
                "seat_id": f"seat-{idx}",
                "desktop_id": f"desktop-{idx}",
                "hwnd": f"0x{idx + 1:x}",
                "profile_dir": f"/profiles/seat-{idx}",
                "input_channel": f"input-{idx}",
                "clipboard_slot": f"clipboard-{idx}",
            }
            barrier.wait(timeout=15.0)
            acq = scheduler.acquire_seat_input_lease(
                agent_id=agent_id,
                ttl_ms=30_000,
                now_ms=base_ms,
                **resources,
            )
            assert acq["ok"] is True, f"seat {idx} failed to acquire: {acq}"
            lease = acq["lease"]
            token = lease["lease_token"]
            gen = lease["generation"]

            with lock:
                assert token not in seen_tokens
                assert gen not in seen_generations
                seen_tokens.add(token)
                seen_generations.add(gen)
                for kind, res_id in resources.items():
                    key = f"{kind}:{res_id}"
                    assert key not in active_resources, f"bleed detected on {key}"
                    active_resources[key] = agent_id

            ren = scheduler.renew_seat_input_lease(token, agent_id, ttl_ms=30_000, now_ms=base_ms + 50)
            assert ren["ok"] is True

            with lock:
                for kind, res_id in resources.items():
                    active_resources.pop(f"{kind}:{res_id}", None)

            rel = scheduler.release_seat_input_lease(token, agent_id)
            assert rel["ok"] is True
            return {"idx": idx, "generation": gen, "token": token}

        with ThreadPoolExecutor(max_workers=SEAT_COUNT) as pool:
            results = list(pool.map(_seat_worker, range(SEAT_COUNT)))

        assert len(results) == SEAT_COUNT
        assert len(seen_generations) == SEAT_COUNT
        assert len(seen_tokens) == SEAT_COUNT
        assert not active_resources

        status = scheduler.input_lease_arbiter_status(now_ms=base_ms + 100)
        assert status["ok"] is True
        assert status["active_count"] == 0
        assert status["total_granted"] == SEAT_COUNT
        assert status["total_renewed"] == SEAT_COUNT
        assert status["total_released"] == SEAT_COUNT
        assert status["total_conflicts"] == 0
    finally:
        scheduler.close()
        arbiter.close()
