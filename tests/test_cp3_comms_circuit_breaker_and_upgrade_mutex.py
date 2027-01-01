"""Adversarial falsification tests for CP-3 (#8368):

1. Dead-endpoint circuit breaker on a real closed loopback port:
   - Bind an ephemeral loopback socket, close it to guarantee real
     ConnectionRefusedError / WinError 10061.
   - Send 10 consecutive pushes via the live comms entrypoint
     (`fractalpus.comms.auto_push.push_to_endpoint`).
   - 1st refusal opens the circuit immediately.
   - Next 9 calls return `status == "circuit_open"` in `< 1ms` with `0` socket dials.
   - TTL expiry and `refresh_endpoint()` both re-enable dialing.
2. Single-flight coalescing mutex in `fractalpus.local_self_upgrade`:
   - 5 concurrent callers -> exactly 1 executes, 4 return `status == "coalesced_in_flight"`.
   - Zero duplicate lock receipts written for coalesced callers.
   - Stale dead-PID lock file is automatically reclaimed.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fractalpus.comms.auto_push import push_to_endpoint
from fractalpus.comms.push import (
    DeadEndpointCircuitBreaker,
    comms_push,
    is_connection_refused_error,
)
from fractalpus.local_self_upgrade import (
    _is_pid_alive,
    acquire_single_flight_upgrade_mutex,
    single_flight_upgrade_mutex,
)


def _get_closed_loopback_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    finally:
        sock.close()
    return port


def test_is_connection_refused_error_variants() -> None:
    assert is_connection_refused_error(ConnectionRefusedError("refused"))
    assert is_connection_refused_error("WinError 10061: target machine actively refused it")
    assert is_connection_refused_error("ECONNREFUSED")
    os_err = OSError(111, "Connection refused")
    assert is_connection_refused_error(os_err)
    assert not is_connection_refused_error(TimeoutError("timed out"))
    assert not is_connection_refused_error("some unrelated error")


def test_dead_endpoint_circuit_breaker_real_closed_loopback_port() -> None:
    port = _get_closed_loopback_port()
    endpoint = f"127.0.0.1:{port}"
    breaker = DeadEndpointCircuitBreaker(base_ttl_s=60.0)
    dial_count = 0

    def _real_dial_counter(ep: str, payload: Any) -> dict[str, Any]:
        nonlocal dial_count
        dial_count += 1
        host, port_str = ep.split(":", 1)
        with socket.create_connection((host, int(port_str)), timeout=3.0):
            return {"ok": True}

    results: list[dict[str, Any]] = []
    short_circuit_ms: list[float] = []

    for idx in range(10):
        t0 = time.perf_counter()
        res = push_to_endpoint(
            endpoint,
            {"seq": idx},
            dial_fn=_real_dial_counter,
            breaker=breaker,
            timeout_s=1.0,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        results.append(res)
        if idx >= 1:
            short_circuit_ms.append(elapsed_ms)

    assert dial_count == 1, f"Expected 1 real dial before breaker opened, got {dial_count}"
    assert results[0]["ok"] is False
    assert results[0]["status"] == "connection_refused"
    assert results[0]["circuit_opened"] is True
    assert results[0]["dialed"] is True

    for idx in range(1, 10):
        assert results[idx]["ok"] is False
        assert results[idx]["status"] == "circuit_open"
        assert results[idx]["dialed"] is False
        assert short_circuit_ms[idx - 1] < 1.0, (
            f"Call {idx} short-circuit took {short_circuit_ms[idx - 1]:.3f}ms (must be <1ms)"
        )

    # Refresh re-enables dialing immediately
    breaker.refresh_endpoint(endpoint)
    assert not breaker.is_open(endpoint)
    res_after_refresh = comms_push(
        endpoint,
        {"seq": 10},
        dial_fn=_real_dial_counter,
        breaker=breaker,
    )
    assert dial_count == 2
    assert res_after_refresh["status"] == "connection_refused"

    # TTL expiry re-enables dialing
    future_now = time.monotonic() + 3600.0
    assert not breaker.is_open(endpoint, now=future_now)
    res_after_ttl = comms_push(
        endpoint,
        {"seq": 11},
        dial_fn=_real_dial_counter,
        breaker=breaker,
        now=future_now,
    )
    assert dial_count == 3
    assert res_after_ttl["status"] == "connection_refused"


def test_single_flight_upgrade_mutex_five_concurrent_callers(tmp_path: Path) -> None:
    lock_path = tmp_path / "upgrade.lock"
    barrier = threading.Barrier(5)
    executions = 0
    exec_lock = threading.Lock()
    receipt_lines: list[str] = []

    def _caller(idx: int) -> dict[str, Any]:
        nonlocal executions
        barrier.wait(timeout=5.0)
        with single_flight_upgrade_mutex(
            lock_path,
            metadata={"caller": idx, "version": "test"},
        ) as (acquired, holder):
            if not acquired:
                return {
                    "ok": True,
                    "status": "coalesced_in_flight",
                    "coalesced": True,
                    "holder_pid": holder.get("pid"),
                }
            with exec_lock:
                executions += 1
                receipt_lines.append(f"exec-{idx}")
            time.sleep(0.15)
            return {"ok": True, "status": "executed", "coalesced": False}

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = list(pool.map(_caller, range(5)))

    assert executions == 1, f"Expected exactly 1 execution, got {executions}"
    assert len(receipt_lines) == 1, f"Expected 1 receipt, got {len(receipt_lines)}"
    coalesced = [o for o in outcomes if o.get("status") == "coalesced_in_flight"]
    executed = [o for o in outcomes if o.get("status") == "executed"]
    assert len(executed) == 1
    assert len(coalesced) == 4
    for item in coalesced:
        assert item["coalesced"] is True
        assert isinstance(item["holder_pid"], int)


def test_single_flight_upgrade_mutex_reclaims_dead_pid_lock(tmp_path: Path) -> None:
    lock_path = tmp_path / "stale_upgrade.lock"
    # Pick a guaranteed non-existent PID
    dead_pid = 999999
    assert not _is_pid_alive(dead_pid)
    lock_path.write_text(
        json.dumps({"pid": dead_pid, "acquired_utc": "2020-01-01T00:00:00Z"}),
        encoding="utf-8",
    )

    acquired, holder = acquire_single_flight_upgrade_mutex(
        lock_path,
        metadata={"purpose": "stale-reclaim-test"},
    )
    assert acquired is True
    assert holder.get("purpose") == "stale-reclaim-test"
    # Clean up via context manager semantics on a fresh test path
    with single_flight_upgrade_mutex(tmp_path / "fresh.lock") as (acq2, _):
        assert acq2 is True
    assert not (tmp_path / "fresh.lock").exists()
