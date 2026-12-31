"""Hardening tests for machine_pressure_broker and self_cleaning_lease."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.machine_pressure_broker import (
    _DB_FILENAME,
    acquire_machine_lease,
    inspect_machine_pressure,
    machine_pressure_lease,
    reclaim_dead_leases,
    release_machine_lease,
    sample_machine_pressure,
)
from fractalpus.bus.self_cleaning_lease import (
    LeaseManager,
    LeaseRecord,
    LeaseScope,
    atomic_rebind,
)


def _sampler(
    *,
    total_ram_mb: float = 8192.0,
    avail_ram_mb: float = 4096.0,
    cpu_busy_ratio: float = 0.25,
) -> Any:
    def _sample() -> dict[str, Any]:
        return {
            "total_ram_mb": total_ram_mb,
            "avail_ram_mb": avail_ram_mb,
            "cpu_busy_ratio": cpu_busy_ratio,
        }

    return _sample


def _always_alive(_pid: int) -> bool:
    return True


def _always_dead(_pid: int) -> bool:
    return False


class TestMachinePressureBrokerValidation:
    """Validate parameter rejection for non-finite and out-of-range inputs."""

    @pytest.mark.parametrize(
        "bad_ram",
        [float("nan"), float("inf"), float("-inf"), -1.0, -0.001],
    )
    def test_acquire_rejects_invalid_estimated_ram_mb(
        self, tmp_path: Path, bad_ram: float
    ) -> None:
        with pytest.raises(ValueError):
            acquire_machine_lease(
                "pytest",
                estimated_ram_mb=bad_ram,
                lease_dir=tmp_path,
                pressure_sampler=_sampler(),
                pid_alive_fn=_always_alive,
            )

    @pytest.mark.parametrize(
        "bad_ttl",
        [float("nan"), float("inf"), float("-inf"), 0.0, -10.0],
    )
    def test_acquire_rejects_invalid_ttl_seconds(
        self, tmp_path: Path, bad_ttl: float
    ) -> None:
        with pytest.raises(ValueError):
            acquire_machine_lease(
                "pytest",
                ttl_seconds=bad_ttl,
                lease_dir=tmp_path,
                pressure_sampler=_sampler(),
                pid_alive_fn=_always_alive,
            )

    @pytest.mark.parametrize(
        "bad_timeout",
        [float("nan"), float("inf"), float("-inf"), -0.1, -5.0],
    )
    def test_acquire_rejects_invalid_timeout_seconds(
        self, tmp_path: Path, bad_timeout: float
    ) -> None:
        with pytest.raises(ValueError):
            acquire_machine_lease(
                "pytest",
                timeout_seconds=bad_timeout,
                lease_dir=tmp_path,
                pressure_sampler=_sampler(),
                pid_alive_fn=_always_alive,
            )

    @pytest.mark.parametrize(
        "bad_ratio",
        [float("nan"), float("inf"), float("-inf"), -0.01, 1.01, 2.0],
    )
    def test_acquire_rejects_invalid_min_free_ram_ratio(
        self, tmp_path: Path, bad_ratio: float
    ) -> None:
        with pytest.raises(ValueError):
            acquire_machine_lease(
                "pytest",
                min_free_ram_ratio=bad_ratio,
                lease_dir=tmp_path,
                pressure_sampler=_sampler(),
                pid_alive_fn=_always_alive,
            )

    @pytest.mark.parametrize(
        "bad_ratio",
        [float("nan"), float("inf"), float("-inf"), -0.01, 1.01, 2.0],
    )
    def test_acquire_rejects_invalid_max_cpu_busy_ratio(
        self, tmp_path: Path, bad_ratio: float
    ) -> None:
        with pytest.raises(ValueError):
            acquire_machine_lease(
                "pytest",
                max_cpu_busy_ratio=bad_ratio,
                lease_dir=tmp_path,
                pressure_sampler=_sampler(),
                pid_alive_fn=_always_alive,
            )

    @pytest.mark.parametrize(
        "bad_sample_seconds",
        [float("nan"), float("inf"), float("-inf"), -0.01, -1.0],
    )
    def test_sample_machine_pressure_rejects_invalid_cpu_sample_seconds(
        self, bad_sample_seconds: float
    ) -> None:
        with pytest.raises(ValueError):
            sample_machine_pressure(cpu_sample_seconds=bad_sample_seconds)


class TestMachinePressureBrokerFailClosed:
    """Ensure non-finite OS pressure readings fail closed."""

    @pytest.mark.parametrize(
        ("field", "bad_value"),
        [
            ("total_ram_mb", float("nan")),
            ("total_ram_mb", float("inf")),
            ("avail_ram_mb", float("nan")),
            ("avail_ram_mb", float("inf")),
            ("cpu_busy_ratio", float("nan")),
            ("cpu_busy_ratio", float("inf")),
        ],
    )
    def test_acquire_fails_closed_on_non_finite_pressure(
        self, tmp_path: Path, field: str, bad_value: float
    ) -> None:
        sample = {
            "total_ram_mb": 8192.0,
            "avail_ram_mb": 4096.0,
            "cpu_busy_ratio": 0.2,
        }
        sample[field] = bad_value

        result = acquire_machine_lease(
            "build",
            estimated_ram_mb=256.0,
            timeout_seconds=0.0,
            lease_dir=tmp_path,
            pressure_sampler=lambda: dict(sample),
            pid_alive_fn=_always_alive,
        )
        assert result["ok"] is False
        assert result["acquired"] is False
        assert result["reason"] == "pressure_timeout"


class TestMachinePressureBrokerLifecycle:
    """Behavioral tests for SQLite WAL admission, backpressure, release, and reclaim."""

    def test_admit_backpressure_release_and_double_release(
        self, tmp_path: Path
    ) -> None:
        sampler = _sampler(total_ram_mb=4096.0, avail_ram_mb=2048.0, cpu_busy_ratio=0.3)

        first = acquire_machine_lease(
            "pytest",
            repo_root=tmp_path,
            estimated_ram_mb=1200.0,
            ttl_seconds=120.0,
            timeout_seconds=0.0,
            min_free_ram_ratio=0.10,
            lease_dir=tmp_path,
            pressure_sampler=sampler,
            pid_alive_fn=_always_alive,
            pid=101,
        )
        assert first["ok"] is True
        assert first["acquired"] is True
        lease_id = first["lease_id"]

        # Second request exceeds remaining RAM headroom (2048 - 1200 = 848 < 1000).
        blocked = acquire_machine_lease(
            "pytest",
            repo_root=tmp_path,
            estimated_ram_mb=1000.0,
            ttl_seconds=120.0,
            timeout_seconds=0.0,
            min_free_ram_ratio=0.10,
            lease_dir=tmp_path,
            pressure_sampler=sampler,
            pid_alive_fn=_always_alive,
            pid=102,
        )
        assert blocked["ok"] is False
        assert blocked["acquired"] is False
        assert blocked["reason"] == "pressure_timeout"
        assert blocked["reserved_ram_mb"] == pytest.approx(1200.0)

        # Release frees headroom for subsequent acquire.
        rel1 = release_machine_lease(lease_id, lease_dir=tmp_path)
        assert rel1 == {"ok": True, "released": True, "lease_id": lease_id}

        # Double release is idempotent and returns released=False without error.
        rel2 = release_machine_lease(lease_id, lease_dir=tmp_path)
        assert rel2["ok"] is True
        assert rel2["released"] is False
        assert rel2["lease_id"] == lease_id

        second = acquire_machine_lease(
            "pytest",
            repo_root=tmp_path,
            estimated_ram_mb=1000.0,
            ttl_seconds=120.0,
            timeout_seconds=0.0,
            min_free_ram_ratio=0.10,
            lease_dir=tmp_path,
            pressure_sampler=sampler,
            pid_alive_fn=_always_alive,
            pid=102,
        )
        assert second["ok"] is True
        assert second["acquired"] is True

    def test_cpu_busy_backpressure_rejects(self, tmp_path: Path) -> None:
        sampler = _sampler(total_ram_mb=8192.0, avail_ram_mb=6144.0, cpu_busy_ratio=0.98)
        result = acquire_machine_lease(
            "build",
            estimated_ram_mb=256.0,
            timeout_seconds=0.0,
            max_cpu_busy_ratio=0.90,
            lease_dir=tmp_path,
            pressure_sampler=sampler,
            pid_alive_fn=_always_alive,
        )
        assert result["ok"] is False
        assert result["acquired"] is False
        assert result["reason"] == "pressure_timeout"

    def test_context_manager_releases_on_exception(self, tmp_path: Path) -> None:
        sampler = _sampler(total_ram_mb=8192.0, avail_ram_mb=4096.0, cpu_busy_ratio=0.2)
        with pytest.raises(RuntimeError, match="boom"):
            with machine_pressure_lease(
                "pytest",
                estimated_ram_mb=512.0,
                timeout_seconds=0.0,
                lease_dir=tmp_path,
                pressure_sampler=sampler,
                pid_alive_fn=_always_alive,
            ) as lease:
                assert lease["acquired"] is True
                mid = inspect_machine_pressure(
                    lease_dir=tmp_path,
                    pressure_sampler=sampler,
                    pid_alive_fn=_always_alive,
                )
                assert mid["active_lease_count"] == 1
                raise RuntimeError("boom")

        after = inspect_machine_pressure(
            lease_dir=tmp_path,
            pressure_sampler=sampler,
            pid_alive_fn=_always_alive,
        )
        assert after["active_lease_count"] == 0
        assert after["reserved_ram_mb"] == pytest.approx(0.0)

    def test_reclaim_dead_expired_and_corrupted_rows(self, tmp_path: Path) -> None:
        sampler = _sampler(total_ram_mb=8192.0, avail_ram_mb=4096.0, cpu_busy_ratio=0.2)
        now = time.time()

        # Bootstrap DB via a real acquire (which stays alive).
        live = acquire_machine_lease(
            "live-job",
            estimated_ram_mb=256.0,
            ttl_seconds=600.0,
            timeout_seconds=0.0,
            lease_dir=tmp_path,
            pressure_sampler=sampler,
            pid_alive_fn=_always_alive,
            pid=2001,
        )
        assert live["acquired"] is True

        db_path = tmp_path / _DB_FILENAME
        conn = sqlite3.connect(str(db_path))
        try:
            rows = [
                ("ml-expired", 2002, "tok-exp", str(tmp_path), "exp", 128.0, "u", "u", now - 30.0),
                ("ml-dead-pid", 2003, "tok-dead", str(tmp_path), "dead", 128.0, "u", "u", now + 600.0),
                ("ml-nan-exp", 2004, "tok-nan", str(tmp_path), "nan", 128.0, "u", "u", "NaN"),
                ("ml-bad-pid", 0, "tok-pid0", str(tmp_path), "pid0", 128.0, "u", "u", now + 600.0),
                ("ml-neg-pid", -5, "tok-neg", str(tmp_path), "neg", 128.0, "u", "u", now + 600.0),
            ]
            conn.executemany(
                "INSERT INTO machine_leases ("
                "lease_id, pid, process_token, repo_root, workload_kind, "
                "estimated_ram_mb, acquired_utc, expires_utc, expires_epoch"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        def _selective_alive(pid: int) -> bool:
            return pid in {2001, 2002, 2004}

        result = reclaim_dead_leases(
            lease_dir=tmp_path,
            pid_alive_fn=_selective_alive,
        )
        reclaimed = set(result["reclaimed_lease_ids"])
        assert "ml-expired" in reclaimed
        assert "ml-dead-pid" in reclaimed
        assert "ml-nan-exp" in reclaimed
        assert "ml-bad-pid" in reclaimed
        assert "ml-neg-pid" in reclaimed
        assert live["lease_id"] not in reclaimed
        assert result["remaining_count"] == 1


class TestSelfCleaningLeaseHardening:
    """Behavioral tests for LeaseManager, LeaseScope, LeaseRecord, and atomic_rebind."""

    def test_acquire_get_list_release_and_double_release(self, tmp_path: Path) -> None:
        cleaned: list[str] = []
        closed: list[tuple[int, str]] = []
        mgr = LeaseManager(
            tmp_path / ".ops",
            worktree_cleanup_fn=cleaned.append,
            issue_close_fn=lambda num, cid: closed.append((num, cid)),
        )

        rec = mgr.acquire_lease("cid-alpha", issue_number=42, worktree_path="wt/alpha")
        assert rec.cid == "cid-alpha"
        assert rec.issue_number == 42

        fetched = mgr.get_lease("cid-alpha")
        assert fetched is not None
        assert fetched.cid == "cid-alpha"

        active = mgr.list_active_leases()
        assert [r.cid for r in active] == ["cid-alpha"]

        receipt1 = mgr.release_lease("cid-alpha", cascade=True)
        assert receipt1["retired_order"] == ["cid-alpha"]
        assert cleaned == ["wt/alpha"]
        assert closed == [(42, "cid-alpha")]
        assert mgr.get_lease("cid-alpha") is None
        assert mgr.list_active_leases() == []

        # Double release succeeds cleanly without error.
        receipt2 = mgr.release_lease("cid-alpha", cascade=True)
        assert receipt2["retired_order"] == ["cid-alpha"]
        assert receipt2["errors"] == []

    def test_lease_scope_cascades_release_on_exception(self, tmp_path: Path) -> None:
        mgr = LeaseManager(
            tmp_path / ".ops",
            worktree_cleanup_fn=lambda _p: None,
            issue_close_fn=lambda _n, _c: None,
        )
        with pytest.raises(RuntimeError, match="scope-fail"):
            with LeaseScope(mgr, "parent-1"):
                mgr.acquire_lease("child-1", parent_cid="parent-1")
                assert mgr.get_lease("child-1") is not None
                raise RuntimeError("scope-fail")

        assert mgr.get_lease("child-1") is None
        assert mgr.get_lease("parent-1") is None
        assert mgr.list_active_leases() == []

    def test_corrupted_json_skipped_by_list_and_get(self, tmp_path: Path) -> None:
        mgr = LeaseManager(tmp_path / ".ops")
        mgr.acquire_lease("good-cid")
        corrupt_path = mgr.leases_dir / "bad-cid.json"
        corrupt_path.write_text("{not valid json!!!", encoding="utf-8")

        assert mgr.get_lease("bad-cid") is None
        active = mgr.list_active_leases()
        assert [r.cid for r in active] == ["good-cid"]

    @pytest.mark.parametrize("bool_val", [True, False])
    def test_lease_record_from_dict_ignores_boolean_issue_number(
        self, bool_val: bool
    ) -> None:
        rec = LeaseRecord.from_dict({"cid": "bool-test", "issue_number": bool_val})
        assert rec.issue_number is None

    def test_atomic_rebind_protects_child_from_old_parent_cascade(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        mgr = LeaseManager(
            ops_dir,
            worktree_cleanup_fn=lambda _p: None,
            issue_close_fn=lambda _n, _c: None,
        )
        mgr.acquire_lease("old-parent")
        mgr.acquire_lease("new-parent")
        mgr.acquire_lease("child-x", parent_cid="old-parent")

        rebound = atomic_rebind(ops_dir, "child-x", "new-parent")
        assert rebound.parent_cid == "new-parent"
        assert rebound.rebound_from_cid == "old-parent"

        old_p = mgr.get_lease("old-parent")
        new_p = mgr.get_lease("new-parent")
        assert old_p is not None and "child-x" not in old_p.children
        assert new_p is not None and "child-x" in new_p.children

        # Releasing old parent must NOT retire rebound child.
        receipt = mgr.release_lease("old-parent", cascade=True)
        assert receipt["retired_order"] == ["old-parent"]
        assert mgr.get_lease("child-x") is not None
        assert mgr.get_lease("new-parent") is not None
