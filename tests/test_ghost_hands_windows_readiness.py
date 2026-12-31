"""Behavioral tests for Ghost Hands Windows readiness helpers."""

from __future__ import annotations

import os
from pathlib import Path

from fractalpus.ghost_hands import browser_farm, orchestrator
from fractalpus.ghost_hands.readiness_probe import (
    WindowsReadinessSnapshot,
    find_gh_cli,
    probe_cpu_load,
    probe_windows_readiness,
)


def test_orchestrator_exported_cleanly() -> None:
    """``from fractalpus.ghost_hands import orchestrator`` exposes core API."""
    assert hasattr(orchestrator, "GhostHandsOrchestrator")
    assert hasattr(orchestrator, "dispatch_orchestrator")
    assert callable(orchestrator.dispatch_orchestrator)


def test_probe_cpu_load_without_getloadavg(monkeypatch) -> None:
    """CPU-load probe succeeds cleanly when ``os.getloadavg`` is unavailable."""
    monkeypatch.delattr(os, "getloadavg", raising=False)
    load_1m, source = probe_cpu_load()
    assert isinstance(load_1m, float)
    assert load_1m >= 0.0
    assert source in {"windows.GetSystemTimes", "fallback.unavailable"}


def test_probe_cpu_load_when_getloadavg_raises_oserror(monkeypatch) -> None:
    """CPU-load probe falls back cleanly when ``os.getloadavg`` raises OSError."""

    def _boom() -> tuple[float, float, float]:
        raise OSError("not supported")

    monkeypatch.setattr(os, "getloadavg", _boom, raising=False)
    load_1m, source = probe_cpu_load()
    assert isinstance(load_1m, float)
    assert load_1m >= 0.0
    assert source in {"windows.GetSystemTimes", "fallback.unavailable"}


def test_find_gh_cli_from_path_and_missing(tmp_path: Path) -> None:
    """``find_gh_cli`` locates ``gh`` on PATH and returns ``None`` when absent."""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert find_gh_cli(path_override=str(empty_dir), env={}) is None

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh_name = "gh.exe" if os.name == "nt" else "gh"
    gh_file = bin_dir / gh_name
    gh_file.write_text("", encoding="utf-8")
    if os.name != "nt":
        gh_file.chmod(0o755)

    found = find_gh_cli(path_override=str(bin_dir), env={})
    assert found is not None
    assert Path(found).name.lower().startswith("gh")


def test_find_gh_cli_standard_windows_env_dir(tmp_path: Path) -> None:
    """``find_gh_cli`` checks env-derived standard Windows install paths."""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    gh_dir = tmp_path / "ProgramFiles" / "GitHub CLI"
    gh_dir.mkdir(parents=True)
    gh_exe = gh_dir / "gh.exe"
    gh_exe.write_text("", encoding="utf-8")

    found = find_gh_cli(
        path_override=str(empty_dir),
        env={"ProgramFiles": str(tmp_path / "ProgramFiles")},
    )
    assert found == str(gh_exe)


def test_probe_windows_readiness_snapshot(tmp_path: Path) -> None:
    """``probe_windows_readiness`` returns a complete serializable snapshot."""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    snap = probe_windows_readiness(path_override=str(empty_dir), env={})
    assert isinstance(snap, WindowsReadinessSnapshot)
    assert snap.cpu_count >= 1
    assert snap.cpu_load_1m >= 0.0
    assert snap.gh_cli_available is False
    assert snap.orchestrator_exportable is True
    payload = snap.to_dict()
    assert payload["platform"] == snap.platform
    assert payload["orchestrator_exportable"] is True


def test_browser_farm_probe_headroom_uses_readiness_probe() -> None:
    """Live consumer ``browser_farm.probe_browser_headroom`` reports valid headroom."""
    snapshot = browser_farm.probe_browser_headroom()
    assert snapshot.cpu_count >= 1
    assert snapshot.cpu_load_pct >= 0.0
    assert snapshot.recommended_concurrency >= 1
    assert snapshot.total_ram_mb >= snapshot.free_ram_mb >= 0.0
