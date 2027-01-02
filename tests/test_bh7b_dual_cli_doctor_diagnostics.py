"""Tests for offline dual-CLI (claude + codex) doctor diagnostics (#9495)."""

from __future__ import annotations

import os
import socket
import stat
import subprocess
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.commands.cli_cells import _doctor_checks_extra, doctor_checks_cell


def _forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"network call forbidden in offline doctor diagnostics: {args}")

    monkeypatch.setattr(urllib.request, "urlopen", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


def _isolate_cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, path_dir: Path | None = None) -> Path:
    """Isolate PATH and OS standard discovery dirs to a fresh tmp_path subtree."""
    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir(exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    appdata = tmp_path / "appdata"
    appdata.mkdir(exist_ok=True)
    local_appdata = tmp_path / "localappdata"
    local_appdata.mkdir(exist_ok=True)

    monkeypatch.setenv("PATH", str(path_dir if path_dir is not None else empty_bin))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.delenv("CODEX_CLI_PATH", raising=False)
    monkeypatch.delenv("CLAUDE_CLI_PATH", raising=False)
    return home


def _make_fake_cli(target_dir: Path, name: str, output_line: str) -> Path:
    """Create a cross-OS fake executable shim that prints ``output_line``."""
    target_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        shim = target_dir / f"{name}.cmd"
        shim.write_text(f"@echo off\r\necho {output_line}\r\n", encoding="utf-8")
        return shim
    shim = target_dir / name
    shim.write_text(f"#!/bin/sh\necho '{output_line}'\n", encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim


def test_dual_cli_both_present_via_which(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_network(monkeypatch)
    bin_dir = tmp_path / "bin"
    _make_fake_cli(bin_dir, "claude", "claude 1.2.3")
    _make_fake_cli(bin_dir, "codex", "codex 1.2.3")
    _isolate_cli_env(tmp_path, monkeypatch, path_dir=bin_dir)

    rows: list[tuple[str, str, str]] = []
    result = _doctor_checks_extra._check_dual_cli_diagnostics(tmp_path, {}, lambda n, s, d: rows.append((n, s, d)))

    assert result["claude"]["found"] is True
    assert result["claude"]["ready"] is True
    assert result["claude"]["version"] == "claude 1.2.3"
    assert result["claude"]["offline"] is True
    assert result["codex"]["found"] is True
    assert result["codex"]["ready"] is True
    assert result["codex"]["version"] == "codex 1.2.3"
    assert result["codex"]["offline"] is True
    assert rows == [("dual_cli", "PASS", "both CLIs ready (claude=claude 1.2.3, codex=codex 1.2.3; offline)")]


def test_dual_cli_fallback_to_standard_os_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_network(monkeypatch)
    home = _isolate_cli_env(tmp_path, monkeypatch)
    local_bin = home / ".local" / "bin"
    claude_bin = _make_fake_cli(local_bin, "claude", "claude 2.0.0")
    codex_bin = _make_fake_cli(local_bin, "codex", "codex 2.0.0")

    rows: list[tuple[str, str, str]] = []
    result = _doctor_checks_extra._check_dual_cli_diagnostics(tmp_path, {}, lambda n, s, d: rows.append((n, s, d)))

    assert Path(result["claude"]["path"]).resolve() == claude_bin.resolve()
    assert Path(result["codex"]["path"]).resolve() == codex_bin.resolve()
    assert result["claude"]["ready"] is True
    assert result["codex"]["ready"] is True
    assert rows[0][0] == "dual_cli"
    assert rows[0][1] == "PASS"


@pytest.mark.parametrize("present_name,missing_name", [("claude", "codex"), ("codex", "claude")])
def test_dual_cli_one_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    present_name: str,
    missing_name: str,
) -> None:
    _forbid_network(monkeypatch)
    bin_dir = tmp_path / "bin"
    _make_fake_cli(bin_dir, present_name, "ok 1.0.0")
    _isolate_cli_env(tmp_path, monkeypatch, path_dir=bin_dir)

    rows: list[tuple[str, str, str]] = []
    result = _doctor_checks_extra._check_dual_cli_diagnostics(tmp_path, {}, lambda n, s, d: rows.append((n, s, d)))

    assert result[present_name]["ready"] is True
    assert result[missing_name]["found"] is False
    assert result[missing_name]["ready"] is False
    assert result[missing_name]["status"] == "missing"
    assert result[missing_name]["fix_hint"]
    assert rows[0][0] == "dual_cli"
    assert rows[0][1] == "WARN"
    assert f"{missing_name}=missing" in rows[0][2]


def test_dual_cli_both_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_network(monkeypatch)
    _isolate_cli_env(tmp_path, monkeypatch)

    rows: list[tuple[str, str, str]] = []
    result = _doctor_checks_extra._check_dual_cli_diagnostics(tmp_path, {}, lambda n, s, d: rows.append((n, s, d)))

    for name in ("claude", "codex"):
        assert result[name]["found"] is False
        assert result[name]["ready"] is False
        assert result[name]["offline"] is True
        assert result[name]["fix_hint"]
    assert rows[0][0] == "dual_cli"
    assert rows[0][1] == "WARN"
    assert "claude=missing" in rows[0][2]
    assert "codex=missing" in rows[0][2]


def test_dual_cli_probe_errors_graceful_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_network(monkeypatch)
    bin_dir = tmp_path / "bin"
    claude_bin = _make_fake_cli(bin_dir, "claude", "claude 0.0.0")
    _make_fake_cli(bin_dir, "codex", "codex 0.0.0")
    _isolate_cli_env(tmp_path, monkeypatch, path_dir=bin_dir)

    def _run_mixed(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        stem = Path(cmd[0]).stem
        if stem == "claude":
            raise subprocess.TimeoutExpired(cmd, 5)
        return SimpleNamespace(returncode=2, stdout="", stderr="boom")

    monkeypatch.setattr(_doctor_checks_extra.subprocess, "run", _run_mixed)
    rows: list[tuple[str, str, str]] = []
    result = _doctor_checks_extra._check_dual_cli_diagnostics(tmp_path, {}, lambda n, s, d: rows.append((n, s, d)))

    assert result["claude"]["found"] is True
    assert result["claude"]["ready"] is False
    assert result["claude"]["status"] == "not_ready"
    assert "timeout" in result["claude"]["detail"]
    assert result["claude"]["fix_hint"]
    assert result["codex"]["found"] is True
    assert result["codex"]["ready"] is False
    assert "exit 2" in result["codex"]["detail"]
    assert result["codex"]["fix_hint"]
    assert rows[0][1] == "WARN"

    def _raise_oserror(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        raise OSError("permission denied")

    monkeypatch.setattr(_doctor_checks_extra.subprocess, "run", _raise_oserror)
    ok, version, reason = _doctor_checks_extra._probe_cli_version(str(claude_bin))
    assert ok is False
    assert version == ""
    assert "permission denied" in reason


def test_run_doctor_checks_dual_cli_schema_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_network(monkeypatch)
    _isolate_cli_env(tmp_path, monkeypatch)

    out = doctor_checks_cell._run_doctor_checks(tmp_path, tmp_path / "plugins")

    assert "dual_cli" in out
    assert {"claude", "codex"} <= set(out["dual_cli"].keys())
    assert any(c["name"] == "dual_cli" for c in out["checks"])
