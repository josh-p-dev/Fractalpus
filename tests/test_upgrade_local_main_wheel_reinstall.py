"""Behavioral tests for Issue #5551: local-main wheel rebuild/reinstall freshness & fail-closed verification."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus import local_self_upgrade
from fractalpus.commands import upgrade_cmd
from fractalpus.upgrade_cells import local_main_sync


def _make_minimal_wheel(dest: Path, *, init_bytes: bytes = b'__version__ = "1.2.3"\n') -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("fractalpus/__init__.py", init_bytes)
    return dest


def _seed_repo_and_cache(
    tmp_path: Path,
    *,
    version: str = "1.2.3",
    commit_sha: str = "a" * 40,
    dirty_receipt: bool = False,
) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / "fractalpus").mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(f'[project]\nname = "fractalpus"\nversion = "{version}"\n', encoding="utf-8")
    (repo / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": version}), encoding="utf-8")
    (repo / "fractalpus" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")

    wheel_name = f"fractalpus-{version}-py3-none-any.whl"
    wheel_path = _make_minimal_wheel(
        repo / ".ops" / "cache" / "wheels" / wheel_name,
        init_bytes=f'__version__ = "{version}"\n'.encode(),
    )
    # Ensure wheel mtime is strictly newer than source files by default.
    future_ns = (repo / "fractalpus" / "__init__.py").stat().st_mtime_ns + 2_000_000_000
    os.utime(wheel_path, ns=(future_ns, future_ns))

    wheel_sha = hashlib.sha256(wheel_path.read_bytes()).hexdigest().lower()
    receipt_path = repo / ".ops" / "rsi" / "host_upgrade_receipts.jsonl"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "ok": True,
        "version": version,
        "merge_commit_sha": commit_sha,
        "dirty_checkout": dirty_receipt,
        "wheel_name": wheel_name,
        "wheel_sha256": wheel_sha,
    }
    receipt_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return repo, wheel_path


def _fake_git_runner(commit_sha: str, *, dirty: bool = False):
    def _runner(_repo: Path, *git_args: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if git_args[:2] == ("rev-parse", "HEAD"):
            return subprocess.CompletedProcess(["git", *git_args], 0, stdout=f"{commit_sha}\n", stderr="")
        if git_args[:2] == ("status", "--porcelain"):
            out = " M fractalpus/local_self_upgrade.py\n" if dirty else ""
            return subprocess.CompletedProcess(["git", *git_args], 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(["git", *git_args], 0, stdout="", stderr="")

    return _runner


def _make_base_args(repo: Path, plugins_dir: Path, *, skip_wheel: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        repo_root=str(repo),
        repo=str(repo),
        plugins_dir=str(plugins_dir),
        dry_run=False,
        json=False,
        force=False,
        force_deps=False,
        skip_wheel=skip_wheel,
        skip_native=True,
        rebuild_native=False,
    )


# ---------------------------------------------------------------------------
# 1. Same-version (pyproject.toml unchanged) / new HEAD commit SHA
# ---------------------------------------------------------------------------


def test_cached_wheel_info_invalidated_on_new_commit_sha_same_version(tmp_path: Path) -> None:
    old_sha = "1" * 40
    new_sha = "2" * 40
    repo, wheel_path = _seed_repo_and_cache(tmp_path, version="1.2.3", commit_sha=old_sha)

    hit = local_self_upgrade._read_cached_wheel_info(
        repo,
        merge_commit_sha=old_sha,
        version="1.2.3",
        dirty=False,
    )
    assert hit is not None
    assert Path(hit["wheel_path"]) == wheel_path

    miss = local_self_upgrade._read_cached_wheel_info(
        repo,
        merge_commit_sha=new_sha,
        version="1.2.3",
        dirty=False,
    )
    assert miss is None


def test_local_main_full_sync_rebuilds_and_reinstalls_all_pythons_on_new_commit_sha_same_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_sha = "a" * 40
    new_sha = "b" * 40
    repo, _ = _seed_repo_and_cache(tmp_path, version="1.2.3", commit_sha=old_sha)
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "fractalpus").mkdir(parents=True, exist_ok=True)
    (plugins_dir / "fractalpus" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "1.2.3"}),
        encoding="utf-8",
    )

    py_a_pkg = tmp_path / "py_a" / "site-packages" / "fractalpus"
    py_b_pkg = tmp_path / "py_b" / "site-packages" / "fractalpus"
    py_a_pkg.mkdir(parents=True, exist_ok=True)
    py_b_pkg.mkdir(parents=True, exist_ok=True)
    (py_a_pkg / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    (py_b_pkg / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    # py_a has an older commit SHA; py_b has no sidecar meta at all.
    (py_a_pkg / local_self_upgrade._WHEEL_INSTALL_META_FILENAME).write_text(
        json.dumps({"commit_sha": old_sha, "version": "1.2.3"}),
        encoding="utf-8",
    )

    py_a = str(tmp_path / "py_a" / "python.exe")
    py_b = str(tmp_path / "py_b" / "python.exe")
    built_calls: list[str] = []
    install_calls: list[tuple[list[str], str | None]] = []

    def _fake_probe_all(*, repo_root: Path, prober: Any = None) -> dict[str, dict[str, Any]]:
        _ = (repo_root, prober)
        return {
            py_a: {
                "ok": True,
                "version": "1.2.3",
                "is_site_packages": True,
                "package_location": str(py_a_pkg / "__init__.py"),
            },
            py_b: {
                "ok": True,
                "version": "1.2.3",
                "is_site_packages": True,
                "package_location": str(py_b_pkg / "__init__.py"),
            },
        }

    def _fake_build_wheel_once(
        repo_root: Path | str,
        wheel_dir: Path | str,
        *,
        python_exe: str | None = None,
        timeout: float = 180.0,
    ) -> dict[str, Any]:
        _ = (repo_root, timeout)
        built_calls.append(str(python_exe or ""))
        whl = _make_minimal_wheel(Path(wheel_dir) / "fractalpus-1.2.3-py3-none-any.whl")
        return {
            "wheel_path": whl,
            "wheel_name": whl.name,
            "wheel_sha256": hashlib.sha256(whl.read_bytes()).hexdigest().lower(),
            "elapsed_s": 0.01,
        }

    def _fake_install_wheel(
        wheel_path: Path | str,
        interpreters: list[str],
        *,
        expected_version: str | None = None,
        expected_commit_sha: str | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        _ = (wheel_path, expected_version, kwargs)
        install_calls.append((list(interpreters), expected_commit_sha))
        # Simulate writing fresh sidecar metadata into both site-packages dirs.
        for pkg_dir in (py_a_pkg, py_b_pkg):
            (pkg_dir / local_self_upgrade._WHEEL_INSTALL_META_FILENAME).write_text(
                json.dumps({"commit_sha": expected_commit_sha, "version": "1.2.3"}),
                encoding="utf-8",
            )
        return [{"interpreter": exe, "ok": True, "version": "1.2.3"} for exe in interpreters]

    monkeypatch.setattr(local_main_sync, "_run_git", _fake_git_runner(new_sha, dirty=False))
    monkeypatch.setattr(local_main_sync, "probe_all_local_pythons", _fake_probe_all)
    monkeypatch.setattr(local_main_sync, "discover_local_python_interpreters", lambda **_kw: [py_a, py_b])
    monkeypatch.setattr(local_main_sync, "build_wheel_once", _fake_build_wheel_once)
    monkeypatch.setattr(local_main_sync, "install_wheel_across_interpreters", _fake_install_wheel)

    args = _make_base_args(repo, plugins_dir)
    result = local_main_sync.run_local_main_with_full_sync(
        args,
        upgrade_runner=lambda _a: 0,
        repo_root=repo,
        plugins_dir=plugins_dir,
        home_dir=tmp_path / "home",
    )

    assert result["ok"] is True
    assert result["rc"] == 0
    assert result["wheel_sync"]["attempted"] is True
    assert set(result["wheel_sync"]["stale_interpreters"]) == {py_a, py_b}
    assert "commit_sha_mismatch" in result["wheel_sync"]["stale_reasons"][py_a]
    assert "commit_sha_mismatch" in result["wheel_sync"]["stale_reasons"][py_b]
    assert len(built_calls) == 1
    assert len(install_calls) == 1
    assert set(install_calls[0][0]) == {py_a, py_b}
    assert install_calls[0][1] == new_sha


# ---------------------------------------------------------------------------
# 2. Dirty checkout on same HEAD SHA
# ---------------------------------------------------------------------------


def test_cached_wheel_info_invalidated_when_dirty_or_source_newer(tmp_path: Path) -> None:
    sha = "c" * 40
    repo, wheel_path = _seed_repo_and_cache(tmp_path, version="1.2.3", commit_sha=sha)

    # Clean & older source -> cache hit.
    assert (
        local_self_upgrade._read_cached_wheel_info(
            repo,
            merge_commit_sha=sha,
            version="1.2.3",
            dirty=False,
        )
        is not None
    )

    # Dirty checkout -> cache miss even on identical HEAD SHA and version.
    assert (
        local_self_upgrade._read_cached_wheel_info(
            repo,
            merge_commit_sha=sha,
            version="1.2.3",
            dirty=True,
        )
        is None
    )

    # Source file newer than cached wheel -> cache miss even when dirty=False.
    src_file = repo / "fractalpus" / "__init__.py"
    newer_ns = wheel_path.stat().st_mtime_ns + 5_000_000_000
    os.utime(src_file, ns=(newer_ns, newer_ns))
    assert (
        local_self_upgrade._read_cached_wheel_info(
            repo,
            merge_commit_sha=sha,
            version="1.2.3",
            dirty=False,
        )
        is None
    )


def test_local_main_full_sync_forces_rebuild_on_dirty_checkout_same_sha(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha = "d" * 40
    repo, _ = _seed_repo_and_cache(tmp_path, version="1.2.3", commit_sha=sha)
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "fractalpus").mkdir(parents=True, exist_ok=True)
    (plugins_dir / "fractalpus" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "1.2.3"}),
        encoding="utf-8",
    )

    py_pkg = tmp_path / "py_a" / "site-packages" / "fractalpus"
    py_pkg.mkdir(parents=True, exist_ok=True)
    (py_pkg / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    (py_pkg / local_self_upgrade._WHEEL_INSTALL_META_FILENAME).write_text(
        json.dumps({"commit_sha": sha, "version": "1.2.3"}),
        encoding="utf-8",
    )
    py_a = str(tmp_path / "py_a" / "python.exe")

    built_calls: list[str] = []
    install_calls: list[list[str]] = []

    def _fake_probe_all(*, repo_root: Path, prober: Any = None) -> dict[str, dict[str, Any]]:
        _ = (repo_root, prober)
        return {
            py_a: {
                "ok": True,
                "version": "1.2.3",
                "is_site_packages": True,
                "package_location": str(py_pkg / "__init__.py"),
            }
        }

    def _fake_build_wheel_once(
        repo_root: Path | str,
        wheel_dir: Path | str,
        *,
        python_exe: str | None = None,
        timeout: float = 180.0,
    ) -> dict[str, Any]:
        _ = (repo_root, timeout)
        built_calls.append(str(python_exe or ""))
        whl = _make_minimal_wheel(Path(wheel_dir) / "fractalpus-1.2.3-py3-none-any.whl")
        return {
            "wheel_path": whl,
            "wheel_name": whl.name,
            "wheel_sha256": hashlib.sha256(whl.read_bytes()).hexdigest().lower(),
            "elapsed_s": 0.01,
        }

    def _fake_install_wheel(
        wheel_path: Path | str,
        interpreters: list[str],
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        _ = (wheel_path, kwargs)
        install_calls.append(list(interpreters))
        return [{"interpreter": exe, "ok": True, "version": "1.2.3"} for exe in interpreters]

    monkeypatch.setattr(local_main_sync, "_run_git", _fake_git_runner(sha, dirty=True))
    monkeypatch.setattr(local_main_sync, "probe_all_local_pythons", _fake_probe_all)
    monkeypatch.setattr(local_main_sync, "discover_local_python_interpreters", lambda **_kw: [py_a])
    monkeypatch.setattr(local_main_sync, "build_wheel_once", _fake_build_wheel_once)
    monkeypatch.setattr(local_main_sync, "install_wheel_across_interpreters", _fake_install_wheel)

    args = _make_base_args(repo, plugins_dir)
    result = local_main_sync.run_local_main_with_full_sync(
        args,
        upgrade_runner=lambda _a: 0,
        repo_root=repo,
        plugins_dir=plugins_dir,
        home_dir=tmp_path / "home",
    )

    assert result["ok"] is True
    assert result["rc"] == 0
    assert result["wheel_sync"]["attempted"] is True
    assert result["wheel_sync"]["stale_reasons"][py_a] == "repo_dirty"
    assert len(built_calls) == 1
    assert install_calls == [[py_a]]


# ---------------------------------------------------------------------------
# 3. Fail-closed post-install verification
# ---------------------------------------------------------------------------


def test_install_wheel_across_interpreters_fails_closed_on_stale_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    whl = _make_minimal_wheel(
        tmp_path / "fractalpus-1.2.3-py3-none-any.whl",
        init_bytes=b'__version__ = "1.2.3"\n# fresh payload\n',
    )
    stale_digest = hashlib.sha256(b'__version__ = "1.2.3"\n# stale payload\n').hexdigest().lower()

    def _fake_subprocess_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "pip" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="Successfully installed fractalpus-1.2.3\n", stderr="")
        probe_payload = {
            "version": "1.2.3",
            "package_location": str(tmp_path / "site-packages" / "fractalpus" / "__init__.py"),
            "package_dir": str(tmp_path / "site-packages" / "fractalpus"),
            "is_site_packages": True,
            "digests": {"__init__.py": stale_digest},
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(probe_payload) + "\n", stderr="")

    monkeypatch.setattr(local_self_upgrade.subprocess, "run", _fake_subprocess_run)

    rows = local_self_upgrade.install_wheel_across_interpreters(
        whl,
        [str(tmp_path / "python.exe")],
        expected_version="1.2.3",
        expected_commit_sha="e" * 40,
    )
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert "digest mismatch" in str(rows[0]["error"]).lower()


def test_install_wheel_across_interpreters_fails_closed_on_non_site_packages_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_bytes = b'__version__ = "1.2.3"\n'
    whl = _make_minimal_wheel(tmp_path / "fractalpus-1.2.3-py3-none-any.whl", init_bytes=init_bytes)
    matching_digest = hashlib.sha256(init_bytes).hexdigest().lower()

    def _fake_subprocess_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "pip" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="Successfully installed fractalpus-1.2.3\n", stderr="")
        probe_payload = {
            "version": "1.2.3",
            "package_location": str(tmp_path / "repo" / "fractalpus" / "__init__.py"),
            "package_dir": str(tmp_path / "repo" / "fractalpus"),
            "is_site_packages": False,
            "digests": {"__init__.py": matching_digest},
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(probe_payload) + "\n", stderr="")

    monkeypatch.setattr(local_self_upgrade.subprocess, "run", _fake_subprocess_run)

    rows = local_self_upgrade.install_wheel_across_interpreters(
        whl,
        [str(tmp_path / "python.exe")],
        expected_version="1.2.3",
        expected_commit_sha="e" * 40,
    )
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert "not from site-packages" in str(rows[0]["error"]).lower()


@pytest.mark.parametrize("failure_mode", ["stale_commit_sha", "non_site_packages"])
def test_local_main_full_sync_fails_closed_on_post_install_probe_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    old_sha = "1" * 40
    new_sha = "2" * 40
    repo, _ = _seed_repo_and_cache(tmp_path, version="1.2.3", commit_sha=old_sha)
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "fractalpus").mkdir(parents=True, exist_ok=True)
    (plugins_dir / "fractalpus" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "1.2.3"}),
        encoding="utf-8",
    )

    py_pkg = tmp_path / "py_a" / "site-packages" / "fractalpus"
    py_pkg.mkdir(parents=True, exist_ok=True)
    (py_pkg / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    (py_pkg / local_self_upgrade._WHEEL_INSTALL_META_FILENAME).write_text(
        json.dumps({"commit_sha": old_sha, "version": "1.2.3"}),
        encoding="utf-8",
    )
    py_a = str(tmp_path / "py_a" / "python.exe")

    def _fake_probe_all(*, repo_root: Path, prober: Any = None) -> dict[str, dict[str, Any]]:
        _ = (repo_root, prober)
        if failure_mode == "non_site_packages":
            return {
                py_a: {
                    "ok": True,
                    "version": "1.2.3",
                    "is_site_packages": False,
                    "package_location": str(repo / "fractalpus" / "__init__.py"),
                }
            }
        # stale_commit_sha: sidecar meta still has old_sha even after install.
        return {
            py_a: {
                "ok": True,
                "version": "1.2.3",
                "is_site_packages": True,
                "package_location": str(py_pkg / "__init__.py"),
            }
        }

    def _fake_build_wheel_once(
        repo_root: Path | str,
        wheel_dir: Path | str,
        *,
        python_exe: str | None = None,
        timeout: float = 180.0,
    ) -> dict[str, Any]:
        _ = (repo_root, python_exe, timeout)
        whl = _make_minimal_wheel(Path(wheel_dir) / "fractalpus-1.2.3-py3-none-any.whl")
        return {
            "wheel_path": whl,
            "wheel_name": whl.name,
            "wheel_sha256": hashlib.sha256(whl.read_bytes()).hexdigest().lower(),
            "elapsed_s": 0.01,
        }

    # Install claims ok=True, but does NOT update sidecar meta / site-packages.
    def _fake_install_wheel(
        wheel_path: Path | str,
        interpreters: list[str],
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        _ = (wheel_path, kwargs)
        return [{"interpreter": exe, "ok": True, "version": "1.2.3"} for exe in interpreters]

    monkeypatch.setattr(local_main_sync, "_run_git", _fake_git_runner(new_sha, dirty=False))
    monkeypatch.setattr(local_main_sync, "probe_all_local_pythons", _fake_probe_all)
    monkeypatch.setattr(local_main_sync, "discover_local_python_interpreters", lambda **_kw: [py_a])
    monkeypatch.setattr(local_main_sync, "build_wheel_once", _fake_build_wheel_once)
    monkeypatch.setattr(local_main_sync, "install_wheel_across_interpreters", _fake_install_wheel)

    args = _make_base_args(repo, plugins_dir)
    result = local_main_sync.run_local_main_with_full_sync(
        args,
        upgrade_runner=lambda _a: 0,
        repo_root=repo,
        plugins_dir=plugins_dir,
        home_dir=tmp_path / "home",
    )

    assert result["ok"] is False
    assert result["rc"] != 0
    assert result["wheel_sync"]["ok"] is False
    assert "post-install verification failed" in result["wheel_sync"]["error"]
    if failure_mode == "non_site_packages":
        assert "not_site_packages" in result["wheel_sync"]["error"]
    else:
        assert "commit_sha_mismatch" in result["wheel_sync"]["error"]


# ---------------------------------------------------------------------------
# 4. Explicit --skip-wheel
# ---------------------------------------------------------------------------


def test_upgrade_cmd_parser_accepts_skip_wheel() -> None:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(subparsers)

    parsed_with = parser.parse_args(["upgrade", "--local-main", "--skip-wheel"])
    assert parsed_with.local_main is True
    assert parsed_with.skip_wheel is True

    parsed_without = parser.parse_args(["upgrade", "--local-main"])
    assert parsed_without.local_main is True
    assert parsed_without.skip_wheel is False


def test_run_local_self_upgrade_cli_forwards_skip_wheel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_run_local_self_upgrade(repo_root: Path | str, **kwargs: Any) -> dict[str, Any]:
        captured["repo_root"] = Path(repo_root)
        captured.update(kwargs)
        return {
            "ok": True,
            "version": "1.2.3",
            "merge_commit_sha": "f" * 40,
            "elapsed_s": 0.01,
            "canary_5of5_ok": True,
            "native_deny_parity_ok": True,
            "rolled_back": False,
        }

    monkeypatch.setattr(local_self_upgrade, "run_local_self_upgrade", _fake_run_local_self_upgrade)

    args = argparse.Namespace(
        repo_root=str(tmp_path),
        repo=None,
        plugins_dir=str(tmp_path / "plugins"),
        skip_wheel=True,
        skip_native=True,
        rebuild_native=False,
        dry_run=False,
        force=False,
        json=True,
    )
    rc = local_self_upgrade.run_local_self_upgrade_cli(args)
    assert rc == 0
    assert captured["skip_wheel"] is True


def test_local_main_full_sync_skip_wheel_skips_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = _seed_repo_and_cache(tmp_path, version="1.2.3", commit_sha="a" * 40)
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "fractalpus").mkdir(parents=True, exist_ok=True)
    (plugins_dir / "fractalpus" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "1.2.3"}),
        encoding="utf-8",
    )

    py_a = str(tmp_path / "py_a" / "python.exe")

    def _fake_probe_all(*, repo_root: Path, prober: Any = None) -> dict[str, dict[str, Any]]:
        _ = (repo_root, prober)
        return {
            py_a: {
                "ok": True,
                "version": "0.0.1",
                "is_site_packages": True,
                "package_location": str(tmp_path / "py_a" / "site-packages" / "fractalpus" / "__init__.py"),
            }
        }

    def _must_not_call(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("wheel build/install must not be invoked when skip_wheel=True")

    monkeypatch.setattr(local_main_sync, "_run_git", _fake_git_runner("b" * 40, dirty=True))
    monkeypatch.setattr(local_main_sync, "probe_all_local_pythons", _fake_probe_all)
    monkeypatch.setattr(local_main_sync, "build_wheel_once", _must_not_call)
    monkeypatch.setattr(local_main_sync, "install_wheel_across_interpreters", _must_not_call)

    args = _make_base_args(repo, plugins_dir, skip_wheel=True)
    result = local_main_sync.run_local_main_with_full_sync(
        args,
        upgrade_runner=lambda _a: 0,
        repo_root=repo,
        plugins_dir=plugins_dir,
        home_dir=tmp_path / "home",
    )

    assert result["ok"] is True
    assert result["rc"] == 0
    assert result["wheel_sync"]["skipped"] == "skip_wheel"
    assert result["wheel_sync"]["ok"] is True
    assert result["wheel_sync"]["attempted"] is False
