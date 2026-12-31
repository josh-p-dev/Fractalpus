"""Regression tests for P0 RSI #5715: host bin isolation, hook-helper audit, and upgrade timeout retry."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import local_self_upgrade
from fractalpus.native_cutover.installer import NativeBinaryInstaller
from fractalpus.native_cutover.manifest import (
    BLOOD_TOOLCHAIN_VERSION,
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    UNIFIED_MANIFEST_FILENAME,
    NativeReleaseManifest,
    PlatformBinaryEntry,
    asset_name_for,
    installed_binary_name,
    write_sha256sums,
)


def _snapshot_dir(path: Path) -> dict[str, tuple[int, str]]:
    if not path.exists():
        return {}
    snap: dict[str, tuple[int, str]] = {}
    for item in sorted(path.rglob("*")):
        if item.is_file():
            rel = item.relative_to(path).as_posix()
            data = item.read_bytes()
            snap[rel] = (len(data), hashlib.sha256(data).hexdigest())
    return snap


def _load_borax_stub_audit() -> Any:
    repo_root = Path(__file__).resolve().parents[1]
    script_path = repo_root / "scripts" / "borax_stub_audit.py"
    mod_name = "borax_stub_audit_test_mod"
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return mod


def test_installer_mirror_slots_isolated_from_host_native_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_host_bin = Path.home() / ".config" / "fractalpus" / "bin"
    before = _snapshot_dir(real_host_bin)

    fake_home = tmp_path / "isolated_home"
    fake_xdg = fake_home / ".config"
    fake_bin_dir = fake_xdg / "fractalpus" / "bin"
    fake_bin_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_xdg))
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(fake_bin_dir))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    platform_name = "windows-x86_64"
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    payload = b"MZ" + b"p0-isolation-binary"
    digest = hashlib.sha256(payload).hexdigest()
    asset = asset_name_for(UNIFIED_BINARY_TARGET, platform_name)
    installed = installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)
    (dist_dir / asset).write_bytes(payload)
    entry = PlatformBinaryEntry(
        target=UNIFIED_BINARY_TARGET,
        platform=platform_name,
        asset_name=asset,
        installed_name=installed,
        sha256=digest,
        size_bytes=len(payload),
        blood_version=BLOOD_TOOLCHAIN_VERSION,
        abi_format="PE",
    )
    manifest = NativeReleaseManifest(
        schema_version="1.0",
        version="9.9.9",
        blood_toolchain_version=BLOOD_TOOLCHAIN_VERSION,
        generated_utc="2026-12-31T00:00:00Z",
        commit_sha="0" * 40,
        entries=(entry,),
    )
    manifest.write_json(dist_dir / UNIFIED_MANIFEST_FILENAME)
    write_sha256sums([entry], dist_dir / SHA256SUMS_FILENAME, include_dual_entries=True)
    write_sha256sums([entry], dist_dir / MAIN_RELEASE_SHA256SUMS_FILENAME, include_dual_entries=True)

    ops_native = tmp_path / "repo" / ".ops" / "native"
    ops_native.mkdir(parents=True, exist_ok=True)
    installer = NativeBinaryInstaller(install_root=tmp_path / "bin_root")
    res = installer.install_from_dist(
        dist_dir,
        "9.9.9",
        platform_name=platform_name,
        targets=(UNIFIED_BINARY_TARGET,),
        smoke_test=False,
        check_abi=False,
        mirror_slots=True,
        extra_mirror_slots=[ops_native],
    )
    assert res.ok is True
    assert res.verified is True

    after = _snapshot_dir(real_host_bin)
    assert after == before


def test_borax_stub_audit_recognizes_explicit_hook_helpers(tmp_path: Path) -> None:
    audit = _load_borax_stub_audit()
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir(parents=True)
    (tmp_path / "hooks.json").write_text("{}", encoding="utf-8")

    (hooks_dir / "comment_helper.py").write_text(
        "#!/usr/bin/env python3\n# fractalpus: hook-helper\n",
        encoding="utf-8",
    )
    (hooks_dir / "assign_helper.py").write_text(
        "FRACTALPUS_HOOK_HELPER = True\n",
        encoding="utf-8",
    )
    (hooks_dir / "ann_assign_helper.py").write_text(
        "FRACTALPUS_HOOK_HELPER: bool = True\n",
        encoding="utf-8",
    )
    (hooks_dir / "unmarked_hook.py").write_text(
        "def run() -> None:\n    pass\n",
        encoding="utf-8",
    )

    alarms = audit._check_unregistered_hooks(tmp_path)
    flagged = {alarm.symbol for alarm in alarms}
    assert flagged == {"unmarked_hook"}

    repo_root = Path(__file__).resolve().parents[1]
    repo_alarms = audit._check_unregistered_hooks(repo_root)
    repo_flagged = {alarm.path for alarm in repo_alarms}
    assert "hooks/channel_lint.py" not in repo_flagged


def test_default_wheel_install_timeout_platform_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_WHEEL_INSTALL_TIMEOUT_SECONDS", raising=False)

    monkeypatch.setattr(local_self_upgrade.os, "name", "nt")
    assert local_self_upgrade._default_wheel_install_timeout() == 300.0

    monkeypatch.setattr(local_self_upgrade.os, "name", "posix")
    assert local_self_upgrade._default_wheel_install_timeout() == 120.0

    monkeypatch.setenv("FRACTALPUS_WHEEL_INSTALL_TIMEOUT_SECONDS", "450.5")
    assert local_self_upgrade._default_wheel_install_timeout() == 450.5

    monkeypatch.setenv("FRACTALPUS_WHEEL_INSTALL_TIMEOUT_SECONDS", "-10")
    assert local_self_upgrade._default_wheel_install_timeout() == 120.0

    monkeypatch.setenv("FRACTALPUS_WHEEL_INSTALL_TIMEOUT_SECONDS", "invalid")
    assert local_self_upgrade._default_wheel_install_timeout() == 120.0


def test_install_wheel_across_interpreters_retries_timeout_sequentially(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_whl = tmp_path / "fractalpus-1.0.0-py3-none-any.whl"
    fake_whl.write_bytes(b"fake-wheel-bytes")

    monkeypatch.setattr(local_self_upgrade, "_extract_wheel_verification_digests", lambda _whl: {})

    calls: dict[str, int] = {}

    def _fake_install_single(
        exe: str,
        wheel_path: Path,
        tmp_cwd: str,
        clean_env: dict[str, str],
        expected_version: str,
        timeout: float,
        **kwargs: Any,
    ) -> dict[str, Any]:
        calls[exe] = calls.get(exe, 0) + 1
        if exe == "python-slow" and calls[exe] == 1:
            return {
                "interpreter": exe,
                "ok": False,
                "error": "TimeoutExpired: Command timed out after 300 seconds",
                "timeout_used": timeout,
            }
        return {
            "interpreter": exe,
            "ok": True,
            "error": None,
            "timeout_used": timeout,
        }

    monkeypatch.setattr(local_self_upgrade, "_install_single_wheel_and_verify", _fake_install_single)
    monkeypatch.setenv("FRACTALPUS_WHEEL_INSTALL_TIMEOUT_SECONDS", "275")

    results = local_self_upgrade.install_wheel_across_interpreters(
        fake_whl,
        ["python-fast", "python-slow"],
    )
    assert len(results) == 2
    assert calls == {"python-fast": 1, "python-slow": 2}

    by_exe = {row["interpreter"]: row for row in results}
    assert by_exe["python-fast"]["ok"] is True
    assert by_exe["python-fast"]["timeout_used"] == 275.0
    assert "retried_sequential_after_timeout" not in by_exe["python-fast"]

    assert by_exe["python-slow"]["ok"] is True
    assert by_exe["python-slow"]["timeout_used"] == 275.0
    assert by_exe["python-slow"]["retried_sequential_after_timeout"] is True
    assert "TimeoutExpired" in by_exe["python-slow"]["initial_timeout_error"]
