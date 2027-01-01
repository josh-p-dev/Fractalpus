"""Behavioral tests for AX-1 #8091: Windows lock retry/holder diagnostics & utf-8-sig BOM JSON."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus import fs_atomic
from fractalpus.rsi import consult


def _win_oserror(winerror: int, message: str = "locked") -> OSError:
    err = OSError(message)
    err.winerror = winerror  # type: ignore[attr-defined]
    return err


def test_is_transient_fs_error_covers_winerror_and_posix() -> None:
    assert fs_atomic.is_transient_fs_error(PermissionError("denied")) is True
    for code in (5, 32, 33):
        assert fs_atomic.is_transient_fs_error(_win_oserror(code)) is True
    for err_no in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EBUSY):
        assert fs_atomic.is_transient_fs_error(OSError(err_no, "busy")) is True
    assert fs_atomic.is_transient_fs_error(OSError(errno.ENOENT, "missing")) is False


def test_atomic_replace_with_retry_recovers_from_transient_errors(tmp_path: Path) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("ok", encoding="utf-8")

    real_replace = os.replace
    calls = 0

    def flaky_replace(a: str, b: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _win_oserror(5, "access denied")
        if calls == 2:
            raise _win_oserror(33, "lock violation")
        real_replace(a, b)

    with patch.object(os, "replace", side_effect=flaky_replace):
        fs_atomic.atomic_replace_with_retry(src, dst, timeout_s=2.0, base_delay_s=0.001)

    assert calls == 3
    assert dst.read_text(encoding="utf-8") == "ok"


def test_atomic_file_lock_writes_and_cleans_holder_meta(tmp_path: Path) -> None:
    lock_target = tmp_path / "state.json"
    lock_path = fs_atomic.normalize_lock_path(lock_target)
    holder_path = lock_path.with_name(f"{lock_path.name}.holder")

    with fs_atomic.atomic_file_lock(lock_target, timeout_s=1.0) as acquired:
        assert acquired == lock_path
        assert holder_path.is_file()
        meta = json.loads(holder_path.read_text(encoding="utf-8"))
        assert meta["pid"] == os.getpid()
        assert "acquired_at_utc" in meta
        assert "hostname" in meta

    assert not holder_path.exists()


def test_atomic_file_lock_recovers_from_transient_lock_contention(tmp_path: Path) -> None:
    lock_target = tmp_path / "contended.lock"
    attempts = 0
    real_try_lock = fs_atomic._try_lock_fd

    def flaky_lock(fd: int) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _win_oserror(33, "lock violation")
        real_try_lock(fd)

    with (
        patch.object(fs_atomic, "_try_lock_fd", side_effect=flaky_lock),
        fs_atomic.acquire_file_lock(lock_target, timeout_s=1.0, base_delay_s=0.001),
    ):
        assert attempts == 3


def test_atomic_file_lock_timeout_reports_holder_pid_diagnostics(tmp_path: Path) -> None:
    lock_target = tmp_path / "held.json"
    lock_path = fs_atomic.normalize_lock_path(lock_target)
    holder_path = lock_path.with_name(f"{lock_path.name}.holder")
    holder_path.write_text(
        json.dumps({"pid": 424242, "acquired_at_utc": "2027-01-01T00:00:00+00:00", "hostname": "test-host"}),
        encoding="utf-8",
    )

    def always_locked(_fd: int) -> None:
        raise _win_oserror(32, "sharing violation")

    with (
        patch.object(fs_atomic, "_try_lock_fd", side_effect=always_locked),
        pytest.raises(TimeoutError) as exc_info,
        fs_atomic.atomic_file_lock(lock_target, timeout_s=0.03, base_delay_s=0.005),
    ):
        pass

    msg = str(exc_info.value)
    assert "holder_pid=424242" in msg
    assert str(lock_path) in msg
    assert "waited_s=" in msg
    assert "last_error=" in msg


def test_consult_safe_load_json_handles_utf8_bom_and_standard_utf8(tmp_path: Path) -> None:
    bom_json = tmp_path / "bom.json"
    bom_json.write_bytes(b'\xef\xbb\xbf{"ok": true, "count": 3}\n')
    assert consult._safe_load_json(bom_json) == {"ok": True, "count": 3}

    plain_json = tmp_path / "plain.json"
    plain_json.write_text('{"ok": true}\n', encoding="utf-8")
    assert consult._safe_load_json(plain_json) == {"ok": True}

    empty_json = tmp_path / "empty.json"
    empty_json.write_bytes(b"\xef\xbb\xbf")
    assert consult._safe_load_json(empty_json) is None
