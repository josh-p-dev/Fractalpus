"""Tests for offline dual-CLI (claude + codex) doctor diagnostics (#9495)."""

from __future__ import annotations

import socket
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


def test_dual_cli_both_present_via_which(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_network(monkeypatch)
    fake_bins = {
        "claude": str(tmp_path / "claude"),
        "codex": str(tmp_path / "codex"),
    }
    monkeypatch.setattr(_doctor_checks_extra.shutil, "which", lambda name: fake_bins.get(name))

    def _fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        name = Path(cmd[0]).name
        return SimpleNamespace(returncode=0, stdout=f"{name} 1.2.3\n", stderr="")

    monkeypatch.setattr(_doctor_checks_extra.subprocess, "run", _fake_run)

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
    claude_bin = tmp_path / "claude"
    codex_bin = tmp_path / "codex"
    claude_bin.write_text("", encoding="utf-8")
    codex_bin.write_text("", encoding="utf-8")

    monkeypatch.setattr(_doctor_checks_extra.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        _doctor_checks_extra,
        "_standard_cli_candidate_paths",
        lambda name: [claude_bin] if name == "claude" else [codex_bin],
    )
    monkeypatch.setattr(
        "fractalpus.capability_discovery._discover_harness_binary_extra",
        lambda _name: None,
    )
    monkeypatch.setattr(
        "fractalpus.onboarding.consent_discovery.discover_local_claude_cli",
        lambda: None,
    )
    monkeypatch.setattr(
        _doctor_checks_extra.subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout=f"{Path(cmd[0]).name} 2.0.0\n", stderr=""),
    )

    rows: list[tuple[str, str, str]] = []
    result = _doctor_checks_extra._check_dual_cli_diagnostics(tmp_path, {}, lambda n, s, d: rows.append((n, s, d)))

    assert result["claude"]["path"] == str(claude_bin)
    assert result["codex"]["path"] == str(codex_bin)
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
    present_path = str(tmp_path / present_name)
    monkeypatch.setattr(
        _doctor_checks_extra,
        "_discover_cli_binary",
        lambda name: present_path if name == present_name else None,
    )
    monkeypatch.setattr(
        _doctor_checks_extra.subprocess,
        "run",
        lambda _cmd, **kwargs: SimpleNamespace(returncode=0, stdout="ok 1.0.0\n", stderr=""),
    )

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
    monkeypatch.setattr(_doctor_checks_extra, "_discover_cli_binary", lambda _name: None)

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
    monkeypatch.setattr(
        _doctor_checks_extra,
        "_discover_cli_binary",
        lambda name: str(tmp_path / name),
    )

    def _run_mixed(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        name = Path(cmd[0]).name
        if name == "claude":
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
    ok, version, reason = _doctor_checks_extra._probe_cli_version(str(tmp_path / "claude"))
    assert ok is False
    assert version == ""
    assert "permission denied" in reason


def test_run_doctor_checks_dual_cli_schema_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_network(monkeypatch)
    monkeypatch.setattr(_doctor_checks_extra, "_discover_cli_binary", lambda _name: None)
    monkeypatch.setattr(
        doctor_checks_cell,
        "_run_doctor_extra_checks",
        lambda repo_dir, plugin_root, plugins_dir, eff_cfg, add_check: (
            {"detected": [], "found": [], "missing": []},
            {"jev": {"status": "degraded_offline_safe", "detail": "offline"}},
            _doctor_checks_extra._check_dual_cli_diagnostics(repo_dir, eff_cfg, add_check),
        ),
    )

    out = doctor_checks_cell._run_doctor_checks(tmp_path, tmp_path / "plugins")

    assert "dual_cli" in out
    assert set(out["dual_cli"].keys()) == {"claude", "codex"}
    assert any(c["name"] == "dual_cli" for c in out["checks"])
