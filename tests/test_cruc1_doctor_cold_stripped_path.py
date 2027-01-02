"""CRUC-1 (#10015): Cold empty git repo, stripped-PATH doctor acceptance tests.

Exercises real doctor check functions, real filesystems, and real subprocess
execution under a stripped OS/GUI PATH with zero mock-tautologies.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

from fractalpus.doctor_cells.hooks_canary import _check_hooks_stripped_path_canary
from fractalpus.doctor_cells.locks import _check_lock_pip_debris, _scan_pip_debris_dirs
from fractalpus.doctor_cells.native_blood import (
    _lookup_native_sums_entry,
    audit_split_brain_parity,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _init_cold_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bin_name() -> str:
    return "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"


def _host_target_alias(stem: str = "fractalpus-native") -> str:
    if sys.platform.lower().startswith("win"):
        os_tag, ext = "windows", ".exe"
    elif sys.platform.lower() == "darwin":
        os_tag, ext = "macos", ""
    else:
        os_tag, ext = "linux", ""
    mach = platform.machine().strip().lower()
    arch_tag = "arm64" if mach in {"arm64", "aarch64"} else "x86_64"
    return f"{stem}-{os_tag}-{arch_tag}{ext}"


def _stage_installed_plugin(tmp_path: Path) -> tuple[Path, Path]:
    plugins_dir = tmp_path / "plugins"
    installed = plugins_dir / "fractalpus"
    installed.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "hooks.json", installed / "hooks.json")
    shutil.copytree(REPO_ROOT / "hooks", installed / "hooks")
    shutil.copytree(REPO_ROOT / "scripts", installed / "scripts")
    plugin_json = REPO_ROOT / "plugin.json"
    if plugin_json.is_file():
        shutil.copy2(plugin_json, installed / "plugin.json")
    return plugins_dir, installed


def test_lock_pip_debris_bounded_deduped_and_detects_real_debris(tmp_path: Path) -> None:
    repo = tmp_path / "cold_repo"
    _init_cold_git_repo(repo)

    sp = tmp_path / "site-packages"
    pkg = sp / "fractalpus"
    pkg.mkdir(parents=True)

    # Create genuine debris in site-packages and shallow package dir.
    debris_sp_dir = sp / "~-fractalpus-0.0.1.dist-info"
    debris_sp_dir.mkdir()
    debris_sp_file = sp / "pip-partial-cruc1.tmp"
    debris_sp_file.write_text("partial", encoding="utf-8")
    debris_pkg_dir = pkg / "subpkg" / "~-stale.dist-info"
    debris_pkg_dir.mkdir(parents=True)

    # Heavy skipped dirs and deep nesting beyond the bound must be pruned fast.
    for skip_name in ("target", "build", "dist", ".ops", "node_modules"):
        heavy = pkg / skip_name / "deep"
        heavy.mkdir(parents=True)
        (heavy / "ignored.txt").write_text("x", encoding="utf-8")
    deep = pkg / "a" / "b" / "c" / "d" / "e"
    deep.mkdir(parents=True)
    (deep / "~-too-deep.dist-info").mkdir()

    # Pass duplicate site-packages entries to verify deduplication.
    t0 = time.perf_counter()
    found = _scan_pip_debris_dirs([sp, sp, sp / "."])
    elapsed_scan = time.perf_counter() - t0
    assert elapsed_scan < 2.0, f"_scan_pip_debris_dirs took {elapsed_scan:.3f}s"

    found_resolved = {p.resolve() for p in found}
    assert debris_sp_dir.resolve() in found_resolved
    assert debris_sp_file.resolve() in found_resolved
    assert debris_pkg_dir.resolve() in found_resolved
    assert len(found) == len(found_resolved), "duplicate debris paths returned"

    t1 = time.perf_counter()
    check_res = _check_lock_pip_debris(repo, {"apply_fix": False, "plugins_dir": sp})
    elapsed_check = time.perf_counter() - t1
    assert elapsed_check < 2.0, f"_check_lock_pip_debris took {elapsed_check:.3f}s"
    assert check_res["status"] == "warn"
    assert check_res["fixable"] is True

    # Normal repo without debris passes quickly.
    clean_sp = tmp_path / "clean_sp"
    (clean_sp / "fractalpus").mkdir(parents=True)
    clean_res = _check_lock_pip_debris(repo, {"apply_fix": False, "plugins_dir": clean_sp})
    assert clean_res["status"] == "ok"


def test_native_checksum_resolves_alias_consensus_and_fails_on_tamper(tmp_path: Path) -> None:
    repo = tmp_path / "cold_repo"
    _init_cold_git_repo(repo)
    native_dir = repo / ".ops" / "native"
    native_dir.mkdir(parents=True)
    bin_path = native_dir / _bin_name()
    payload = b"valid-native-binary-payload"
    bin_path.write_bytes(payload)
    good_sha = _sha256_bytes(payload)
    stale_sha = _sha256_bytes(b"stale-previous-release")
    target_alias = _host_target_alias()

    # Prefixed manifest has matching exact + alias; generic SHA256SUMS.txt has a stale
    # bare-name entry alongside the matching platform target alias.
    (native_dir / "fractalpus-native-SHA256SUMS.txt").write_text(
        f"{good_sha}  {bin_path.name}\n{good_sha}  {target_alias}\n",
        encoding="utf-8",
    )
    (native_dir / "SHA256SUMS.txt").write_text(
        f"{stale_sha}  {bin_path.name}\n{good_sha}  {target_alias}\n",
        encoding="utf-8",
    )

    exp_sha, src, err = _lookup_native_sums_entry(bin_path)
    assert err is None
    assert src == "fractalpus-native-SHA256SUMS.txt"
    assert exp_sha == good_sha

    ok_audit = audit_split_brain_parity(
        repo,
        python_versions=[{"interpreter": sys.executable, "version": "1.0.0", "ok": True}],
        plugin_version="1.0.0",
        native_binary=bin_path,
        mcp_status={"tool_count": 25, "repo_root": str(repo)},
    )
    assert ok_audit["native_binary"]["verified"] is True
    assert ok_audit["native_binary"]["error"] is None

    # Genuine binary tampering must still fail closed with sha256_mismatch.
    bin_path.write_bytes(b"tampered-native-binary-bytes")
    tamper_audit = audit_split_brain_parity(
        repo,
        python_versions=[{"interpreter": sys.executable, "version": "1.0.0", "ok": True}],
        plugin_version="1.0.0",
        native_binary=bin_path,
        mcp_status={"tool_count": 25, "repo_root": str(repo)},
    )
    assert tamper_audit["ok"] is False
    assert tamper_audit["native_binary"]["verified"] is False
    assert "native_binary_integrity:sha256_mismatch" in tamper_audit["mismatches"]


def test_hooks_stripped_path_canary_passes_5_of_5_and_fails_on_broken_hook(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "cold_repo"
    _init_cold_git_repo(repo)
    plugins_dir, installed = _stage_installed_plugin(tmp_path)
    hooks_json_path = installed / "hooks.json"
    original_hooks_text = hooks_json_path.read_text(encoding="utf-8")

    # Strip ambient PATH so python, python3, and fractalpus-native are not on PATH.
    stripped = r"C:\Windows\System32;C:\Windows" if os.name == "nt" else "/usr/bin:/bin"
    monkeypatch.setenv("PATH", stripped)
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))

    ok_res = _check_hooks_stripped_path_canary(
        repo,
        {"plugins_dir": str(plugins_dir), "native_bin": None},
    )
    assert ok_res["status"] == "ok", ok_res
    assert ok_res["evidence"]["checked_count"] == 5
    assert ok_res["evidence"]["passed_count"] == 5
    assert ok_res["evidence"]["failed_count"] == 0
    # Source hooks.json must remain untouched (portable repo template).
    assert hooks_json_path.read_text(encoding="utf-8") == original_hooks_text

    # Negative tests: use a minimal single-hook manifest pointing at the real broken
    # scripts so fail-closed subprocess execution is fast even under heavy host load.
    neg_plugins = tmp_path / "neg_plugins"
    neg_installed = neg_plugins / "fractalpus"
    neg_hooks_dir = neg_installed / "hooks"
    neg_hooks_dir.mkdir(parents=True)
    broken_hook = neg_hooks_dir / "session_start.py"
    neg_manifest = (
        '{"broken-session": {"enabled": true, "SessionStart": ['
        '{"type": "command", "command": '
        '"fractalpus-native hooks session-start || python3 -B ./hooks/session_start.py '
        '|| python -B ./hooks/session_start.py", "timeout": 10}]}}\n'
    )
    (neg_installed / "hooks.json").write_text(neg_manifest, encoding="utf-8")

    # Genuine hook crash must fail closed.
    broken_hook.write_text("raise RuntimeError('broken hook')\n", encoding="utf-8")
    crash_res = _check_hooks_stripped_path_canary(
        repo,
        {"plugins_dir": str(neg_plugins), "native_bin": None},
    )
    assert crash_res["status"] == "error"
    assert crash_res["evidence"]["failed_count"] >= 1
    assert crash_res["evidence"]["failure_kind"] == "genuine_breakage"

    # Syntax error hook must fail closed.
    broken_hook.write_text("def broken(:\n", encoding="utf-8")
    syntax_res = _check_hooks_stripped_path_canary(
        repo,
        {"plugins_dir": str(neg_plugins), "native_bin": None},
    )
    assert syntax_res["status"] == "error"
    assert syntax_res["evidence"]["failed_count"] >= 1
    assert syntax_res["evidence"]["failure_kind"] == "genuine_breakage"
