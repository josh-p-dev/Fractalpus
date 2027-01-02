"""Behavioral tests for SING-36C (#9937) doctor sub-2s disk caching.

Tests real disk-cache hit/miss behavior, instant invalidation on file/ref/binary
mutation, ``single_check`` bypass, and warm latency across:
- ``env.powershell_profile``
- ``worktree.stale_merged``
- ``parity.split_brain`` (binary SHA-256 and Python version probe caches)
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus.doctor_cells import native_blood, shell_profile, worktrees_shifts


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def _create_fake_powershell_shim(bin_dir: Path, profile_path: Path, counter_file: Path) -> Path:
    """Create a real executable shim named ``powershell(.cmd|)`` that logs invocations."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        shim = bin_dir / "powershell.cmd"
        shim.write_text(
            "@echo off\r\n"
            f'echo ok >>"{counter_file}"\r\n'
            'if "%~4"=="$PROFILE" (\r\n'
            f"    echo {profile_path}\r\n"
            ") else (\r\n"
            "    echo 1\r\n"
            ")\r\n",
            encoding="utf-8",
        )
        return shim
    shim = bin_dir / "powershell"
    shim.write_text(
        "#!/bin/sh\n"
        f"echo 1 >> '{counter_file}'\n"
        "case \"$*\" in\n"
        f"  *'$PROFILE'*) echo '{profile_path}' ;;\n"
        "  *) echo 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


@pytest.mark.skipif(sys.platform != "win32", reason="env.powershell_profile check is Windows-only")
def test_powershell_profile_disk_cache_hit_invalidation_and_single_check_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    bin_dir = tmp_path / "bin"
    profile_path = tmp_path / "Microsoft.PowerShell_profile.ps1"
    counter_file = tmp_path / "calls.log"
    profile_path.write_text("# initial profile\n", encoding="utf-8")

    shim = _create_fake_powershell_shim(bin_dir, profile_path, counter_file)
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(cache_dir))
    monkeypatch.setattr(shutil, "which", lambda name: str(shim) if "powershell" in name.lower() else None)

    fast_ctx = {"fast_default_run": True, "single_check": False}
    single_ctx = {"fast_default_run": True, "single_check": True}

    # 1. Cold run: miss, executes 3 subprocesses.
    res1 = shell_profile._check_env_powershell_profile(tmp_path, fast_ctx)
    assert res1["id"] == "env.powershell_profile"
    assert res1["evidence"]["cache_hit"] is False
    cold_calls = len(counter_file.read_text(encoding="utf-8").splitlines())
    assert cold_calls == 3

    # 2. Warm run: hit, zero subprocesses, fast latency.
    t0 = time.perf_counter()
    res2 = shell_profile._check_env_powershell_profile(tmp_path, fast_ctx)
    warm_ms = (time.perf_counter() - t0) * 1000.0
    assert res2["evidence"]["cache_hit"] is True
    assert warm_ms < 250.0
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == cold_calls

    # 3. single_check bypass: always executes live subprocesses.
    res_single = shell_profile._check_env_powershell_profile(tmp_path, single_ctx)
    assert res_single["evidence"]["cache_hit"] is False
    after_single_calls = len(counter_file.read_text(encoding="utf-8").splitlines())
    assert after_single_calls == cold_calls + 3

    # 4. Profile mutation (size + mtime change): instant cache invalidation.
    profile_path.write_text("# modified profile with extra bytes\nWrite-Host 'hi'\n", encoding="utf-8")
    res_mut = shell_profile._check_env_powershell_profile(tmp_path, fast_ctx)
    assert res_mut["evidence"]["cache_hit"] is False
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == after_single_calls + 3

    # 5. Profile deletion: instant cache invalidation.
    profile_path.unlink()
    res_del = shell_profile._check_env_powershell_profile(tmp_path, fast_ctx)
    assert res_del["evidence"]["cache_hit"] is False
    assert len(counter_file.read_text(encoding="utf-8").splitlines()) == after_single_calls + 6


def test_worktree_stale_merged_disk_cache_invalidation_and_single_check_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    repo = tmp_path / "repo"
    wt_extra = tmp_path / "repo-wt-1"
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(cache_dir))

    _init_git_repo(repo)
    fast_ctx = {"apply_fix": False, "fast_default_run": True, "single_check": False}
    single_ctx = {"apply_fix": False, "fast_default_run": True, "single_check": True}

    # 1. Cold run: miss.
    res1 = worktrees_shifts._check_worktree_stale_merged(repo, fast_ctx)
    assert res1["status"] == "ok"
    assert res1["evidence"]["linked_worktrees"] == 0
    assert res1["evidence"]["cache_hit"] is False

    # 2. Warm run: hit, fast latency.
    t0 = time.perf_counter()
    res2 = worktrees_shifts._check_worktree_stale_merged(repo, fast_ctx)
    warm_ms = (time.perf_counter() - t0) * 1000.0
    assert res2["evidence"]["linked_worktrees"] == 0
    assert res2["evidence"]["cache_hit"] is True
    assert warm_ms < 100.0

    # 3. single_check bypass: always misses cache.
    res_single = worktrees_shifts._check_worktree_stale_merged(repo, single_ctx)
    assert res_single["evidence"]["cache_hit"] is False
    assert res_single["evidence"]["linked_worktrees"] == 0

    # 4. Adding a linked worktree invalidates cache immediately and updates count.
    subprocess.run(
        ["git", "worktree", "add", "-b", "feat/cache-test", str(wt_extra)],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    res_wt = worktrees_shifts._check_worktree_stale_merged(repo, fast_ctx)
    assert res_wt["evidence"]["cache_hit"] is False
    assert res_wt["evidence"]["linked_worktrees"] == 1

    # 5. Subsequent warm run hits cache with count=1.
    res_wt_warm = worktrees_shifts._check_worktree_stale_merged(repo, fast_ctx)
    assert res_wt_warm["evidence"]["cache_hit"] is True
    assert res_wt_warm["evidence"]["linked_worktrees"] == 1

    # 6. Branch ref mutation invalidates cache immediately.
    subprocess.run(["git", "branch", "feat/other-ref"], cwd=str(repo), check=True, capture_output=True)
    res_ref = worktrees_shifts._check_worktree_stale_merged(repo, fast_ctx)
    assert res_ref["evidence"]["cache_hit"] is False
    assert res_ref["evidence"]["linked_worktrees"] == 1

    # Clean up linked worktree cleanly via git.
    subprocess.run(["git", "worktree", "remove", str(wt_extra)], cwd=str(repo), check=True, capture_output=True)


def test_native_binary_sha256_cache_fail_closed_and_single_check_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    ops_native = tmp_path / ".ops" / "native"
    ops_native.mkdir(parents=True)
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    bin_path = ops_native / bin_name
    payload_v1 = b"fractalpus-native-binary-v1"
    bin_path.write_bytes(payload_v1)
    digest_v1 = _sha256(payload_v1)
    (ops_native / "fractalpus-native-SHA256SUMS.txt").write_text(
        f"{digest_v1}  {bin_name}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(cache_dir))

    # 1. Cold fast_mode audit verifies and populates SHA-256 disk cache.
    audit1 = native_blood.audit_split_brain_parity(
        tmp_path,
        python_versions=[{"interpreter": "python", "version": "1.0.0", "ok": True}],
        plugin_version="1.0.0",
        native_binary=bin_path,
        mcp_status={"tool_count": 25},
        fast_mode=True,
    )
    assert audit1["native_binary"]["verified"] is True
    assert audit1["native_binary"]["sha256_actual"] == digest_v1

    cache_file = cache_dir / f"fractalpus-doctor-cache-{native_blood._NATIVE_SHA256_CACHE_NAME}.json"
    assert cache_file.is_file()

    # 2. Warm fast_mode audit returns cached digest cleanly.
    t0 = time.perf_counter()
    cached_digest = native_blood._sha256_file_cached(bin_path, use_disk_cache=True)
    warm_ms = (time.perf_counter() - t0) * 1000.0
    assert cached_digest == digest_v1
    assert warm_ms < 50.0

    # 3. Mutating the binary invalidates cache immediately and fails closed on mismatch.
    payload_v2 = b"fractalpus-native-binary-TAMPERED-v2"
    bin_path.write_bytes(payload_v2)
    audit_tampered = native_blood.audit_split_brain_parity(
        tmp_path,
        python_versions=[{"interpreter": "python", "version": "1.0.0", "ok": True}],
        plugin_version="1.0.0",
        native_binary=bin_path,
        mcp_status={"tool_count": 25},
        fast_mode=True,
    )
    assert audit_tampered["native_binary"]["verified"] is False
    assert audit_tampered["native_binary"]["error"] == "sha256_mismatch"
    assert audit_tampered["native_binary"]["sha256_actual"] == _sha256(payload_v2)

    # 4. single_check / fast_mode=False bypasses disk cache entirely.
    digest_live = native_blood._sha256_file_cached(bin_path, use_disk_cache=False)
    assert digest_live == _sha256(payload_v2)


def test_python_version_probe_disk_cache_hit_and_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(cache_dir))

    # 1. Cold fast_mode run populates python_versions_v1 cache.
    rows1 = native_blood._probe_python_fractalpus_versions(fast_mode=True)
    assert len(rows1) >= 1
    primary1 = rows1[0]
    assert primary1.get("cache_hit") is not True

    # 2. Warm fast_mode run hits disk cache for primary interpreter.
    t0 = time.perf_counter()
    rows2 = native_blood._probe_python_fractalpus_versions(fast_mode=True)
    warm_ms = (time.perf_counter() - t0) * 1000.0
    assert len(rows2) >= 1
    if primary1.get("ok") is True:
        assert rows2[0].get("cache_hit") is True
        assert rows2[0].get("version") == primary1.get("version")
        assert warm_ms < 250.0

    # 3. Non-fast / single_check bypasses cache completely.
    rows_live = native_blood._probe_python_fractalpus_versions(fast_mode=False)
    assert len(rows_live) >= 1
    assert rows_live[0].get("cache_hit") is not True
