"""Tests for HYP-1B (#9626): SHA-256-verified native hygiene cutover bridge."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fractalpus.commands.native_hygiene_cmd import cmd_native_hygiene, register_parser
from fractalpus.native_cutover import hygiene_native_bridge as bridge

REQUIRED_KEYS = {
    "ok",
    "used_native",
    "latency_ms",
    "binary_sha256",
    "fallback_reason",
    "scanned_count",
    "findings",
}


def _fake_binary(tmp_path: Path, payload: bytes = b"MZfake-native-bin") -> tuple[Path, str]:
    bin_path = tmp_path / "fractalpus-native.exe"
    bin_path.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    return bin_path, digest


def _synthetic_win_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "project"


def _synthetic_mac_path() -> str:
    return "/" + "Users" + "/" + "alice" + "/" + "src" + "/" + "app.py"


def _synthetic_linux_path() -> str:
    return "/" + "home" + "/" + "bob" + "/" + "repo" + "/" + "main.py"


def _synthetic_github_token() -> str:
    return "gh" + "p_" + ("A" * 24) + ("1" * 12)


def _synthetic_aws_key() -> str:
    return "AK" + "IA" + "0123456789ABCDEF"


def _synthetic_private_key() -> str:
    return "-----BEGIN " + "OPENSSH " + "PRIVATE KEY-----"


def test_binary_missing_falls_back_to_python(tmp_path: Path) -> None:
    scan_dir = tmp_path / "repo"
    scan_dir.mkdir()
    (scan_dir / "clean.py").write_text("x = 1\n", encoding="utf-8")

    with patch.object(bridge, "locate_fractalpus_native", return_value=None):
        report = bridge.run_native_hygiene_scan(scan_dir)

    assert REQUIRED_KEYS.issubset(report.keys())
    assert report["ok"] is True
    assert report["used_native"] is False
    assert report["binary_sha256"] is None
    assert report["fallback_reason"] == "binary_absent"
    assert report["scanned_count"] == 1
    assert report["findings"] == []
    assert isinstance(report["latency_ms"], float)


def test_sha256_mismatch_fails_closed_without_executing_binary(tmp_path: Path) -> None:
    bin_path, actual_sha = _fake_binary(tmp_path)
    scan_dir = tmp_path / "repo"
    scan_dir.mkdir()
    (scan_dir / "clean.txt").write_text("hello world\n", encoding="utf-8")
    wrong_sha = "0" * 64

    with (
        patch.object(bridge, "locate_fractalpus_native", return_value=bin_path),
        patch.object(bridge.subprocess, "run") as mock_run,
    ):
        report = bridge.run_native_hygiene_scan(scan_dir, expected_sha256=wrong_sha)

    mock_run.assert_not_called()
    assert report["ok"] is True
    assert report["used_native"] is False
    assert report["binary_sha256"] == actual_sha
    assert report["fallback_reason"] == "sha256_mismatch"
    assert report["scanned_count"] == 1
    assert report["findings"] == []


def test_native_lacking_hygiene_scan_subcommand_falls_back(tmp_path: Path) -> None:
    bin_path, actual_sha = _fake_binary(tmp_path)
    scan_dir = tmp_path / "repo"
    scan_dir.mkdir()
    (scan_dir / "clean.py").write_text("print('ok')\n", encoding="utf-8")

    fake_proc = subprocess.CompletedProcess(
        args=[str(bin_path), "hygiene-scan"],
        returncode=2,
        stdout="",
        stderr="error: unknown subcommand 'hygiene-scan'\n",
    )

    with (
        patch.object(bridge, "locate_fractalpus_native", return_value=bin_path),
        patch.object(bridge.subprocess, "run", return_value=fake_proc) as mock_run,
    ):
        report = bridge.run_native_hygiene_scan(scan_dir, expected_sha256=actual_sha)

    mock_run.assert_called_once()
    assert report["ok"] is True
    assert report["used_native"] is False
    assert report["binary_sha256"] == actual_sha
    assert report["fallback_reason"] == "native_subcommand_unsupported"
    assert report["scanned_count"] == 1
    assert report["findings"] == []


def test_native_invalid_json_falls_back(tmp_path: Path) -> None:
    bin_path, actual_sha = _fake_binary(tmp_path)
    scan_dir = tmp_path / "repo"
    scan_dir.mkdir()
    (scan_dir / "leak.txt").write_text(f"token={_synthetic_github_token()}\n", encoding="utf-8")

    fake_proc = subprocess.CompletedProcess(
        args=[str(bin_path), "hygiene-scan"],
        returncode=0,
        stdout="{not valid json",
        stderr="",
    )

    with (
        patch.object(bridge, "locate_fractalpus_native", return_value=bin_path),
        patch.object(bridge.subprocess, "run", return_value=fake_proc),
    ):
        report = bridge.run_native_hygiene_scan(scan_dir, expected_sha256=actual_sha)

    assert report["ok"] is False
    assert report["used_native"] is False
    assert report["binary_sha256"] == actual_sha
    assert report["fallback_reason"] == "native_invalid_json"
    assert report["scanned_count"] == 1
    assert len(report["findings"]) == 1
    assert report["findings"][0]["rule"] == "secret_github_token"


def test_mocked_valid_native_hygiene_scan(tmp_path: Path) -> None:
    bin_path, actual_sha = _fake_binary(tmp_path)
    scan_dir = tmp_path / "repo"
    scan_dir.mkdir()
    (scan_dir / "clean.py").write_text("value = 42\n", encoding="utf-8")

    payload: dict[str, Any] = {
        "scanned_count": 7,
        "findings": [
            {
                "file": "sample.py",
                "line": 3,
                "rule": "host_path_linux_home",
                "preview": "/hom...bob/",
            }
        ],
    }
    fake_proc = subprocess.CompletedProcess(
        args=[str(bin_path), "hygiene-scan"],
        returncode=0,
        stdout=json.dumps(payload),
        stderr="",
    )

    with (
        patch.object(bridge, "locate_fractalpus_native", return_value=bin_path),
        patch.object(bridge.subprocess, "run", return_value=fake_proc) as mock_run,
    ):
        report = bridge.run_native_hygiene_scan(scan_dir, expected_sha256=actual_sha)

    mock_run.assert_called_once()
    assert report["ok"] is False
    assert report["used_native"] is True
    assert report["binary_sha256"] == actual_sha
    assert report["fallback_reason"] is None
    assert report["scanned_count"] == 7
    assert report["findings"] == payload["findings"]


def test_python_scan_clean_vs_synthetic_leaks(tmp_path: Path) -> None:
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    (clean_dir / "ok.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    with patch.object(bridge, "locate_fractalpus_native", return_value=None):
        clean_report = bridge.run_native_hygiene_scan(clean_dir)
    assert clean_report["ok"] is True
    assert clean_report["findings"] == []

    leak_dir = tmp_path / "leaks"
    leak_dir.mkdir()
    (leak_dir / "notes.txt").write_text(
        "\n".join(
            [
                f"win={_synthetic_win_path()}",
                f"mac={_synthetic_mac_path()}",
                f"linux={_synthetic_linux_path()}",
                f"gh={_synthetic_github_token()}",
                f"aws={_synthetic_aws_key()}",
                _synthetic_private_key(),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with patch.object(bridge, "locate_fractalpus_native", return_value=None):
        leak_report = bridge.run_native_hygiene_scan(leak_dir)

    assert leak_report["ok"] is False
    assert leak_report["used_native"] is False
    assert leak_report["scanned_count"] == 1
    rules = {f["rule"] for f in leak_report["findings"]}
    assert "host_path_windows_users" in rules
    assert "host_path_macos_users" in rules
    assert "host_path_linux_home" in rules
    assert "secret_github_token" in rules
    assert "secret_aws_access_key" in rules
    assert "secret_private_key_header" in rules


def test_cli_native_hygiene_json_contract(tmp_path: Path, capsys: Any) -> None:
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    (clean_dir / "ok.txt").write_text("clean content\n", encoding="utf-8")

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)

    args = parser.parse_args(["native-hygiene", "--path", str(clean_dir), "--json"])
    with patch.object(bridge, "locate_fractalpus_native", return_value=None):
        rc = cmd_native_hygiene(args)

    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert rc == 0
    assert REQUIRED_KEYS.issubset(parsed.keys())
    assert parsed["ok"] is True
    assert parsed["used_native"] is False
    assert parsed["fallback_reason"] == "binary_absent"

    leak_dir = tmp_path / "leak"
    leak_dir.mkdir()
    (leak_dir / "bad.txt").write_text(f"path={_synthetic_win_path()}\n", encoding="utf-8")
    leak_args = parser.parse_args(["native-hygiene", "--path", str(leak_dir), "--json"])
    with patch.object(bridge, "locate_fractalpus_native", return_value=None):
        rc_leak = cmd_native_hygiene(leak_args)

    parsed_leak = json.loads(capsys.readouterr().out)
    assert rc_leak == 1
    assert parsed_leak["ok"] is False
    assert len(parsed_leak["findings"]) == 1


def test_commands_live_entrypoint_dispatches_native_hygiene(
    tmp_path: Path, capsys: Any
) -> None:
    from fractalpus import commands

    clean_dir = tmp_path / "clean_live"
    clean_dir.mkdir()
    (clean_dir / "module.py").write_text("ANSWER = 42\n", encoding="utf-8")

    commands.discover_commands()
    spec = commands.get_command_spec("native-hygiene")
    assert spec is not None
    assert spec.name == "native-hygiene"
    assert spec.group == "native"

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    commands.register_all_commands(sub)

    args = parser.parse_args(["native-hygiene", "--path", str(clean_dir), "--json"])
    with patch.object(bridge, "locate_fractalpus_native", return_value=None):
        rc = args.func(args)

    parsed = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert REQUIRED_KEYS.issubset(parsed.keys())
    assert parsed["ok"] is True
    assert parsed["used_native"] is False
    assert parsed["fallback_reason"] == "binary_absent"
    assert parsed["scanned_count"] == 1
    assert parsed["findings"] == []

