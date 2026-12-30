"""Behavioral tests for the Pure-Blood S0 Multi-Seat Lease Broker bridge & CLI."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import fractalpus.commands as commands_registry
from fractalpus.ghost_hands.seat_lease_bridge import (
    BACKEND_BLOOD_S0,
    BACKEND_PYTHON_FALLBACK,
    SeatLeaseBrokerClient,
    acquire_seat_lease,
    benchmark_broker,
    broker_status,
    discover_seat_lease_broker_binary,
    list_active_leases,
    ping_broker,
    release_seat_lease,
    renew_seat_lease,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_clients() -> list[tuple[str, bool]]:
    modes: list[tuple[str, bool]] = [(BACKEND_PYTHON_FALLBACK, True)]
    if discover_seat_lease_broker_binary(REPO_ROOT) is not None:
        modes.append((BACKEND_BLOOD_S0, False))
    return modes


def _run_lifecycle(client: SeatLeaseBrokerClient, expected_backend: str) -> None:
    pong = ping_broker(client=client)
    assert pong["ok"] is True
    assert pong["status"] == "PONG"
    assert pong["backend"] == expected_backend
    assert isinstance(pong["elapsed_ms"], float)
    assert pong["elapsed_ms"] >= 0.0

    # Disjoint acquires succeed simultaneously.
    a1 = acquire_seat_lease(
        "agent-1",
        seat_id="seat-1",
        hwnd="0x1001",
        profile_dir="/profiles/p1",
        ttl_ms=5000,
        now_ms=1000,
        client=client,
    )
    a2 = acquire_seat_lease(
        "agent-2",
        seat_id="seat-2",
        hwnd="0x1002",
        profile_dir="/profiles/p2",
        ttl_ms=5000,
        now_ms=1000,
        client=client,
    )
    assert a1["ok"] is True and a1["status"] == "GRANTED"
    assert a2["ok"] is True and a2["status"] == "GRANTED"
    assert a1["backend"] == expected_backend
    tok1 = a1["lease"]["lease_token"]
    tok2 = a2["lease"]["lease_token"]
    assert tok1 != tok2

    # Conflict on seat_id alone must reject atomically WITHOUT leaking hwnd/profile.
    c_seat = acquire_seat_lease(
        "agent-3",
        seat_id="seat-1",
        hwnd="0x9999",
        profile_dir="/profiles/unused-1",
        ttl_ms=5000,
        now_ms=1100,
        client=client,
    )
    assert c_seat["ok"] is False
    assert c_seat["status"] == "LEASE_CONFLICT"
    assert c_seat["conflict_resource_kind"] == "seat"
    assert c_seat["conflict_resource_id"] == "seat-1"
    assert c_seat["holder_agent_id"] == "agent-1"

    # Conflict on hwnd alone must reject atomically WITHOUT leaking seat/profile.
    c_hwnd = acquire_seat_lease(
        "agent-3",
        seat_id="seat-unused-2",
        hwnd="0x1001",
        profile_dir="/profiles/unused-2",
        ttl_ms=5000,
        now_ms=1100,
        client=client,
    )
    assert c_hwnd["ok"] is False
    assert c_hwnd["status"] == "LEASE_CONFLICT"
    assert c_hwnd["conflict_resource_kind"] == "hwnd"
    assert c_hwnd["conflict_resource_id"] == "0x1001"
    assert c_hwnd["holder_agent_id"] == "agent-1"

    # Conflict on profile_dir alone must reject atomically WITHOUT leaking seat/hwnd.
    c_prof = acquire_seat_lease(
        "agent-3",
        seat_id="seat-unused-3",
        hwnd="0x8888",
        profile_dir="/profiles/p1",
        ttl_ms=5000,
        now_ms=1100,
        client=client,
    )
    assert c_prof["ok"] is False
    assert c_prof["status"] == "LEASE_CONFLICT"
    assert c_prof["conflict_resource_kind"] == "profile"
    assert c_prof["conflict_resource_id"] == "/profiles/p1"
    assert c_prof["holder_agent_id"] == "agent-1"

    # None of the uncontested resources from the rejected partial requests were leaked.
    after_conflicts = acquire_seat_lease(
        "agent-4",
        seat_id="seat-unused-2",
        hwnd="0x9999",
        profile_dir="/profiles/unused-1",
        ttl_ms=5000,
        now_ms=1200,
        client=client,
    )
    assert after_conflicts["ok"] is True
    assert after_conflicts["status"] == "GRANTED"
    tok4 = after_conflicts["lease"]["lease_token"]

    # Wrong owner cannot renew or release.
    bad_renew = renew_seat_lease(tok1, "agent-2", ttl_ms=5000, now_ms=1500, client=client)
    assert bad_renew["ok"] is False and bad_renew["status"] == "TOKEN_MISMATCH"
    bad_rel = release_seat_lease(tok1, "agent-2", client=client)
    assert bad_rel["ok"] is False and bad_rel["status"] == "TOKEN_MISMATCH"

    # Valid renew extends TTL.
    ren = renew_seat_lease(tok1, "agent-1", ttl_ms=10_000, now_ms=2000, client=client)
    assert ren["ok"] is True and ren["status"] == "RENEWED"
    assert ren["lease"]["expires_at_ms"] == 12_000

    # Release frees all bound resources cleanly.
    rel1 = release_seat_lease(tok1, "agent-1", client=client)
    assert rel1["ok"] is True and rel1["status"] == "RELEASED"
    reacq = acquire_seat_lease(
        "agent-5",
        seat_id="seat-1",
        hwnd="0x1001",
        profile_dir="/profiles/p1",
        ttl_ms=1000,
        now_ms=3000,
        client=client,
    )
    assert reacq["ok"] is True and reacq["status"] == "GRANTED"

    # TTL expiry allows takeover without explicit release.
    expired_takeover = acquire_seat_lease(
        "agent-6",
        seat_id="seat-1",
        hwnd="0x1001",
        profile_dir="/profiles/p1",
        ttl_ms=2000,
        now_ms=4000,
        client=client,
    )
    assert expired_takeover["ok"] is True and expired_takeover["status"] == "GRANTED"

    # List & status reflect active leases and counters.
    listed = list_active_leases(now_ms=4500, client=client)
    assert listed["ok"] is True
    assert listed["active_count"] == 3  # tok2, tok4, expired_takeover
    assert len(listed["leases"]) == 3

    st = broker_status(now_ms=4500, client=client)
    assert st["ok"] is True
    assert st["backend"] == expected_backend
    assert st["active_count"] == 3
    assert st["total_granted"] == 5
    assert st["total_conflicts"] == 3
    assert st["total_renewed"] == 1
    assert st["total_released"] == 1
    assert st["total_expired"] >= 1

    # Release remaining leases cleanly.
    assert release_seat_lease(tok2, "agent-2", client=client)["ok"] is True
    assert release_seat_lease(tok4, "agent-4", client=client)["ok"] is True
    assert (
        release_seat_lease(expired_takeover["lease"]["lease_token"], "agent-6", client=client)["ok"]
        is True
    )


@pytest.mark.parametrize("expected_backend,force_fallback", _make_clients())
def test_seat_lease_lifecycle_and_atomic_conflict(
    expected_backend: str, force_fallback: bool
) -> None:
    with SeatLeaseBrokerClient(force_fallback=force_fallback, repo_root=REPO_ROOT) as client:
        _run_lifecycle(client, expected_backend)


@pytest.mark.parametrize("expected_backend,force_fallback", _make_clients())
def test_concurrent_race_single_winner(expected_backend: str, force_fallback: bool) -> None:
    workers = 16
    barrier = threading.Barrier(workers)
    with SeatLeaseBrokerClient(force_fallback=force_fallback, repo_root=REPO_ROOT) as client:
        def attempt(idx: int) -> dict:
            barrier.wait()
            return acquire_seat_lease(
                agent_id=f"racer-{idx}",
                seat_id="shared-seat",
                hwnd="0xBEEF",
                profile_dir="/profiles/shared",
                ttl_ms=30_000,
                now_ms=10_000,
                client=client,
            )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(attempt, range(workers)))

        winners = [r for r in results if r["ok"]]
        losers = [r for r in results if not r["ok"]]
        assert len(winners) == 1
        assert len(losers) == workers - 1
        assert all(r["status"] == "LEASE_CONFLICT" for r in losers)
        assert all(r["backend"] == expected_backend for r in results)


def test_blood_s0_live_binary_benchmark() -> None:
    binary = discover_seat_lease_broker_binary(REPO_ROOT)
    if binary is None:
        pytest.skip("native seat_lease_broker binary not yet compiled")
    with SeatLeaseBrokerClient(binary_path=binary) as client:
        bench = benchmark_broker(iterations=100, client=client)
        assert bench["ok"] is True
        assert bench["backend"] == BACKEND_BLOOD_S0
        assert bench["p50_ms"] < 5.0, f"expected fast S0 p50 < 5ms, got {bench['p50_ms']:.3f}ms"


def test_cli_live_entrypoint_roundtrip() -> None:
    proc_status = subprocess.run(
        [sys.executable, "-m", "fractalpus", "gh-lease-broker", "status", "--json", "--force-fallback"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_status.returncode == 0, f"stdout={proc_status.stdout}\nstderr={proc_status.stderr}"
    status_payload = json.loads(proc_status.stdout)
    assert status_payload["ok"] is True
    assert status_payload["backend"] == BACKEND_PYTHON_FALLBACK
    assert "active_count" in status_payload

    proc_bench = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "gh-lease-broker",
            "benchmark",
            "--iterations",
            "10",
            "--json",
            "--force-fallback",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bench.returncode == 0, f"stdout={proc_bench.stdout}\nstderr={proc_bench.stderr}"
    bench_payload = json.loads(proc_bench.stdout)
    assert bench_payload["ok"] is True
    assert bench_payload["iterations"] == 10
    assert bench_payload["total_ops"] == 30


def test_commands_dispatcher_live_entrypoint(capsys: pytest.CaptureFixture[str]) -> None:
    """Invoke gh-lease-broker directly through the fractalpus.commands registry."""
    commands_registry.discover_commands()
    spec = commands_registry.get_command_spec("gh-lease-broker")
    assert spec is not None
    assert spec.register_parser is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    status_args = parser.parse_args(
        ["gh-lease-broker", "status", "--json", "--force-fallback"]
    )
    rc = status_args.func(status_args)
    assert rc == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["ok"] is True
    assert status_out["backend"] == BACKEND_PYTHON_FALLBACK
    assert "active_count" in status_out

    acq_args = parser.parse_args(
        [
            "gh-lease-broker",
            "acquire",
            "--agent-id",
            "cmd-test-agent",
            "--seat-id",
            "cmd-seat-1",
            "--hwnd",
            "0xC0DE",
            "--profile-dir",
            "/profiles/cmd-test",
            "--ttl-ms",
            "5000",
            "--now-ms",
            "2000",
            "--json",
            "--force-fallback",
        ]
    )
    assert acq_args.func(acq_args) == 0
    acq_out = json.loads(capsys.readouterr().out)
    assert acq_out["ok"] is True
    assert acq_out["status"] == "GRANTED"
    token = acq_out["lease"]["lease_token"]

    rel_args = parser.parse_args(
        [
            "gh-lease-broker",
            "release",
            "--lease-token",
            token,
            "--agent-id",
            "cmd-test-agent",
            "--json",
            "--force-fallback",
        ]
    )
    assert rel_args.func(rel_args) == 0
    rel_out = json.loads(capsys.readouterr().out)
    assert rel_out["ok"] is True
    assert rel_out["status"] == "RELEASED"
