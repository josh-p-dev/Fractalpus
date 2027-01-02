"""Adversarial falsification tests for CRUC-3 (#10017):
MM-4 ``release-parity --local-parity`` multi-Python ISO4 discovery and
platform-qualified ``SHA256SUMS.txt`` native binary matching.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from fractalpus import release_parity_mirror as rpm
from fractalpus.upgrade_cells import local_upgrade_plan as lup


def _make_fake_python_script(tmp_path: Path, name: str, reported_version: str) -> Path:
    """Create a real executable wrapper that responds to ``-I -c ...`` with a fixed version."""
    if sys.platform == "win32":
        script = tmp_path / f"{name}.cmd"
        script.write_text(f"@echo off\r\necho {reported_version}\r\n", encoding="utf-8")
    else:
        script = tmp_path / name
        script.write_text(f"#!/bin/sh\necho {reported_version}\n", encoding="utf-8")
        script.chmod(0o755)
    return script


def _make_release_repo(root: Path, *, version: str = "5.21.84") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{version}"\ndependencies = []\n',
        encoding="utf-8",
    )
    (root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}, indent=2) + "\n",
        encoding="utf-8",
    )
    return root


def _make_plugin_json(tmp_path: Path, version: str = "5.21.84") -> Path:
    plugin_json = tmp_path / "plugin" / "plugin.json"
    plugin_json.parent.mkdir(parents=True, exist_ok=True)
    plugin_json.write_text(
        json.dumps({"name": "fractalpus", "version": version}),
        encoding="utf-8",
    )
    return plugin_json


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


# ---------------------------------------------------------------------------
# 1. Multi-Python ISO4 Discovery & Stale Interpreter Drift Detection
# ---------------------------------------------------------------------------


def test_discover_python_interpreters_surfaces_all_deduped_hosts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_a = _make_fake_python_script(tmp_path, "py_311", "5.21.84")
    py_b = _make_fake_python_script(tmp_path, "py_313", "5.21.84")
    py_c = _make_fake_python_script(tmp_path, "py_conda", "5.21.84")

    # Simulate canonical multi-Python discovery returning duplicates + multiple distinct hosts.
    monkeypatch.setattr(
        lup,
        "discover_local_python_interpreters",
        lambda: [str(py_a), str(py_b), str(py_a)],
    )

    # Also place a third interpreter inside a simulated CONDA_PREFIX.
    conda_dir = tmp_path / "conda_env"
    if sys.platform == "win32":
        conda_py = conda_dir / "python.exe"
    else:
        conda_py = conda_dir / "bin" / "python3"
    conda_py.parent.mkdir(parents=True, exist_ok=True)
    conda_py.write_bytes(py_c.read_bytes())
    if sys.platform != "win32":
        conda_py.chmod(0o755)

    monkeypatch.setenv("CONDA_PREFIX", str(conda_dir))
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setattr(rpm.shutil, "which", lambda _cmd: str(py_b))

    discovered = rpm._discover_python_interpreters()
    discovered_resolved = {str(Path(p).resolve()).lower() for p in discovered}

    assert str(py_a.resolve()).lower() in discovered_resolved
    assert str(py_b.resolve()).lower() in discovered_resolved
    assert str(conda_py.resolve()).lower() in discovered_resolved
    assert len(discovered) == len(discovered_resolved)
    assert len(discovered) >= 3


def test_discover_python_interpreters_filters_windowsapps_stub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_py = _make_fake_python_script(tmp_path, "real_py", "5.21.84")
    winapps_dir = tmp_path / "Microsoft" / "WindowsApps"
    winapps_dir.mkdir(parents=True, exist_ok=True)
    stub = winapps_dir / "python.exe"
    stub.write_bytes(b"stub")

    monkeypatch.setattr(
        lup,
        "discover_local_python_interpreters",
        lambda: [str(real_py), str(stub)],
    )
    monkeypatch.setattr(rpm.shutil, "which", lambda _cmd: str(stub))
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    discovered = rpm._discover_python_interpreters()
    lowered = [p.lower() for p in discovered]
    assert all("windowsapps" not in p for p in lowered)
    assert any(Path(p).resolve() == real_py.resolve() for p in discovered)


def test_local_parity_gate_detects_stale_version_in_one_of_three_discovered_interpreters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_release_repo(tmp_path / "repo", version="5.21.84")
    plugin_json = _make_plugin_json(tmp_path, version="5.21.84")

    py_ok_1 = _make_fake_python_script(tmp_path, "py_ok_1", "5.21.84")
    py_stale = _make_fake_python_script(tmp_path, "py_stale", "5.21.83")
    py_ok_2 = _make_fake_python_script(tmp_path, "py_ok_2", "5.21.84")

    monkeypatch.setattr(rpm.sys, "executable", str(py_ok_1))
    monkeypatch.setattr(
        lup,
        "discover_local_python_interpreters",
        lambda: [str(py_ok_1), str(py_stale), str(py_ok_2)],
    )
    monkeypatch.setattr(rpm.shutil, "which", lambda _cmd: None)
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    report = rpm.run_post_release_local_parity_gate(
        tag="v5.21.84",
        repo_root=repo,
        plugin_json_path=plugin_json,
    )

    assert report.ok is False
    assert report.exit_code != 0
    py_check = next(c for c in report.checks if c["name"] == "python_interpreters_version_parity")
    probed = py_check["evidence"]["interpreters"]
    assert len(probed) == 3
    assert any(
        s["surface"] == "python_interpreter"
        and s["actual"] == "5.21.83"
        and s["expected"] == "5.21.84"
        and Path(s["target"]).resolve() == py_stale.resolve()
        for s in report.skews
    )


# ---------------------------------------------------------------------------
# 2. Platform-Qualified SHA256SUMS.txt Native Matching & Tamper Enforcement
# ---------------------------------------------------------------------------


def test_read_expected_native_sha256_matches_multi_platform_entries(tmp_path: Path) -> None:
    win_sha = _sha256_bytes(b"win-binary")
    lin_sha = _sha256_bytes(b"linux-binary")
    mac_darwin_sha = _sha256_bytes(b"darwin-arm64-binary")
    mac_macos_sha = _sha256_bytes(b"macos-arm64-binary")
    lin_arm_sha = _sha256_bytes(b"linux-arm64-binary")

    sums = tmp_path / "SHA256SUMS.txt"
    sums.write_text(
        "\n".join(
            [
                f"{lin_sha}  fractalpus-native-linux-x86_64",
                f"{lin_arm_sha}  ./dist/fractalpus-native-linux-arm64",
                f"{mac_darwin_sha} *fractalpus-native-darwin-arm64",
                f"{win_sha}  fractalpus-native-windows-x86_64.exe",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert rpm._read_expected_native_sha256(
        sums, "fractalpus-native.exe", system="Windows", machine="AMD64"
    ) == (win_sha, "fractalpus-native-windows-x86_64.exe")

    assert rpm._read_expected_native_sha256(
        sums, "fractalpus-native", system="Linux", machine="x86_64"
    ) == (lin_sha, "fractalpus-native-linux-x86_64")

    assert rpm._read_expected_native_sha256(
        sums, "fractalpus-native", system="Linux", machine="aarch64"
    ) == (lin_arm_sha, "./dist/fractalpus-native-linux-arm64")

    assert rpm._read_expected_native_sha256(
        sums, "fractalpus-native", system="Darwin", machine="arm64"
    ) == (mac_darwin_sha, "fractalpus-native-darwin-arm64")

    macos_sums = tmp_path / "SHA256SUMS_macos.txt"
    macos_sums.write_text(
        f"{mac_macos_sha}  fractalpus-native-macos-arm64\n",
        encoding="utf-8",
    )
    assert rpm._read_expected_native_sha256(
        macos_sums, "fractalpus-native", system="Darwin", machine="arm64"
    ) == (mac_macos_sha, "fractalpus-native-macos-arm64")


def test_read_expected_native_sha256_does_not_cross_match_wrong_platform(tmp_path: Path) -> None:
    lin_sha = _sha256_bytes(b"linux-only-binary")
    sums = tmp_path / "SHA256SUMS.txt"
    sums.write_text(f"{lin_sha}  fractalpus-native-linux-x86_64\n", encoding="utf-8")

    assert rpm._read_expected_native_sha256(
        sums, "fractalpus-native.exe", system="Windows", machine="AMD64"
    ) == (None, None)


def test_local_parity_gate_verifies_qualified_windows_asset_and_fails_on_one_byte_tamper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_release_repo(tmp_path / "repo", version="5.21.84")
    plugin_json = _make_plugin_json(tmp_path, version="5.21.84")
    py_ok = _make_fake_python_script(tmp_path, "py_ok", "5.21.84")

    # Force active platform to Windows/AMD64 so this falsification test runs on all OS CI runners.
    monkeypatch.setattr(rpm.platform, "system", lambda: "Windows")
    monkeypatch.setattr(rpm.platform, "machine", lambda: "AMD64")

    genuine_payload = b"MZ-fractalpus-native-release-payload-v5.21.84"
    tampered_payload = genuine_payload[:-1] + bytes([genuine_payload[-1] ^ 0x01])
    win_sha = _sha256_bytes(genuine_payload)
    lin_sha = _sha256_bytes(b"ELF-linux-x86_64-payload")
    mac_sha = _sha256_bytes(b"MACHO-darwin-arm64-payload")

    sums_file = tmp_path / "SHA256SUMS.txt"
    sums_file.write_text(
        "\n".join(
            [
                f"{lin_sha}  fractalpus-native-linux-x86_64",
                f"{mac_sha}  fractalpus-native-darwin-arm64",
                f"{win_sha}  fractalpus-native-windows-x86_64.exe",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    native_bin = tmp_path / "fractalpus-native.exe"
    native_bin.write_bytes(genuine_payload)

    pass_report = rpm.run_post_release_local_parity_gate(
        tag="v5.21.84",
        repo_root=repo,
        python_interpreters=[py_ok],
        plugin_json_path=plugin_json,
        native_binary_path=native_bin,
        sha256sums_path=sums_file,
    )
    assert pass_report.ok is True, f"skews={pass_report.skews}, failures={pass_report.failures}"
    assert pass_report.exit_code == 0
    nb_pass = next(c for c in pass_report.checks if c["name"] == "native_binary_sha256_parity")
    assert nb_pass["evidence"]["matched_entry"] == "fractalpus-native-windows-x86_64.exe"
    assert nb_pass["evidence"]["expected_sha256"] == win_sha
    assert nb_pass["evidence"]["actual_sha256"] == win_sha

    # 1-byte tamper MUST fail closed (never skip).
    native_bin.write_bytes(tampered_payload)
    fail_report = rpm.run_post_release_local_parity_gate(
        tag="v5.21.84",
        repo_root=repo,
        python_interpreters=[py_ok],
        plugin_json_path=plugin_json,
        native_binary_path=native_bin,
        sha256sums_path=sums_file,
    )
    assert fail_report.ok is False
    assert fail_report.exit_code != 0
    assert any(
        s["surface"] == "native_binary_sha256"
        and s["reason"] == "sha256_mismatch"
        and s["expected"] == win_sha
        and s["actual"] == _sha256_bytes(tampered_payload)
        for s in fail_report.skews
    )


def test_local_parity_gate_warns_cleanly_when_no_native_entry_exists(tmp_path: Path) -> None:
    repo = _make_release_repo(tmp_path / "repo", version="5.21.84")
    plugin_json = _make_plugin_json(tmp_path, version="5.21.84")
    py_ok = _make_fake_python_script(tmp_path, "py_ok", "5.21.84")

    sums_file = tmp_path / "SHA256SUMS.txt"
    wheel_sha = _sha256_bytes(b"wheel-artifact")
    sums_file.write_text(f"{wheel_sha}  fractalpus-5.21.84-py3-none-any.whl\n", encoding="utf-8")

    report = rpm.run_post_release_local_parity_gate(
        tag="v5.21.84",
        repo_root=repo,
        python_interpreters=[py_ok],
        plugin_json_path=plugin_json,
        sha256sums_path=sums_file,
    )
    assert report.ok is True
    assert report.exit_code == 0
    assert report.skews == []
    assert any("skipped" in w["message"].lower() for w in report.warnings)
