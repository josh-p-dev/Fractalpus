"""Behavioral tests for Windows WinError 32 wheel_sync cleanup & release_train post-cut verification."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus.release_train.policy import ReleaseTrainPolicy
from fractalpus.release_train.runner import run_release
from fractalpus.upgrade_cells import local_main_sync
from fractalpus.upgrade_cells.local_main_sync import (
    resilient_rmtree,
    resilient_temp_dir,
    run_local_main_with_full_sync,
)


def _make_winerror32(message: str = "The process cannot access the file") -> OSError:
    exc = OSError(13, message)
    exc.winerror = 32  # type: ignore[attr-defined]
    return exc


def _init_minimal_upgrade_repo(tmp_path: Path, version: str = "1.2.3") -> tuple[Path, Path, Path]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    (repo_root / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    plugin_dir = repo_root / ".claude-plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}),
        encoding="utf-8",
    )
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    plugins_dir = home_dir / ".gemini" / "config" / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    return repo_root, home_dir, plugins_dir


def _build_minimal_wheel(dist_dir: Path, pkg_name: str = "demo_pkg", version: str = "0.1.0") -> tuple[Path, Path]:
    dist_dir.mkdir(parents=True, exist_ok=True)
    wheel_name = f"{pkg_name}-{version}-py3-none-any.whl"
    wheel_path = dist_dir / wheel_name
    dist_info = f"{pkg_name}-{version}.dist-info"

    init_bytes = f'__version__ = "{version}"\n'.encode()
    metadata_bytes = (
        f"Metadata-Version: 2.1\n"
        f"Name: {pkg_name}\n"
        f"Version: {version}\n"
    ).encode()
    wheel_meta_bytes = (
        b"Wheel-Version: 1.0\n"
        b"Generator: test\n"
        b"Root-Is-Purelib: true\n"
        b"Tag: py3-none-any\n"
    )
    record_bytes = (
        f"{pkg_name}/__init__.py,,\n"
        f"{dist_info}/METADATA,,\n"
        f"{dist_info}/WHEEL,,\n"
        f"{dist_info}/RECORD,,\n"
    ).encode()

    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{pkg_name}/__init__.py", init_bytes)
        zf.writestr(f"{dist_info}/METADATA", metadata_bytes)
        zf.writestr(f"{dist_info}/WHEEL", wheel_meta_bytes)
        zf.writestr(f"{dist_info}/RECORD", record_bytes)

    digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest().lower()
    sums_path = dist_dir / "SHA256SUMS"
    sums_path.write_text(f"{digest}  {wheel_name}\n", encoding="utf-8")
    return wheel_path, sums_path


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=True,
    )


def test_resilient_rmtree_transient_winerror32_backoff_and_deletion(tmp_path: Path) -> None:
    target_dir = tmp_path / "locked_temp"
    nested = target_dir / "sub"
    nested.mkdir(parents=True)
    (nested / "artifact.whl").write_bytes(b"wheel-bytes")

    attempts = 0
    sleeps: list[float] = []
    real_rmtree = shutil.rmtree

    def flaky_rmtree(path: Path | str, **_kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise _make_winerror32(f"locked on attempt {attempts}")
        real_rmtree(path)

    res = resilient_rmtree(
        target_dir,
        max_attempts=5,
        base_delay_s=0.05,
        sleep_fn=sleeps.append,
        rmtree_fn=flaky_rmtree,
    )

    assert res["ok"] is True
    assert res["attempts"] == 3
    assert res["warning"] is None
    assert sleeps == [pytest.approx(0.05), pytest.approx(0.10)]
    assert not target_dir.exists()


def test_wheel_sync_transient_winerror32_retry_succeeds_without_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, home_dir, plugins_dir = _init_minimal_upgrade_repo(tmp_path, version="1.2.3")
    real_rmtree = shutil.rmtree
    real_resilient_temp_dir = resilient_temp_dir

    created_dirs: list[str] = []
    sleeps: list[float] = []
    rmtree_attempts = 0

    def flaky_rmtree(path: Path | str, **_kwargs: Any) -> None:
        nonlocal rmtree_attempts
        rmtree_attempts += 1
        if rmtree_attempts <= 2:
            raise _make_winerror32(f"sharing violation #{rmtree_attempts}")
        real_rmtree(path)

    @contextlib.contextmanager
    def patched_resilient_temp_dir(**kwargs: Any) -> Any:
        kwargs["base_delay_s"] = 0.01
        kwargs["sleep_fn"] = sleeps.append
        kwargs["rmtree_fn"] = flaky_rmtree
        with real_resilient_temp_dir(**kwargs) as d:
            created_dirs.append(d)
            yield d

    probe_calls = 0

    def fake_probe(*, repo_root: Path | str, prober: Any = None) -> dict[str, dict[str, Any]]:
        nonlocal probe_calls
        probe_calls += 1
        if probe_calls == 1:
            return {sys.executable: {"ok": True, "version": "1.0.0"}}
        return {sys.executable: {"ok": True, "version": "1.2.3"}}

    def fake_build_wheel(root: Path | str, wheel_dir: Path | str, python_exe: str | None = None) -> dict[str, Any]:
        whl = Path(wheel_dir) / "fractalpus-1.2.3-py3-none-any.whl"
        whl.write_bytes(b"fake-wheel-data")
        return {"wheel_path": str(whl), "version": "1.2.3"}

    monkeypatch.setattr(local_main_sync, "resilient_temp_dir", patched_resilient_temp_dir)
    monkeypatch.setattr(local_main_sync, "probe_all_local_pythons", fake_probe)
    monkeypatch.setattr(local_main_sync, "_read_cached_wheel_info", lambda *a, **kw: None)
    monkeypatch.setattr(
        local_main_sync,
        "discover_local_python_interpreters",
        lambda *, repo_root: [sys.executable],
    )
    monkeypatch.setattr(local_main_sync, "build_wheel_once", fake_build_wheel)
    monkeypatch.setattr(
        local_main_sync,
        "install_wheel_across_interpreters",
        lambda wheel_path, interpreters, expected_version=None: [
            {"python": interp, "ok": True, "version": "1.2.3"} for interp in interpreters
        ],
    )

    args = argparse.Namespace(
        repo=str(repo_root),
        plugins_dir=str(plugins_dir),
        dry_run=False,
        json=False,
        skip_native=True,
    )
    try:
        result = run_local_main_with_full_sync(
            args,
            repo_root=repo_root,
            home_dir=home_dir,
            plugins_dir=plugins_dir,
            upgrade_runner=lambda _a: 0,
        )
    finally:
        for d in created_dirs:
            if Path(d).exists():
                real_rmtree(d, ignore_errors=True)

    assert rmtree_attempts == 3
    assert sleeps == [pytest.approx(0.01), pytest.approx(0.02)]
    assert len(created_dirs) == 1
    assert not Path(created_dirs[0]).exists()
    assert result["wheel_sync"]["attempted"] is True
    assert result["wheel_sync"]["ok"] is True
    assert "cleanup_warning" not in result["wheel_sync"]
    assert result["ok"] is True
    assert result["rc"] == 0


def test_wheel_sync_persistent_winerror32_exhaustion_degrades_gracefully(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, home_dir, plugins_dir = _init_minimal_upgrade_repo(tmp_path, version="1.2.3")
    real_rmtree = shutil.rmtree
    real_resilient_temp_dir = resilient_temp_dir

    created_dirs: list[str] = []
    sleeps: list[float] = []
    rmtree_attempts = 0
    max_attempts = 3

    def always_locked_rmtree(path: Path | str, **_kwargs: Any) -> None:
        nonlocal rmtree_attempts
        rmtree_attempts += 1
        raise _make_winerror32(f"persistent lock #{rmtree_attempts}")

    @contextlib.contextmanager
    def patched_resilient_temp_dir(**kwargs: Any) -> Any:
        kwargs["max_attempts"] = max_attempts
        kwargs["base_delay_s"] = 0.01
        kwargs["sleep_fn"] = sleeps.append
        kwargs["rmtree_fn"] = always_locked_rmtree
        with real_resilient_temp_dir(**kwargs) as d:
            created_dirs.append(d)
            yield d

    probe_calls = 0

    def fake_probe(*, repo_root: Path | str, prober: Any = None) -> dict[str, dict[str, Any]]:
        nonlocal probe_calls
        probe_calls += 1
        if probe_calls == 1:
            return {sys.executable: {"ok": True, "version": "1.0.0"}}
        return {sys.executable: {"ok": True, "version": "1.2.3"}}

    def fake_build_wheel(root: Path | str, wheel_dir: Path | str, python_exe: str | None = None) -> dict[str, Any]:
        whl = Path(wheel_dir) / "fractalpus-1.2.3-py3-none-any.whl"
        whl.write_bytes(b"fake-wheel-data")
        return {"wheel_path": str(whl), "version": "1.2.3"}

    monkeypatch.setattr(local_main_sync, "resilient_temp_dir", patched_resilient_temp_dir)
    monkeypatch.setattr(local_main_sync, "probe_all_local_pythons", fake_probe)
    monkeypatch.setattr(local_main_sync, "_read_cached_wheel_info", lambda *a, **kw: None)
    monkeypatch.setattr(
        local_main_sync,
        "discover_local_python_interpreters",
        lambda *, repo_root: [sys.executable],
    )
    monkeypatch.setattr(local_main_sync, "build_wheel_once", fake_build_wheel)
    monkeypatch.setattr(
        local_main_sync,
        "install_wheel_across_interpreters",
        lambda wheel_path, interpreters, expected_version=None: [
            {"python": interp, "ok": True, "version": "1.2.3"} for interp in interpreters
        ],
    )

    args = argparse.Namespace(
        repo=str(repo_root),
        plugins_dir=str(plugins_dir),
        dry_run=False,
        json=False,
        skip_native=True,
    )
    try:
        result = run_local_main_with_full_sync(
            args,
            repo_root=repo_root,
            home_dir=home_dir,
            plugins_dir=plugins_dir,
            upgrade_runner=lambda _a: 0,
        )

        assert rmtree_attempts == max_attempts
        assert sleeps == [pytest.approx(0.01), pytest.approx(0.02)]
        assert len(created_dirs) == 1
        assert result["ok"] is True
        assert result["rc"] == 0
        assert result["wheel_sync"]["ok"] is True

        warning = result["wheel_sync"].get("cleanup_warning")
        assert isinstance(warning, dict)
        assert warning["path"] == created_dirs[0]
        assert warning["attempts"] == max_attempts
        assert warning["winerror"] == 32
        assert isinstance(warning["error"], str) and warning["error"]
    finally:
        for d in created_dirs:
            if Path(d).exists():
                real_rmtree(d, ignore_errors=True)


def test_run_release_post_cut_verification_dry_run_local_wheel(tmp_path: Path) -> None:
    repo_root = tmp_path / "git_repo"
    repo_root.mkdir(parents=True)

    _run_git(repo_root, "init", "-b", "main")
    _run_git(repo_root, "config", "user.name", "Test Bot")
    _run_git(repo_root, "config", "user.email", "test@example.com")

    (repo_root / "README.md").write_text("# Demo\n", encoding="utf-8")
    _run_git(repo_root, "add", "README.md")
    _run_git(repo_root, "commit", "-m", "chore: initial commit")
    _run_git(repo_root, "tag", "-a", "v0.1.0", "-m", "Release v0.1.0")

    (repo_root / "feature.txt").write_text("new feature\n", encoding="utf-8")
    _run_git(repo_root, "add", "feature.txt")
    _run_git(repo_root, "commit", "-m", "feat: add demo feature")

    whl_path, sums_path = _build_minimal_wheel(tmp_path / "dist", pkg_name="demo_pkg", version="0.1.0")

    policy = ReleaseTrainPolicy(
        enabled=True,
        branch="main",
        remote="",
        min_commits=1,
        cooldown_seconds=0,
        require_ci_green=False,
    )

    result = run_release(
        repo_root,
        execute=False,
        policy=policy,
        run_parity=False,
        post_cut_wheel_path=whl_path,
        post_cut_checksum_file=sums_path,
        post_cut_no_deps=True,
        post_cut_canary_cmd=(
            "python",
            "-c",
            "import demo_pkg, json; print(json.dumps({'ok': True, 'ver': demo_pkg.__version__}))",
        ),
    )

    assert result["dry_run"] is True
    assert result["tag_created"] is False

    tags_proc = _run_git(repo_root, "tag", "-l")
    assert tags_proc.stdout.strip().splitlines() == ["v0.1.0"]

    pcv = result.get("post_cut_verification")
    assert isinstance(pcv, dict)
    assert pcv["ok"] is True
    assert pcv["mode"] == "local_wheel"

    receipt = pcv["receipt"]
    assert isinstance(receipt, dict)
    assert receipt["checksum_verified"] is True
    assert receipt["venv_install_ok"] is True
    assert receipt["canary_ok"] is True
    assert receipt["overall_ok"] is True

    receipt_path = Path(pcv["receipt_path"])
    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["ok"] is True
    assert persisted["mode"] == "local_wheel"
    assert persisted["receipt"] == receipt
