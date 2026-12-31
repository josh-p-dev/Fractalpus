"""Cross-platform Blood toolchain auto-discovery tests (#7018).

Uses synthetic ``tmp_path`` fixtures and ``monkeypatch`` with zero
machine-local paths or hardcoded usernames.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus import native_blood_runner
from fractalpus.autopilot.phase4_cells import verify_blood
from fractalpus.native_cutover.blood_path import _locate_blood_detailed, locate_blood


def _touch_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def test_locate_blood_prefers_path_over_standard_dir(tmp_path: Path) -> None:
    path_dir = tmp_path / "on_path"
    path_bin = _touch_exe(path_dir / "blood.exe")
    local_app = tmp_path / "local_appdata"
    _touch_exe(local_app / "Programs" / "Blood" / "bin" / "blood.exe")

    env = {
        "PATH": str(path_dir),
        "LOCALAPPDATA": str(local_app),
        "USERPROFILE": str(tmp_path / "empty_profile"),
    }
    found, source, _checked = _locate_blood_detailed(
        env=env,
        repo_root=tmp_path / "repo",
        platform_name="Windows",
    )
    assert found == path_bin
    assert source == "path"


def test_locate_blood_windows_falls_back_to_localappdata_without_mutating_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app = tmp_path / "local_appdata"
    expected = _touch_exe(local_app / "Programs" / "Blood" / "bin" / "blood.exe")
    original_path = os.environ.get("PATH", "")

    env = {
        "PATH": str(tmp_path / "empty_bin"),
        "LOCALAPPDATA": str(local_app),
        "USERPROFILE": str(tmp_path / "empty_profile"),
    }
    found, source, checked = _locate_blood_detailed(
        env=env,
        repo_root=tmp_path / "repo",
        platform_name="Windows",
    )
    assert found == expected
    assert source == "standard_dir"
    assert str(expected) in checked
    assert os.environ.get("PATH", "") == original_path


def test_locate_blood_env_override_precedence(tmp_path: Path) -> None:
    fp_bin = _touch_exe(tmp_path / "fp" / "blood.exe")
    b_bin = _touch_exe(tmp_path / "b" / "blood.exe")
    path_dir = tmp_path / "path_dir"
    _touch_exe(path_dir / "blood.exe")

    env_both = {
        "FRACTALPUS_BLOOD_BIN": str(fp_bin),
        "BLOOD_BIN": str(b_bin),
        "PATH": str(path_dir),
    }
    found_both, source_both, _ = _locate_blood_detailed(
        env=env_both,
        repo_root=tmp_path / "repo",
        platform_name="Windows",
    )
    assert found_both == fp_bin
    assert source_both == "env:FRACTALPUS_BLOOD_BIN"

    env_blood_only = {
        "BLOOD_BIN": str(b_bin),
        "PATH": str(path_dir),
    }
    found_b, source_b, _ = _locate_blood_detailed(
        env=env_blood_only,
        repo_root=tmp_path / "repo",
        platform_name="Windows",
    )
    assert found_b == b_bin
    assert source_b == "env:BLOOD_BIN"


def test_locate_blood_absent_returns_none_with_checked_locations(tmp_path: Path) -> None:
    env = {
        "PATH": str(tmp_path / "missing_path"),
        "LOCALAPPDATA": str(tmp_path / "missing_local"),
        "USERPROFILE": str(tmp_path / "missing_profile"),
    }
    assert locate_blood(env=env, repo_root=tmp_path / "repo", platform_name="Windows") is None
    found, source, checked = _locate_blood_detailed(
        env=env,
        repo_root=tmp_path / "repo",
        platform_name="Windows",
    )
    assert found is None
    assert source is None
    assert any("Programs" in entry and "blood.exe" in entry for entry in checked)


def test_verify_blood_resolve_delegates_to_blood_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = _touch_exe(tmp_path / "explicit" / "blood.exe")
    discovered = _touch_exe(tmp_path / "discovered" / "blood.exe")

    assert verify_blood._resolve_blood_bin(explicit) == str(explicit)

    monkeypatch.setattr(verify_blood, "locate_blood", lambda: discovered)
    assert verify_blood._resolve_blood_bin() == str(discovered)

    monkeypatch.setattr(verify_blood, "locate_blood", lambda: None)
    assert verify_blood._resolve_blood_bin() is None


def test_native_blood_runner_reuses_blood_path_and_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = _touch_exe(tmp_path / "fake" / "blood.exe")
    pin_dir = tmp_path / "repo" / "fractalpus-native" / "toolchain"
    pin_dir.mkdir(parents=True, exist_ok=True)
    (pin_dir / "BLOOD_VERSION").write_text("0.9.9\n", encoding="utf-8")

    monkeypatch.setattr(
        "fractalpus.native_cutover.blood_path._locate_blood_detailed",
        lambda repo_root=None: (fake_bin, "standard_dir", [str(fake_bin)]),
    )

    def _ok_measure(argv: list[str], cwd: Path, *, timeout: float | None = None) -> dict[str, Any]:
        return {
            "argv": argv,
            "returncode": 0,
            "latency_ms": 1.0,
            "stdout": "blood 0.9.9",
            "stderr": "",
        }

    monkeypatch.setattr(native_blood_runner, "_measure", _ok_measure)
    assert native_blood_runner.resolve_blood_binary(tmp_path / "repo") == fake_bin.resolve()

    def _bad_measure(argv: list[str], cwd: Path, *, timeout: float | None = None) -> dict[str, Any]:
        return {
            "argv": argv,
            "returncode": 1,
            "latency_ms": 1.0,
            "stdout": "",
            "stderr": "broken binary",
        }

    monkeypatch.setattr(native_blood_runner, "_measure", _bad_measure)
    with pytest.raises(ValueError, match="FRACTALPUS_BLOOD_BIN"):
        native_blood_runner.resolve_blood_binary(tmp_path / "repo")
