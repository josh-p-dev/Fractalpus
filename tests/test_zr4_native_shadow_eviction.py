"""Tests for ZR-4 disguised native shadow binary detection & eviction."""
from __future__ import annotations

from pathlib import Path

from fractalpus.doctor_cells.native_shadow_check import (
    audit_native_path_shadow,
    fix_native_path_shadow,
)
from fractalpus.upgrade_cells.shadow_eviction import (
    DISGUISED_NATIVE_MAX_SCRIPT_BYTES,
    detect_disguised_native_binaries,
    evict_disguised_native_binaries,
)


def _write_bytes(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_detect_and_evict_oversized_wrapper_unix(tmp_path: Path) -> None:
    bin_dir = tmp_path / "local_bin"
    qdir = tmp_path / "quarantine"
    disguised = _write_bytes(bin_dir / "fractalpus", DISGUISED_NATIVE_MAX_SCRIPT_BYTES + 10)

    detected = detect_disguised_native_binaries([bin_dir], probe_version=False)
    assert len(detected) == 1
    assert detected[0]["name"] == "fractalpus"
    assert "size_exceeds_threshold" in detected[0]["reasons"]

    res = evict_disguised_native_binaries([bin_dir], quarantine_dir=qdir, probe_version=False)
    assert res["ok"] is True
    assert not disguised.exists()
    assert len(res["evicted"]) == 1
    assert (qdir / "fractalpus").exists()


def test_detect_and_evict_oversized_wrapper_exe(tmp_path: Path) -> None:
    bin_dir = tmp_path / "local_bin"
    qdir = tmp_path / "quarantine"
    disguised = _write_bytes(bin_dir / "fractalpus.exe", DISGUISED_NATIVE_MAX_SCRIPT_BYTES + 100)

    res = evict_disguised_native_binaries([bin_dir], quarantine_dir=qdir, probe_version=False)
    assert res["ok"] is True
    assert not disguised.exists()
    assert len(res["evicted"]) == 1
    assert (qdir / "fractalpus.exe").exists()


def test_detect_and_evict_small_wrapper_reporting_native(tmp_path: Path) -> None:
    bin_dir = tmp_path / "local_bin"
    qdir = tmp_path / "quarantine"
    f_unix = _write_bytes(bin_dir / "fractalpus", 2048)
    f_exe = _write_bytes(bin_dir / "fractalpus.exe", 2048)

    res = evict_disguised_native_binaries(
        [bin_dir],
        quarantine_dir=qdir,
        probe_version=True,
        version_runner=lambda _p: "fractalpus-native 0.1.0",
    )
    assert res["ok"] is True
    assert not f_unix.exists()
    assert not f_exe.exists()
    assert len(res["evicted"]) == 2
    for item in res["evicted"]:
        assert "reports_fractalpus_native" in item["reasons"]


def test_preserves_genuine_python_console_script(tmp_path: Path) -> None:
    bin_dir = tmp_path / "local_bin"
    qdir = tmp_path / "quarantine"
    f_unix = _write_bytes(bin_dir / "fractalpus", 2048)
    f_exe = _write_bytes(bin_dir / "fractalpus.exe", 2048)

    res = evict_disguised_native_binaries(
        [bin_dir],
        quarantine_dir=qdir,
        probe_version=True,
        version_runner=lambda _p: "fractalpus 5.21.42",
    )
    assert res["ok"] is True
    assert res["evicted"] == []
    assert f_unix.exists()
    assert f_exe.exists()
    preserved_names = {p["name"] for p in res["preserved"]}
    assert preserved_names == {"fractalpus", "fractalpus.exe"}


def test_preserves_legitimate_fractalpus_native_binaries(tmp_path: Path) -> None:
    bin_dir = tmp_path / "local_bin"
    qdir = tmp_path / "quarantine"
    n_unix = _write_bytes(bin_dir / "fractalpus-native", DISGUISED_NATIVE_MAX_SCRIPT_BYTES + 10)
    n_exe = _write_bytes(bin_dir / "fractalpus-native.exe", DISGUISED_NATIVE_MAX_SCRIPT_BYTES + 10)

    res = evict_disguised_native_binaries(
        [bin_dir],
        quarantine_dir=qdir,
        probe_version=True,
        version_runner=lambda _p: "fractalpus-native 0.1.0",
    )
    assert res["ok"] is True
    assert res["detected"] == []
    assert res["evicted"] == []
    assert n_unix.exists()
    assert n_exe.exists()
    preserved_names = {p["name"] for p in res["preserved"]}
    assert preserved_names == {"fractalpus-native", "fractalpus-native.exe"}


def test_dry_run_reports_planned_without_mutating(tmp_path: Path) -> None:
    bin_dir = tmp_path / "local_bin"
    qdir = tmp_path / "quarantine"
    disguised = _write_bytes(bin_dir / "fractalpus.exe", DISGUISED_NATIVE_MAX_SCRIPT_BYTES + 1)

    res = evict_disguised_native_binaries(
        [bin_dir],
        quarantine_dir=qdir,
        dry_run=True,
        probe_version=False,
    )
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert len(res["planned"]) == 1
    assert res["evicted"] == []
    assert disguised.exists()
    assert not qdir.exists()


def test_doctor_check_detects_and_fix_converges(tmp_path: Path) -> None:
    bin_dir = tmp_path / "local_bin"
    qdir = tmp_path / "quarantine"
    disguised = _write_bytes(bin_dir / "fractalpus.exe", DISGUISED_NATIVE_MAX_SCRIPT_BYTES + 1)

    warn_res = audit_native_path_shadow(
        path_env=str(bin_dir),
        local_bin_dir=bin_dir,
        probe_version=False,
    )
    assert warn_res["status"] == "warn"
    assert warn_res["fixable"] is True
    assert len(warn_res["evidence"]["disguised_native_binaries"]) == 1

    fixed = fix_native_path_shadow(
        ctx={
            "path_env": str(bin_dir),
            "local_bin_dir": bin_dir,
            "quarantine_dir": qdir,
            "probe_version": False,
        }
    )
    assert fixed["status"] == "ok"
    assert not disguised.exists()
    assert (qdir / "fractalpus.exe").exists()


def test_transient_lock_error_retries_and_defers(tmp_path: Path) -> None:
    bin_dir = tmp_path / "local_bin"
    qdir = tmp_path / "quarantine"
    disguised = _write_bytes(bin_dir / "fractalpus.exe", DISGUISED_NATIVE_MAX_SCRIPT_BYTES + 1)
    calls: list[Path] = []

    def _always_locked(src: Path, _dest: Path) -> None:
        calls.append(src)
        raise PermissionError("WinError 32: file is locked")

    res = evict_disguised_native_binaries(
        [bin_dir],
        quarantine_dir=qdir,
        probe_version=False,
        move_fn=_always_locked,
        max_attempts=2,
        retry_delay_s=0.0,
    )
    assert len(calls) == 2
    assert res["ok"] is False
    assert res["degraded"] is True
    assert len(res["deferred"]) == 1
    assert disguised.exists()
