"""Adversarial falsification tests for the atomic upgrade-in-progress sentinel."""
from __future__ import annotations

import json
import os
import pathlib
from datetime import datetime, timedelta, timezone

import pytest

from fractalpus.bus_cells._deps import record_degraded_organ
from fractalpus.upgrade_cells.upgrade_sentinel_lock import (
    LOCK_FILENAME,
    is_upgrade_in_progress,
    upgrade_in_progress_lock,
)


def _read_jsonl(path: pathlib.Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_atomic_lock_creation_and_cleanup_on_normal_exit(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    lock_file = ops_dir / LOCK_FILENAME

    assert not lock_file.exists()
    with upgrade_in_progress_lock(ops_dir, ttl_seconds=60.0) as acquired:
        assert acquired == lock_file
        assert lock_file.is_file()
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        assert payload["pid"] == os.getpid()
        assert isinstance(payload["started_utc"], str)
        assert isinstance(payload["expires_utc"], str)
        assert payload["ttl_seconds"] == 60.0
        started = datetime.fromisoformat(payload["started_utc"])
        expires = datetime.fromisoformat(payload["expires_utc"])
        assert started.tzinfo is not None
        assert expires.tzinfo is not None
        assert timedelta(seconds=59) <= (expires - started) <= timedelta(seconds=61)
        assert is_upgrade_in_progress(ops_dir) is True

    assert not lock_file.exists()
    assert is_upgrade_in_progress(ops_dir) is False


def test_lock_cleanup_on_raised_exception(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    lock_file = ops_dir / LOCK_FILENAME

    with pytest.raises(RuntimeError, match="boom"), upgrade_in_progress_lock(ops_dir, pid=4242):
        assert lock_file.is_file()
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        assert payload["pid"] == 4242
        raise RuntimeError("boom")

    assert not lock_file.exists()
    assert is_upgrade_in_progress(ops_dir) is False


def test_suppresses_module_not_found_during_active_upgrade(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    jsonl_path = ops_dir / "degraded_organs.jsonl"

    with upgrade_in_progress_lock(ops_dir, ttl_seconds=120.0):
        res = record_degraded_organ(
            "demo_organ",
            ModuleNotFoundError("No module named 'fractalpus.missing'"),
            context="mid_upgrade",
            ops_dir=ops_dir,
            emit_stderr=False,
        )
        assert res.get("suppressed_during_upgrade") is True
        assert _read_jsonl(jsonl_path) == []

    # After lock release, ModuleNotFoundError is logged normally.
    res_after = record_degraded_organ(
        "demo_organ",
        ModuleNotFoundError("No module named 'fractalpus.missing'"),
        context="post_upgrade",
        ops_dir=ops_dir,
        emit_stderr=False,
    )
    assert res_after.get("suppressed_during_upgrade") is not True
    rows = _read_jsonl(jsonl_path)
    assert len(rows) == 1
    assert rows[0]["error_type"] == "ModuleNotFoundError"
    assert rows[0]["context"] == "post_upgrade"


def test_expired_lock_does_not_suppress_module_not_found(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    lock_file = ops_dir / LOCK_FILENAME
    jsonl_path = ops_dir / "degraded_organs.jsonl"

    past = datetime.now(timezone.utc) - timedelta(seconds=30)
    expired_payload = {
        "pid": os.getpid(),
        "started_utc": (past - timedelta(seconds=120)).isoformat(),
        "expires_utc": past.isoformat(),
        "ttl_seconds": 120.0,
    }
    lock_file.write_text(json.dumps(expired_payload), encoding="utf-8")

    assert is_upgrade_in_progress(ops_dir) is False
    res = record_degraded_organ(
        "demo_organ",
        ModuleNotFoundError("No module named 'fractalpus.stale'"),
        context="stale_lock",
        ops_dir=ops_dir,
        emit_stderr=False,
    )
    assert res.get("suppressed_during_upgrade") is not True
    rows = _read_jsonl(jsonl_path)
    assert len(rows) == 1
    assert rows[0]["error_type"] == "ModuleNotFoundError"


def test_non_module_not_found_logged_during_active_upgrade(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    jsonl_path = ops_dir / "degraded_organs.jsonl"

    with upgrade_in_progress_lock(ops_dir, ttl_seconds=120.0):
        res = record_degraded_organ(
            "demo_organ",
            RuntimeError("real failure during upgrade"),
            context="active_upgrade",
            ops_dir=ops_dir,
            emit_stderr=False,
        )
        assert res.get("suppressed_during_upgrade") is not True

    rows = _read_jsonl(jsonl_path)
    assert len(rows) == 1
    assert rows[0]["error_type"] == "RuntimeError"
    assert rows[0]["error"] == "real failure during upgrade"


def test_corrupt_lock_json_fails_open(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    lock_file = ops_dir / LOCK_FILENAME
    jsonl_path = ops_dir / "degraded_organs.jsonl"

    lock_file.write_text("{not valid json", encoding="utf-8")

    assert is_upgrade_in_progress(ops_dir) is False
    res = record_degraded_organ(
        "demo_organ",
        ModuleNotFoundError("No module named 'fractalpus.corrupt'"),
        context="corrupt_lock",
        ops_dir=ops_dir,
        emit_stderr=False,
    )
    assert res.get("suppressed_during_upgrade") is not True
    rows = _read_jsonl(jsonl_path)
    assert len(rows) == 1
    assert rows[0]["error_type"] == "ModuleNotFoundError"
