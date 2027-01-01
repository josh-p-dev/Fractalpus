"""Behavioral tests for crash-safe ephemeral harness lease ledger (XO-1 #7458)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fractalpus.sovereign.harness_adapter import (
    ExecutiveDispatchRequest,
    dispatch_with_substrate_failover,
)
from fractalpus.sovereign.harness_lease_ledger import (
    HarnessLeaseLedger,
    evaluate_backpressure,
)


def test_acquire_release_and_atomic_persistence(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.json"
    ledger = HarnessLeaseLedger(ledger_path, pid_alive_fn=lambda _pid: True)

    lease = ledger.acquire("S1", "jev-1.16.0", metadata={"task": "triage"})
    assert lease.tier == "S1"
    assert lease.harness_id == "jev-1.16.0"
    assert lease.pid == os.getpid()
    assert lease.status == "active"
    assert lease_path_exists(ledger_path)

    # Reload from disk in a fresh instance to verify real atomic persistence.
    reloaded = HarnessLeaseLedger(ledger_path, pid_alive_fn=lambda _pid: True)
    fetched = reloaded.get_lease(lease.lease_id)
    assert fetched is not None
    assert fetched.status == "active"
    assert fetched.metadata == {"task": "triage"}

    released = reloaded.release(lease.lease_id, metadata={"ok": True})
    assert released.status == "released"
    assert released.released_utc is not None
    assert released.metadata == {"task": "triage", "ok": True}
    assert reloaded.active_count() == 0

    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == "1.0"
    assert raw["leases"][lease.lease_id]["status"] == "released"


def lease_path_exists(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def test_crash_recovery_reclaims_stale_pid_leases(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.json"
    dead_pid = 999_991
    live_pid = os.getpid()

    alive_map = {dead_pid: False, live_pid: True}
    ledger = HarnessLeaseLedger(ledger_path, pid_alive_fn=lambda pid: alive_map.get(pid, False))

    stale = ledger.acquire("S2.5", "antigravity", pid=dead_pid, auto_reclaim=False)
    live = ledger.acquire("S2", "deepseek-v4.1-flash", pid=live_pid, auto_reclaim=False)
    assert ledger.active_count() == 2

    reclaimed = ledger.reclaim_stale()
    assert [entry.lease_id for entry in reclaimed] == [stale.lease_id]
    assert reclaimed[0].status == "reclaimed"
    assert reclaimed[0].reclaimed_utc is not None
    assert reclaimed[0].fallback_reason == "stale_pid_reclaimed"

    still_live = ledger.get_lease(live.lease_id)
    assert still_live is not None
    assert still_live.status == "active"


def test_backpressure_429_and_retry_after_defers_lease(tmp_path: Path) -> None:
    bp = evaluate_backpressure(http_status=429, retry_after_seconds=12.5)
    assert bp.deferred is True
    assert bp.reason == "http_429_retry_after"
    assert bp.retry_after_seconds == 12.5

    ledger = HarnessLeaseLedger(tmp_path / "ledger.json", pid_alive_fn=lambda _pid: True)
    deferred = ledger.acquire("S1", "jev-1.16.0", backpressure=bp)
    assert deferred.status == "deferred"
    assert deferred.fallback_reason == "http_429_retry_after"
    assert deferred.backpressure["http_status"] == 429
    assert deferred.backpressure["retry_after_seconds"] == 12.5

    receipt = ledger.emit_receipt(deferred.lease_id)
    data = receipt.to_dict()
    assert data["tier"] == "S1"
    assert data["harness_id"] == "jev-1.16.0"
    assert data["lease_id"] == deferred.lease_id
    assert data["backpressure"]["deferred"] is True
    assert data["fallback_reason"] == "http_429_retry_after"


def test_invalid_tier_raises_value_error(tmp_path: Path) -> None:
    ledger = HarnessLeaseLedger(tmp_path / "ledger.json", pid_alive_fn=lambda _pid: True)
    with pytest.raises(ValueError, match="Invalid tier"):
        ledger.acquire("S9", "unknown")


def test_harness_adapter_dispatch_wires_lease_ledger(tmp_path: Path) -> None:
    ledger_path = tmp_path / "adapter_ledger.json"
    telemetry_path = tmp_path / "telemetry.jsonl"
    request = ExecutiveDispatchRequest(
        role="builder",
        prompt="Verify XO-1 lease ledger wiring",
        repo_root=str(tmp_path),
    )

    result = dispatch_with_substrate_failover(
        request,
        preferred_order=("sovereign_standalone",),
        dry_run=True,
        telemetry_path=telemetry_path,
        lease_ledger_path=ledger_path,
        tier="S2.5",
    )

    assert "lease_receipt" in result
    receipt = result["lease_receipt"]
    assert receipt["tier"] == "S2.5"
    assert receipt["harness_id"] == "sovereign_standalone"
    assert receipt["status"] == "released"
    assert receipt["released_utc"] is not None
    assert receipt["pid"] == os.getpid()

    ledger = HarnessLeaseLedger(ledger_path)
    stored = ledger.get_lease(receipt["lease_id"])
    assert stored is not None
    assert stored.status == "released"
