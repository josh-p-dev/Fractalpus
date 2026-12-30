"""Tests for local_main_sync error propagation and upgrade_cmd formatting."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.upgrade_cmd import _format_local_main_line
from fractalpus.upgrade_cells import local_main_sync


def _make_args(**overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "dry_run": False,
        "json": False,
        "skip_native": True,
        "repo_root": None,
        "repo": None,
        "plugins_dir": None,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _patch_common_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        local_main_sync,
        "_run_git",
        lambda *_a, **_kw: argparse.Namespace(returncode=0, stdout="deadbeef\n"),
    )
    monkeypatch.setattr(
        local_main_sync,
        "evict_shadow_plugin_dirs_resilient",
        lambda _p: {"ok": True, "degraded": False, "evicted": [], "deferred": []},
    )
    monkeypatch.setattr(local_main_sync, "_read_repo_version", lambda _r: "5.9.0")
    monkeypatch.setattr(
        local_main_sync,
        "probe_all_local_pythons",
        lambda **_kw: {"C:/Python312/python.exe": {"ok": True, "version": "5.9.0"}},
    )
    monkeypatch.setattr(local_main_sync, "find_fresh_native_binary", lambda _r: None)
    monkeypatch.setattr(local_main_sync, "read_plugin_json_version", lambda _p: "5.9.0")
    monkeypatch.setattr(local_main_sync, "_read_latest_recycled_mcp_pids", lambda _r: [])
    monkeypatch.setattr(
        local_main_sync,
        "write_activation_receipts",
        lambda _r, **_kw: {"repo": str(tmp_path / "receipt.json")},
    )
    monkeypatch.setattr(
        local_main_sync,
        "sync_ops_lockfile",
        lambda _r, **_kw: {"ok": True, "updated": False, "reason": "lockfile_not_present"},
    )


def test_wheel_sync_failure_populates_error_and_failed_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_common_success(monkeypatch, tmp_path)
    monkeypatch.setattr(
        local_main_sync,
        "probe_all_local_pythons",
        lambda **_kw: {"C:/Python312/python.exe": {"ok": True, "version": "5.8.0"}},
    )
    monkeypatch.setattr(
        local_main_sync,
        "_read_cached_wheel_info",
        lambda *_a, **_kw: {
            "wheel_path": str(tmp_path / "fractalpus-5.9.0-py3-none-any.whl"),
            "wheel_name": "fractalpus-5.9.0-py3-none-any.whl",
            "wheel_sha256": "abc123",
        },
    )
    monkeypatch.setattr(
        local_main_sync,
        "install_wheel_across_interpreters",
        lambda *_a, **_kw: [
            {
                "python": "C:/Python312/python.exe",
                "ok": False,
                "error": "PermissionError: locked site-packages",
            }
        ],
    )

    res = local_main_sync.run_local_main_with_full_sync(
        _make_args(skip_native=True),
        upgrade_runner=lambda _a: 0,
        repo_root=tmp_path,
        plugins_dir=tmp_path / "plugins",
        home_dir=tmp_path / "home",
    )

    assert res["ok"] is False
    assert res["rc"] == 1
    assert any("wheel_sync:" in s for s in res["failed_steps"])
    assert "PermissionError: locked site-packages" in res["error"]
    line = _format_local_main_line(res)
    assert line.startswith("  local_main: [failed] (")
    assert "wheel_sync:" in line


def test_native_sync_not_found_populates_error_and_failed_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_common_success(monkeypatch, tmp_path)

    res = local_main_sync.run_local_main_with_full_sync(
        _make_args(skip_native=False),
        upgrade_runner=lambda _a: 0,
        repo_root=tmp_path,
        plugins_dir=tmp_path / "plugins",
        home_dir=tmp_path / "home",
    )

    assert res["ok"] is False
    assert any("native_sync:" in s for s in res["failed_steps"])
    assert "no fresh native binary found" in res["error"]
    line = _format_local_main_line(res)
    assert "native_sync: no fresh native binary found" in line


def test_shadow_eviction_failure_populates_error_and_failed_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_common_success(monkeypatch, tmp_path)
    monkeypatch.setattr(
        local_main_sync,
        "evict_shadow_plugin_dirs_resilient",
        lambda _p: {"ok": False, "error": "WinError 5: Access is denied"},
    )

    res = local_main_sync.run_local_main_with_full_sync(
        _make_args(skip_native=True),
        upgrade_runner=lambda _a: 0,
        repo_root=tmp_path,
        plugins_dir=tmp_path / "plugins",
        home_dir=tmp_path / "home",
    )

    assert res["ok"] is False
    assert res["failed_steps"] == ["shadow_eviction: WinError 5: Access is denied"]
    assert "WinError 5: Access is denied" in res["error"]
    assert "WinError 5: Access is denied" in _format_local_main_line(res)


def test_write_errors_populates_error_and_failed_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_common_success(monkeypatch, tmp_path)
    monkeypatch.setattr(
        local_main_sync,
        "write_activation_receipts",
        lambda _r, **_kw: {"write_errors": {"plugin": "OSError: disk full"}},
    )

    res = local_main_sync.run_local_main_with_full_sync(
        _make_args(skip_native=True),
        upgrade_runner=lambda _a: 0,
        repo_root=tmp_path,
        plugins_dir=tmp_path / "plugins",
        home_dir=tmp_path / "home",
    )

    assert res["ok"] is False
    assert any("write_errors:" in s for s in res["failed_steps"])
    assert "OSError: disk full" in res["error"]
    assert "write_errors:" in _format_local_main_line(res)


def test_format_local_main_line_synthesizes_when_error_missing() -> None:
    raw_result = {
        "ok": False,
        "rc": 1,
        "wheel_sync": {
            "ok": False,
            "error": "",
            "results": [{"python": "python3", "ok": False, "error": "pip exited 1"}],
        },
        "native_sync": {"ok": True, "skipped": "skip_native"},
        "shadow_eviction": {"ok": True},
    }
    line = _format_local_main_line(raw_result)
    assert line == "  local_main: [failed] (wheel_sync: python3: pip exited 1)"

    minimal_fail = {"ok": False, "rc": 2}
    assert _format_local_main_line(minimal_fail) == "  local_main: [failed] (exit_code=2)"
