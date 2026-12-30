"""Tests for P40-4 lockfile field parity across sync_ops_lockfile_version and run_downstream_auto_upgrade."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    run_downstream_auto_upgrade,
    sync_ops_lockfile_version,
)

FIXED_NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _make_downstream_repo(tmp_path: Path, *, enabled: bool = True) -> Path:
    repo = tmp_path / "downstream"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    _write_json(
        ops / "fractalpus.json",
        {
            "auto_upgrade": {
                "enabled": enabled,
                "check_interval_minutes": 15,
                "allow_major": False,
                "verify_canary": True,
                "rollback_on_failure": True,
            }
        },
    )
    return repo


def _fake_fetch(version: str = "1.2.3", *, tag: str | None = None, verified: bool = True) -> Any:
    resolved_tag = tag or f"v{version}"

    def _fetch(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "not_modified": False,
            "tag": resolved_tag,
            "version": version,
            "etag": '"etag-test"',
            "wheel_sha256_verified": verified,
        }

    return _fetch


def test_fresh_lockfile_creation_sets_all_three_fields_normalized(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)

    receipt = sync_ops_lockfile_version(repo, "v1.4.2", create_if_missing=True)

    assert receipt["ok"] is True
    assert receipt["present"] is True
    assert receipt["created"] is True
    assert receipt["updated"] is True
    assert receipt["installed_version"] == "1.4.2"
    assert receipt["version"] == "1.4.2"
    assert receipt["plugin_version"] == "1.4.2"

    lock_path = repo / ".ops" / "fractalpus.lock.json"
    data = _read_json(lock_path)
    assert data["installed_version"] == "1.4.2"
    assert data["version"] == "1.4.2"
    assert data["plugin_version"] == "1.4.2"
    assert data["updated_utc"]
    assert data["updated_at"]


def test_missing_lockfile_without_create_returns_all_three_fields(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)

    receipt = sync_ops_lockfile_version(repo, "V2.0.1", create_if_missing=False)

    assert receipt["ok"] is True
    assert receipt["present"] is False
    assert receipt["updated"] is False
    assert receipt["installed_version"] == "2.0.1"
    assert receipt["version"] == "2.0.1"
    assert receipt["plugin_version"] == "2.0.1"
    assert not (repo / ".ops" / "fractalpus.lock.json").exists()


@pytest.mark.parametrize(
    "legacy_data",
    [
        {"version": "0.9.0", "custom_key": "keep-me"},
        {"installed_version": "0.9.0", "custom_key": "keep-me"},
        {
            "installed_version": "v0.9.0",
            "version": "V0.8.0",
            "plugin_version": "v0.7.0",
            "custom_key": "keep-me",
        },
    ],
)
def test_upgrade_legacy_lockfile_normalizes_all_three_and_preserves_keys(
    tmp_path: Path,
    legacy_data: dict[str, Any],
) -> None:
    repo = tmp_path / "repo"
    lock_path = repo / ".ops" / "fractalpus.lock.json"
    _write_json(lock_path, legacy_data)

    receipt = sync_ops_lockfile_version(repo, "v1.5.0")

    assert receipt["ok"] is True
    assert receipt["present"] is True
    assert receipt["updated"] is True
    assert receipt["installed_version"] == "1.5.0"
    assert receipt["version"] == "1.5.0"
    assert receipt["plugin_version"] == "1.5.0"

    data = _read_json(lock_path)
    assert data["installed_version"] == "1.5.0"
    assert data["version"] == "1.5.0"
    assert data["plugin_version"] == "1.5.0"
    assert data["custom_key"] == "keep-me"
    assert data["updated_utc"]
    assert data["updated_at"]


def test_idempotent_repeat_sync_does_not_rewrite_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    lock_path = repo / ".ops" / "fractalpus.lock.json"
    _write_json(
        lock_path,
        {
            "installed_version": "1.6.0",
            "version": "1.6.0",
            "plugin_version": "1.6.0",
            "updated_utc": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "extra": "untouched",
        },
    )
    old_mtime = time.time() - 120
    os.utime(lock_path, (old_mtime, old_mtime))
    before_content = lock_path.read_text(encoding="utf-8")
    before_mtime_ns = lock_path.stat().st_mtime_ns

    receipt = sync_ops_lockfile_version(repo, "1.6.0")

    assert receipt["ok"] is True
    assert receipt["present"] is True
    assert receipt["updated"] is False
    assert receipt["installed_version"] == "1.6.0"
    assert receipt["version"] == "1.6.0"
    assert receipt["plugin_version"] == "1.6.0"
    assert lock_path.read_text(encoding="utf-8") == before_content
    assert lock_path.stat().st_mtime_ns == before_mtime_ns


@pytest.mark.parametrize(
    "drifted_fields",
    [
        {"installed_version": "1.7.0"},
        {"installed_version": "1.7.0", "version": "1.6.9", "plugin_version": "1.7.0"},
        {"installed_version": "1.7.0", "version": "1.7.0", "plugin_version": "1.6.9"},
        {"installed_version": "1.7.0", "version": "v1.7.0", "plugin_version": "1.7.0"},
        {"installed_version": "1.7.0", "version": "1.7.0", "plugin_version": "V1.7.0"},
        {"installed_version": "v1.7.0", "version": "1.7.0", "plugin_version": "1.7.0"},
    ],
)
def test_drift_repair_when_installed_version_matches_target(
    tmp_path: Path,
    drifted_fields: dict[str, Any],
) -> None:
    repo = tmp_path / "repo"
    lock_path = repo / ".ops" / "fractalpus.lock.json"
    _write_json(lock_path, {**drifted_fields, "preserve": True})

    receipt = sync_ops_lockfile_version(repo, "1.7.0")

    assert receipt["ok"] is True
    assert receipt["present"] is True
    assert receipt["updated"] is True
    assert receipt["installed_version"] == "1.7.0"
    assert receipt["version"] == "1.7.0"
    assert receipt["plugin_version"] == "1.7.0"

    data = _read_json(lock_path)
    assert data["installed_version"] == "1.7.0"
    assert data["version"] == "1.7.0"
    assert data["plugin_version"] == "1.7.0"
    assert data["preserve"] is True


def test_run_downstream_auto_upgrade_upgraded_path_syncs_all_three_fields(
    tmp_path: Path,
) -> None:
    repo = _make_downstream_repo(tmp_path)
    lock_path = repo / ".ops" / "fractalpus.lock.json"
    _write_json(
        lock_path,
        {
            "installed_version": "1.0.0",
            "version": "v0.9.0",
            "plugin_version": "0.8.0",
            "custom": "keep",
        },
    )

    def _runner(_ref: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "changed": True,
            "canary_ok": True,
            "wheel_sha256_verified": True,
            "installed_version": "v1.2.3",
        }

    receipt = run_downstream_auto_upgrade(
        repo,
        user_config_path=tmp_path / "missing_user_config.json",
        state_dir=tmp_path / "state",
        installed_version="1.0.0",
        fetch_fn=_fake_fetch("1.2.3"),
        upgrade_runner=_runner,
        now=FIXED_NOW,
    )

    assert receipt["status"] == "upgraded"
    assert receipt["lockfile_sync"]["ok"] is True
    assert receipt["lockfile_sync"]["updated"] is True
    data = _read_json(lock_path)
    assert data["installed_version"] == "1.2.3"
    assert data["version"] == "1.2.3"
    assert data["plugin_version"] == "1.2.3"
    assert data["custom"] == "keep"


def test_run_downstream_auto_upgrade_metadata_sync_only_syncs_all_three_fields(
    tmp_path: Path,
) -> None:
    repo = _make_downstream_repo(tmp_path)
    lock_path = repo / ".ops" / "fractalpus.lock.json"
    _write_json(
        lock_path,
        {
            "installed_version": "1.0.0",
            "version": "1.0.0",
            "custom": "keep",
        },
    )

    def _runner(_ref: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "changed": False,
            "wheel_sha256_verified": True,
            "installed_version": "1.2.3",
        }

    receipt = run_downstream_auto_upgrade(
        repo,
        user_config_path=tmp_path / "missing_user_config.json",
        state_dir=tmp_path / "state",
        installed_version="1.0.0",
        fetch_fn=_fake_fetch("1.2.3"),
        upgrade_runner=_runner,
        now=FIXED_NOW,
    )

    assert receipt["status"] == "metadata_sync_only"
    assert receipt["lockfile_sync"]["ok"] is True
    assert receipt["lockfile_sync"]["updated"] is True
    data = _read_json(lock_path)
    assert data["installed_version"] == "1.2.3"
    assert data["version"] == "1.2.3"
    assert data["plugin_version"] == "1.2.3"
    assert data["custom"] == "keep"


@pytest.mark.parametrize(
    "drifted_lock",
    [
        {"installed_version": "1.2.3", "custom": "keep"},
        {"installed_version": "1.2.3", "version": "1.1.0", "plugin_version": "1.2.3", "custom": "keep"},
        {"installed_version": "1.2.3", "version": "1.2.3", "plugin_version": "v1.2.3", "custom": "keep"},
    ],
)
def test_run_downstream_auto_upgrade_up_to_date_repo_sync_repairs_drift(
    tmp_path: Path,
    drifted_lock: dict[str, Any],
) -> None:
    repo = _make_downstream_repo(tmp_path)
    lock_path = repo / ".ops" / "fractalpus.lock.json"
    _write_json(lock_path, drifted_lock)

    receipt = run_downstream_auto_upgrade(
        repo,
        user_config_path=tmp_path / "missing_user_config.json",
        state_dir=tmp_path / "state",
        installed_version="1.2.3",
        fetch_fn=_fake_fetch("1.2.3"),
        now=FIXED_NOW,
    )

    assert receipt["status"] == "repo_synced"
    assert receipt["lockfile_sync"]["ok"] is True
    assert receipt["lockfile_sync"]["updated"] is True
    data = _read_json(lock_path)
    assert data["installed_version"] == "1.2.3"
    assert data["version"] == "1.2.3"
    assert data["plugin_version"] == "1.2.3"
    assert data["custom"] == "keep"


def test_run_downstream_auto_upgrade_failed_upgrade_leaves_lockfile_untouched(
    tmp_path: Path,
) -> None:
    repo = _make_downstream_repo(tmp_path)
    lock_path = repo / ".ops" / "fractalpus.lock.json"
    original = {
        "installed_version": "1.0.0",
        "version": "1.0.0",
        "plugin_version": "1.0.0",
        "custom": "keep",
    }
    _write_json(lock_path, original)
    before_text = lock_path.read_text(encoding="utf-8")

    def _runner(_ref: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "changed": False,
            "rolled_back": True,
            "rollback_ok": True,
            "rollback_reason": "canary_failed",
            "wheel_sha256_verified": True,
            "installed_version": "1.0.0",
            "error": "upgrade_failed",
        }

    receipt = run_downstream_auto_upgrade(
        repo,
        user_config_path=tmp_path / "missing_user_config.json",
        state_dir=tmp_path / "state",
        installed_version="1.0.0",
        fetch_fn=_fake_fetch("1.2.3"),
        upgrade_runner=_runner,
        now=FIXED_NOW,
    )

    assert receipt["status"] == "failed"
    assert receipt["rolled_back"] is True
    assert "lockfile_sync" not in receipt
    assert lock_path.read_text(encoding="utf-8") == before_text
