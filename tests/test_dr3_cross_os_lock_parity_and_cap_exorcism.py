"""Behavioral parity tests for DR-3 #8598: cross-OS file-lock parity and HARD_CAP exorcism."""

from __future__ import annotations

import errno
import json
import os
import pathlib
import threading
import time
from typing import Any

import pytest

from fractalpus import anti_sandbag_auditor
from fractalpus.fs_atomic import (
    atomic_file_lock,
    atomic_replace_with_retry,
    atomic_write_json,
    is_transient_fs_error,
)
from fractalpus.graveyard_cells import file_lock as gy_file_lock

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCOUT_PATH = _REPO_ROOT / "scripts" / "ghost_hands_research_scout.py"


def _run_contention_scenario(
    target_path: pathlib.Path,
    lock_path: pathlib.Path,
    *,
    use_graveyard: bool,
    n_writers: int = 6,
    increments_per_writer: int = 12,
) -> None:
    """Run concurrent read-modify-write writers plus a continuous JSON reader."""
    if use_graveyard:
        gy_file_lock._atomic_write_json(target_path, {"count": 0})
    else:
        atomic_write_json(target_path, {"count": 0})

    errors: list[BaseException] = []
    stop_reader = threading.Event()
    torn_reads = 0

    def _reader() -> None:
        nonlocal torn_reads
        while not stop_reader.is_set():
            try:
                raw = target_path.read_text(encoding="utf-8-sig")
                data = json.loads(raw)
                if not isinstance(data, dict) or not isinstance(data.get("count"), int):
                    torn_reads += 1
            except (ValueError, TypeError):
                torn_reads += 1
            except OSError:
                # Transient Windows sharing violation during concurrent replace is ok.
                pass
            time.sleep(0.002)

    def _writer() -> None:
        for _ in range(increments_per_writer):
            try:
                if use_graveyard:
                    with gy_file_lock._graveyard_file_lock(lock_path, timeout_s=10.0):
                        current = json.loads(target_path.read_text(encoding="utf-8-sig"))
                        gy_file_lock._atomic_write_json(
                            target_path,
                            {"count": int(current["count"]) + 1},
                        )
                else:
                    with atomic_file_lock(lock_path, timeout_s=10.0):
                        current = json.loads(target_path.read_text(encoding="utf-8-sig"))
                        atomic_write_json(
                            target_path,
                            {"count": int(current["count"]) + 1},
                        )
            except Exception as exc:  # noqa: BLE001  # pragma: no cover - captured for assertion
                errors.append(exc)
                return

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()
    writers = [threading.Thread(target=_writer) for _ in range(n_writers)]
    for t in writers:
        t.start()
    for t in writers:
        t.join(timeout=20.0)
    stop_reader.set()
    reader_thread.join(timeout=5.0)

    assert not errors, f"Writer errors under contention: {errors!r}"
    assert torn_reads == 0
    final_data = json.loads(target_path.read_text(encoding="utf-8-sig"))
    assert final_data["count"] == n_writers * increments_per_writer


def test_fs_atomic_concurrent_contention(tmp_path: pathlib.Path) -> None:
    _run_contention_scenario(
        tmp_path / "counter.json",
        tmp_path / "counter.json.lock",
        use_graveyard=False,
    )


def test_graveyard_file_lock_concurrent_contention(tmp_path: pathlib.Path) -> None:
    _run_contention_scenario(
        tmp_path / "gy_counter.json",
        tmp_path / "gy_counter.json.lock",
        use_graveyard=True,
    )


def test_atomic_file_lock_timeout_reports_holder_and_waited(tmp_path: pathlib.Path) -> None:
    lock_path = tmp_path / "held.lock"
    acquired_evt = threading.Event()
    release_evt = threading.Event()

    def _holder() -> None:
        with atomic_file_lock(lock_path, timeout_s=2.0):
            acquired_evt.set()
            release_evt.wait(timeout=5.0)

    t = threading.Thread(target=_holder)
    t.start()
    try:
        assert acquired_evt.wait(timeout=3.0)
        with (
            pytest.raises(TimeoutError) as exc_info,
            atomic_file_lock(lock_path, timeout_s=0.12, base_delay_s=0.01, max_delay_s=0.03),
        ):
            pytest.fail("Expected TimeoutError while lock is held")
        msg = str(exc_info.value)
        assert "holder_pid=" in msg
        assert "waited_s=" in msg
        assert "last_error=" in msg
    finally:
        release_evt.set()
        t.join(timeout=5.0)
    assert lock_path.exists()


def test_graveyard_file_lock_timeout_reports_holder_and_waited(tmp_path: pathlib.Path) -> None:
    lock_path = tmp_path / "gy_held.lock"
    acquired_evt = threading.Event()
    release_evt = threading.Event()

    def _holder() -> None:
        with gy_file_lock._graveyard_file_lock(lock_path, timeout_s=2.0):
            acquired_evt.set()
            release_evt.wait(timeout=5.0)

    t = threading.Thread(target=_holder)
    t.start()
    try:
        assert acquired_evt.wait(timeout=3.0)
        with (
            pytest.raises(TimeoutError) as exc_info,
            gy_file_lock._graveyard_file_lock(
                lock_path,
                timeout_s=0.12,
                base_delay_s=0.01,
                max_delay_s=0.03,
            ),
        ):
            pytest.fail("Expected TimeoutError while graveyard lock is held")
        msg = str(exc_info.value)
        assert "holder_pid=" in msg
        assert "waited_s=" in msg
        assert "last_error=" in msg
    finally:
        release_evt.set()
        t.join(timeout=5.0)
    assert lock_path.exists()


def test_non_transient_errors_propagate_immediately(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "a.tmp"
    dst = tmp_path / "a.json"
    src.write_text("{}", encoding="utf-8")

    # Non-transient error classification sanity
    assert not is_transient_fs_error(FileNotFoundError("missing"))
    assert not is_transient_fs_error(OSError(errno.EINVAL, "bad arg"))

    calls = 0

    def _bad_replace(_s: Any, _d: Any) -> None:
        nonlocal calls
        calls += 1
        raise OSError(errno.EINVAL, "invalid replace")

    monkeypatch.setattr(os, "replace", _bad_replace)
    start = time.monotonic()
    with pytest.raises(OSError) as exc_info:
        atomic_replace_with_retry(src, dst, max_attempts=5, base_delay_s=0.05)
    assert exc_info.value.errno == errno.EINVAL
    assert calls == 1
    assert (time.monotonic() - start) < 0.25


def test_graveyard_lock_propagates_non_transient_lock_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_path = tmp_path / "nontransient.lock"

    def _fail_lock(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.EBADF, "bad fd")

    if gy_file_lock._msvcrt is not None:
        monkeypatch.setattr(gy_file_lock._msvcrt, "locking", _fail_lock)
    elif gy_file_lock._fcntl is not None:
        monkeypatch.setattr(gy_file_lock._fcntl, "flock", _fail_lock)
    else:
        pytest.skip("No OS lock backend available")

    start = time.monotonic()
    with (
        pytest.raises(OSError) as exc_info,
        gy_file_lock._graveyard_file_lock(lock_path, timeout_s=2.0),
    ):
        pytest.fail("Expected immediate OSError propagation")
    assert exc_info.value.errno == errno.EBADF
    assert (time.monotonic() - start) < 0.5


def test_transient_permission_error_retries_and_exhausts(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_replace = os.replace
    src = tmp_path / "retry.tmp"
    dst = tmp_path / "retry.json"
    src.write_text('{"ok": true}\n', encoding="utf-8")

    # Succeeds on 3rd attempt (2 transient failures: PermissionError + winerror=32)
    attempts = 0

    def _flaky_replace(s: Any, d: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError("busy 1")
        if attempts == 2:
            err = OSError(errno.EACCES, "sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        real_replace(s, d)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    atomic_replace_with_retry(src, dst, max_attempts=5, base_delay_s=0.001, max_delay_s=0.005)
    assert attempts == 3
    assert json.loads(dst.read_text(encoding="utf-8")) == {"ok": True}

    # Same retry behavior through graveyard_cells.file_lock._atomic_write_bytes
    attempts = 0
    gy_file_lock._atomic_write_bytes(dst, b'{"via": "graveyard"}\n')
    assert attempts == 3
    assert json.loads(dst.read_text(encoding="utf-8")) == {"via": "graveyard"}

    # Persistent PermissionError exhausts retries and raises
    def _always_denied(_s: Any, _d: Any) -> None:
        raise PermissionError("permanently locked")

    monkeypatch.setattr(os, "replace", _always_denied)
    src2 = tmp_path / "perm.tmp"
    src2.write_text("x", encoding="utf-8")
    with pytest.raises(PermissionError):
        atomic_replace_with_retry(src2, dst, max_attempts=3, base_delay_s=0.001, max_delay_s=0.005)


def test_fallback_stale_lock_recovery_by_mtime_and_dead_pid(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gy_file_lock, "_msvcrt", None)
    monkeypatch.setattr(gy_file_lock, "_fcntl", None)

    # 1. Expired mtime recovery
    lock_mtime = tmp_path / "stale_mtime.lock"
    lock_mtime.write_text("not-a-pid\n", encoding="utf-8")
    old_ts = time.time() - 600.0
    os.utime(lock_mtime, (old_ts, old_ts))
    with gy_file_lock._graveyard_file_lock(lock_mtime, timeout_s=0.5):
        assert lock_mtime.exists()
    assert not lock_mtime.exists()

    # 2. Dead PID recovery (even when mtime is fresh)
    lock_pid = tmp_path / "stale_pid.lock"
    lock_pid.write_text("99999999 0.0\n", encoding="utf-8")
    monkeypatch.setattr(gy_file_lock, "_pid_is_alive", lambda _pid: False)
    with gy_file_lock._graveyard_file_lock(lock_pid, timeout_s=0.5):
        assert lock_pid.exists()
    assert not lock_pid.exists()


def test_ghost_hands_research_scout_has_zero_hard_cap_symbols() -> None:
    text = _SCOUT_PATH.read_text(encoding="utf-8")
    assert "HARD_CAP" not in text
    findings = anti_sandbag_auditor.scan_python_for_hard_cap_slop(_SCOUT_PATH)
    assert findings == []
