"""Tests for bounded pip debris scanning and parallel dual-CLI doctor probes (SING-19A, #9808)."""

from __future__ import annotations

import os
import stat
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.commands.cli_cells import _doctor_checks_extra


def test_collect_pip_debris_catches_plugins_site_packages_and_pkg_top_level(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    site_packages = tmp_path / "site-packages"
    installed_pkg = site_packages / "fractalpus"
    plugins_pkg = plugins_dir / "fractalpus"

    # Real pip ~* debris across all 3 scanned roots (+ plugins_dir/fractalpus).
    (plugins_dir / "~ractalpus-1.0.dist-info").mkdir(parents=True)
    (site_packages / "~-fractalpus-2.0.egg-info").mkdir(parents=True)
    (installed_pkg / "~temp.dist-info").mkdir(parents=True)
    (plugins_pkg / "~0stale").mkdir(parents=True)

    # Non-debris directories should be ignored.
    (plugins_dir / "normal_plugin").mkdir(parents=True)
    (site_packages / "other_pkg").mkdir(parents=True)
    (installed_pkg / "commands").mkdir(parents=True)

    debris = _doctor_checks_extra._collect_pip_debris(plugins_dir, installed_pkg)

    assert debris == [
        "fractalpus/~0stale",
        "fractalpus/~temp.dist-info",
        "~-fractalpus-2.0.egg-info",
        "~ractalpus-1.0.dist-info",
    ]


def test_collect_pip_debris_ignores_deep_plugin_root_subtree_and_is_fast(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    site_packages = tmp_path / "site-packages"
    installed_pkg = site_packages / "fractalpus"
    plugin_root = installed_pkg / "_plugin_root"

    # Create 500 nested/sibling directories inside _plugin_root, including a fake ~* dir deep inside.
    for i in range(500):
        branch = plugin_root / f"d{i:03d}"
        branch.mkdir(parents=True)
    (plugin_root / "d499" / "~nested.dist-info").mkdir(parents=True)

    # Also drop a real top-level debris dir outside _plugin_root to prove it is still caught.
    (installed_pkg / "~top.dist-info").mkdir(parents=True)

    t0 = time.perf_counter()
    debris = _doctor_checks_extra._collect_pip_debris(plugins_dir, installed_pkg)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert debris == ["fractalpus/~top.dist-info"]
    assert elapsed_ms < 50.0, f"_collect_pip_debris took {elapsed_ms:.2f}ms (expected < 50ms)"


def test_collect_pip_debris_deduplicates_when_plugins_dir_is_site_packages(tmp_path: Path) -> None:
    shared_root = tmp_path / "shared"
    installed_pkg = shared_root / "fractalpus"
    (shared_root / "~dup.dist-info").mkdir(parents=True)
    (installed_pkg / "~pkg.dist-info").mkdir(parents=True)

    debris = _doctor_checks_extra._collect_pip_debris(shared_root, installed_pkg)

    assert debris == ["fractalpus/~pkg.dist-info", "~dup.dist-info"]


def test_collect_pip_debris_skips_symlinks_when_supported(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = plugins_dir / "~linked.dist-info"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this OS/privilege level")

    debris = _doctor_checks_extra._collect_pip_debris(plugins_dir, None)
    assert debris == []


def test_live_wheel_plugin_parity_under_100ms() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    plugins_dir = Path.home() / ".gemini" / "config" / "plugins"
    rows: list[tuple[str, str, str]] = []

    t0 = time.perf_counter()
    _doctor_checks_extra._check_wheel_plugin_parity(repo_root, plugins_dir, lambda n, s, d: rows.append((n, s, d)))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(rows) == 1
    assert rows[0][0] == "wheel_plugin_parity"
    assert rows[0][1] in {"PASS", "FAIL"}
    assert elapsed_ms < 100.0, f"_check_wheel_plugin_parity took {elapsed_ms:.2f}ms (expected < 100ms)"


def _make_stub_cli(bin_dir: Path, name: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        stub = bin_dir / f"{name}.cmd"
        stub.write_text(f"@echo off\r\necho {name} 9.9.9\r\n", encoding="utf-8")
        return stub
    stub = bin_dir / name
    stub.write_text(f"#!/bin/sh\necho '{name} 9.9.9'\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub


def test_dual_cli_diagnostics_runs_probes_in_parallel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub_cli(bin_dir, "claude")
    _make_stub_cli(bin_dir, "codex")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("CLAUDE_CLI_PATH", raising=False)
    monkeypatch.delenv("CODEX_CLI_PATH", raising=False)

    barrier = threading.Barrier(2, timeout=2.0)
    thread_names: dict[str, str] = {}
    lock = threading.Lock()

    def _fake_subprocess_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        name = Path(cmd[0]).stem.lower()
        with lock:
            thread_names[name] = threading.current_thread().name
        barrier.wait()
        return SimpleNamespace(returncode=0, stdout=f"{name} 9.9.9\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)

    rows: list[tuple[str, str, str]] = []
    result: dict[str, dict[str, Any]] = _doctor_checks_extra._check_dual_cli_diagnostics(
        tmp_path,
        {},
        lambda n, s, d: rows.append((n, s, d)),
    )

    assert "claude" in thread_names
    assert "codex" in thread_names
    assert thread_names["claude"] != thread_names["codex"]
    assert result["claude"]["ready"] is True
    assert result["codex"]["ready"] is True
    assert rows == [("dual_cli", "PASS", "both CLIs ready (claude=claude 9.9.9, codex=codex 9.9.9; offline)")]
