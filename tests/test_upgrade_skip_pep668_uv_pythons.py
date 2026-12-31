"""Behavioral tests for Issue #5572: skip PEP 668 EXTERNALLY-MANAGED / uv-managed base Pythons."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus import local_self_upgrade


def _touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_minimal_wheel(dest: Path, *, version: str = "2.0.0") -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("fractalpus/__init__.py", f'__version__ = "{version}"\n')
    return dest


# ---------------------------------------------------------------------------
# 1. _is_externally_managed_base_python() against real temp directory layouts
# ---------------------------------------------------------------------------


def test_is_externally_managed_base_python_windows_lib_marker(tmp_path: Path) -> None:
    exe = _touch(tmp_path / "py311" / "python.exe")
    _touch(tmp_path / "py311" / "Lib" / "EXTERNALLY-MANAGED", "[externally-managed]\n")
    assert local_self_upgrade._is_externally_managed_base_python(exe) is True


def test_is_externally_managed_base_python_posix_lib_python_marker(tmp_path: Path) -> None:
    exe = _touch(tmp_path / "usr" / "bin" / "python3")
    _touch(tmp_path / "usr" / "lib" / "python3.11" / "EXTERNALLY-MANAGED", "[externally-managed]\n")
    assert local_self_upgrade._is_externally_managed_base_python(exe) is True


def test_is_externally_managed_base_python_direct_exe_dir_marker(tmp_path: Path) -> None:
    exe = _touch(tmp_path / "managed_py" / "python.exe")
    _touch(tmp_path / "managed_py" / "EXTERNALLY-MANAGED", "[externally-managed]\n")
    assert local_self_upgrade._is_externally_managed_base_python(exe) is True


def test_is_externally_managed_base_python_uv_python_cache_without_pyvenv(tmp_path: Path) -> None:
    exe = _touch(
        tmp_path / "AppData" / "Roaming" / "uv" / "python" / "cpython-3.11.15-windows-x86_64-none" / "python.exe"
    )
    assert local_self_upgrade._is_externally_managed_base_python(exe) is True


def test_is_externally_managed_base_python_never_skips_real_venv(tmp_path: Path) -> None:
    win_venv_exe = _touch(tmp_path / "uv" / "python" / "myvenv" / "Scripts" / "python.exe")
    _touch(tmp_path / "uv" / "python" / "myvenv" / "pyvenv.cfg", "home = C:\\Python311\n")
    _touch(tmp_path / "uv" / "python" / "myvenv" / "Lib" / "EXTERNALLY-MANAGED", "[externally-managed]\n")
    assert local_self_upgrade._is_externally_managed_base_python(win_venv_exe) is False

    posix_venv_exe = _touch(tmp_path / "venv" / "bin" / "python3")
    _touch(tmp_path / "venv" / "pyvenv.cfg", "home = /usr/bin\n")
    _touch(tmp_path / "venv" / "lib" / "python3.11" / "EXTERNALLY-MANAGED", "[externally-managed]\n")
    assert local_self_upgrade._is_externally_managed_base_python(posix_venv_exe) is False


def test_is_externally_managed_base_python_standard_host_python_returns_false(tmp_path: Path) -> None:
    exe = _touch(tmp_path / "Python311" / "python.exe")
    (tmp_path / "Python311" / "Lib").mkdir(parents=True, exist_ok=True)
    assert local_self_upgrade._is_externally_managed_base_python(exe) is False
    assert local_self_upgrade._is_externally_managed_base_python("python") is False


# ---------------------------------------------------------------------------
# 2. discover_local_python_interpreters() filtering vs explicit preservation
# ---------------------------------------------------------------------------


def test_discover_local_python_interpreters_skips_auto_uv_and_pep668_preserves_explicit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uv_exe = _touch(
        tmp_path / "uv" / "python" / "cpython-3.11.15-windows-x86_64-none" / "python.exe"
    )
    pep668_auto_exe = _touch(tmp_path / "auto_pep668" / "python.exe")
    _touch(tmp_path / "auto_pep668" / "Lib" / "EXTERNALLY-MANAGED", "[externally-managed]\n")

    explicit_pep668_exe = _touch(tmp_path / "explicit_pep668" / "python.exe")
    _touch(tmp_path / "explicit_pep668" / "Lib" / "EXTERNALLY-MANAGED", "[externally-managed]\n")

    std_exe = _touch(tmp_path / "Python312" / "python.exe")

    def _fake_subprocess_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=f"{uv_exe}\n{pep668_auto_exe}\n",
            stderr="",
        )

    monkeypatch.setattr(local_self_upgrade.subprocess, "run", _fake_subprocess_run)
    monkeypatch.setattr(
        local_self_upgrade,
        "_discover_standard_host_pythons",
        lambda: [str(uv_exe), str(std_exe)],
    )
    monkeypatch.setattr(
        local_self_upgrade,
        "_probe_python_interpreter",
        lambda cand, timeout=5.0: str(cand),
    )

    found = local_self_upgrade.discover_local_python_interpreters(
        extra_interpreters=[explicit_pep668_exe],
        probe_where=True,
    )
    found_canons = {os.path.normcase(os.path.realpath(p)) for p in found}

    assert os.path.normcase(os.path.realpath(sys.executable)) in found_canons
    assert os.path.normcase(os.path.realpath(str(explicit_pep668_exe))) in found_canons
    assert os.path.normcase(os.path.realpath(str(std_exe))) in found_canons
    assert os.path.normcase(os.path.realpath(str(uv_exe))) not in found_canons
    assert os.path.normcase(os.path.realpath(str(pep668_auto_exe))) not in found_canons


# ---------------------------------------------------------------------------
# 3. run_local_self_upgrade() wheel install PEP 668 resilience & rollback
# ---------------------------------------------------------------------------


def _seed_upgrade_env(
    tmp_path: Path,
    *,
    old_version: str = "1.0.0",
    new_version: str = "2.0.0",
    commit_sha: str = "a" * 40,
) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / "fractalpus").mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{new_version}"\n',
        encoding="utf-8",
    )
    (repo / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": new_version}),
        encoding="utf-8",
    )
    (repo / "hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"command": "python hooks/noop.py"}]}}),
        encoding="utf-8",
    )
    (repo / "fractalpus" / "__init__.py").write_text(
        f'__version__ = "{new_version}"\n',
        encoding="utf-8",
    )

    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    live_plugin.mkdir(parents=True, exist_ok=True)
    (live_plugin / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": old_version}),
        encoding="utf-8",
    )
    return repo, plugins_dir


def _patch_upgrade_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    repo: Path,
    new_version: str,
    commit_sha: str,
    interpreters: list[str],
    install_results: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr(
        local_self_upgrade,
        "verify_local_main",
        lambda _root, require_main=True: {
            "repo_root": str(repo),
            "branch": "main",
            "merge_commit_sha": commit_sha,
            "short_sha": commit_sha[:8],
            "version": new_version,
            "dirty": False,
        },
    )
    monkeypatch.setattr(
        local_self_upgrade,
        "discover_local_python_interpreters",
        lambda **_kw: list(interpreters),
    )
    monkeypatch.setattr(
        local_self_upgrade,
        "_verify_plugin_slot",
        lambda *_a, **_kw: {
            "ok": True,
            "violations": [],
            "canary_5of5_ok": True,
            "native_deny_parity_ok": True,
            "stripped_path_canary_ok": True,
        },
    )
    monkeypatch.setattr(
        local_self_upgrade,
        "recycle_stale_mcp_processes",
        lambda *_a, **_kw: {"recycled_pids": [], "errors": []},
    )

    def _fake_build_wheel_once(
        _repo_root: Path | str,
        wheel_dir: Path | str,
        *,
        python_exe: str | None = None,
        timeout: float = 180.0,
    ) -> dict[str, Any]:
        _ = (python_exe, timeout)
        whl = _make_minimal_wheel(Path(wheel_dir) / f"fractalpus-{new_version}-py3-none-any.whl", version=new_version)
        return {
            "wheel_path": whl,
            "wheel_name": whl.name,
            "wheel_sha256": hashlib.sha256(whl.read_bytes()).hexdigest().lower(),
            "elapsed_s": 0.01,
        }

    monkeypatch.setattr(local_self_upgrade, "build_wheel_once", _fake_build_wheel_once)
    monkeypatch.setattr(
        local_self_upgrade,
        "install_wheel_across_interpreters",
        lambda *_a, **_kw: list(install_results),
    )


def test_run_local_self_upgrade_skips_auxiliary_pep668_and_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, plugins_dir = _seed_upgrade_env(tmp_path, old_version="1.0.0", new_version="2.0.0")
    aux_exe = str(_touch(tmp_path / "aux_uv" / "python.exe"))
    pep668_err = "error: externally-managed-environment\nThis environment is externally managed"

    _patch_upgrade_harness(
        monkeypatch,
        repo=repo,
        new_version="2.0.0",
        commit_sha="b" * 40,
        interpreters=[sys.executable, aux_exe],
        install_results=[
            {"interpreter": sys.executable, "ok": True, "version": "2.0.0", "is_site_packages": True},
            {
                "interpreter": aux_exe,
                "ok": False,
                "pep668_externally_managed": True,
                "error": pep668_err,
            },
        ],
    )

    receipt = local_self_upgrade.run_local_self_upgrade(
        repo,
        plugins_dir=plugins_dir,
        skip_native=True,
    )

    assert receipt["ok"] is True
    assert receipt["rolled_back"] is False
    live_meta = json.loads((plugins_dir / "fractalpus" / "plugin.json").read_text(encoding="utf-8"))
    assert live_meta["version"] == "2.0.0"
    assert len(receipt["interpreters_skipped"]) == 1
    assert receipt["interpreters_skipped"][0]["interpreter"] == aux_exe
    assert receipt["interpreters_skipped"][0]["reason"] == "externally_managed_pep668"
    assert len(receipt["interpreters_verified"]) == 1
    assert receipt["interpreters_verified"][0]["interpreter"] == sys.executable


def test_run_local_self_upgrade_rolls_back_when_sys_executable_hits_pep668(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, plugins_dir = _seed_upgrade_env(tmp_path, old_version="1.0.0", new_version="2.0.0")
    aux_exe = str(_touch(tmp_path / "aux_std" / "python.exe"))

    _patch_upgrade_harness(
        monkeypatch,
        repo=repo,
        new_version="2.0.0",
        commit_sha="c" * 40,
        interpreters=[sys.executable, aux_exe],
        install_results=[
            {
                "interpreter": sys.executable,
                "ok": False,
                "pep668_externally_managed": True,
                "error": "error: externally-managed-environment",
            },
            {"interpreter": aux_exe, "ok": True, "version": "2.0.0", "is_site_packages": True},
        ],
    )

    receipt = local_self_upgrade.run_local_self_upgrade(
        repo,
        plugins_dir=plugins_dir,
        skip_native=True,
    )

    assert receipt["ok"] is False
    assert receipt["rolled_back"] is True
    live_meta = json.loads((plugins_dir / "fractalpus" / "plugin.json").read_text(encoding="utf-8"))
    assert live_meta["version"] == "1.0.0"


def test_run_local_self_upgrade_rolls_back_on_auxiliary_non_pep668_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, plugins_dir = _seed_upgrade_env(tmp_path, old_version="1.0.0", new_version="2.0.0")
    aux_exe = str(_touch(tmp_path / "aux_broken" / "python.exe"))

    _patch_upgrade_harness(
        monkeypatch,
        repo=repo,
        new_version="2.0.0",
        commit_sha="d" * 40,
        interpreters=[sys.executable, aux_exe],
        install_results=[
            {"interpreter": sys.executable, "ok": True, "version": "2.0.0", "is_site_packages": True},
            {
                "interpreter": aux_exe,
                "ok": False,
                "error": "PermissionError: [WinError 5] Access is denied",
            },
        ],
    )

    receipt = local_self_upgrade.run_local_self_upgrade(
        repo,
        plugins_dir=plugins_dir,
        skip_native=True,
    )

    assert receipt["ok"] is False
    assert receipt["rolled_back"] is True
    assert receipt["interpreters_skipped"] == []
    live_meta = json.loads((plugins_dir / "fractalpus" / "plugin.json").read_text(encoding="utf-8"))
    assert live_meta["version"] == "1.0.0"
