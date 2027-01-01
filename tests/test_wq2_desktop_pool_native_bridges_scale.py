"""Behavioral parallel-seat scale & contention tests for desktop pool native bridges."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from fractalpus.desktop_pool import (
    native_audio_route_bridge,
    native_lease_reap_bridge,
    native_seat_pressure_bridge,
    native_seat_sched_bridge,
    native_wasapi_meter_bridge,
)


def test_parallel_audio_route_validation_no_cross_seat_contamination() -> None:
    """Concurrent seat validations remain isolated with exact per-seat counts."""
    seat_count = 32

    def _run_seat(idx: int) -> tuple[int, dict]:
        endpoint = f"ep-seat-{idx}"
        routes = [
            {
                "pid": 1000 + idx,
                "seat_id": f"seat-{idx}",
                "process_name": "chrome.exe",
                "endpoint_id": endpoint,
                "expected_endpoint_id": endpoint,
                "sample_rate_hz": 48000,
                "volume_pct": 50,
                "muted": False,
                "leak_to_primary": False,
            },
            {
                "pid": 2000 + idx,
                "seat_id": f"seat-{idx}",
                "process_name": "app.exe",
                "endpoint_id": "ep-primary",
                "expected_endpoint_id": endpoint,
                "sample_rate_hz": 48000,
                "volume_pct": 50,
                "muted": False,
                "leak_to_primary": idx % 2 == 0,
            },
        ]
        res = native_audio_route_bridge.validate_audio_routes(routes, force_python=True)
        return idx, res

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(_run_seat, range(seat_count)))

    assert len(results) == seat_count
    for idx, res in results:
        assert res["ok"] is True
        assert res["valid_count"] == 1
        assert res["invalid_count"] == 1
        assert res["valid"][0]["seat_id"] == f"seat-{idx}"
        expected_reason = "leak_to_primary" if idx % 2 == 0 else "endpoint_mismatch"
        assert res["invalid"][0]["reason"] == expected_reason


def test_parallel_lease_reap_partition_is_deterministic() -> None:
    """Concurrent lease reap calls partition active/expired/dead leases cleanly."""
    now_ms = 100_000

    def _run_batch(idx: int) -> dict:
        leases = [
            {
                "lease_id": f"L-active-{idx}",
                "holder_cid": f"cid-{idx}",
                "pid": 100 + idx,
                "expires_at_ms": now_ms + 5_000,
                "status": "active",
                "pid_alive": True,
            },
            {
                "lease_id": f"L-expired-{idx}",
                "holder_cid": f"cid-{idx}",
                "pid": 200 + idx,
                "expires_at_ms": now_ms - 1,
                "status": "active",
                "pid_alive": True,
            },
            {
                "lease_id": f"L-dead-{idx}",
                "holder_cid": f"cid-{idx}",
                "pid": 300 + idx,
                "expires_at_ms": now_ms + 5_000,
                "status": "active",
                "pid_alive": False,
            },
        ]
        return native_lease_reap_bridge.reap_leases(now_ms, leases, force_python=True)

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(_run_batch, range(32)))

    for res in results:
        assert res["ok"] is True
        assert res["keep_count"] == 1
        assert res["reap_count"] == 2
        reasons = {item["reason"] for item in res["reap"]}
        assert reasons == {"ttl_expired", "dead_pid"}


def test_parallel_seat_pressure_has_no_invented_cap() -> None:
    """Healthy pressure admits arbitrary requested seat counts concurrently."""
    requests = [1, 8, 64, 256, 1024] * 6

    def _eval(n: int) -> tuple[int, dict]:
        return n, native_seat_pressure_bridge.evaluate_seat_pressure(
            requested_seats=n,
            ram_used_pct=40.0,
            cpu_used_pct=35.0,
            force_python=True,
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_eval, requests))

    for n, res in results:
        assert res["ok"] is True
        assert res["decision"] == "admit"
        assert res["admitted_seats"] == n


def test_parallel_seat_sched_protects_desktop_1_and_scales() -> None:
    """Concurrent scheduling always protects desktop 1 and admits healthy HDESK >= 2."""

    def _sched(idx: int) -> tuple[int, dict]:
        if idx == 1:
            return idx, native_seat_sched_bridge.score_and_admit_seat(
                requested_desktop_index=1,
                requested_seats=4,
                force_python=True,
            )
        return idx, native_seat_sched_bridge.score_and_admit_seat(
            requested_desktop_index=idx + 2,
            active_seats=idx,
            requested_seats=idx + 4,
            ram_used_pct=30.0,
            cpu_used_pct=25.0,
            force_python=True,
        )

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(_sched, range(24)))

    for idx, res in results:
        if idx == 1:
            assert res["ok"] is False
            assert res["decision"] == "reject"
            assert res["reason"] == "desktop_1_forbidden"
            assert res["admitted"] is False
        else:
            assert res["ok"] is True
            assert res["decision"] == "admit"
            assert res["admitted"] is True
            assert res["allocated_desktop_index"] >= 2


def test_parallel_wasapi_meter_rejects_bool_peak_and_isolates_leaks() -> None:
    """Boolean peaks are flagged invalid rather than coerced to 0.0/1.0 under concurrency."""
    now_ms = 50_000

    def _validate(idx: int) -> dict:
        return native_wasapi_meter_bridge.validate_meters(
            now_ms=now_ms,
            stale_after_ms=1000,
            noise_floor=0.01,
            target_pids=[100 + idx],
            samples=[
                {
                    "pid": 100 + idx,
                    "state": "active",
                    "muted": False,
                    "timestamp_ms": now_ms - 10,
                    "peak": 0.4,
                },
                {
                    "pid": 200 + idx,
                    "state": "active",
                    "muted": False,
                    "timestamp_ms": now_ms - 10,
                    "peak": True,
                },
            ],
            force_python=True,
        )

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(_validate, range(24)))

    for idx, res in enumerate(results):
        assert res["ok"] is True
        assert res["active_session_count"] == 2
        assert 200 + idx in res["invalid_pids"]
        assert res["isolation_ok"] is False
