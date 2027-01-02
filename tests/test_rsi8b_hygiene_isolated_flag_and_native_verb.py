"""RSI-8B (#9707): Isolated `python -I` hygiene CLI & live `hygiene-scan scan` verb tests."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.native_cutover import hygiene_native_bridge as bridge
from fractalpus.native_cutover.blood_path import locate_fractalpus_native

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_public_hygiene.py"


def _syn_win_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "project"


def _syn_mac_path() -> str:
    return "/" + "Users" + "/" + "alice" + "/" + "src" + "/" + "app.py"


def _syn_linux_path() -> str:
    return "/" + "home" + "/" + "bob" + "/" + "repo" + "/" + "main.py"


def _syn_gh_token() -> str:
    return "gh" + "p_" + ("A" * 24) + ("1" * 12)


def _syn_aws_key() -> str:
    return "AK" + "IA" + "0123456789ABCDEF"


def _syn_private_key() -> str:
    return "-----BEGIN " + "OPENSSH " + "PRIVATE KEY-----"


def _write_synthetic_leak_file(directory: Path, name: str = "leak.txt") -> Path:
    path = directory / name
    path.write_text(
        "\n".join(
            [
                f"win={_syn_win_path()}",
                f"mac={_syn_mac_path()}",
                f"linux={_syn_linux_path()}",
                f"gh={_syn_gh_token()}",
                f"aws={_syn_aws_key()}",
                _syn_private_key(),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def _stripped_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    return env


@pytest.mark.parametrize("flag", ["-I", "-B"])
def test_check_public_hygiene_changed_only_runs_cleanly_under_flag(flag: str) -> None:
    proc = subprocess.run(
        [sys.executable, flag, str(SCRIPT_PATH), "--changed-only"],
        cwd=str(REPO_ROOT),
        env=_stripped_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert "ImportError" not in proc.stderr
    assert "ModuleNotFoundError" not in proc.stderr
    assert proc.returncode == 0, f"flag={flag} stdout={proc.stdout} stderr={proc.stderr}"


def test_bridge_invokes_scan_subcommand_and_parses_exit_1_findings(tmp_path: Path) -> None:
    bin_path = tmp_path / "fractalpus-native.exe"
    payload = b"MZfake-native-bin"
    bin_path.write_bytes(payload)
    actual_sha = hashlib.sha256(payload).hexdigest()

    scan_dir = tmp_path / "scan_dir"
    scan_dir.mkdir()
    clean_file = scan_dir / "clean.py"
    clean_file.write_text("VALUE = 1\n", encoding="utf-8")
    leak_file = _write_synthetic_leak_file(scan_dir)

    native_json = {
        "ok": False,
        "scanned_count": 2,
        "findings": [
            {
                "path": str(leak_file),
                "line": 1,
                "kind": "windows_user_path",
                "message": "machine-local Windows user path detected",
            }
        ],
    }
    fake_proc = subprocess.CompletedProcess(
        args=[str(bin_path), "hygiene-scan", "scan", "--json"],
        returncode=1,
        stdout=json.dumps(native_json),
        stderr="",
    )

    with (
        patch.object(bridge, "locate_fractalpus_native", return_value=bin_path),
        patch.object(bridge.subprocess, "run", return_value=fake_proc) as mock_run,
    ):
        report = bridge.run_native_hygiene_scan(scan_dir, expected_sha256=actual_sha)

    mock_run.assert_called_once()
    called_cmd = mock_run.call_args.args[0]
    assert called_cmd[:4] == [str(bin_path), "hygiene-scan", "scan", "--json"]
    assert "--path" not in called_cmd
    assert str(scan_dir) not in called_cmd
    assert str(clean_file) in called_cmd
    assert str(leak_file) in called_cmd

    assert report["used_native"] is True
    assert report["ok"] is False
    assert report["fallback_reason"] is None
    assert report["scanned_count"] == 2
    assert len(report["findings"]) == 1
    assert report["findings"][0]["kind"] == "windows_user_path"


def test_bridge_exit_1_with_unsupported_subcommand_still_falls_back(tmp_path: Path) -> None:
    bin_path = tmp_path / "fractalpus-native.exe"
    payload = b"MZfake-native-bin"
    bin_path.write_bytes(payload)
    actual_sha = hashlib.sha256(payload).hexdigest()

    scan_dir = tmp_path / "scan_dir"
    scan_dir.mkdir()
    (scan_dir / "clean.py").write_text("VALUE = 1\n", encoding="utf-8")

    fake_proc = subprocess.CompletedProcess(
        args=[str(bin_path), "hygiene-scan", "scan"],
        returncode=1,
        stdout="",
        stderr="error: unknown subcommand 'hygiene-scan'\n",
    )

    with (
        patch.object(bridge, "locate_fractalpus_native", return_value=bin_path),
        patch.object(bridge.subprocess, "run", return_value=fake_proc),
    ):
        report = bridge.run_native_hygiene_scan(scan_dir, expected_sha256=actual_sha)

    assert report["used_native"] is False
    assert report["fallback_reason"] == "native_subcommand_unsupported"
    assert report["ok"] is True
    assert report["scanned_count"] == 1


def test_live_native_hygiene_scan_clean_and_seeded_leaks(tmp_path: Path) -> None:
    live_bin = locate_fractalpus_native()
    if live_bin is None or not live_bin.is_file():
        pytest.skip("fractalpus-native binary not installed on host")

    live_sha = hashlib.sha256(live_bin.read_bytes()).hexdigest()
    # Stage a copy in tmp_path so verification uses live_sha directly without
    # colliding with any stale sibling SHA256SUMS.txt/manifest in the install dir.
    staged_bin = tmp_path / live_bin.name
    shutil.copy2(live_bin, staged_bin)

    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    empty_report = bridge.run_native_hygiene_scan(
        empty_dir,
        binary_path=staged_bin,
        expected_sha256=live_sha,
    )
    assert empty_report["used_native"] is True
    assert empty_report["ok"] is True
    assert empty_report["scanned_count"] == 0
    assert empty_report["findings"] == []

    clean_dir = tmp_path / "clean_dir"
    clean_dir.mkdir()
    clean_file = clean_dir / "ok.py"
    clean_file.write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
    clean_report = bridge.run_native_hygiene_scan(
        clean_dir,
        binary_path=staged_bin,
        expected_sha256=live_sha,
    )
    assert clean_report["used_native"] is True
    assert clean_report["ok"] is True
    assert clean_report["scanned_count"] == 1
    assert clean_report["findings"] == []

    leak_dir = tmp_path / "leak_dir"
    leak_dir.mkdir()
    _write_synthetic_leak_file(leak_dir)
    leak_report = bridge.run_native_hygiene_scan(
        leak_dir,
        binary_path=staged_bin,
        expected_sha256=live_sha,
    )
    assert leak_report["used_native"] is True
    assert leak_report["ok"] is False
    assert leak_report["fallback_reason"] is None
    assert leak_report["scanned_count"] == 1
    kinds = {f.get("kind") for f in leak_report["findings"]}
    assert {
        "windows_user_path",
        "macos_user_path",
        "linux_home_path",
        "github_pat",
        "aws_access_key",
        "private_key_header",
    }.issubset(kinds)
    assert "read_error" not in kinds


def test_python_fallback_detects_all_seeded_leaks_when_binary_absent(tmp_path: Path) -> None:
    leak_dir = tmp_path / "fallback_leak_dir"
    leak_dir.mkdir()
    _write_synthetic_leak_file(leak_dir)

    with patch.object(bridge, "locate_fractalpus_native", return_value=None):
        report = bridge.run_native_hygiene_scan(leak_dir)

    assert report["used_native"] is False
    assert report["fallback_reason"] == "binary_absent"
    assert report["ok"] is False
    assert report["scanned_count"] == 1
    rules = {f["rule"] for f in report["findings"]}
    assert {
        "host_path_windows_users",
        "host_path_macos_users",
        "host_path_linux_home",
        "secret_github_token",
        "secret_aws_access_key",
        "secret_private_key_header",
    }.issubset(rules)


def test_batch_file_args_splits_under_os_limit() -> None:
    paths = [Path(f"dir_{i}/" + ("a" * 200) + ".py") for i in range(200)]
    batches = bridge._batch_file_args(paths, base_cmd_len=80)
    assert len(batches) > 1
    flattened = [item for batch in batches for item in batch]
    assert flattened == [str(p) for p in paths]
    for batch in batches:
        total_len = 80 + sum(len(item) + 3 for item in batch)
        assert total_len <= bridge._NATIVE_ARG_BUDGET_CHARS
