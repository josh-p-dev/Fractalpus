from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from fractalpus.bus.hardware_resource_leases import (
    HardwareResourceLeaseManager,
    LeaseReceipt,
    is_pid_alive,
)


def _parse_iso(ts: str | None) -> float:
    assert ts is not None
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=5.0)
    # Give the OS a brief moment if needed, though wait() already reaped it.
    for _ in range(20):
        if not is_pid_alive(proc.pid):
            return proc.pid
        time.sleep(0.05)
    assert not is_pid_alive(proc.pid), f"Subprocess PID {proc.pid} still appears alive"
    return proc.pid


def test_acquire_and_contention_receipt(tmp_path: Path) -> None:
    mgr = HardwareResourceLeaseManager(tmp_path / "leases", default_ttl_s=30.0)
    owner_a = "worker-a"
    owner_b = "worker-b"
    my_pid = os.getpid()

    r_a = mgr.acquire("gpu-render", owner_id=owner_a, pid=my_pid, metadata={"job": "render-1"})
    assert isinstance(r_a, LeaseReceipt)
    assert r_a.acquired is True
    assert r_a.resource == "gpu-render"
    assert r_a.holder_pid == my_pid
    assert r_a.holder_id == owner_a
    assert r_a.lease_id
    assert r_a.acquired_utc
    assert r_a.expires_utc
    assert r_a.reaped_previous is False

    r_b = mgr.acquire("gpu-render", owner_id=owner_b, pid=my_pid)
    assert r_b.acquired is False
    assert r_b.resource == "gpu-render"
    assert r_b.holder_pid == my_pid
    assert r_b.holder_id == owner_a
    assert r_b.expires_utc == r_a.expires_utc
    assert r_b.wait_hint_s > 0.0


def test_renew_and_ownership_enforcement(tmp_path: Path) -> None:
    mgr = HardwareResourceLeaseManager(tmp_path / "leases", default_ttl_s=1.0)
    my_pid = os.getpid()

    r_a = mgr.acquire("gpu-render", owner_id="worker-a", pid=my_pid, ttl_s=1.0)
    assert r_a.acquired is True
    old_expires = _parse_iso(r_a.expires_utc)

    time.sleep(0.1)
    renewed_a = mgr.renew("gpu-render", lease_id=r_a.lease_id, owner_id="worker-a", pid=my_pid, ttl_s=10.0)
    assert renewed_a.acquired is True
    new_expires = _parse_iso(renewed_a.expires_utc)
    assert new_expires > old_expires

    # Worker B cannot renew or release Worker A's lease.
    denied_renew = mgr.renew("gpu-render", lease_id="wrong-id", owner_id="worker-b", pid=my_pid, ttl_s=30.0)
    assert denied_renew.acquired is False
    assert denied_renew.holder_id == "worker-a"

    assert mgr.release("gpu-render", lease_id="wrong-id", owner_id="worker-b", pid=my_pid) is False

    inspected = mgr.inspect("gpu-render")
    assert inspected is not None
    assert inspected.holder_id == "worker-a"
    assert inspected.lease_id == r_a.lease_id


def test_release_allows_immediate_reacquire(tmp_path: Path) -> None:
    mgr = HardwareResourceLeaseManager(tmp_path / "leases", default_ttl_s=30.0)
    my_pid = os.getpid()

    r_a = mgr.acquire("gpu-render", owner_id="worker-a", pid=my_pid)
    assert r_a.acquired is True

    assert mgr.release("gpu-render", lease_id=r_a.lease_id, owner_id="worker-a", pid=my_pid) is True
    assert mgr.inspect("gpu-render") is None

    r_b = mgr.acquire("gpu-render", owner_id="worker-b", pid=my_pid)
    assert r_b.acquired is True
    assert r_b.holder_id == "worker-b"
    assert r_b.reaped_previous is False


def test_ttl_auto_reap(tmp_path: Path) -> None:
    mgr = HardwareResourceLeaseManager(tmp_path / "leases", default_ttl_s=0.15)
    my_pid = os.getpid()

    r_a = mgr.acquire("gpu-render", owner_id="worker-a", pid=my_pid, ttl_s=0.15)
    assert r_a.acquired is True

    time.sleep(0.25)

    r_b = mgr.acquire("gpu-render", owner_id="worker-b", pid=my_pid, ttl_s=30.0)
    assert r_b.acquired is True
    assert r_b.holder_id == "worker-b"
    assert r_b.reaped_previous is True
    assert r_b.reap_reason == "ttl_expired"


def test_dead_pid_auto_reap(tmp_path: Path) -> None:
    mgr = HardwareResourceLeaseManager(tmp_path / "leases", default_ttl_s=60.0)
    dead = _dead_pid()

    r_a = mgr.acquire("gpu-render", owner_id="worker-dead", pid=dead, ttl_s=60.0)
    assert r_a.acquired is True
    assert r_a.holder_pid == dead

    r_b = mgr.acquire("gpu-render", owner_id="worker-live", pid=os.getpid(), ttl_s=60.0)
    assert r_b.acquired is True
    assert r_b.holder_id == "worker-live"
    assert r_b.reaped_previous is True
    assert r_b.reap_reason == "dead_pid"


def test_concurrent_multithread_contention(tmp_path: Path) -> None:
    mgr = HardwareResourceLeaseManager(tmp_path / "leases", default_ttl_s=30.0)
    thread_count = 12
    barrier = threading.Barrier(thread_count)
    receipts: list[LeaseReceipt] = []
    lock = threading.Lock()
    my_pid = os.getpid()

    def worker(idx: int) -> None:
        barrier.wait()
        receipt = mgr.acquire("gpu-render", owner_id=f"thread-{idx}", pid=my_pid, ttl_s=30.0)
        with lock:
            receipts.append(receipt)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(thread_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(receipts) == thread_count
    winners = [r for r in receipts if r.acquired]
    losers = [r for r in receipts if not r.acquired]
    assert len(winners) == 1
    assert len(losers) == thread_count - 1
    for loser in losers:
        assert loser.holder_pid == my_pid
        assert loser.expires_utc == winners[0].expires_utc
        assert loser.wait_hint_s >= 0.0


def test_reap_stale_preserves_live_leases(tmp_path: Path) -> None:
    mgr = HardwareResourceLeaseManager(tmp_path / "leases", default_ttl_s=60.0)
    my_pid = os.getpid()
    dead = _dead_pid()

    live_r = mgr.acquire("live-gpu", owner_id="live", pid=my_pid, ttl_s=60.0)
    assert live_r.acquired is True

    expired_r = mgr.acquire("expired-build", owner_id="expired", pid=my_pid, ttl_s=0.1)
    assert expired_r.acquired is True

    dead_r = mgr.acquire("dead-sim", owner_id="dead", pid=dead, ttl_s=60.0)
    assert dead_r.acquired is True

    time.sleep(0.2)

    reaped = mgr.reap_stale()
    assert "expired-build" in reaped
    assert "dead-sim" in reaped
    assert "live-gpu" not in reaped

    assert mgr.inspect("live-gpu") is not None
    assert mgr.inspect("expired-build") is None
    assert mgr.inspect("dead-sim") is None


def test_distinct_resources_do_not_block(tmp_path: Path) -> None:
    mgr = HardwareResourceLeaseManager(tmp_path / "leases", default_ttl_s=30.0)
    my_pid = os.getpid()

    r_gpu = mgr.acquire("gpu-render", owner_id="worker-a", pid=my_pid)
    r_rust = mgr.acquire("compiler-rust", owner_id="worker-b", pid=my_pid)
    assert r_gpu.acquired is True
    assert r_rust.acquired is True
    assert r_gpu.resource == "gpu-render"
    assert r_rust.resource == "compiler-rust"
