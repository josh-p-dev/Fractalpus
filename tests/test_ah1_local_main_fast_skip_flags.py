"""Behavioral tests for AH-1 (#7968): fast --skip-wheel/--skip-native paths and stage timings."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus import local_self_upgrade
from fractalpus.upgrade_cells import local_main_sync

EXPECTED_SYNC_STAGE_KEYS = frozenset(
    {
        "shadow_eviction_ms",
        "plugin_sync_ms",
        "skill_prune_ms",
        "git_metadata_ms",
        "python_probe_ms",
        "wheel_install_ms",
        "native_sync_ms",
        "canary_ms",
        "receipt_write_ms",
        "lockfile_sync_ms",
        "total_ms",
    }
)

EXPECTED_UPGRADE_STAGE_KEYS = frozenset(
    {
        "verify_main_ms",
        "python_discovery_ms",
        "stage_and_canary_ms",
        "wheel_install_ms",
        "native_sync_ms",
        "mcp_recycle_ms",
        "total_ms",
    }
)


def _make_fake_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "fractalpus").mkdir(parents=True)
    (repo / "fractalpus" / "__init__.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "9.9.9"\n', encoding="utf-8")
    (repo / "plugin.json").write_text('{"name": "fractalpus", "version": "9.9.9"}\n', encoding="utf-8")
    (repo / "hooks.json").write_text('{"hooks": {}}\n', encoding="utf-8")
    return repo


def _make_args(*, skip_wheel: bool = True, skip_native: bool = True, dry_run: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        skip_wheel=skip_wheel,
        skip_native=skip_native,
        dry_run=dry_run,
        force_deps=False,
        json=False,
        plugins_dir=None,
    )


def test_local_main_sync_fast_skip_flags_bypass_probe_wheel_and_native(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()

    with (
        patch.object(local_main_sync, "probe_all_local_pythons", side_effect=AssertionError("must not probe pythons")),
        patch.object(
            local_main_sync,
            "discover_local_python_interpreters",
            side_effect=AssertionError("must not discover pythons"),
        ),
        patch.object(local_main_sync, "build_wheel_once", side_effect=AssertionError("must not build wheel")),
        patch.object(
            local_main_sync,
            "install_wheel_across_interpreters",
            side_effect=AssertionError("must not install wheel"),
        ),
        patch.object(
            local_main_sync,
            "find_fresh_native_binary",
            side_effect=AssertionError("must not scan native binary"),
        ),
        patch.object(
            local_main_sync,
            "sync_native_binary_to_local_bin",
            side_effect=AssertionError("must not sync native binary"),
        ),
        patch.object(
            local_main_sync,
            "_run_git",
            return_value=subprocess.CompletedProcess(["git"], 0, stdout="deadbeef12345678\n", stderr=""),
        ),
        patch.object(
            local_main_sync,
            "evict_shadow_plugin_dirs_resilient",
            return_value={"ok": True, "degraded": False, "evicted": [], "deferred": []},
        ),
        patch.object(
            local_main_sync,
            "write_activation_receipts",
            return_value={"repo_receipt": str(tmp_path / "r1.json"), "plugin_receipt": str(tmp_path / "r2.json")},
        ),
    ):
        result = local_main_sync.run_local_main_with_full_sync(
            _make_args(skip_wheel=True, skip_native=True),
            upgrade_runner=lambda _a: 0,
            repo_root=repo,
            plugins_dir=plugins_dir,
            home_dir=home_dir,
            python_prober=None,
        )

    assert result["ok"] is True
    assert result["rc"] == 0
    assert result["wheel_sync"]["ok"] is True
    assert result["wheel_sync"]["skipped"] == "skip_wheel"
    assert result["wheel_sync"]["python_probe_skipped"] == "skip_wheel"
    assert result["native_sync"]["ok"] is True
    assert result["native_sync"]["skipped"] == "skip_native"
    assert result["native_sync"]["source"] == ""
    assert result["native_sync"]["sha256"] == ""
    assert result["python_site_packages"] == {}


def test_local_main_sync_emits_granular_and_legacy_stage_timings(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()

    with (
        patch.object(
            local_main_sync,
            "_run_git",
            return_value=subprocess.CompletedProcess(["git"], 0, stdout="deadbeef12345678\n", stderr=""),
        ),
        patch.object(
            local_main_sync,
            "evict_shadow_plugin_dirs_resilient",
            return_value={"ok": True, "degraded": False, "evicted": [], "deferred": []},
        ),
        patch.object(
            local_main_sync,
            "write_activation_receipts",
            return_value={"repo_receipt": str(tmp_path / "r1.json"), "plugin_receipt": str(tmp_path / "r2.json")},
        ),
    ):
        result = local_main_sync.run_local_main_with_full_sync(
            _make_args(skip_wheel=True, skip_native=True),
            upgrade_runner=lambda _a: 0,
            repo_root=repo,
            plugins_dir=plugins_dir,
            home_dir=home_dir,
            python_prober=None,
        )

    timings = result["stage_timings_ms"]
    assert EXPECTED_SYNC_STAGE_KEYS.issubset(timings.keys())
    for key in EXPECTED_SYNC_STAGE_KEYS:
        val = timings[key]
        assert isinstance(val, (int, float)) and not isinstance(val, bool)
        assert val >= 0.0

    # Backward-compatibility keys remain intact.
    assert "stage_timings" in result
    for legacy_key in ("download_ms", "wheel_install_ms", "plugin_sync_ms", "canary_ms", "total_ms"):
        assert legacy_key in result
        assert result[legacy_key] >= 0.0


def test_local_self_upgrade_skip_wheel_bypasses_multi_python_discovery(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    fake_meta: dict[str, Any] = {
        "repo_root": str(repo),
        "branch": "main",
        "merge_commit_sha": "deadbeef12345678",
        "short_sha": "deadbeef",
        "version": "9.9.9",
        "dirty": False,
        "consumer_dirty": False,
        "is_source_checkout": True,
    }

    with (
        patch.object(local_self_upgrade, "verify_local_main", return_value=fake_meta),
        patch.object(
            local_self_upgrade,
            "discover_local_python_interpreters",
            side_effect=AssertionError("must not discover multi-python interpreters when skip_wheel=True"),
        ),
    ):
        receipt = local_self_upgrade.run_local_self_upgrade(
            repo,
            plugins_dir=plugins_dir,
            skip_wheel=True,
            skip_native=True,
            dry_run=True,
        )

    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["python_discovery_skipped"] == "skip_wheel"
    timings = receipt["stage_timings_ms"]
    assert EXPECTED_UPGRADE_STAGE_KEYS.issubset(timings.keys())
    for key in EXPECTED_UPGRADE_STAGE_KEYS:
        val = timings[key]
        assert isinstance(val, (int, float)) and not isinstance(val, bool)
        assert val >= 0.0


def test_run_git_fails_fast_on_timeout_without_retry() -> None:
    calls: list[dict[str, Any]] = []

    def _timeout_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, "timeout": kwargs.get("timeout")})
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=float(kwargs.get("timeout") or 0.0))

    with (
        patch.object(local_self_upgrade.subprocess, "run", side_effect=_timeout_run),
        pytest.raises(subprocess.TimeoutExpired),
    ):
        local_self_upgrade._run_git(Path("."), "rev-parse", "HEAD")

    assert len(calls) == 1
    assert calls[0]["timeout"] == 15.0


def test_local_main_sync_handles_git_metadata_timeout_cleanly(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()

    def _timed_out_git(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=["git", "rev-parse", "HEAD"], timeout=10.0)

    with (
        patch.object(local_main_sync, "_run_git", side_effect=_timed_out_git),
        patch.object(
            local_main_sync,
            "evict_shadow_plugin_dirs_resilient",
            return_value={"ok": True, "degraded": False, "evicted": [], "deferred": []},
        ),
        patch.object(
            local_main_sync,
            "write_activation_receipts",
            return_value={"repo_receipt": str(tmp_path / "r1.json"), "plugin_receipt": str(tmp_path / "r2.json")},
        ),
    ):
        result = local_main_sync.run_local_main_with_full_sync(
            _make_args(skip_wheel=True, skip_native=True),
            upgrade_runner=lambda _a: 0,
            repo_root=repo,
            plugins_dir=plugins_dir,
            home_dir=home_dir,
            python_prober=None,
        )

    assert result["ok"] is True
    assert result["stage_timings_ms"]["git_metadata_ms"] >= 0.0


def test_probe_python_interpreter_and_mcp_lister_handle_timeout_cleanly() -> None:
    def _timeout_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=float(kwargs.get("timeout") or 0.0))

    with patch.object(local_self_upgrade.subprocess, "run", side_effect=_timeout_run):
        assert local_self_upgrade._probe_python_interpreter("python") is None
        assert local_self_upgrade._default_list_mcp_processes() == []
