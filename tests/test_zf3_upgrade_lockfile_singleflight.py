"""Behavioral tests for legacy lockfile version sync and self-upgrade single-flight mutex."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from fractalpus.commands.cli_cells._upgrade_helpers import _sync_repo_lockfile
from fractalpus.local_self_upgrade import (
    _process_birth_time,
    _self_upgrade_single_flight_lock,
    run_local_self_upgrade,
)
from fractalpus.plugin_recovery import plugin_state_dir
from fractalpus.upgrade_cells.downstream_auto_upgrade import sync_ops_lockfile_version
from fractalpus.upgrade_cells.local_main_sync import sync_ops_lockfile


def _write_plugin_json(plugin_root: Path, version: str) -> None:
    plugin_root.mkdir(parents=True, exist_ok=True)
    (plugin_root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}),
        encoding="utf-8",
    )


def test_sync_repo_lockfile_updates_stale_legacy_keys_and_is_idempotent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    plugin_root = tmp_path / "plugin"
    _write_plugin_json(plugin_root, "2.5.0")

    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text(json.dumps({"schema_version": "3.2"}), encoding="utf-8")

    lock_path = ops_dir / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "schema_version": "3.2",
                "installed_version": "2.5.0",
                "version": "1.0.0",
                "plugin_version": "1.1.0",
                "fractalpus_version": "1.2.0",
            }
        ),
        encoding="utf-8",
    )

    out_path, written = _sync_repo_lockfile(repo, plugin_root)
    assert out_path == lock_path
    assert written is True

    data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == "3.2"
    assert data["installed_version"] == "2.5.0"
    assert data["version"] == "2.5.0"
    assert data["plugin_version"] == "2.5.0"
    assert data["fractalpus_version"] == "2.5.0"

    # Second call with identical semantic state must be a no-op.
    _, written_again = _sync_repo_lockfile(repo, plugin_root)
    assert written_again is False


def test_sync_repo_lockfile_leaves_absent_legacy_keys_omitted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    plugin_root = tmp_path / "plugin"
    _write_plugin_json(plugin_root, "3.1.4")

    lock_path = ops_dir / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "installed_version": "2.0.0",
            }
        ),
        encoding="utf-8",
    )

    _, written = _sync_repo_lockfile(repo, plugin_root)
    assert written is True
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert data["installed_version"] == "3.1.4"
    for absent_key in ("version", "plugin_version", "fractalpus_version"):
        assert absent_key not in data


def test_local_main_sync_ops_lockfile_updates_stale_legacy_keys(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    lock_path = ops_dir / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "installed_version": "1.0.0",
                "version": "0.9.0",
                "plugin_version": "0.9.1",
                "fractalpus_version": "0.9.2",
            }
        ),
        encoding="utf-8",
    )

    res = sync_ops_lockfile(repo, installed_version="v2.7.0", commit_sha="abc12345")
    assert res["ok"] is True
    assert res["updated"] is True
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert data["installed_version"] == "2.7.0"
    assert data["version"] == "2.7.0"
    assert data["plugin_version"] == "2.7.0"
    assert data["fractalpus_version"] == "2.7.0"
    assert data["previous_version"] == "1.0.0"
    assert data["ref"] == "v2.7.0"
    assert data["commit_sha"] == "abc12345"


def test_downstream_sync_ops_lockfile_version_updates_stale_legacy_keys(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    lock_path = ops_dir / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "installed_version": "2.8.0",
                "version": "1.0.0",
                "plugin_version": "1.0.1",
                "fractalpus_version": "1.0.2",
            }
        ),
        encoding="utf-8",
    )

    res = sync_ops_lockfile_version(repo, "2.8.0")
    assert res["ok"] is True
    assert res["updated"] is True
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert data["installed_version"] == "2.8.0"
    assert data["version"] == "2.8.0"
    assert data["plugin_version"] == "2.8.0"
    assert data["fractalpus_version"] == "2.8.0"

    # Second call sees all keys aligned and skips rewriting.
    res_second = sync_ops_lockfile_version(repo, "2.8.0")
    assert res_second["ok"] is True
    assert res_second["updated"] is False


def test_single_flight_lock_excludes_overlap_and_releases_on_exit(tmp_path: Path) -> None:
    live_plugin = tmp_path / "plugins" / "fractalpus"
    lock_path = plugin_state_dir(live_plugin.parent) / "fractalpus.self_upgrade.lock"

    with _self_upgrade_single_flight_lock(live_plugin) as (acquired_first, holder_first):
        assert acquired_first is True
        assert isinstance(holder_first, dict)
        assert holder_first["pid"] == os.getpid()
        assert lock_path.is_file()

        with _self_upgrade_single_flight_lock(live_plugin) as (acquired_second, holder_second):
            assert acquired_second is False
            assert isinstance(holder_second, dict)
            assert holder_second["pid"] == os.getpid()
            assert holder_second["token"] == holder_first["token"]

    assert not lock_path.exists()


def test_single_flight_lock_releases_on_exception(tmp_path: Path) -> None:
    live_plugin = tmp_path / "plugins" / "fractalpus"
    lock_path = plugin_state_dir(live_plugin.parent) / "fractalpus.self_upgrade.lock"

    with (
        pytest.raises(RuntimeError, match="boom"),
        _self_upgrade_single_flight_lock(live_plugin) as (acquired, _holder),
    ):
        assert acquired is True
        assert lock_path.is_file()
        raise RuntimeError("boom")

    assert not lock_path.exists()


def test_single_flight_lock_reclaims_dead_pid_and_expired_timestamp(tmp_path: Path) -> None:
    live_plugin = tmp_path / "plugins" / "fractalpus"
    state_dir = plugin_state_dir(live_plugin.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "fractalpus.self_upgrade.lock"

    # Case 1: Dead PID.
    lock_path.write_text(
        json.dumps(
            {
                "pid": 999999999,
                "birth_time": None,
                "created_ts": time.time(),
                "acquired_utc": "2027-01-01T00:00:00Z",
                "token": "deadtoken",
            }
        ),
        encoding="utf-8",
    )
    with _self_upgrade_single_flight_lock(live_plugin) as (acquired, holder):
        assert acquired is True
        assert isinstance(holder, dict)
        assert holder["token"] != "deadtoken"
    assert not lock_path.exists()

    # Case 2: Live PID with expired created_ts.
    lock_path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "birth_time": _process_birth_time(os.getpid()),
                "created_ts": time.time() - 3600.0,
                "acquired_utc": "2026-12-31T00:00:00Z",
                "token": "expiredtoken",
            }
        ),
        encoding="utf-8",
    )
    with _self_upgrade_single_flight_lock(live_plugin, stale_after_sec=60.0) as (acquired, holder):
        assert acquired is True
        assert isinstance(holder, dict)
        assert holder["token"] != "expiredtoken"
    assert not lock_path.exists()


def test_single_flight_lock_token_mismatch_does_not_unlink_successor(tmp_path: Path) -> None:
    live_plugin = tmp_path / "plugins" / "fractalpus"
    lock_path = plugin_state_dir(live_plugin.parent) / "fractalpus.self_upgrade.lock"
    successor_payload = {
        "pid": os.getpid(),
        "birth_time": _process_birth_time(os.getpid()),
        "created_ts": time.time(),
        "acquired_utc": "2027-01-01T00:00:00Z",
        "token": "successortoken123",
    }

    with _self_upgrade_single_flight_lock(live_plugin) as (acquired, _holder):
        assert acquired is True
        lock_path.write_text(json.dumps(successor_payload), encoding="utf-8")

    assert lock_path.is_file()
    remaining = json.loads(lock_path.read_text(encoding="utf-8"))
    assert remaining["token"] == "successortoken123"


def test_run_local_self_upgrade_skips_when_single_flight_lock_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    (repo / "fractalpus").mkdir(parents=True)
    (repo / "fractalpus" / "__init__.py").write_text('__version__ = "2.5.0"\n', encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "2.5.0"\n',
        encoding="utf-8",
    )
    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    receipt_path = repo / ".ops" / "rsi" / "host_upgrade_receipts.jsonl"

    monkeypatch.setattr(
        "fractalpus.local_self_upgrade.verify_local_main",
        lambda _root, require_main=True: {
            "repo_root": str(repo),
            "branch": "main",
            "merge_commit_sha": "a" * 40,
            "short_sha": "aaaaaaaa",
            "version": "2.5.0",
            "dirty": False,
            "consumer_dirty": False,
            "is_source_checkout": True,
        },
    )

    with _self_upgrade_single_flight_lock(live_plugin) as (acquired, holder):
        assert acquired is True
        assert isinstance(holder, dict)
        result = run_local_self_upgrade(
            repo,
            plugins_dir=plugins_dir,
            receipt_path=receipt_path,
            skip_wheel=True,
            skip_native=True,
            probe_where=False,
        )

    assert result["ok"] is True
    assert result["skipped"] is True
    assert result["status"] == "skipped_already_running"
    assert result["reason"] == "already_running"
    assert result["skipped_reason"] == "already_running"
    assert result["lock_holder_pid"] == os.getpid()
    assert result["merge_commit_sha"] == "a" * 40
    assert result["version"] == "2.5.0"
    assert result["error"] is None
    assert not receipt_path.exists()
