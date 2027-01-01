"""Behavioral and adversarial tests for FJ-1 #8959 multi-Python parity verifier."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells import multi_python_parity_verifier as mpv
from fractalpus.upgrade_cells import post_upgrade_parity_gate as gate


def _make_package(
    base_dir: Path,
    package_name: str,
    *,
    version: str = "2.4.0",
    broken_sub: bool = False,
) -> Path:
    pkg_root = base_dir / package_name
    sub_dir = pkg_root / "sub"
    sub_dir.mkdir(parents=True)
    (pkg_root / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    if broken_sub:
        (sub_dir / "__init__.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    else:
        (sub_dir / "__init__.py").write_text("OK = True\n", encoding="utf-8")
    return pkg_root


def _assert_utc_z(ts: Any) -> None:
    assert isinstance(ts, str) and ts.endswith("Z")
    parsed = datetime.fromisoformat(ts[:-1] + "+00:00")
    assert parsed.tzinfo == timezone.utc


def test_aligned_interpreter_passes_with_origin_and_version(tmp_path: Path) -> None:
    pkg_name = "fj1alignedpkg"
    pkg_root = _make_package(tmp_path, pkg_name, version="3.1.0")

    report = mpv.verify_multi_python_parity(
        pkg_name,
        required_modules=[f"{pkg_name}.sub"],
        expected_version="3.1.0",
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        expected_origin_root=pkg_root,
        require_same_origin=True,
    )

    assert report.ok is True
    assert report.parity_ok is True
    assert report.violation_codes == []
    assert report.violations == []
    assert len(report.interpreters) == 1
    probe = report.interpreters[0]
    assert probe.ok is True
    assert probe.package_version == "3.1.0"
    assert probe.python_version
    assert probe.site_packages_roots
    assert f"{pkg_name}.sub" in probe.imported_modules
    assert Path(probe.module_origin).resolve().is_relative_to(pkg_root.resolve())
    _assert_utc_z(report.timestamp_utc)

    as_dict = report.to_dict()
    assert as_dict["schema"] == mpv.SCHEMA_VERSION
    assert as_dict["ok"] is True
    assert as_dict["parity_ok"] is True
    assert len(as_dict["interpreters"]) == 1


def test_expected_version_mismatch_fails_closed(tmp_path: Path) -> None:
    pkg_name = "fj1vermismatch"
    _make_package(tmp_path, pkg_name, version="1.0.0")

    report = mpv.verify_multi_python_parity(
        pkg_name,
        expected_version="2.0.0",
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
    )

    assert report.ok is False
    assert report.parity_ok is False
    assert mpv.VIOLATION_VERSION_MISMATCH in report.violation_codes
    assert report.interpreters[0].ok is False
    assert report.interpreters[0].package_version == "1.0.0"


def test_split_brain_version_drift_fails_closed(tmp_path: Path, monkeypatch: Any) -> None:
    py_a = tmp_path / "py_a"
    py_b = tmp_path / "py_b"
    py_a.write_text("", encoding="utf-8")
    py_b.write_text("", encoding="utf-8")

    responses = {
        str(py_a): {
            "python_version": "3.11.9",
            "package_version": "1.2.0",
            "module_origin": str(tmp_path / "env_a" / "pkg" / "__init__.py"),
            "site_packages_roots": [str(tmp_path / "env_a")],
            "imported_modules": ["fj1driftpkg"],
            "missing_modules": [],
            "errors": [],
        },
        str(py_b): {
            "python_version": "3.12.7",
            "package_version": "1.3.0",
            "module_origin": str(tmp_path / "env_b" / "pkg" / "__init__.py"),
            "site_packages_roots": [str(tmp_path / "env_b")],
            "imported_modules": ["fj1driftpkg"],
            "missing_modules": [],
            "errors": [],
        },
    }

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        exe = cmd[0]
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps(responses[exe]) + "\n",
            stderr="",
        )

    monkeypatch.setattr(mpv.subprocess, "run", _fake_run)

    report = mpv.verify_multi_python_parity(
        "fj1driftpkg",
        python_executables=[str(py_a), str(py_b)],
    )

    assert report.ok is False
    assert report.parity_ok is False
    assert mpv.VIOLATION_VERSION_DRIFT in report.violation_codes
    assert all(not p.ok for p in report.interpreters)


def test_failed_import_and_missing_module_fail_even_with_cwd_shadow(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    pkg_name = "fj1shadowpkg"
    shadow_dir = tmp_path / "shadow_cwd"
    target_dir = tmp_path / "real_target"
    shadow_dir.mkdir()
    target_dir.mkdir()

    _make_package(shadow_dir, pkg_name, broken_sub=False)
    _make_package(target_dir, pkg_name, broken_sub=True)
    monkeypatch.chdir(shadow_dir)

    broken_report = mpv.verify_multi_python_parity(
        pkg_name,
        required_modules=[f"{pkg_name}.sub"],
        python_executables=[sys.executable],
        sys_path_entries=[target_dir],
    )
    assert broken_report.ok is False
    assert mpv.VIOLATION_IMPORT_FAILED in broken_report.violation_codes
    assert "boom" in broken_report.interpreters[0].error

    missing_report = mpv.verify_multi_python_parity(
        pkg_name,
        required_modules=[f"{pkg_name}.does_not_exist"],
        python_executables=[sys.executable],
        sys_path_entries=[shadow_dir],
    )
    assert missing_report.ok is False
    assert mpv.VIOLATION_MISSING_MODULE in missing_report.violation_codes
    assert f"{pkg_name}.does_not_exist" in missing_report.interpreters[0].error


def test_origin_mismatch_and_origin_drift_fail_closed(tmp_path: Path, monkeypatch: Any) -> None:
    pkg_name = "fj1originpkg"
    _make_package(tmp_path, pkg_name, version="1.0.0")
    other_root = tmp_path / "other_site"
    other_root.mkdir()

    mismatch_report = mpv.verify_multi_python_parity(
        pkg_name,
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        expected_origin_root=other_root,
    )
    assert mismatch_report.ok is False
    assert mpv.VIOLATION_ORIGIN_MISMATCH in mismatch_report.violation_codes

    py_a = tmp_path / "py_origin_a"
    py_b = tmp_path / "py_origin_b"
    py_a.write_text("", encoding="utf-8")
    py_b.write_text("", encoding="utf-8")

    payloads = {
        str(py_a): {
            "python_version": "3.11.9",
            "package_version": "1.0.0",
            "module_origin": str(tmp_path / "site_a" / pkg_name / "__init__.py"),
            "site_packages_roots": [str(tmp_path / "site_a")],
            "imported_modules": [pkg_name],
            "missing_modules": [],
            "errors": [],
        },
        str(py_b): {
            "python_version": "3.11.9",
            "package_version": "1.0.0",
            "module_origin": str(tmp_path / "site_b" / pkg_name / "__init__.py"),
            "site_packages_roots": [str(tmp_path / "site_b")],
            "imported_modules": [pkg_name],
            "missing_modules": [],
            "errors": [],
        },
    }

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps(payloads[cmd[0]]) + "\n",
            stderr="",
        )

    monkeypatch.setattr(mpv.subprocess, "run", _fake_run)

    drift_report = mpv.verify_multi_python_parity(
        pkg_name,
        python_executables=[str(py_a), str(py_b)],
        require_same_origin=True,
    )
    assert drift_report.ok is False
    assert mpv.VIOLATION_ORIGIN_DRIFT in drift_report.violation_codes


def test_deduplication_missing_exe_and_no_interpreters_fail_closed(tmp_path: Path) -> None:
    empty_report = mpv.verify_multi_python_parity(
        "fj1empty",
        python_executables=[],
    )
    assert empty_report.ok is False
    assert empty_report.parity_ok is False
    assert mpv.VIOLATION_NO_INTERPRETERS in empty_report.violation_codes

    missing_exe = tmp_path / "nonexistent_python_exe"
    missing_report = mpv.verify_multi_python_parity(
        "fj1missingexe",
        python_executables=[str(missing_exe)],
    )
    assert missing_report.ok is False
    assert mpv.VIOLATION_INTERPRETER_MISSING in missing_report.violation_codes

    pkg_name = "fj1deduppkg"
    _make_package(tmp_path, pkg_name, version="1.0.0")
    dup_exe = sys.executable.upper() if os.name == "nt" else str(Path(sys.executable).resolve())
    dedup_report = mpv.verify_multi_python_parity(
        pkg_name,
        python_executables=[sys.executable, dup_exe, sys.executable],
        sys_path_entries=[tmp_path],
    )
    assert dedup_report.ok is True
    assert len(dedup_report.interpreters) == 1


def test_discover_python_interpreters_includes_env_venvs(tmp_path: Path, monkeypatch: Any) -> None:
    fake_venv = tmp_path / "venv"
    fake_bin = fake_venv / ("Scripts" if os.name == "nt" else "bin")
    fake_bin.mkdir(parents=True)
    fake_py = fake_bin / ("python.exe" if os.name == "nt" else "python3")
    fake_py.write_text("", encoding="utf-8")

    monkeypatch.setenv("VIRTUAL_ENV", str(fake_venv))
    found = mpv.discover_python_interpreters(include_current=True, include_path=False)
    norm_keys = [os.path.normcase(os.path.realpath(p)) for p in found]
    assert len(norm_keys) == len(set(norm_keys))
    assert os.path.normcase(os.path.realpath(str(fake_py))) in norm_keys


def test_post_upgrade_parity_gate_wiring(tmp_path: Path) -> None:
    pkg_name = "fj1gatewire"
    pkg_root = _make_package(tmp_path, pkg_name, version="4.5.6")

    ok_receipt = gate.run_post_upgrade_parity_gate(
        pkg_root,
        package_name=pkg_name,
        subpackages=[f"{pkg_name}.sub"],
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        verify_parity=True,
        expected_version="4.5.6",
        expected_origin_root=pkg_root,
    )
    assert ok_receipt["passed"] is True
    assert ok_receipt["multi_python_parity"]["ok"] is True
    assert ok_receipt["multi_python_parity"]["parity_ok"] is True

    fail_receipt = gate.run_post_upgrade_parity_gate(
        pkg_root,
        package_name=pkg_name,
        subpackages=[f"{pkg_name}.sub"],
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        verify_parity=True,
        expected_version="9.9.9",
    )
    assert fail_receipt["passed"] is False
    assert mpv.VIOLATION_VERSION_MISMATCH in fail_receipt["violation_codes"]
    assert fail_receipt["multi_python_parity"]["ok"] is False
