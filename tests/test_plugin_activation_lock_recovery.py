"""Behavioral tests for plugin activation lock jittered backoff and stale-PID reclamation."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus import plugin_recovery


def _make_live(tmp_path: Path) -> Path:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    return plugins_dir / "fractalpus"


def test_plugin_lock_writes_owner_metadata_and_compat_fields(tmp_path: Path) -> None:
    live = _make_live(tmp_path)
    state_dir = plugin_recovery.plugin_state_dir(live.parent)
    meta_path = state_dir / "activation.lock.meta"

    with plugin_recovery.plugin_lock(live, timeout_s=2.0, holder_caller="test:owner_meta"):
        assert meta_path.is_file()
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        assert data["pid"] == os.getpid()
        assert data["host"] == socket.gethostname()
        assert data["holder_caller"] == "test:owner_meta"
        assert isinstance(data["thread_id"], int)
        assert isinstance(data["acquired_at_utc"], str) and data["acquired_at_utc"]
        assert data["acquired_utc"] == data["acquired_at_utc"]

    assert not meta_path.exists()


def test_jittered_exponential_backoff_succeeds_when_lock_releases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _make_live(tmp_path)
    held_ready = threading.Event()
    release_now = threading.Event()
    holder_errors: list[BaseException] = []

    def _holder() -> None:
        try:
            with plugin_recovery.plugin_lock(live, timeout_s=2.0, holder_caller="test:holder"):
                held_ready.set()
                release_now.wait(timeout=2.0)
        except OSError as exc:  # pragma: no cover
            holder_errors.append(exc)
            held_ready.set()

    thread = threading.Thread(target=_holder, daemon=True)
    thread.start()
    assert held_ready.wait(timeout=2.0)
    assert not holder_errors

    recorded_sleeps: list[float] = []
    real_sleep = time.sleep

    def _spy_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)
        if len(recorded_sleeps) >= 3:
            release_now.set()
        real_sleep(min(seconds, 0.01))

    monkeypatch.setattr(plugin_recovery.time, "sleep", _spy_sleep)
    monkeypatch.setattr(plugin_recovery.random, "random", lambda: 0.5)

    with plugin_recovery.plugin_lock(
        live,
        timeout_s=3.0,
        poll_interval_s=0.01,
        holder_caller="test:waiter",
    ):
        pass

    thread.join(timeout=2.0)
    assert not holder_errors
    assert len(recorded_sleeps) >= 3
    # With random() == 0.5, jitter factor is 0.75: 0.0075, 0.015, 0.030 (exponential growth).
    assert recorded_sleeps[0] < recorded_sleeps[1] < recorded_sleeps[2]


def test_dead_pid_stale_lock_exceeding_grace_is_reclaimed_with_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _make_live(tmp_path)
    state_dir = plugin_recovery.plugin_state_dir(live.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "activation.lock"
    meta_path = state_dir / "activation.lock.meta"

    stale_pid = 999_999
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
    lock_path.write_bytes(b"stale")
    meta_path.write_text(
        json.dumps(
            {
                "pid": stale_pid,
                "host": socket.gethostname(),
                "acquired_at_utc": old_ts,
                "acquired_utc": old_ts,
                "holder_caller": "crashed:worker",
            }
        ),
        encoding="utf-8",
    )

    real_try = plugin_recovery._try_acquire_lock_nb
    attempts = {"count": 0}

    def _contend_once_then_real(lock: object, fd: int) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise OSError("simulated stale lock contention")
        real_try(lock, fd)

    monkeypatch.setattr(plugin_recovery, "_try_acquire_lock_nb", _contend_once_then_real)

    receipts: list[dict[str, object]] = []
    with plugin_recovery.plugin_lock(
        live,
        timeout_s=2.0,
        poll_interval_s=0.01,
        pid_alive_checker=lambda pid: False,
        stale_grace_s=30.0,
        on_reclaim=receipts.append,
    ):
        current_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert current_meta["pid"] == os.getpid()

    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt["event"] == "reclaimed_stale_lock"
    assert receipt["stale_pid"] == stale_pid
    assert receipt["host"] == socket.gethostname()
    assert receipt["lock_path"] == str(lock_path)
    assert isinstance(receipt["age_s"], float) and receipt["age_s"] >= 100.0
    assert isinstance(receipt["reclaimed_at_utc"], str) and receipt["reclaimed_at_utc"]
    assert receipt["reclaimed_by_pid"] == os.getpid()


def test_dead_pid_within_stale_grace_is_not_reclaimed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _make_live(tmp_path)
    state_dir = plugin_recovery.plugin_state_dir(live.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "activation.lock"
    meta_path = state_dir / "activation.lock.meta"

    recent_ts = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()
    lock_path.write_bytes(b"fresh")
    meta_path.write_text(
        json.dumps(
            {
                "pid": 999_999,
                "host": socket.gethostname(),
                "acquired_at_utc": recent_ts,
                "acquired_utc": recent_ts,
            }
        ),
        encoding="utf-8",
    )

    def _always_contend(lock: object, fd: int) -> None:
        raise OSError("locked")

    monkeypatch.setattr(plugin_recovery, "_try_acquire_lock_nb", _always_contend)

    receipts: list[dict[str, object]] = []
    with (
        pytest.raises(OSError, match="plugin activation lock unavailable"),
        plugin_recovery.plugin_lock(
            live,
            timeout_s=0.05,
            poll_interval_s=0.01,
            pid_alive_checker=lambda pid: False,
            stale_grace_s=30.0,
            on_reclaim=receipts.append,
        ),
    ):
        pass

    assert receipts == []
    assert meta_path.is_file()


def test_live_pid_lock_is_strictly_respected_never_broken(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _make_live(tmp_path)
    state_dir = plugin_recovery.plugin_state_dir(live.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "activation.lock"
    meta_path = state_dir / "activation.lock.meta"

    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    lock_path.write_bytes(b"live")
    meta_path.write_text(
        json.dumps(
            {
                "pid": 424242,
                "host": socket.gethostname(),
                "acquired_at_utc": old_ts,
                "acquired_utc": old_ts,
                "holder_caller": "live:holder",
            }
        ),
        encoding="utf-8",
    )

    def _always_contend(lock: object, fd: int) -> None:
        raise OSError("locked by live process")

    monkeypatch.setattr(plugin_recovery, "_try_acquire_lock_nb", _always_contend)

    receipts: list[dict[str, object]] = []
    with (
        pytest.raises(OSError, match="plugin activation lock unavailable"),
        plugin_recovery.plugin_lock(
            live,
            timeout_s=0.05,
            poll_interval_s=0.01,
            pid_alive_checker=lambda pid: True,
            stale_grace_s=1.0,
            on_reclaim=receipts.append,
        ),
    ):
        pass

    assert receipts == []
    assert lock_path.read_bytes() == b"live"
    assert json.loads(meta_path.read_text(encoding="utf-8"))["pid"] == 424242


def test_different_host_or_invalid_pid_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = _make_live(tmp_path)
    state_dir = plugin_recovery.plugin_state_dir(live.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "activation.lock"
    meta_path = state_dir / "activation.lock.meta"

    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    lock_path.write_bytes(b"remote")

    def _always_contend(lock: object, fd: int) -> None:
        raise OSError("locked")

    monkeypatch.setattr(plugin_recovery, "_try_acquire_lock_nb", _always_contend)

    for bad_meta in (
        {"pid": 999_999, "host": "other-host.invalid", "acquired_at_utc": old_ts},
        {"pid": "not-an-int", "host": socket.gethostname(), "acquired_at_utc": old_ts},
    ):
        meta_path.write_text(json.dumps(bad_meta), encoding="utf-8")
        receipts: list[dict[str, object]] = []
        with (
            pytest.raises(OSError, match="plugin activation lock unavailable"),
            plugin_recovery.plugin_lock(
                live,
                timeout_s=0.03,
                poll_interval_s=0.01,
                pid_alive_checker=lambda pid: False,
                stale_grace_s=1.0,
                on_reclaim=receipts.append,
            ),
        ):
            pass
        assert receipts == []


def test_is_pid_alive_reports_current_process_alive_and_invalid_dead() -> None:
    assert plugin_recovery._is_pid_alive(os.getpid()) is True
    assert plugin_recovery._is_pid_alive(0) is False
    assert plugin_recovery._is_pid_alive(-42) is False
