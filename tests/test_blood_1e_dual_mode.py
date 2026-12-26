"""Real E2E test suite for Blood 1E dual-mode CLI dispatcher.

Covers all 5 contracts without mocking `dual_mode_dispatch`:
1. Real compiled Blood binary (`blood check/lint/test/build`) + SHA-256 lockfile
   match (plus portable cross-OS executable stub test that always runs).
2. 1-byte tamper fail-closed fallback (tampered binary is never executed).
3. Missing binary, missing/malformed manifest, unsupported platform,
   `FRACTALPUS_DISABLE_NATIVE=1`, real `guard_universal_safety.py` pass-through,
   and Exit-78 (`NOT_YET_LINKED`) stdin replay fallback.
4. `BLOOD_CALLS` JSONL telemetry & 4x circuit-breaker boundary thresholds.
5. Static `.blood` safety invariants and `check_public_hygiene.py` zero-violation
   check for all Blood 1E files.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DISPATCH_SCRIPT = REPO_ROOT / "scripts" / "dual_mode_dispatch.py"
CLI_BLOOD_DIR = REPO_ROOT / "fractalpus-native" / "cli"
HYGIENE_SCRIPT = REPO_ROOT / "scripts" / "check_public_hygiene.py"

REQUIRED_TELEMETRY_KEYS = {
    "timestamp_utc",
    "event_type",
    "command",
    "outcome",
    "retries",
    "duration_ms",
    "sha256_verified",
    "fallback_reason",
    "mode",
    "worker_slot",
}


def _load_dispatch_module() -> Any:
    """Import scripts/dual_mode_dispatch.py cleanly without mutating sys.path."""
    module_name = "dual_mode_dispatch_e2e"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, str(DISPATCH_SCRIPT))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


dmd = _load_dispatch_module()


def _find_blood_bin() -> Path | None:
    """Locate the Blood compiler via BLOOD_BIN env var or PATH."""
    env_bin = os.environ.get("BLOOD_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate
    found = shutil.which("blood")
    if found:
        candidate = Path(found)
        if candidate.is_file():
            return candidate
    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _write_sha256sums(directory: Path, entries: dict[str, str], filename: str = "SHA256SUMS.txt") -> Path:
    path = directory / filename
    lines = [f"{sha}  {name}" for name, sha in entries.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_json_binaries_manifest(
    directory: Path,
    entries: dict[str, str],
    *,
    nested: bool = False,
    filename: str = "manifest.json",
) -> Path:
    path = directory / filename
    if nested:
        payload = {"binaries": {name: {"sha256": sha} for name, sha in entries.items()}}
    else:
        payload = {"binaries": dict(entries)}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _write_json_assets_manifest(
    directory: Path,
    entries: dict[str, str],
    filename: str = "manifest.json",
) -> Path:
    path = directory / filename
    payload = {"assets": [{"name": name, "sha256": sha} for name, sha in entries.items()]}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _make_stub_executable(
    directory: Path,
    name_stem: str,
    *,
    marker_path: Path | None = None,
    exit_code: int = 0,
    stdout_text: str = "",
) -> Path:
    """Create a real cross-OS executable wrapper script (.cmd on Windows, sh on POSIX)."""
    is_win = platform.system().lower() == "windows"
    if is_win:
        stub = directory / f"{name_stem}.cmd"
        lines = ["@echo off"]
        if marker_path is not None:
            lines.append(f'echo executed> "{marker_path}"')
        if stdout_text:
            escaped = stdout_text.replace("^", "^^").replace("&", "^&").replace("|", "^|")
            lines.append(f"echo {escaped}")
        lines.append(f"exit /b {exit_code}")
        stub.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    else:
        stub = directory / name_stem
        lines = ["#!/bin/sh"]
        if marker_path is not None:
            lines.append(f'printf "executed" > "{marker_path}"')
        if stdout_text:
            escaped = stdout_text.replace("'", "'\"'\"'")
            lines.append(f"printf '%s\\n' '{escaped}'")
        lines.append(f"exit {exit_code}")
        stub.write_text("\n".join(lines) + "\n", encoding="utf-8")
        mode = stub.stat().st_mode
        stub.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub


def _run_dispatch_cli(
    args: list[str],
    *,
    stdin_bytes: bytes | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-B", str(DISPATCH_SCRIPT), *args],
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        check=False,
    )


def _is_deny_result(stdout: str, exit_code: int) -> bool:
    if exit_code != 0:
        return True
    stripped = stdout.strip()
    if not stripped:
        return False
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return "deny" in stripped.lower() or "block" in stripped.lower()
    if not isinstance(payload, dict):
        return False
    decision = str(payload.get("decision") or "").lower()
    if decision in {"deny", "block"}:
        return True
    hook_out = payload.get("hookSpecificOutput")
    if isinstance(hook_out, dict):
        perm = str(hook_out.get("permissionDecision") or "").lower()
        if perm in {"deny", "block"}:
            return True
    return False


def _is_allow_result(stdout: str, exit_code: int) -> bool:
    if exit_code != 0:
        return False
    stripped = stdout.strip()
    if not stripped:
        return True
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return True
    if not isinstance(payload, dict):
        return True
    decision = str(payload.get("decision") or "").lower()
    if decision in {"deny", "block"}:
        return False
    hook_out = payload.get("hookSpecificOutput")
    if isinstance(hook_out, dict):
        perm = str(hook_out.get("permissionDecision") or "").lower()
        if perm in {"deny", "block"}:
            return False
    return True


def _flip_one_byte(data: bytes) -> bytes:
    """Flip a single byte in the middle of a file payload."""
    assert len(data) > 0
    buf = bytearray(data)
    idx = len(buf) // 2
    buf[idx] ^= 0x01
    return bytes(buf)


def _require_blood_bin() -> Path:
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler not found via BLOOD_BIN or PATH")
    return blood_bin


@pytest.fixture(scope="session")
def compiled_blood_cli(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Compile fractalpus-native/cli/ once per session into an isolated temp directory."""
    blood_bin = _require_blood_bin()
    build_root = tmp_path_factory.mktemp("blood_1e_build")
    db_dir = build_root / "blood_db"
    db_dir.mkdir(parents=True, exist_ok=True)
    exe_suffix = ".exe" if platform.system().lower() == "windows" else ""
    out_exe = build_root / f"fractalpus-native{exe_suffix}"

    check_proc = subprocess.run(
        [str(blood_bin), "check", "--db", str(db_dir)],
        cwd=str(CLI_BLOOD_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert check_proc.returncode == 0, (
        f"blood check failed (rc={check_proc.returncode}):\n"
        f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
    )

    lint_proc = subprocess.run(
        [str(blood_bin), "lint", "--db", str(db_dir), "--json"],
        cwd=str(CLI_BLOOD_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert lint_proc.returncode == 0, (
        f"blood lint failed (rc={lint_proc.returncode}):\n"
        f"STDOUT:\n{lint_proc.stdout}\nSTDERR:\n{lint_proc.stderr}"
    )
    lint_findings_count = 0
    lint_stdout = lint_proc.stdout.strip()
    if lint_stdout:
        try:
            lint_payload = json.loads(lint_stdout)
            if isinstance(lint_payload, dict):
                findings = lint_payload.get("diagnostics") or lint_payload.get("findings") or []
                if isinstance(findings, list):
                    lint_findings_count = len(findings)
            elif isinstance(lint_payload, list):
                lint_findings_count = len(lint_payload)
        except json.JSONDecodeError:
            pass
    assert lint_findings_count == 0, f"Expected 0 lint findings, got: {lint_stdout}"

    test_proc = subprocess.run(
        [str(blood_bin), "test", "--db", str(db_dir)],
        cwd=str(CLI_BLOOD_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert test_proc.returncode == 0, (
        f"blood test failed (rc={test_proc.returncode}):\n"
        f"STDOUT:\n{test_proc.stdout}\nSTDERR:\n{test_proc.stderr}"
    )

    build_proc = subprocess.run(
        [str(blood_bin), "build", "--release", "--db", str(db_dir), "-o", str(out_exe)],
        cwd=str(CLI_BLOOD_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert build_proc.returncode == 0, (
        f"blood build failed (rc={build_proc.returncode}):\n"
        f"STDOUT:\n{build_proc.stdout}\nSTDERR:\n{build_proc.stderr}"
    )
    assert out_exe.is_file() and out_exe.stat().st_size > 0

    sha256 = _sha256_file(out_exe)
    sums_path = _write_sha256sums(build_root, {out_exe.name: sha256})
    manifest_binaries_path = _write_json_binaries_manifest(
        build_root,
        {out_exe.name: sha256},
        filename="manifest_binaries.json",
    )
    manifest_binaries_nested_path = _write_json_binaries_manifest(
        build_root,
        {out_exe.name: sha256},
        nested=True,
        filename="manifest_binaries_nested.json",
    )
    manifest_assets_path = _write_json_assets_manifest(
        build_root,
        {out_exe.name: sha256},
        filename="manifest_assets.json",
    )

    return {
        "build_root": build_root,
        "exe": out_exe,
        "sha256": sha256,
        "sums_path": sums_path,
        "manifest_binaries_path": manifest_binaries_path,
        "manifest_binaries_nested_path": manifest_binaries_nested_path,
        "manifest_assets_path": manifest_assets_path,
    }


# ---------------------------------------------------------------------------
# Contract 1: Real Compiled Blood Binary + SHA-256 Lockfile Match
# ---------------------------------------------------------------------------


def test_real_blood_binary_verify_all_manifest_formats(compiled_blood_cli: dict[str, Any]) -> None:
    exe = compiled_blood_cli["exe"]
    expected_sha = compiled_blood_cli["sha256"]

    for key in (
        "sums_path",
        "manifest_binaries_path",
        "manifest_binaries_nested_path",
        "manifest_assets_path",
    ):
        res = dmd.verify_native_binary(
            binary_path=exe,
            manifest_path=compiled_blood_cli[key],
        )
        assert res.verified is True, f"Verification failed for {key}: {res}"
        assert res.fallback_reason is None
        assert res.expected_sha256 == expected_sha
        assert res.actual_sha256 == expected_sha


def test_real_blood_binary_dispatch_health_and_version_api_and_cli(
    compiled_blood_cli: dict[str, Any],
    tmp_path: Path,
) -> None:
    exe = compiled_blood_cli["exe"]
    sums = compiled_blood_cli["sums_path"]
    telemetry = tmp_path / "blood_calls.jsonl"

    # Python API: health --json
    health_res = dmd.dispatch(
        target="cli",
        args=["health", "--json"],
        binary_path=exe,
        manifest_path=sums,
        telemetry_path=telemetry,
        worker_slot="e2e-api",
    )
    assert health_res.mode == "native"
    assert health_res.sha256_verified is True
    assert health_res.fallback_reason is None
    assert health_res.exit_code == 0
    health_body = json.loads(health_res.stdout)
    assert health_body["ok"] is True
    assert health_body["unsafe_free"] is True
    assert health_body["mode"] == "native_standalone"

    # Python API: --version
    ver_res = dmd.dispatch(
        target="cli",
        args=["--version"],
        binary_path=exe,
        manifest_path=sums,
        telemetry_path=telemetry,
        worker_slot="e2e-api",
    )
    assert ver_res.mode == "native"
    assert ver_res.sha256_verified is True
    assert ver_res.exit_code == 0
    assert "fractalpus-native" in ver_res.stdout

    # CLI subprocess: dispatch --target cli --json -- health --json
    cli_health = _run_dispatch_cli(
        [
            "dispatch",
            "--target",
            "cli",
            "--binary-path",
            str(exe),
            "--manifest-path",
            str(sums),
            "--telemetry-path",
            str(telemetry),
            "--json",
            "--",
            "health",
            "--json",
        ]
    )
    assert cli_health.returncode == 0, cli_health.stderr.decode("utf-8", errors="replace")
    dispatch_obj = json.loads(cli_health.stdout.decode("utf-8"))
    assert dispatch_obj["mode"] == "native"
    assert dispatch_obj["sha256_verified"] is True
    assert dispatch_obj["exit_code"] == 0
    inner_health = json.loads(dispatch_obj["stdout"])
    assert inner_health["ok"] is True
    assert inner_health["unsafe_free"] is True
    assert inner_health["mode"] == "native_standalone"

    # CLI subprocess: dispatch --target cli --json -- --version
    cli_ver = _run_dispatch_cli(
        [
            "dispatch",
            "--target",
            "cli",
            "--binary-path",
            str(exe),
            "--manifest-path",
            str(sums),
            "--telemetry-path",
            str(telemetry),
            "--json",
            "--",
            "--version",
        ]
    )
    assert cli_ver.returncode == 0, cli_ver.stderr.decode("utf-8", errors="replace")
    ver_obj = json.loads(cli_ver.stdout.decode("utf-8"))
    assert ver_obj["mode"] == "native"
    assert ver_obj["sha256_verified"] is True
    assert ver_obj["exit_code"] == 0
    assert "fractalpus-native" in ver_obj["stdout"]


def test_real_blood_binary_hook_pre_exit_78_fallback(
    compiled_blood_cli: dict[str, Any],
    tmp_path: Path,
) -> None:
    exe = compiled_blood_cli["exe"]
    sums = compiled_blood_cli["sums_path"]
    telemetry = tmp_path / "blood_calls.jsonl"

    safe_payload = json.dumps(
        {"tool_name": "read_file", "tool_input": {"Path": "README.md"}}
    ).encode("utf-8")
    res_allow = dmd.dispatch(
        target="guard-safety",
        stdin_bytes=safe_payload,
        binary_path=exe,
        manifest_path=sums,
        telemetry_path=telemetry,
    )
    assert res_allow.mode == "python_fallback"
    assert res_allow.sha256_verified is True
    assert res_allow.fallback_reason == "native_not_yet_linked"
    assert _is_allow_result(res_allow.stdout, res_allow.exit_code)

    danger_payload = json.dumps(
        {"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}
    ).encode("utf-8")
    res_block = dmd.dispatch(
        target="guard-safety",
        stdin_bytes=danger_payload,
        binary_path=exe,
        manifest_path=sums,
        telemetry_path=telemetry,
    )
    assert res_block.mode == "python_fallback"
    assert res_block.sha256_verified is True
    assert res_block.fallback_reason == "native_not_yet_linked"
    assert _is_deny_result(res_block.stdout, res_block.exit_code)


def test_portable_stub_verify_and_dispatch(tmp_path: Path) -> None:
    marker = tmp_path / "stub_ran.marker"
    stub = _make_stub_executable(
        tmp_path,
        "portable_native_stub",
        marker_path=marker,
        exit_code=0,
        stdout_text="stub-ok-v1",
    )
    sha = _sha256_file(stub)
    sums = _write_sha256sums(tmp_path, {stub.name: sha})
    json_bins = _write_json_binaries_manifest(tmp_path, {stub.name: sha}, filename="bins.json")
    json_assets = _write_json_assets_manifest(tmp_path, {stub.name: sha}, filename="assets.json")

    for manifest in (sums, json_bins, json_assets):
        ver = dmd.verify_native_binary(binary_path=stub, manifest_path=manifest)
        assert ver.verified is True
        assert ver.fallback_reason is None
        assert ver.expected_sha256 == sha
        assert ver.actual_sha256 == sha

    res = dmd.dispatch(
        target="cli",
        args=["--version"],
        binary_path=stub,
        manifest_path=sums,
        telemetry_path=tmp_path / "blood_calls.jsonl",
    )
    assert res.mode == "native"
    assert res.sha256_verified is True
    assert res.exit_code == 0
    assert "stub-ok-v1" in res.stdout
    assert marker.is_file()


# ---------------------------------------------------------------------------
# Contract 2: 1-Byte Tamper Fail-Closed Fallback (never executed)
# ---------------------------------------------------------------------------


def test_one_byte_tamper_real_blood_binary_fail_closed(
    compiled_blood_cli: dict[str, Any],
    tmp_path: Path,
) -> None:
    src_exe = compiled_blood_cli["exe"]
    tampered_exe = tmp_path / src_exe.name
    tampered_exe.write_bytes(_flip_one_byte(src_exe.read_bytes()))

    sums = _write_sha256sums(tmp_path, {tampered_exe.name: compiled_blood_cli["sha256"]})
    manifest = _write_json_binaries_manifest(
        tmp_path,
        {tampered_exe.name: compiled_blood_cli["sha256"]},
    )

    for mf in (sums, manifest):
        ver = dmd.verify_native_binary(binary_path=tampered_exe, manifest_path=mf)
        assert ver.verified is False
        assert ver.fallback_reason == "sha256_mismatch"
        assert ver.expected_sha256 == compiled_blood_cli["sha256"]
        assert ver.actual_sha256 is not None
        assert ver.expected_sha256 != ver.actual_sha256

    res = dmd.dispatch(
        target="cli",
        args=["--version"],
        binary_path=tampered_exe,
        manifest_path=sums,
        telemetry_path=tmp_path / "blood_calls.jsonl",
    )
    assert res.mode == "python_fallback"
    assert res.sha256_verified is False
    assert res.fallback_reason == "sha256_mismatch"
    assert res.exit_code == 0


def test_one_byte_tamper_stub_never_executed(tmp_path: Path) -> None:
    marker = tmp_path / "MUST_NOT_EXIST.marker"
    clean_stub = _make_stub_executable(
        tmp_path,
        "clean_stub",
        marker_path=marker,
        exit_code=0,
        stdout_text="should-never-run",
    )
    original_sha = _sha256_file(clean_stub)

    tampered_dir = tmp_path / "tampered"
    tampered_dir.mkdir()
    tampered_stub = tampered_dir / clean_stub.name
    tampered_stub.write_bytes(_flip_one_byte(clean_stub.read_bytes()))
    if platform.system().lower() != "windows":
        mode = tampered_stub.stat().st_mode
        tampered_stub.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    sums = _write_sha256sums(tampered_dir, {tampered_stub.name: original_sha})
    json_manifest = _write_json_assets_manifest(tampered_dir, {tampered_stub.name: original_sha})

    for mf in (sums, json_manifest):
        ver = dmd.verify_native_binary(binary_path=tampered_stub, manifest_path=mf)
        assert ver.verified is False
        assert ver.fallback_reason == "sha256_mismatch"
        assert ver.expected_sha256 == original_sha
        assert ver.actual_sha256 != original_sha

    res = dmd.dispatch(
        target="cli",
        args=["--version"],
        binary_path=tampered_stub,
        manifest_path=sums,
        telemetry_path=tmp_path / "blood_calls.jsonl",
    )
    assert res.mode == "python_fallback"
    assert res.sha256_verified is False
    assert res.fallback_reason == "sha256_mismatch"
    assert res.exit_code == 0
    assert not marker.exists(), "Tampered stub MUST NEVER be executed!"


# ---------------------------------------------------------------------------
# Contract 3: Missing Binary/Manifest, Unsupported Platform, Disable, Exit-78
# ---------------------------------------------------------------------------


def test_missing_binary_falls_back(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.exe"
    empty_dir = tmp_path / "empty_bin"
    empty_dir.mkdir()

    ver = dmd.verify_native_binary(binary_path=missing, binary_dir=empty_dir)
    assert ver.verified is False
    assert ver.fallback_reason == "binary_missing"

    res = dmd.dispatch(
        target="cli",
        args=["--version"],
        binary_path=missing,
        binary_dir=empty_dir,
        telemetry_path=tmp_path / "blood_calls.jsonl",
    )
    assert res.mode == "python_fallback"
    assert res.sha256_verified is False
    assert res.fallback_reason == "binary_missing"
    assert res.exit_code == 0


def test_missing_and_malformed_manifest_fall_back(tmp_path: Path) -> None:
    stub = _make_stub_executable(tmp_path, "manifest_test_stub", stdout_text="ok")
    sha = _sha256_file(stub)

    # 1. Missing manifest file
    missing_manifest = tmp_path / "no_such_manifest.txt"
    ver_missing = dmd.verify_native_binary(binary_path=stub, manifest_path=missing_manifest)
    assert ver_missing.verified is False
    assert ver_missing.fallback_reason == "manifest_missing"

    # 2. Malformed JSON manifest
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    ver_bad = dmd.verify_native_binary(binary_path=stub, manifest_path=bad_json)
    assert ver_bad.verified is False
    assert ver_bad.fallback_reason == "manifest_missing"

    # 3. Valid manifest but missing entry for this binary
    other_manifest = _write_sha256sums(tmp_path, {"other-binary.exe": sha}, filename="other.txt")
    ver_absent = dmd.verify_native_binary(binary_path=stub, manifest_path=other_manifest)
    assert ver_absent.verified is False
    assert ver_absent.fallback_reason == "manifest_missing"

    # Dispatch transparently falls back
    res = dmd.dispatch(
        target="cli",
        args=["--version"],
        binary_path=stub,
        manifest_path=bad_json,
        telemetry_path=tmp_path / "blood_calls.jsonl",
    )
    assert res.mode == "python_fallback"
    assert res.sha256_verified is False
    assert res.fallback_reason == "manifest_missing"
    assert res.exit_code == 0


@pytest.mark.parametrize(
    ("system_name", "machine_name"),
    [
        ("Darwin", "x86_64"),
        ("FreeBSD", "amd64"),
    ],
)
def test_unsupported_platform_falls_back(
    tmp_path: Path,
    system_name: str,
    machine_name: str,
) -> None:
    ver = dmd.verify_native_binary(system=system_name, machine=machine_name)
    assert ver.verified is False
    assert ver.fallback_reason == "unsupported_platform"
    assert ver.platform_binary is None

    res = dmd.dispatch(
        target="cli",
        args=["--version"],
        system=system_name,
        machine=machine_name,
        telemetry_path=tmp_path / "blood_calls.jsonl",
    )
    assert res.mode == "python_fallback"
    assert res.sha256_verified is False
    assert res.fallback_reason == "unsupported_platform"
    assert res.exit_code == 0


def test_disable_native_env_skips_verified_binary(tmp_path: Path) -> None:
    marker = tmp_path / "disabled_should_not_run.marker"
    stub = _make_stub_executable(
        tmp_path,
        "valid_disabled_stub",
        marker_path=marker,
        exit_code=0,
        stdout_text="should-be-skipped",
    )
    sha = _sha256_file(stub)
    sums = _write_sha256sums(tmp_path, {stub.name: sha})

    res = dmd.dispatch(
        target="cli",
        args=["--version"],
        binary_path=stub,
        manifest_path=sums,
        telemetry_path=tmp_path / "blood_calls.jsonl",
        env={**os.environ, "FRACTALPUS_DISABLE_NATIVE": "1"},
    )
    assert res.mode == "python_fallback"
    assert res.fallback_reason == "native_disabled"
    assert res.exit_code == 0
    assert not marker.exists(), "Native binary MUST NOT run when FRACTALPUS_DISABLE_NATIVE=1"


@pytest.mark.parametrize("target", ["guard-safety", "pre-tool-use"])
def test_real_guard_universal_safety_allow_and_block(tmp_path: Path, target: str) -> None:
    telemetry = tmp_path / "blood_calls.jsonl"
    empty_dir = tmp_path / "no_bin"
    empty_dir.mkdir()

    safe_payload = json.dumps(
        {"tool_name": "read_file", "tool_input": {"Path": "README.md"}}
    ).encode("utf-8")
    allow_res = dmd.dispatch(
        target=target,
        stdin_bytes=safe_payload,
        binary_dir=empty_dir,
        telemetry_path=telemetry,
        disable_native=True,
    )
    assert allow_res.mode == "python_fallback"
    assert _is_allow_result(allow_res.stdout, allow_res.exit_code), (
        f"Expected ALLOW for {target}, got rc={allow_res.exit_code}, stdout={allow_res.stdout!r}, "
        f"stderr={allow_res.stderr!r}"
    )

    danger_payload = json.dumps(
        {"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}
    ).encode("utf-8")
    block_res = dmd.dispatch(
        target=target,
        stdin_bytes=danger_payload,
        binary_dir=empty_dir,
        telemetry_path=telemetry,
        disable_native=True,
    )
    assert block_res.mode == "python_fallback"
    assert _is_deny_result(block_res.stdout, block_res.exit_code), (
        f"Expected BLOCK for {target}, got rc={block_res.exit_code}, stdout={block_res.stdout!r}, "
        f"stderr={block_res.stderr!r}"
    )


def test_exit_78_portable_stub_replays_exact_stdin(tmp_path: Path) -> None:
    stub = _make_stub_executable(
        tmp_path,
        "exit78_stub",
        exit_code=78,
        stdout_text='{"ok":false,"status":"not_yet_linked"}',
    )
    sha = _sha256_file(stub)
    sums = _write_sha256sums(tmp_path, {stub.name: sha})
    telemetry = tmp_path / "blood_calls.jsonl"

    danger_payload = json.dumps(
        {"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}
    ).encode("utf-8")
    res = dmd.dispatch(
        target="guard-safety",
        stdin_bytes=danger_payload,
        binary_path=stub,
        manifest_path=sums,
        telemetry_path=telemetry,
    )
    assert res.mode == "python_fallback"
    assert res.sha256_verified is True
    assert res.fallback_reason == "native_not_yet_linked"
    assert _is_deny_result(res.stdout, res.exit_code), (
        f"Expected replayed stdin to trigger DENY, got rc={res.exit_code}, stdout={res.stdout!r}"
    )


# ---------------------------------------------------------------------------
# Contract 4: BLOOD_CALLS Telemetry & 4x Circuit Breaker Threshold
# ---------------------------------------------------------------------------


def test_blood_calls_telemetry_jsonl_schema(tmp_path: Path) -> None:
    telemetry = tmp_path / "blood_calls.jsonl"
    dmd.record_blood_call(
        command="blood check",
        event_type="compiler_call",
        outcome="ok",
        retries=1,
        duration_ms=12.5,
        sha256_verified=True,
        fallback_reason=None,
        mode="native",
        worker_slot="l3-tests",
        telemetry_path=telemetry,
    )
    dmd.dispatch(
        target="cli",
        args=["--version"],
        binary_dir=tmp_path,
        disable_native=True,
        worker_slot="l3-tests",
        telemetry_path=telemetry,
    )

    lines = [ln for ln in telemetry.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    for line in lines:
        obj = json.loads(line)
        assert REQUIRED_TELEMETRY_KEYS.issubset(obj.keys())
        assert isinstance(obj["timestamp_utc"], str) and obj["timestamp_utc"].endswith("Z")
        assert isinstance(obj["retries"], int)
        assert isinstance(obj["duration_ms"], (int, float))
        assert isinstance(obj["sha256_verified"], bool)


@pytest.mark.parametrize(
    ("retry_rate", "ci_broken_hours", "soundness_incidents", "expect_tripped"),
    [
        (3.9, 0.0, 0, False),
        (4.0, 0.0, 0, False),
        (4.01, 0.0, 0, True),
        (4.5, 0.0, 0, True),
        (0.0, 72.0, 0, False),
        (0.0, 73.0, 0, True),
        (0.0, 0.0, 1, True),
    ],
)
def test_circuit_breaker_exact_boundaries(
    tmp_path: Path,
    retry_rate: float,
    ci_broken_hours: float,
    soundness_incidents: int,
    expect_tripped: bool,
) -> None:
    telemetry = tmp_path / "cb.jsonl"
    result = dmd.evaluate_circuit_breaker(
        telemetry_path=telemetry,
        python_baseline_retries=1.0,
        threshold_multiplier=4.0,
        blood_retry_rate=retry_rate,
        ci_broken_hours=ci_broken_hours,
        soundness_incidents=soundness_incidents,
    )
    assert result["tripped"] is expect_tripped
    assert result["pause_wave2"] is expect_tripped


def test_cli_subcommands_verify_record_and_circuit_breaker(tmp_path: Path) -> None:
    stub = _make_stub_executable(tmp_path, "cli_subcmd_stub", stdout_text="ok")
    sha = _sha256_file(stub)
    sums = _write_sha256sums(tmp_path, {stub.name: sha})
    telemetry = tmp_path / "cli_telemetry.jsonl"

    # verify --json
    v_proc = _run_dispatch_cli(
        [
            "verify",
            "--binary-path",
            str(stub),
            "--manifest-path",
            str(sums),
            "--json",
        ]
    )
    assert v_proc.returncode == 0
    v_obj = json.loads(v_proc.stdout.decode("utf-8"))
    assert v_obj["verified"] is True

    # record-blood-call --json
    r_proc = _run_dispatch_cli(
        [
            "record-blood-call",
            "--command",
            "blood build",
            "--retries",
            "5",
            "--duration-ms",
            "42.0",
            "--worker-slot",
            "l3-tests",
            "--telemetry-path",
            str(telemetry),
            "--json",
        ]
    )
    assert r_proc.returncode == 0
    r_obj = json.loads(r_proc.stdout.decode("utf-8"))
    assert REQUIRED_TELEMETRY_KEYS.issubset(r_obj.keys())
    assert r_obj["retries"] == 5

    # circuit-breaker --json (OK when baseline makes ratio <= 4.0)
    cb_ok = _run_dispatch_cli(
        [
            "circuit-breaker",
            "--telemetry-path",
            str(telemetry),
            "--python-baseline-retries",
            "2.0",
            "--threshold-multiplier",
            "4.0",
            "--json",
        ]
    )
    assert cb_ok.returncode == 0
    cb_ok_obj = json.loads(cb_ok.stdout.decode("utf-8"))
    assert cb_ok_obj["tripped"] is False
    assert cb_ok_obj["pause_wave2"] is False

    # circuit-breaker --json (exit 2 when tripped: 5.0 / 1.0 > 4.0)
    cb_trip = _run_dispatch_cli(
        [
            "circuit-breaker",
            "--telemetry-path",
            str(telemetry),
            "--python-baseline-retries",
            "1.0",
            "--threshold-multiplier",
            "4.0",
            "--json",
        ]
    )
    assert cb_trip.returncode == 2
    cb_trip_obj = json.loads(cb_trip.stdout.decode("utf-8"))
    assert cb_trip_obj["tripped"] is True
    assert cb_trip_obj["pause_wave2"] is True


# ---------------------------------------------------------------------------
# Contract 5: Static Guard & Public Hygiene Verification
# ---------------------------------------------------------------------------


def test_blood_cli_static_safety_invariants() -> None:
    blood_files = sorted(CLI_BLOOD_DIR.rglob("*.blood"))
    assert blood_files, f"No .blood files found under {CLI_BLOOD_DIR}"

    forbidden_patterns = {
        "std.Unsafe": re.compile(r"\bstd\.Unsafe\b"),
        "std.Map": re.compile(r"\bstd\.Map\b"),
        "std.Set": re.compile(r"\bstd\.Set\b"),
        "std.OrderedMap": re.compile(r"\bstd\.OrderedMap\b"),
        "Map.new": re.compile(r"\bMap\.new\b"),
        "Set.new": re.compile(r"\bSet\.new\b"),
        "pkg/tls": re.compile(r"pkg/tls"),
        "std.crypto": re.compile(r"\bstd\.crypto\b"),
        "pkg/bsqlite": re.compile(r"pkg/bsqlite"),
    }

    hits: list[str] = []
    for bf in blood_files:
        text = bf.read_text(encoding="utf-8")
        for label, pattern in forbidden_patterns.items():
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                hits.append(f"{bf.relative_to(REPO_ROOT)}:{line_no} matched {label}")

    assert not hits, "Forbidden Blood constructs found:\n" + "\n".join(hits)


def test_public_hygiene_clean_for_blood_1e_files() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-B", str(HYGIENE_SCRIPT), "--repo", str(REPO_ROOT), "--json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        check=False,
    )
    assert proc.stdout.strip(), f"check_public_hygiene.py produced no JSON (rc={proc.returncode}): {proc.stderr}"
    report = json.loads(proc.stdout)
    findings = report.get("findings") or []

    def _is_blood_1e_path(raw_path: str) -> bool:
        norm = raw_path.replace("\\", "/")
        return (
            norm.startswith("fractalpus-native/cli/")
            or norm == "scripts/dual_mode_dispatch.py"
            or norm == "tests/test_blood_1e_dual_mode.py"
        )

    violations = [
        item
        for item in findings
        if item.get("severity") != "warning" and _is_blood_1e_path(str(item.get("path") or ""))
    ]
    assert not violations, "Public hygiene violations in Blood 1E files:\n" + json.dumps(
        violations, indent=2
    )
