"""Tests for SING-15B Python native bridge across status_reader, install_status_cell, and org_bus."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus import status_reader
from fractalpus.commands.cli_cells import install_status_cell
from scripts import org_bus


def _make_fake_native_script(tmp_path: Path, body: str, *, with_valid_sha: bool = True) -> Path:
    """Write a Python script impersonating a native binary plus optional SHA256SUMS.txt."""
    bin_dir = tmp_path / "native_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "fractalpus-native"
    exe.write_text(body, encoding="utf-8")
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    sums = bin_dir / "SHA256SUMS.txt"
    if with_valid_sha:
        sums.write_text(f"{digest}  {exe.name}\n", encoding="utf-8")
    else:
        sums.write_text(f"{'0' * 64}  {exe.name}\n", encoding="utf-8")
    return exe


def _valid_status_payload(repo_root: Path) -> dict[str, object]:
    return {
        "schema_version": status_reader.SCHEMA_VERSION,
        "command": status_reader.COMMAND_NAME,
        "repo_root": str(repo_root),
        "ops_dir": str(repo_root / ".ops"),
        "config_path": None,
        "read_ms": 1.25,
        "exit_code": 0,
        "mission": {
            "title": "Native Status Test",
            "state": "active",
            "objective": "verify native bridge",
            "schema_version": None,
        },
        "progress": {"total": 1, "done": 1, "working": 0, "stuck": 0, "stale": 0},
        "lanes": [],
        "blockers": [],
        "recent_events": [],
        "cost": {
            "state": "unmeasured",
            "total_usd": None,
            "total_cost_usd": 0.0,
            "ledger_spend_usd": 0.0,
            "jev_cost_usd": 0.0,
            "jev_calls": 0,
            "smartscript_runs": 0,
            "measured_items": 0,
            "unmeasured_items": 0,
        },
        "source_status": [],
        "schema_warnings": [],
    }


def _seed_minimal_repo(tmp_path: Path) -> Path:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "MISSION.json").write_text(
        json.dumps({"title": "Fallback Mission", "state": "active"}),
        encoding="utf-8",
    )
    return tmp_path


def test_status_reader_missing_binary_falls_back_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _seed_minimal_repo(tmp_path)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    with patch(
        "fractalpus.cli_native_portal.resolve_native_binary",
        return_value=(None, "", "binary_not_found"),
    ):
        view, telemetry = status_reader.dispatch_status_native(repo)

    assert view["schema_version"] == status_reader.SCHEMA_VERSION
    assert view["mission"]["title"] == "Fallback Mission"
    assert telemetry["used_native"] is False
    assert telemetry["fallback_reason"] == "binary_not_found"
    assert isinstance(telemetry["latency_ms"], float)
    assert telemetry["latency_ms"] >= 0.0


def test_status_reader_disabled_native_skips_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _seed_minimal_repo(tmp_path)
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    with patch("subprocess.run") as mock_run:
        view, telemetry = status_reader.dispatch_status_native(repo)

    mock_run.assert_not_called()
    assert view["schema_version"] == status_reader.SCHEMA_VERSION
    assert telemetry["used_native"] is False
    assert telemetry["fallback_reason"] == "native_disabled"
    assert telemetry["latency_ms"] >= 0.0


def test_status_reader_sha_mismatch_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _seed_minimal_repo(tmp_path)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    with patch(
        "fractalpus.cli_native_portal.resolve_native_binary",
        return_value=(None, "deadbeef", "sha256_mismatch"),
    ):
        view, telemetry = status_reader.dispatch_status_native(repo)

    assert view["mission"]["title"] == "Fallback Mission"
    assert telemetry["used_native"] is False
    assert telemetry["fallback_reason"] == "sha256_mismatch"
    assert telemetry["latency_ms"] >= 0.0


@pytest.mark.parametrize(
    ("proc_result", "expected_reason"),
    [
        (subprocess.CompletedProcess(args=[], returncode=2, stdout="", stderr="boom"), "native_exit_2"),
        (subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""), "native_empty_stdout"),
        (subprocess.CompletedProcess(args=[], returncode=0, stdout="{not-json", stderr=""), "native_invalid_json"),
        (
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps({"schema_version": "legacy.v0"}),
                stderr="",
            ),
            "native_schema_mismatch",
        ),
    ],
)
def test_status_reader_corrupt_or_failing_native_falls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    proc_result: subprocess.CompletedProcess[str],
    expected_reason: str,
) -> None:
    repo = _seed_minimal_repo(tmp_path)
    fake_exe = _make_fake_native_script(tmp_path, "# stub")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    with (
        patch(
            "fractalpus.cli_native_portal.resolve_native_binary",
            return_value=(fake_exe, "a" * 64, "verified_sha256sums"),
        ),
        patch("subprocess.run", return_value=proc_result),
    ):
        view, telemetry = status_reader.dispatch_status_native(repo)

    assert view["mission"]["title"] == "Fallback Mission"
    assert telemetry["used_native"] is False
    assert telemetry["fallback_reason"] == expected_reason
    assert telemetry["latency_ms"] >= 0.0


def test_status_reader_timeout_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _seed_minimal_repo(tmp_path)
    fake_exe = _make_fake_native_script(tmp_path, "# stub")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    with (
        patch(
            "fractalpus.cli_native_portal.resolve_native_binary",
            return_value=(fake_exe, "a" * 64, "verified_sha256sums"),
        ),
        patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=str(fake_exe), timeout=0.1),
        ),
    ):
        view, telemetry = status_reader.dispatch_status_native(repo, timeout_s=0.1)

    assert view["mission"]["title"] == "Fallback Mission"
    assert telemetry["used_native"] is False
    assert telemetry["fallback_reason"] == "native_timeout"
    assert telemetry["latency_ms"] >= 0.0


def test_status_reader_valid_native_json_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _seed_minimal_repo(tmp_path)
    fake_exe = _make_fake_native_script(tmp_path, "# stub")
    expected_payload = _valid_status_payload(repo)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    proc = subprocess.CompletedProcess(
        args=[str(fake_exe), "status", "--json"],
        returncode=0,
        stdout=json.dumps(expected_payload),
        stderr="",
    )
    with (
        patch(
            "fractalpus.cli_native_portal.resolve_native_binary",
            return_value=(fake_exe, "a" * 64, "verified_sha256sums"),
        ),
        patch("subprocess.run", return_value=proc) as mock_run,
    ):
        enriched = status_reader._try_dispatch_native_status(repo)

    assert mock_run.called
    called_argv = mock_run.call_args.args[0]
    assert called_argv[0] == str(fake_exe)
    assert "status" in called_argv
    assert "--json" in called_argv
    assert enriched["mission"]["title"] == "Native Status Test"
    nd = enriched["native_dispatch"]
    assert nd["used_native"] is True
    assert nd["fallback_reason"] is None
    assert isinstance(nd["latency_ms"], float)
    assert nd["latency_ms"] >= 0.0


def test_install_status_cell_surfaces_native_telemetry_json_and_human(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _seed_minimal_repo(tmp_path)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    # 1. Missing native binary -> honest python_fallback telemetry in --json output
    with patch(
        "fractalpus.cli_native_portal.resolve_native_binary",
        return_value=(None, "", "binary_not_found"),
    ):
        rc_json = install_status_cell.cmd_status(
            argparse.Namespace(
                repo=str(repo),
                plugins_dir=str(plugins_dir),
                json=True,
                shifts_dir=None,
            )
        )
    out_json = capsys.readouterr().out
    parsed = json.loads(out_json)
    assert rc_json == 0
    assert parsed["native_dispatch"]["used_native"] is False
    assert parsed["native_dispatch"]["fallback_reason"] == "binary_not_found"
    assert isinstance(parsed["native_dispatch"]["latency_ms"], float)
    assert parsed["native_dispatch"]["latency_ms"] >= 0.0
    assert parsed["status_reader"]["mission"]["title"] == "Fallback Mission"

    # 2. Valid native binary response -> native dispatch telemetry in human output
    fake_exe = _make_fake_native_script(tmp_path, "# stub")
    fake_view = _valid_status_payload(repo)
    proc = subprocess.CompletedProcess(
        args=[str(fake_exe), "status", "--json"],
        returncode=0,
        stdout=json.dumps(fake_view),
        stderr="",
    )
    with (
        patch(
            "fractalpus.cli_native_portal.resolve_native_binary",
            return_value=(fake_exe, "a" * 64, "verified_sha256sums"),
        ),
        patch("subprocess.run", return_value=proc),
    ):
        rc_human = install_status_cell.cmd_status(
            argparse.Namespace(
                repo=str(repo),
                plugins_dir=str(plugins_dir),
                json=False,
                shifts_dir=None,
            )
        )
    out_human = capsys.readouterr().out
    assert rc_human == 0
    assert "native_dispatch   : native (" in out_human
    assert "Native Status Test" in out_human


def test_org_bus_readonly_native_routing_success_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_exe = _make_fake_native_script(tmp_path, "# stub")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    # 1. Valid native JSON for read-only `bus status --json`
    proc_ok = subprocess.CompletedProcess(
        args=[str(fake_exe), "bus", "status", "--json"],
        returncode=0,
        stdout=json.dumps({"ok": True, "lanes": []}),
        stderr="",
    )
    with (
        patch(
            "fractalpus.cli_native_portal.resolve_native_binary",
            return_value=(fake_exe, "a" * 64, "verified_sha256sums"),
        ),
        patch("subprocess.run", return_value=proc_ok) as mock_run,
    ):
        rc = org_bus._try_native_readonly_bus(["status", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "lanes": []}
    assert mock_run.call_args.args[0] == [str(fake_exe), "bus", "status", "--json"]

    # 2. Invalid JSON -> returns None for clean Python fallback
    proc_bad = subprocess.CompletedProcess(
        args=[],
        returncode=0,
        stdout="not-json",
        stderr="",
    )
    with (
        patch(
            "fractalpus.cli_native_portal.resolve_native_binary",
            return_value=(fake_exe, "a" * 64, "verified_sha256sums"),
        ),
        patch("subprocess.run", return_value=proc_bad),
    ):
        assert org_bus._try_native_readonly_bus(["inbox", "--json"]) is None

    # 3. Write/non-read-only commands never hit native fast-path
    with patch("fractalpus.cli_native_portal.resolve_native_binary") as mock_resolve:
        assert org_bus._try_native_readonly_bus(["launch-one", "--level", "L3"]) is None
        assert org_bus._try_native_readonly_bus(["status", "--tree"]) is None
        assert org_bus._try_native_readonly_bus(["directory", "unknown-sub"]) is None
        mock_resolve.assert_not_called()

    # 4. Missing binary returns None without running subprocess
    with (
        patch(
            "fractalpus.cli_native_portal.resolve_native_binary",
            return_value=(None, "", "binary_not_found"),
        ),
        patch("subprocess.run") as mock_run2,
    ):
        assert org_bus._try_native_readonly_bus(["directory", "load", "--json"]) is None
        mock_run2.assert_not_called()

    # 5. Disabled native returns None cleanly
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    with patch("subprocess.run") as mock_run3:
        assert org_bus._try_native_readonly_bus(["status", "--json"]) is None
        mock_run3.assert_not_called()


def test_org_bus_main_dispatches_readonly_native_without_python_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_exe = _make_fake_native_script(tmp_path, "# stub")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--json"])
    proc_ok = subprocess.CompletedProcess(
        args=[str(fake_exe), "bus", "status", "--json"],
        returncode=0,
        stdout=json.dumps({"ok": True, "lanes": [], "source": "native"}),
        stderr="",
    )
    with (
        patch(
            "fractalpus.cli_native_portal.resolve_native_binary",
            return_value=(fake_exe, "a" * 64, "verified_sha256sums"),
        ),
        patch("subprocess.run", return_value=proc_ok) as mock_run,
    ):
        rc = org_bus.main()

    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "lanes": [],
        "source": "native",
    }
    mock_run.assert_called_once()
    assert mock_run.call_args.args[0] == [str(fake_exe), "bus", "status", "--json"]
