"""Tests for cross-OS <5ms stripped-PATH Blood & fractalpus-native auto-locator."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

from fractalpus.native_cutover.blood_path import (
    locate_all,
    locate_blood,
    locate_fractalpus_native,
    main as blood_path_main,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCATOR_SCRIPT = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _touch_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"binary")
    return path


def test_blood_bin_env_override(tmp_path: Path) -> None:
    custom = _touch_exe(tmp_path / "custom" / "blood.exe")
    env = {"BLOOD_BIN": str(custom), "PATH": ""}
    found = locate_blood(env=env, repo_root=tmp_path, platform_name="Windows")
    assert found == custom

    info = locate_all(env=env, repo_root=tmp_path, platform_name="Windows")
    assert info["blood"] == str(custom)
    assert info["blood_source"] == "env:BLOOD_BIN"


def test_fractalpus_native_bin_env_override(tmp_path: Path) -> None:
    custom = _touch_exe(tmp_path / "custom" / "fractalpus-native")
    env = {"FRACTALPUS_NATIVE_BIN": str(custom), "PATH": ""}
    found = locate_fractalpus_native(env=env, repo_root=tmp_path, platform_name="Linux")
    assert found == custom

    info = locate_all(env=env, repo_root=tmp_path, platform_name="Linux")
    assert info["native"] == str(custom)
    assert info["native_source"] == "env:FRACTALPUS_NATIVE_BIN"


def test_stripped_windows_path_finds_localappdata_programs_blood(tmp_path: Path) -> None:
    fake_local = tmp_path / "LocalAppData"
    fake_home = tmp_path / "UserProfile"
    expected = _touch_exe(fake_local / "Programs" / "Blood" / "bin" / "blood.exe")

    env = {
        "PATH": r"C:\Windows\System32;C:\Windows",
        "LOCALAPPDATA": str(fake_local),
        "USERPROFILE": str(fake_home),
    }
    found = locate_blood(env=env, repo_root=tmp_path, platform_name="Windows")
    assert found == expected


def test_stripped_posix_path_finds_local_and_cargo_blood(tmp_path: Path) -> None:
    fake_home = tmp_path / "home_local"
    expected_local = _touch_exe(fake_home / ".local" / "bin" / "blood")
    env_local = {"PATH": "/usr/bin:/bin", "HOME": str(fake_home)}
    assert locate_blood(env=env_local, repo_root=tmp_path, platform_name="Linux") == expected_local

    fake_home_cargo = tmp_path / "home_cargo"
    expected_cargo = _touch_exe(fake_home_cargo / ".cargo" / "bin" / "blood")
    env_cargo = {"PATH": "/usr/bin:/bin", "HOME": str(fake_home_cargo)}
    assert locate_blood(env=env_cargo, repo_root=tmp_path, platform_name="Darwin") == expected_cargo


def test_fractalpus_native_repo_target_release_discovery(tmp_path: Path) -> None:
    expected = _touch_exe(tmp_path / "fractalpus-native" / "target" / "release" / "fractalpus-native.exe")
    env = {"PATH": r"C:\Windows\System32;C:\Windows", "USERPROFILE": str(tmp_path / "empty_home")}
    found = locate_fractalpus_native(env=env, repo_root=tmp_path, platform_name="Windows")
    assert found == expected


def test_missing_binaries_return_none_cleanly(tmp_path: Path) -> None:
    env = {
        "PATH": "",
        "LOCALAPPDATA": str(tmp_path / "no_local"),
        "USERPROFILE": str(tmp_path / "no_home"),
        "HOME": str(tmp_path / "no_home"),
    }
    assert locate_blood(env=env, repo_root=tmp_path, platform_name="Windows") is None
    assert locate_fractalpus_native(env=env, repo_root=tmp_path, platform_name="Windows") is None


def test_cli_json_and_standalone_locator(tmp_path: Path, monkeypatch, capsys) -> None:
    fake_blood = _touch_exe(tmp_path / "bin" / "blood.exe")
    monkeypatch.setenv("BLOOD_BIN", str(fake_blood))
    rc = blood_path_main(["--tool", "blood", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["blood"] == str(fake_blood)
    assert payload["source"] == "env:BLOOD_BIN"

    env = dict(os.environ)
    env["BLOOD_BIN"] = str(fake_blood)
    proc = subprocess.run(
        [sys.executable, "-B", str(LOCATOR_SCRIPT), "--tool", "blood", "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    standalone_payload = json.loads(proc.stdout)
    assert standalone_payload["blood"] == str(fake_blood)


def test_live_stripped_path_latency_under_5ms() -> None:
    env = {
        "PATH": r"C:\Windows\System32;C:\Windows" if os.name == "nt" else "/usr/bin:/bin",
        "LOCALAPPDATA": os.environ.get("LOCALAPPDATA", ""),
        "USERPROFILE": os.environ.get("USERPROFILE", ""),
        "HOME": os.environ.get("HOME", ""),
    }
    # Warm-up call
    locate_blood(env=env)

    timings_ms: list[float] = []
    for _ in range(20):
        t0 = time.perf_counter()
        locate_blood(env=env)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)

    median_ms = statistics.median(timings_ms)
    assert median_ms < 5.0, f"Expected median < 5.0ms, got {median_ms:.3f}ms"
