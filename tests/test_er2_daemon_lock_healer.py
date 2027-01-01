"""Behavioral and adversarial tests for daemon lock self-healing and reconciler wiring."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.cross_os_proc import ProcessIdentity
from fractalpus.autopilot.daemon_lock_healer import (
    DEFAULT_LOCK_TTL_SEC,
    heal_expired_daemon_locks,
)
from fractalpus.autopilot.supervisor_reconciler import (
    DesiredDaemonSpec,
    SupervisorReconciler,
)

DEAD_PID_A = 999_991
DEAD_PID_B = 999_992
LIVE_TEST_PID = os.getpid()
BASE_NOW_TS = 1_770_000_000.0


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _write_json_lock(path: Path, payload: dict[str, Any], *, mtime_ts: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if mtime_ts is not None:
        os.utime(path, (mtime_ts, mtime_ts))
    return path


def _write_raw_lock(path: Path, content: str, *, mtime_ts: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if mtime_ts is not None:
        os.utime(path, (mtime_ts, mtime_ts))
    return path


def _details_by_path(receipt: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["path"]: entry for entry in receipt["details"]}


def _identity_stub(pid: int) -> ProcessIdentity | None:
    if pid == LIVE_TEST_PID:
        return ProcessIdentity(pid=pid, create_time=1_769_999_000.0, cmdline=("python", "daemon"))
    return None


def test_core_acceptance_reaps_two_dead_locks_preserves_live_and_writes_receipt(
    tmp_path: Path,
) -> None:
    lock_dir = tmp_path / "locks"
    receipt_path = tmp_path / "receipts" / "lock_heal.json"
    expired_start = BASE_NOW_TS - (DEFAULT_LOCK_TTL_SEC + 120.0)
    fresh_start = BASE_NOW_TS - 30.0

    dead_one = _write_json_lock(
        lock_dir / "worker_a.lock",
        {"pid": DEAD_PID_A, "started_utc": _iso_utc(expired_start)},
        mtime_ts=expired_start,
    )
    dead_two = _write_json_lock(
        lock_dir / "worker_b.lock.lock",
        {"pid": DEAD_PID_B, "started_utc": _iso_utc(expired_start)},
        mtime_ts=expired_start,
    )
    live_lock = _write_json_lock(
        lock_dir / "live_daemon.lock",
        {"pid": LIVE_TEST_PID, "started_utc": _iso_utc(fresh_start)},
        mtime_ts=fresh_start,
    )
    live_before = live_lock.read_text(encoding="utf-8")

    receipt = heal_expired_daemon_locks(
        lock_dir,
        now_ts=BASE_NOW_TS,
        pid_alive_fn=lambda pid: pid == LIVE_TEST_PID,
        identity_fn=_identity_stub,
        receipt_path=receipt_path,
    )

    assert receipt["ok"] is True
    assert receipt["scanned_count"] == 3
    assert receipt["healed_count"] == 2
    assert receipt["preserved_live"] == 1
    assert receipt["errors"] == []
    assert not dead_one.exists()
    assert not dead_two.exists()
    assert live_lock.exists()
    assert live_lock.read_text(encoding="utf-8") == live_before
    assert receipt["reaped_paths"] == sorted([str(dead_one), str(dead_two)])
    assert receipt["preserved_paths"] == [str(live_lock)]

    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted == receipt
    assert persisted["receipt_path"] == str(receipt_path)


def test_sweeps_both_lock_and_double_lock_suffixes_and_ignores_unrelated_files(
    tmp_path: Path,
) -> None:
    lock_dir = tmp_path / "locks"
    dead_single = _write_json_lock(
        lock_dir / "alpha.lock",
        {"pid": DEAD_PID_A, "started_utc": _iso_utc(BASE_NOW_TS - 10.0)},
        mtime_ts=BASE_NOW_TS - 10.0,
    )
    dead_double = _write_json_lock(
        lock_dir / "beta.lock.lock",
        {"pid": DEAD_PID_B, "started_utc": _iso_utc(BASE_NOW_TS - 10.0)},
        mtime_ts=BASE_NOW_TS - 10.0,
    )
    live_double = _write_json_lock(
        lock_dir / "gamma.lock.lock",
        {"pid": LIVE_TEST_PID, "started_utc": _iso_utc(BASE_NOW_TS - 10.0)},
        mtime_ts=BASE_NOW_TS - 10.0,
    )
    ignored_txt = _write_raw_lock(lock_dir / "notes.txt", "keep me")
    ignored_json = _write_raw_lock(lock_dir / "state.json", "{}")
    ignored_pid = _write_json_lock(lock_dir / "daemon.pid", {"pid": DEAD_PID_A})

    receipt = heal_expired_daemon_locks(
        lock_dir,
        ttl_sec=600.0,
        now_ts=BASE_NOW_TS,
        pid_alive_fn=lambda pid: pid == LIVE_TEST_PID,
        identity_fn=_identity_stub,
    )

    assert receipt["ok"] is True
    assert receipt["scanned_count"] == 3
    assert receipt["healed_count"] == 2
    assert receipt["preserved_live"] == 1
    assert not dead_single.exists()
    assert not dead_double.exists()
    assert live_double.exists()
    assert ignored_txt.exists()
    assert ignored_json.exists()
    assert ignored_pid.exists()


def test_ttl_expired_live_pid_reaped_with_lease_expired_across_all_expiry_sources(
    tmp_path: Path,
) -> None:
    lock_dir = tmp_path / "locks"
    ttl_sec = 300.0

    # Expired live locks across explicit expires_utc, explicit expires_at_ts,
    # payload started_utc + ttl_sec, and file mtime + ttl_sec.
    exp_utc_lock = _write_json_lock(
        lock_dir / "exp_utc.lock",
        {"pid": LIVE_TEST_PID, "expires_utc": _iso_utc(BASE_NOW_TS - 1.0)},
        mtime_ts=BASE_NOW_TS - 10.0,
    )
    exp_ts_lock = _write_json_lock(
        lock_dir / "exp_ts.lock",
        {"pid": LIVE_TEST_PID, "expires_at_ts": BASE_NOW_TS - 5.0},
        mtime_ts=BASE_NOW_TS - 10.0,
    )
    started_exp_lock = _write_json_lock(
        lock_dir / "started_exp.lock",
        {"pid": LIVE_TEST_PID, "started_utc": _iso_utc(BASE_NOW_TS - 301.0)},
        mtime_ts=BASE_NOW_TS - 10.0,
    )
    mtime_exp_lock = _write_json_lock(
        lock_dir / "mtime_exp.lock",
        {"pid": LIVE_TEST_PID},
        mtime_ts=BASE_NOW_TS - 301.0,
    )

    # Non-expired live locks across the same expiry sources.
    fresh_utc_lock = _write_json_lock(
        lock_dir / "fresh_utc.lock",
        {"pid": LIVE_TEST_PID, "expires_utc": _iso_utc(BASE_NOW_TS + 60.0)},
        mtime_ts=BASE_NOW_TS - 5000.0,
    )
    fresh_ts_lock = _write_json_lock(
        lock_dir / "fresh_ts.lock",
        {"pid": LIVE_TEST_PID, "expires_at_ts": BASE_NOW_TS + 60.0},
        mtime_ts=BASE_NOW_TS - 5000.0,
    )
    fresh_started_lock = _write_json_lock(
        lock_dir / "fresh_started.lock",
        {"pid": LIVE_TEST_PID, "started_utc": _iso_utc(BASE_NOW_TS - 60.0)},
        mtime_ts=BASE_NOW_TS - 5000.0,
    )
    fresh_mtime_lock = _write_json_lock(
        lock_dir / "fresh_mtime.lock",
        {"pid": LIVE_TEST_PID},
        mtime_ts=BASE_NOW_TS - 60.0,
    )

    receipt = heal_expired_daemon_locks(
        lock_dir,
        ttl_sec=ttl_sec,
        now_ts=BASE_NOW_TS,
        pid_alive_fn=lambda pid: pid == LIVE_TEST_PID,
        identity_fn=_identity_stub,
    )

    assert receipt["ok"] is True
    assert receipt["scanned_count"] == 8
    assert receipt["healed_count"] == 4
    assert receipt["preserved_live"] == 4

    details = _details_by_path(receipt)
    for expired_path, expected_source in (
        (exp_utc_lock, "explicit:expires_utc"),
        (exp_ts_lock, "explicit:expires_at_ts"),
        (started_exp_lock, "payload_ttl:started_utc"),
        (mtime_exp_lock, "mtime_ttl"),
    ):
        assert not expired_path.exists()
        entry = details[str(expired_path)]
        assert entry["action"] == "reaped"
        assert entry["reason"] == "lease_expired"
        assert entry["expired"] is True
        assert entry["expiry_source"] == expected_source

    for fresh_path, expected_source in (
        (fresh_utc_lock, "explicit:expires_utc"),
        (fresh_ts_lock, "explicit:expires_at_ts"),
        (fresh_started_lock, "payload_ttl:started_utc"),
        (fresh_mtime_lock, "mtime_ttl"),
    ):
        assert fresh_path.exists()
        entry = details[str(fresh_path)]
        assert entry["action"] == "preserved"
        assert entry["reason"] == "live_non_expired"
        assert entry["expired"] is False
        assert entry["expiry_source"] == expected_source


def test_malformed_and_empty_lockfiles_respect_ttl_expiry(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    ttl_sec = 600.0
    fresh_mtime = BASE_NOW_TS - 30.0
    expired_mtime = BASE_NOW_TS - 605.0

    fresh_empty = _write_raw_lock(lock_dir / "fresh_empty.lock", "", mtime_ts=fresh_mtime)
    fresh_corrupt = _write_raw_lock(
        lock_dir / "fresh_corrupt.lock", "{not-json", mtime_ts=fresh_mtime
    )
    expired_empty = _write_raw_lock(lock_dir / "expired_empty.lock", "   \n", mtime_ts=expired_mtime)
    expired_corrupt = _write_raw_lock(
        lock_dir / "expired_corrupt.lock.lock", "truncated-garbage", mtime_ts=expired_mtime
    )

    receipt = heal_expired_daemon_locks(
        lock_dir,
        ttl_sec=ttl_sec,
        now_ts=BASE_NOW_TS,
        pid_alive_fn=lambda pid: pid == LIVE_TEST_PID,
        identity_fn=_identity_stub,
    )

    assert receipt["ok"] is True
    assert receipt["scanned_count"] == 4
    assert receipt["healed_count"] == 2
    assert receipt["preserved_live"] == 0
    assert fresh_empty.exists()
    assert fresh_corrupt.exists()
    assert not expired_empty.exists()
    assert not expired_corrupt.exists()
    assert receipt["skipped_paths"] == sorted([str(fresh_empty), str(fresh_corrupt)])
    assert receipt["reaped_paths"] == sorted([str(expired_empty), str(expired_corrupt)])

    details = _details_by_path(receipt)
    assert details[str(expired_empty)]["reason"] == "expired_empty_pid_lock"
    assert details[str(expired_corrupt)]["reason"] == "expired_corrupt_pid_lock"
    assert details[str(fresh_empty)]["action"] == "skipped"
    assert details[str(fresh_corrupt)]["action"] == "skipped"


def test_missing_lock_dir_returns_clean_empty_receipt_and_persists_if_requested(
    tmp_path: Path,
) -> None:
    missing_dir = tmp_path / "does_not_exist"
    receipt_path = tmp_path / "out" / "empty_receipt.json"

    receipt = heal_expired_daemon_locks(
        missing_dir,
        now_ts=BASE_NOW_TS,
        receipt_path=receipt_path,
    )

    assert receipt["ok"] is True
    assert receipt["scanned_count"] == 0
    assert receipt["healed_count"] == 0
    assert receipt["preserved_live"] == 0
    assert receipt["reaped_paths"] == []
    assert receipt["preserved_paths"] == []
    assert receipt["skipped_paths"] == []
    assert receipt["errors"] == []
    assert receipt_path.is_file()
    assert json.loads(receipt_path.read_text(encoding="utf-8")) == receipt


@pytest.mark.parametrize(
    "bad_ttl",
    [-1, -0.001, float("nan"), float("inf"), float("-inf"), True, False, "bad"],
)
def test_invalid_ttl_sec_raises_value_error(tmp_path: Path, bad_ttl: Any) -> None:
    with pytest.raises(ValueError):
        heal_expired_daemon_locks(tmp_path, ttl_sec=bad_ttl)


@pytest.mark.parametrize("bad_now", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_now_ts_raises_value_error(tmp_path: Path, bad_now: float) -> None:
    with pytest.raises(ValueError):
        heal_expired_daemon_locks(tmp_path, now_ts=bad_now)


def test_recursive_sweep_toggle(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    top_dead = _write_json_lock(
        lock_dir / "top.lock",
        {"pid": DEAD_PID_A, "started_utc": _iso_utc(BASE_NOW_TS - 20.0)},
        mtime_ts=BASE_NOW_TS - 20.0,
    )
    nested_dead = _write_json_lock(
        lock_dir / "sub" / "deep" / "nested.lock.lock",
        {"pid": DEAD_PID_B, "started_utc": _iso_utc(BASE_NOW_TS - 20.0)},
        mtime_ts=BASE_NOW_TS - 20.0,
    )
    nested_live = _write_json_lock(
        lock_dir / "sub" / "live.lock",
        {"pid": LIVE_TEST_PID, "started_utc": _iso_utc(BASE_NOW_TS - 20.0)},
        mtime_ts=BASE_NOW_TS - 20.0,
    )

    shallow = heal_expired_daemon_locks(
        lock_dir,
        ttl_sec=600.0,
        now_ts=BASE_NOW_TS,
        pid_alive_fn=lambda pid: pid == LIVE_TEST_PID,
        identity_fn=_identity_stub,
        recursive=False,
    )
    assert shallow["ok"] is True
    assert shallow["recursive"] is False
    assert shallow["scanned_count"] == 1
    assert shallow["healed_count"] == 1
    assert shallow["preserved_live"] == 0
    assert not top_dead.exists()
    assert nested_dead.exists()
    assert nested_live.exists()

    deep = heal_expired_daemon_locks(
        lock_dir,
        ttl_sec=600.0,
        now_ts=BASE_NOW_TS,
        pid_alive_fn=lambda pid: pid == LIVE_TEST_PID,
        identity_fn=_identity_stub,
        recursive=True,
    )
    assert deep["ok"] is True
    assert deep["recursive"] is True
    assert deep["scanned_count"] == 2
    assert deep["healed_count"] == 1
    assert deep["preserved_live"] == 1
    assert not nested_dead.exists()
    assert nested_live.exists()


def test_supervisor_reconciler_heal_lock_dir_and_reconcile_all_integration(
    tmp_path: Path,
) -> None:
    lock_dir = tmp_path / "locks"
    receipt_direct = tmp_path / "receipts" / "direct.json"
    receipt_reconcile = tmp_path / "receipts" / "reconcile.json"

    dead_direct = _write_json_lock(
        lock_dir / "dead_direct.lock",
        {"pid": DEAD_PID_A, "started_utc": _iso_utc(BASE_NOW_TS - 120.0)},
        mtime_ts=BASE_NOW_TS - 120.0,
    )
    live_lock = _write_json_lock(
        lock_dir / "healthy.lock",
        {"pid": LIVE_TEST_PID, "started_utc": _iso_utc(BASE_NOW_TS - 30.0)},
        mtime_ts=BASE_NOW_TS - 30.0,
    )

    reconciler = SupervisorReconciler(
        pid_alive_fn=lambda pid: pid == LIVE_TEST_PID,
        identity_fn=_identity_stub,
        clock=lambda: BASE_NOW_TS,
    )

    direct_receipt = reconciler.heal_lock_dir(
        lock_dir,
        ttl_sec=600.0,
        receipt_path=receipt_direct,
    )
    assert direct_receipt["ok"] is True
    assert direct_receipt["healed_count"] == 1
    assert direct_receipt["preserved_live"] == 1
    assert not dead_direct.exists()
    assert live_lock.exists()
    assert receipt_direct.is_file()

    # Add a fresh dead lock and run reconcile_all with lock healing wired in.
    dead_for_all = _write_json_lock(
        lock_dir / "dead_reconcile.lock.lock",
        {"pid": DEAD_PID_B, "started_utc": _iso_utc(BASE_NOW_TS - 10.0)},
        mtime_ts=BASE_NOW_TS - 10.0,
    )
    spawned: list[str] = []
    specs = [
        DesiredDaemonSpec(name="healthy-svc", pid_path=live_lock),
        DesiredDaemonSpec(name="down-svc", pid_path=dead_for_all),
    ]

    summary = reconciler.reconcile_all(
        specs,
        spawn_fn_factory=lambda spec: (lambda: (spawned.append(spec.name) or {"pid": 4242})),
        lock_dir=lock_dir,
        lock_ttl_sec=600.0,
        lock_receipt_path=receipt_reconcile,
    )

    assert summary["ok"] is True
    assert summary["total"] == 2
    assert summary["counts"] == {"healthy": 1, "resurrected": 1}
    assert spawned == ["down-svc"]
    assert not dead_for_all.exists()
    assert live_lock.exists()

    healing = summary["lock_healing"]
    assert healing["ok"] is True
    assert healing["healed_count"] == 1
    assert healing["preserved_live"] == 1
    assert receipt_reconcile.is_file()
    assert json.loads(receipt_reconcile.read_text(encoding="utf-8")) == healing
