"""Tests for Windows upgrade `~*` hygiene, `<240s` sync timeout, tx reconciliation, atomic lockfile, and PATH shadow doctor check."""

from __future__ import annotations

import inspect
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.commands.cli_cells._install_helpers import _COPY_IGNORE_PATTERNS
from fractalpus.commands.cli_cells._upgrade_helpers import _sync_repo_lockfile
from fractalpus.doctor_cells import build_check_registry
from fractalpus.doctor_cells.native_shadow_check import (
    CHECK_ID,
    MIN_STUB_BYTES,
    audit_native_path_shadow,
)
from fractalpus.local_self_upgrade import _sync_tree_in_place
from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    _default_upgrade_runner,
    reconcile_timed_out_tx,
    run_downstream_auto_upgrade,
)
from scripts.upgrade_lock import cleanup_pip_debris


def test_copy_ignore_patterns_excludes_tilde_prefix() -> None:
    assert "~*" in _COPY_IGNORE_PATTERNS


def test_sync_tree_in_place_skips_tilde_files_and_dirs(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "good_dir").mkdir(parents=True)
    (src / "good_dir" / "ok.txt").write_text("hello", encoding="utf-8")
    (src / "~ractalpus-1.0.dist-info").mkdir(parents=True)
    (src / "~ractalpus-1.0.dist-info" / "METADATA").write_text("debris", encoding="utf-8")
    (src / "~stale.tmp").write_text("debris", encoding="utf-8")
    (src / "good_dir" / "~nested.tmp").write_text("debris", encoding="utf-8")

    _sync_tree_in_place(src, dst)

    assert (dst / "good_dir" / "ok.txt").is_file()
    assert not (dst / "~ractalpus-1.0.dist-info").exists()
    assert not (dst / "~stale.tmp").exists()
    assert not (dst / "good_dir" / "~nested.tmp").exists()


def test_cleanup_pip_debris_sweeps_recursively(tmp_path: Path) -> None:
    sp = tmp_path / "site-packages"
    (sp / "~ractalpus-3.4.0.dist-info").mkdir(parents=True)
    (sp / "~ractalpus-3.4.0.dist-info" / "RECORD").write_text("old", encoding="utf-8")
    (sp / "pkg" / "sub").mkdir(parents=True)
    (sp / "pkg" / "sub" / "~old_dir").mkdir(parents=True)
    (sp / "pkg" / "sub" / "~old_dir" / "a.bin").write_bytes(b"123")
    (sp / "pkg" / "~old_file.pyd").write_bytes(b"456")
    keep = sp / "pkg" / "keep.py"
    keep.write_text("# keep\n", encoding="utf-8")

    removed = cleanup_pip_debris([sp])

    assert len(removed) >= 3
    assert not (sp / "~ractalpus-3.4.0.dist-info").exists()
    assert not (sp / "pkg" / "sub" / "~old_dir").exists()
    assert not (sp / "pkg" / "~old_file.pyd").exists()
    assert keep.is_file()


def test_default_upgrade_runner_timeout_under_240s() -> None:
    sig = inspect.signature(_default_upgrade_runner)
    default_timeout = sig.parameters["timeout"].default
    assert isinstance(default_timeout, (int, float))
    assert default_timeout < 240.0


def test_reconcile_timed_out_tx_marks_stale_pending_tx(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    tx_path = ops / "auto_upgrade_tx.json"
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tx_path.write_text(
        json.dumps({"status": "pending", "ref": "v3.5.0", "started_utc": old_ts}),
        encoding="utf-8",
    )

    res = reconcile_timed_out_tx(tmp_path, tx_timeout_seconds=180.0)
    assert res["ok"] is True
    assert res["reconciled"] is True
    assert res["status"] == "timed_out_reconciled"

    updated = json.loads(tx_path.read_text(encoding="utf-8"))
    assert updated["status"] == "timed_out_reconciled"
    assert updated["previous_status"] == "pending"

    # Re-running is idempotent.
    second = reconcile_timed_out_tx(tmp_path, tx_timeout_seconds=180.0)
    assert second["ok"] is True
    assert second["reconciled"] is False


def test_reconcile_timed_out_tx_leaves_fresh_pending_tx(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    tx_path = ops / "auto_upgrade_tx.json"
    now = datetime.now(timezone.utc)
    tx_path.write_text(
        json.dumps({"status": "pending", "ref": "v3.5.0", "started_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ")}),
        encoding="utf-8",
    )

    res = reconcile_timed_out_tx(tmp_path, tx_timeout_seconds=180.0, now=now + timedelta(seconds=30))
    assert res["ok"] is True
    assert res["reconciled"] is False
    assert res["reason"] == "tx_still_fresh"


def test_run_downstream_auto_upgrade_reconciles_stale_tx(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"auto_upgrade": {"enabled": True, "check_interval_minutes": 15}}),
        encoding="utf-8",
    )
    tx_path = ops / "auto_upgrade_tx.json"
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tx_path.write_text(
        json.dumps({"status": "pending", "ref": "v3.5.0", "started_utc": old_ts}),
        encoding="utf-8",
    )

    receipt = run_downstream_auto_upgrade(
        tmp_path,
        state_dir=ops,
        installed_version="3.5.0",
        fetch_fn=lambda **_kw: {
            "ok": True,
            "not_modified": False,
            "tag": "v3.5.0",
            "version": "3.5.0",
            "etag": "e1",
            "wheel_sha256_verified": True,
        },
    )
    assert receipt["tx_reconciled"]["reconciled"] is True
    assert json.loads(tx_path.read_text(encoding="utf-8"))["status"] == "timed_out_reconciled"


def test_sync_repo_lockfile_syncs_ref_and_package_spec_atomically(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir(parents=True)
    (plugin_root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "3.5.1"}),
        encoding="utf-8",
    )

    lock_path, written = _sync_repo_lockfile(
        tmp_path,
        plugin_root,
        extra_fields={
            "ref": "v3.5.1",
            "package_spec": "https://example.invalid/fractalpus-3.5.1-py3-none-any.whl",
        },
    )
    assert written is True
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert data["installed_version"] == "3.5.1"
    assert data["ref"] == "v3.5.1"
    assert data["package_spec"] == "https://example.invalid/fractalpus-3.5.1-py3-none-any.whl"

    # Second call with identical semantic fields is a no-op.
    _lock_path, written_again = _sync_repo_lockfile(
        tmp_path,
        plugin_root,
        extra_fields={
            "ref": "v3.5.1",
            "package_spec": "https://example.invalid/fractalpus-3.5.1-py3-none-any.whl",
        },
    )
    assert written_again is False


def test_native_shadow_check_registered_and_detects_shadow_and_stub(tmp_path: Path) -> None:
    registry = build_check_registry()
    assert CHECK_ID in registry

    # Clean case: wrapper appears before native, both >= MIN_STUB_BYTES.
    dir_ok_wrap = tmp_path / "wrap_ok"
    dir_ok_native = tmp_path / "native_ok"
    dir_ok_wrap.mkdir()
    dir_ok_native.mkdir()
    (dir_ok_wrap / "fractalpus.exe").write_bytes(b"x" * (MIN_STUB_BYTES + 16))
    (dir_ok_native / "fractalpus-native.exe").write_bytes(b"y" * (MIN_STUB_BYTES + 16))

    res_ok = audit_native_path_shadow(os.pathsep.join([str(dir_ok_wrap), str(dir_ok_native)]))
    assert res_ok["status"] == "ok"

    # Shadowed case: native appears before wrapper.
    res_shadow = audit_native_path_shadow(os.pathsep.join([str(dir_ok_native), str(dir_ok_wrap)]))
    assert res_shadow["status"] == "warn"
    assert res_shadow["evidence"]["shadowed"] is True

    # Stub case: < 1KB binary on PATH.
    dir_stub = tmp_path / "stub_dir"
    dir_stub.mkdir()
    (dir_stub / "fractalpus-native.exe").write_bytes(b"tiny")
    res_stub = audit_native_path_shadow(str(dir_stub))
    assert res_stub["status"] == "warn"
    assert len(res_stub["evidence"]["stubs"]) == 1
