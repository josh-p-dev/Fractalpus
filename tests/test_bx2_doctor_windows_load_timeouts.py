"""Behavioral tests for BX-2 (#8275): Windows load-resilient doctor shell_profile & vitals cache."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.doctor_cells import shell_profile
from fractalpus.vitals import checks_core
from fractalpus.vitals.runner import run_vitals


def _fake_win32_powershell(monkeypatch: pytest.MonkeyPatch) -> str:
    exe = str(Path("C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"))
    monkeypatch.setattr(shell_profile.sys, "platform", "win32")
    monkeypatch.setattr(shell_profile.shutil, "which", lambda _name: exe)
    return exe


def _bump_mtime(path: Path, delta_ns: int = 2_000_000_000) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + delta_ns))


def test_shell_profile_passes_when_noprofile_is_2s_and_default_is_2_4s(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """High baseline host load (-NoProfile=2057ms, default=2400ms) must pass cleanly."""
    _fake_win32_powershell(monkeypatch)
    seen_timeouts: list[tuple[list[str], float]] = []

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del args
        seen_timeouts.append((list(cmd), float(kwargs.get("timeout", 0.0))))
        if cmd[-1] == "$PROFILE":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")

    # -NoProfile: 2057ms, default: 2400ms -> delta: 343ms (< 500ms threshold)
    clock = iter([10.0, 12.057, 20.0, 22.400])
    with (
        patch.object(shell_profile.subprocess, "run", side_effect=fake_run),
        patch.object(time, "perf_counter", side_effect=lambda: next(clock)),
    ):
        result = shell_profile.CELL_CHECKS["env.powershell_profile"](
            tmp_path,
            {"fast_default_run": True},
        )

    assert result["status"] == "ok"
    assert result["severity"] == "OK"
    evidence = result["evidence"]
    assert evidence["noprofile_ms"] == 2057.0
    assert evidence["default_ms"] == 2400.0
    assert evidence["delta_ms"] == 343.0
    assert evidence["timed_out"] is False
    # Baseline-relative default budget: max(2.057 * 2.5, 4.0, 5.0) == 5.143s
    assert evidence["default_timeout_s"] >= 5.14
    assert seen_timeouts[0][1] >= 5.0
    assert seen_timeouts[1][1] == evidence["default_timeout_s"]


def test_shell_profile_fails_closed_on_genuinely_hung_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Fast -NoProfile (500ms) with a hung default profile must warn with remediation."""
    _fake_win32_powershell(monkeypatch)
    seen_timeouts: list[float] = []

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del args
        timeout = float(kwargs.get("timeout", 0.0))
        is_noprofile = any(str(part).lower() in {"-noprofile", "-nop"} for part in cmd)
        if cmd[-1] == "$PROFILE":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        seen_timeouts.append(timeout)
        if is_noprofile:
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

    clock = iter([10.0, 10.500, 20.0, 25.000])
    with (
        patch.object(shell_profile.subprocess, "run", side_effect=fake_run),
        patch.object(time, "perf_counter", side_effect=lambda: next(clock)),
    ):
        result = shell_profile.CELL_CHECKS["env.powershell_profile"](tmp_path, {})

    assert result["status"] == "warn"
    assert result["severity"] == "WARN"
    evidence = result["evidence"]
    assert evidence["timed_out"] is True
    assert evidence["default_timed_out"] is True
    assert evidence["noprofile_ms"] == 500.0
    assert seen_timeouts[0] >= 5.0
    assert seen_timeouts[1] >= 4.0
    remediation = str(result.get("remediation") or "")
    assert "PROFILE" in remediation
    assert "ConsoleHost" in remediation


def test_compiled_code_guards_cache_hit_and_invalidation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Atomic mtime/size cache returns in <100ms on hit and invalidates on file change."""
    repo = tmp_path / "guards_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    config_path = repo / "fractalpus.config.json"
    config_path.write_text(json.dumps({"version": 1}), encoding="utf-8")
    registry_path = ops_dir / "compiled_guards.json"
    registry_path.write_text(json.dumps({"guards": []}), encoding="utf-8")

    calls = {"count": 0}

    def _fake_get_vitals(*, repo_root: Path) -> dict[str, Any]:
        calls["count"] += 1
        data = json.loads((repo_root / ".ops" / "compiled_guards.json").read_text(encoding="utf-8"))
        guards = data.get("guards", [])
        return {
            "status": "healthy",
            "active_count": len(guards),
            "quarantined_count": 0,
            "expired_count": 0,
            "built_in_guards": [],
        }

    fake_mod = types.SimpleNamespace(get_compiled_guards_vitals=_fake_get_vitals)
    monkeypatch.setitem(sys.modules, "rsi_propose", fake_mod)
    checks_core._COMPILED_GUARDS_MEM_CACHE.pop(str(repo.resolve()), None)

    first = checks_core._check_compiled_code_guards(repo)
    assert first["status"] == "healthy"
    assert first["active_count"] == 0
    assert calls["count"] == 1

    cache_file = ops_dir / "vitals_compiled_code_guards.json"
    assert cache_file.is_file()
    leftover_tmps = list(ops_dir.glob("*.tmp"))
    assert leftover_tmps == []

    # Drop in-memory cache so the second call proves the on-disk atomic cache hits cleanly
    # and does NOT self-invalidate from its own presence in .ops/.
    checks_core._COMPILED_GUARDS_MEM_CACHE.pop(str(repo.resolve()), None)
    t0 = time.perf_counter()
    second = checks_core._check_compiled_code_guards(repo)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert second["status"] == "healthy"
    assert second["active_count"] == 0
    assert calls["count"] == 1
    assert elapsed_ms < 100.0

    # Mutate a guarded input file and bump mtime: cache must invalidate and re-evaluate.
    registry_path.write_text(
        json.dumps({"guards": [{"id": "g1", "status": "active"}]}),
        encoding="utf-8",
    )
    _bump_mtime(registry_path)
    checks_core._COMPILED_GUARDS_MEM_CACHE.pop(str(repo.resolve()), None)

    third = checks_core._check_compiled_code_guards(repo)
    assert third["status"] == "healthy"
    assert third["active_count"] == 1
    assert calls["count"] == 2


def test_vitals_runner_timeout_diagnostics_include_elapsed_time(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Timed-out vitals checks must surface measured per-check elapsed time."""
    repo = tmp_path / "vitals_timeout_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    plugins_dir = tmp_path / "empty_plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("FRACTALPUS_VITALS_CHECK_TIMEOUT_S", "0.05")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    release = threading.Event()

    def _slow_check(*, repo_root: Path) -> dict[str, Any]:
        del repo_root
        release.wait(timeout=2.0)
        return {"status": "healthy"}

    monkeypatch.setitem(
        sys.modules,
        "rsi_propose",
        types.SimpleNamespace(get_compiled_guards_vitals=_slow_check),
    )

    try:
        report = run_vitals(
            repo_root=repo,
            fast_local_only=True,
            plugins_dir=plugins_dir,
        )
    finally:
        release.set()

    cg = report["checks"]["compiled_code_guards"]
    assert cg["status"] == "TIMED_OUT"
    assert isinstance(cg.get("elapsed_ms"), float)
    assert cg["elapsed_ms"] > 0.0
    assert "elapsed " in cg["error"]
    assert cg["alarms"]
    assert "elapsed " in cg["alarms"][0]["detail"]
