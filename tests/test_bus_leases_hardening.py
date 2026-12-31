"""Behavioral hardening tests for bus resource leases and self-cleaning ledger locks."""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.bus import resource_leases as leases
from fractalpus.bus.resource_leases import audit_resource_leases, resource_lease
from fractalpus.bus.self_cleaning_lease import (
    LeaseManager,
    _ledger_lock,
    _try_reclaim_stale_lock,
)


def test_stale_lock_reclaim_prevents_split_brain(tmp_path: Path) -> None:
    """Multiple threads racing to reclaim a stale lock preserve mutual exclusion."""
    ops_dir = tmp_path / ".ops"
    lock_file = ops_dir / "leases" / ".lease.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text("99999:stale-token:1.0\n", encoding="utf-8")
    stale_time = time.time() - 120.0
    os.utime(lock_file, (stale_time, stale_time))

    barrier = threading.Barrier(6)
    in_flight = 0
    max_in_flight = 0
    guard = threading.Lock()
    reclaim_results: list[bool] = []

    def worker(_idx: int) -> None:
        nonlocal in_flight, max_in_flight
        barrier.wait(timeout=10)
        reclaimed = _try_reclaim_stale_lock(lock_file, 30.0)
        with guard:
            reclaim_results.append(reclaimed)
        with _ledger_lock(ops_dir):
            with guard:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            time.sleep(0.02)
            with guard:
                in_flight -= 1

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(6)))

    assert max_in_flight == 1
    assert sum(1 for r in reclaim_results if r) <= 1
    assert not lock_file.exists()


def test_ledger_lock_token_verified_release_does_not_unlink_replaced_lock(tmp_path: Path) -> None:
    """A holder must NOT unlink a lockfile replaced by a different ownership token."""
    ops_dir = tmp_path / ".ops"
    lock_file = ops_dir / "leases" / ".lease.lock"
    replacement_token = "4242:other-owner-token:999999.0\n"

    with _ledger_lock(ops_dir):
        assert lock_file.is_file()
        original_token = lock_file.read_text(encoding="utf-8")
        assert original_token != replacement_token
        lock_file.write_text(replacement_token, encoding="utf-8")

    # Lockfile with the other owner's token must remain intact.
    assert lock_file.is_file()
    assert lock_file.read_text(encoding="utf-8") == replacement_token


def test_wrong_fence_release_rejected(tmp_path: Path) -> None:
    """Releasing with a wrong fence or wrong holder is denied and keeps the current holder."""
    grant = resource_lease(tmp_path, "acquire", "gpu-0", holder="alpha", ttl_seconds=60)
    assert grant["ok"] is True
    assert grant["acquired"] is True
    assert grant["fence"] == 1

    wrong_fence = resource_lease(tmp_path, "release", "gpu-0", holder="alpha", fence=99)
    assert wrong_fence["ok"] is False
    assert wrong_fence["outcome"] == "denied"
    assert wrong_fence["holder"] == "alpha"

    wrong_holder = resource_lease(tmp_path, "release", "gpu-0", holder="beta", fence=1)
    assert wrong_holder["ok"] is False
    assert wrong_holder["outcome"] == "denied"
    assert wrong_holder["holder"] == "alpha"

    status = resource_lease(tmp_path, "status", "gpu-0")
    assert status["holder"] == "alpha"
    assert status["fence"] == 1


def test_ttl_expiry_and_reclaim_hygiene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Expired lease cannot be released by old holder/fence; new acquirer gets strictly higher fence."""
    now = 1_000_000_000
    monkeypatch.setattr(leases, "time", SimpleNamespace(time_ns=lambda: now))

    first = resource_lease(tmp_path, "acquire", "port-8080", holder="worker-a", ttl_seconds=5)
    assert first["ok"] is True
    assert first["fence"] == 1

    # Advance past expiry.
    now = first["expires_ns"] + 1

    stale_release = resource_lease(tmp_path, "release", "port-8080", holder="worker-a", fence=1)
    assert stale_release["ok"] is False
    assert stale_release["outcome"] == "denied"

    second = resource_lease(tmp_path, "acquire", "port-8080", holder="worker-b", ttl_seconds=10)
    assert second["ok"] is True
    assert second["acquired"] is True
    assert second["fence"] == 2
    assert second["holder"] == "worker-b"

    old_fence_release = resource_lease(tmp_path, "release", "port-8080", holder="worker-b", fence=1)
    assert old_fence_release["ok"] is False
    assert old_fence_release["outcome"] == "denied"


def test_audit_resource_leases_reports_corrupt_rows_without_mutating(tmp_path: Path) -> None:
    """audit_resource_leases reports corrupt rows accurately without modifying the database."""
    db_path = tmp_path / "resource_leases.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute(
            """CREATE TABLE leases (
                resource TEXT PRIMARY KEY, holder TEXT, fence INTEGER NOT NULL,
                expires_ns INTEGER NOT NULL)"""
        )
        db.execute("INSERT INTO leases VALUES (?, ?, ?, ?)", ("good", "h1", 1, time.time_ns() + 60_000_000_000))
        db.execute("INSERT INTO leases VALUES (?, ?, ?, ?)", ("bad-fence", "h2", -5, 100))
        db.commit()

    report = audit_resource_leases(tmp_path)
    assert report["ok"] is False
    assert report["total_rows"] == 2
    assert report["active_count"] == 1
    assert len(report["corrupt_rows"]) == 1
    assert report["corrupt_rows"][0]["reason"] == "invalid_fence"

    # Verify DB row count was not mutated.
    with sqlite3.connect(db_path) as db:
        count = db.execute("SELECT COUNT(*) FROM leases").fetchone()[0]
    assert count == 2


def test_lease_scope_teardown_on_exception(tmp_path: Path) -> None:
    """LeaseScope releases and archives leases cleanly even when the body raises."""
    ops_dir = tmp_path / ".ops"
    cleaned: list[str] = []
    mgr = LeaseManager(
        ops_dir,
        worktree_cleanup_fn=lambda wt: cleaned.append(wt),
        issue_close_fn=lambda _num, _cid: None,
    )

    with (
        pytest.raises(RuntimeError, match="boom"),
        mgr.lease_scope("cid-hardening", worktree_path="/tmp/wt-hardening"),
    ):
        assert mgr.has_active_lease("cid-hardening")
        raise RuntimeError("boom")

    assert not mgr.has_active_lease("cid-hardening")
    assert mgr.list_active_leases() == []
    assert cleaned == ["/tmp/wt-hardening"]
