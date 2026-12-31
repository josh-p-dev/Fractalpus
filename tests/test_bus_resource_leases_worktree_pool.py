"""Behavioral unit tests for FC-3 (#6264): resource leases & worktree pool hardening."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from fractalpus.bus.resource_leases import audit_resource_leases, resource_lease
from fractalpus.bus.worktree_pool import (
    REGISTRY_FILENAME,
    VolumeInfo,
    inspect_pool_hygiene,
    resolve_worktree_pool_plan,
)


def _seed_raw_lease(ops_dir: Path, resource: str, holder, fence, expires_ns) -> None:
    db_path = ops_dir / "resource_leases.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS leases (
                resource TEXT PRIMARY KEY,
                holder TEXT,
                fence INTEGER NOT NULL,
                expires_ns INTEGER NOT NULL
            )"""
        )
        db.execute(
            "INSERT OR REPLACE INTO leases VALUES (?, ?, ?, ?)",
            (resource, holder, fence, expires_ns),
        )
        db.commit()


def test_resource_lease_rejects_invalid_ttls(tmp_path: Path) -> None:
    for bad_ttl in (0, -1, -60, 1.5, float("nan"), float("inf"), float("-inf"), True, "10"):
        with pytest.raises(ValueError, match="ttl_seconds"):
            resource_lease(tmp_path, "acquire", "gpu:0", holder="w1", ttl_seconds=bad_ttl)


def test_resource_lease_conflict_and_fence_lifecycle(tmp_path: Path) -> None:
    acquired = resource_lease(tmp_path, "acquire", "gpu:0", holder="w1", ttl_seconds=60)
    assert acquired["ok"] is True
    assert acquired["acquired"] is True
    assert acquired["outcome"] == "acquired"
    fence = acquired["fence"]

    busy = resource_lease(tmp_path, "acquire", "gpu:0", holder="w2", ttl_seconds=60)
    assert busy["ok"] is False
    assert busy["acquired"] is False
    assert busy["outcome"] == "busy"
    assert busy["holder"] == "w1"

    denied = resource_lease(tmp_path, "release", "gpu:0", holder="w2", fence=fence)
    assert denied["ok"] is False
    assert denied["outcome"] == "denied"

    released = resource_lease(tmp_path, "release", "gpu:0", holder="w1", fence=fence)
    assert released["ok"] is True
    assert released["outcome"] == "released"

    status = resource_lease(tmp_path, "status", "gpu:0")
    assert status["ok"] is True
    assert status["outcome"] == "available"
    assert status["fence"] == fence


def test_resource_lease_fail_closed_on_corrupt_rows(tmp_path: Path) -> None:
    _seed_raw_lease(tmp_path, "bad-fence", "w1", -5, 999_999_999_999_999_999)
    with pytest.raises(ValueError, match="corrupt lease fence"):
        resource_lease(tmp_path, "status", "bad-fence")

    _seed_raw_lease(tmp_path, "bad-expiry", "w1", 1, -1)
    with pytest.raises(ValueError, match="corrupt lease expiry"):
        resource_lease(tmp_path, "acquire", "bad-expiry", holder="w2", ttl_seconds=30)

    _seed_raw_lease(tmp_path, "bad-holder", "   ", 1, 999_999_999_999_999_999)
    with pytest.raises(ValueError, match="identifier"):
        resource_lease(tmp_path, "status", "bad-holder")


def test_audit_resource_leases_reports_active_expired_and_corrupt(tmp_path: Path) -> None:
    empty = audit_resource_leases(tmp_path)
    assert empty["ok"] is True
    assert empty["total_rows"] == 0

    future_ns = time.time_ns() + 60_000_000_000
    _seed_raw_lease(tmp_path, "active", "w1", 1, future_ns)
    _seed_raw_lease(tmp_path, "stale", "old-worker", 7, 1)
    _seed_raw_lease(tmp_path, "corrupt-fence", "w2", -1, future_ns)
    _seed_raw_lease(tmp_path, "corrupt-expiry", "w3", 2, 0)

    report = audit_resource_leases(tmp_path)
    assert report["ok"] is False
    assert report["total_rows"] == 4
    assert report["active_count"] == 1
    assert report["expired_count"] == 1
    reasons = {row["reason"] for row in report["corrupt_rows"]}
    assert "invalid_fence" in reasons
    assert "invalid_expiry" in reasons


def test_resource_lease_retires_expired_entry(tmp_path: Path) -> None:
    _seed_raw_lease(tmp_path, "stale", "old-worker", 7, 1)
    res = resource_lease(tmp_path, "acquire", "stale", holder="new-worker", ttl_seconds=60)
    assert res["ok"] is True
    assert res["outcome"] == "acquired"
    assert res["holder"] == "new-worker"
    assert res["fence"] == 8


@pytest.mark.parametrize("bad_headroom", [-1.0, float("nan"), float("inf"), float("-inf")])
def test_worktree_pool_plan_rejects_nonfinite_or_negative_headroom(
    tmp_path: Path, bad_headroom: float
) -> None:
    with pytest.raises(ValueError, match="headroom_gb"):
        resolve_worktree_pool_plan(
            tmp_path,
            slot="s1",
            worker_id="w1",
            headroom_gb=bad_headroom,
            record_telemetry=False,
        )


@pytest.mark.parametrize("bad_type", [True, "5"])
def test_worktree_pool_plan_rejects_bad_headroom_type(tmp_path: Path, bad_type) -> None:
    with pytest.raises(TypeError, match="headroom_gb"):
        resolve_worktree_pool_plan(
            tmp_path,
            slot="s1",
            worker_id="w1",
            headroom_gb=bad_type,
            record_telemetry=False,
        )


def test_inspect_pool_hygiene_detects_duplicates_malformed_and_missing(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    existing = tmp_path / "wt-1"
    existing.mkdir()
    missing = tmp_path / "wt-missing"
    vol = VolumeInfo(
        root=str(tmp_path),
        writable_base=str(tmp_path / "pool"),
        total_bytes=500 * 1024**3,
        used_bytes=250 * 1024**3,
        free_bytes=250 * 1024**3,
        free_gb=250.0,
        device_id="test-dev-0",
    )

    reg_path = ops_dir / REGISTRY_FILENAME
    reg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "entries": [
                    {"conversation_id": "cid-1", "worktree_path": str(existing)},
                    {"conversation_id": "cid-1", "worktree_path": str(existing)},
                    {"conversation_id": "cid-2", "worktree_path": str(missing)},
                    {"conversation_id": "", "worktree_path": ""},
                ],
            }
        ),
        encoding="utf-8",
    )

    report = inspect_pool_hygiene(tmp_path, ops_dir=ops_dir, volumes=[vol])
    assert report["ok"] is False
    assert report["entry_count"] == 4
    assert report["malformed_entries"] == 1
    assert report["duplicate_cids"] == ["cid-1"]
    assert report["duplicate_worktrees"] == [str(existing)]
    assert report["missing_worktrees"] == [str(missing)]
