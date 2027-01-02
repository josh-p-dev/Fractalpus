"""RSI-4C (#9680): Fast precompiled hygiene scanner & --changed-only parity tests."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from fractalpus.native_cutover import hygiene_native_bridge as bridge
from scripts import check_public_hygiene as cph


def _syn_win_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "secret.txt"


def _syn_mac_path() -> str:
    return "/" + "Users" + "/" + "alice" + "/" + "app.py"


def _syn_linux_path() -> str:
    return "/" + "home" + "/" + "bob" + "/" + "repo" + "/" + "main.py"


def _syn_gh_token() -> str:
    return "gh" + "p_" + ("A" * 24) + ("1" * 12)


def _syn_aws_key() -> str:
    return "AK" + "IA" + "0123456789ABCDEF"


def _syn_private_key() -> str:
    return "-----BEGIN " + "RSA " + "PRIVATE KEY-----"


def _syn_rfc1918() -> str:
    return "192." + "168." + "1." + "42"


def test_combined_prefilter_has_zero_false_negatives() -> None:
    samples = {
        "windows_user_path": _syn_win_path(),
        "macos_user_path": _syn_mac_path(),
        "linux_home_path": _syn_linux_path(),
        "github_pat": _syn_gh_token(),
        "aws_access_key": _syn_aws_key(),
        "private_key_header": _syn_private_key(),
        "rfc1918_ip": _syn_rfc1918(),
    }
    for expected_rule, text in samples.items():
        findings = cph.scan_file_text("sample.txt", f"prefix {text} suffix\n")
        rules = {f["rule"] for f in findings}
        assert expected_rule in rules, f"missing {expected_rule} in {rules}"


def test_bridge_native_and_python_fallback_parity(tmp_path: Path) -> None:
    scan_dir = tmp_path / "repo"
    scan_dir.mkdir()
    (scan_dir / "clean.py").write_text("VALUE = 123\n", encoding="utf-8")
    (scan_dir / "leak.txt").write_text(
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

    with patch.object(bridge, "locate_fractalpus_native", return_value=None):
        py_report = bridge.run_native_hygiene_scan(scan_dir)

    assert py_report["ok"] is False
    assert py_report["used_native"] is False
    assert py_report["scanned_count"] == 2
    py_rules = {f["rule"] for f in py_report["findings"]}
    assert {
        "host_path_windows_users",
        "host_path_macos_users",
        "host_path_linux_home",
        "secret_github_token",
        "secret_aws_access_key",
        "secret_private_key_header",
    }.issubset(py_rules)

    bin_path = tmp_path / "fractalpus-native.exe"
    payload = b"MZfake-native"
    bin_path.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    native_payload = {
        "scanned_count": py_report["scanned_count"],
        "findings": py_report["findings"],
    }
    fake_proc = subprocess.CompletedProcess(
        args=[str(bin_path), "hygiene-scan"],
        returncode=0,
        stdout=json.dumps(native_payload),
        stderr="",
    )
    with (
        patch.object(bridge, "locate_fractalpus_native", return_value=bin_path),
        patch.object(bridge.subprocess, "run", return_value=fake_proc),
    ):
        native_report = bridge.run_native_hygiene_scan(scan_dir, expected_sha256=digest)

    assert native_report["used_native"] is True
    assert native_report["ok"] == py_report["ok"]
    assert native_report["scanned_count"] == py_report["scanned_count"]
    assert {f["rule"] for f in native_report["findings"]} == py_rules


def test_changed_only_catches_violation_in_new_file(tmp_path: Path) -> None:
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "clean.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    # Clean state passes quickly
    t0 = time.perf_counter()
    rc_clean = cph.main(["--repo", str(repo), "--changed-only", "HEAD", "--summary"])
    assert rc_clean == 0
    assert (time.perf_counter() - t0) < 5.0

    # Introduce a violation in a new untracked file
    (repo / "bad.py").write_text(f"TOKEN = '{_syn_gh_token()}'\n", encoding="utf-8")
    rc_bad = cph.main(["--repo", str(repo), "--changed-only", "HEAD", "--only-violations"])
    assert rc_bad == 1
