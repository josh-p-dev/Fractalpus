"""Behavioral tests for P51 windowless Antigravity hooks cutover."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from fractalpus.native_cutover import hook_daemon, hooks_rewriter, installer
from fractalpus.native_cutover.manifest import (
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    SHA256SUMS_FILENAME,
    parse_sha256sums,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _iter_hooks_json_commands(data: dict[str, Any]) -> list[str]:
    commands: list[str] = []
    for section in data.values():
        if not isinstance(section, dict):
            continue
        for value in section.values():
            if not isinstance(value, list):
                continue
            for item in value:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "command" and isinstance(item.get("command"), str):
                    commands.append(item["command"])
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for hook in nested:
                        if (
                            isinstance(hook, dict)
                            and hook.get("type") == "command"
                            and isinstance(hook.get("command"), str)
                        ):
                            commands.append(hook["command"])
    return commands


# ---------------------------------------------------------------------------
# 1. Windowless hook rewriting & hooks.json
# ---------------------------------------------------------------------------


def test_resolve_windowless_hook_exe_prefers_nativew_and_pythonw_on_windows(
    tmp_path: Path,
) -> None:
    native_exe = tmp_path / "fractalpus-native.exe"
    nativew_exe = tmp_path / "fractalpus-nativew.exe"
    native_exe.write_bytes(b"native")
    nativew_exe.write_bytes(b"nativew")

    assert (
        Path(hooks_rewriter.resolve_windowless_hook_exe(native_exe, platform="win32"))
        == nativew_exe
    )
    assert (
        hooks_rewriter.resolve_windowless_hook_exe(native_exe, platform="linux")
        == str(native_exe)
    )

    nativew_exe.unlink()
    assert (
        hooks_rewriter.resolve_windowless_hook_exe(native_exe, platform="win32")
        == str(native_exe)
    )

    py_exe = tmp_path / "python.exe"
    pyw_exe = tmp_path / "pythonw.exe"
    py_exe.write_bytes(b"py")
    pyw_exe.write_bytes(b"pyw")

    assert (
        Path(hooks_rewriter.resolve_windowless_hook_exe(py_exe, platform="win32"))
        == pyw_exe
    )
    assert (
        hooks_rewriter.resolve_windowless_hook_exe(py_exe, platform="linux")
        == str(py_exe)
    )


def test_format_native_hook_command_and_detect_hooks_mode_with_nativew(
    tmp_path: Path,
) -> None:
    native_exe = tmp_path / "fractalpus-native.exe"
    nativew_exe = tmp_path / "fractalpus-nativew.exe"
    native_exe.write_bytes(b"native")
    nativew_exe.write_bytes(b"nativew")

    cmd_from_native = hooks_rewriter.format_native_hook_command(
        native_exe,
        "pre-tool-use",
        platform="win32",
    )
    assert cmd_from_native.endswith(" hooks pre-tool-use")
    assert "fractalpus-nativew.exe" in cmd_from_native

    cmd_direct = hooks_rewriter.format_native_hook_command(
        nativew_exe,
        "pre-tool-use",
        platform="win32",
    )
    assert cmd_direct.endswith(" hooks pre-tool-use")
    assert "fractalpus-nativew.exe" in cmd_direct

    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "fractalpus-pre-tool-use": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "run_command",
                            "hooks": [{"type": "command", "command": cmd_direct}],
                        }
                    ],
                },
                "fractalpus-pre-invocation": {
                    "enabled": True,
                    "PreInvocation": [
                        {
                            "type": "command",
                            "command": hooks_rewriter.format_native_hook_command(
                                nativew_exe,
                                "pre-invocation",
                                platform="win32",
                            ),
                        }
                    ],
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    detected = hooks_rewriter.detect_hooks_mode(hooks_file)
    assert detected["mode"] == "native_direct"
    assert str(nativew_exe) in detected["native_binary_paths"]


def test_hooks_json_inline_commands_prefer_nativew_and_pass_creationflags() -> None:
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)

    commands = _iter_hooks_json_commands(data)
    inline_commands = [cmd for cmd in commands if " -c " in cmd]
    assert inline_commands, "Expected inline -c hook commands in hooks.json"

    for cmd in inline_commands:
        assert "cf=0x08000000 if os.name=='nt' else 0" in cmd
        assert "|| python3 -B -c " in cmd

        nativew_local_idx = cmd.find(".ops/native/fractalpus-nativew.exe")
        nativew_which_idx = cmd.find("shutil.which('fractalpus-nativew')")
        native_local_idx = cmd.find(".ops/native/fractalpus-native.exe")
        native_posix_idx = cmd.find(".ops/native/fractalpus-native'")

        assert nativew_local_idx != -1
        assert nativew_which_idx != -1
        assert native_local_idx != -1
        assert native_posix_idx != -1
        assert nativew_local_idx < native_local_idx
        assert nativew_which_idx < native_local_idx

        run_calls = re.findall(r"subprocess\.run\(([^)]*)\)", cmd)
        assert run_calls, "Expected subprocess.run calls in inline hook command"
        for call_args in run_calls:
            assert "creationflags=cf" in call_args


# ---------------------------------------------------------------------------
# 2. Windowless hook daemon
# ---------------------------------------------------------------------------


def test_hook_daemon_candidates_and_resolve_native_binary_prefers_nativew(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates = hook_daemon.NATIVE_BINARY_CANDIDATES
    assert candidates.index("fractalpus-nativew.exe") < candidates.index("fractalpus-native.exe")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    native_exe = bin_dir / "fractalpus-native.exe"
    nativew_exe = bin_dir / "fractalpus-nativew.exe"
    native_exe.write_bytes(b"native")
    nativew_exe.write_bytes(b"nativew")

    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOKS_BIN", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(bin_dir))

    resolved_both = hook_daemon.resolve_native_binary()
    assert resolved_both == nativew_exe.resolve()

    nativew_exe.unlink()
    resolved_fallback = hook_daemon.resolve_native_binary()
    assert resolved_fallback == native_exe.resolve()


@pytest.mark.skipif(os.name != "nt", reason="Windows-specific subprocess flags")
def test_hook_daemon_silent_subprocess_kwargs_windows() -> None:
    kwargs = hook_daemon._silent_subprocess_kwargs(DETACHED_PROCESS)
    flags = kwargs["creationflags"]
    assert flags & CREATE_NO_WINDOW
    assert not (flags & DETACHED_PROCESS)
    si = kwargs["startupinfo"]
    assert si.wShowWindow == getattr(subprocess, "SW_HIDE", 0)


def test_hook_daemon_run_native_subprocess_and_start_pass_create_no_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_run_kwargs: dict[str, Any] = {}

    def _fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured_run_kwargs.update(kwargs)
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout=b'{"decision":"allow"}',
            stderr=b"",
        )

    monkeypatch.setattr(hook_daemon.subprocess, "run", _fake_run)
    nativew = tmp_path / "fractalpus-nativew.exe"
    nativew.write_bytes(b"nativew")

    parsed, _stdout, _ms = hook_daemon._run_native_subprocess(
        nativew,
        "pre-tool-use",
        b"{}",
    )
    assert parsed["decision"] == "allow"
    if os.name == "nt":
        assert captured_run_kwargs.get("creationflags", 0) & CREATE_NO_WINDOW

    # Verify _resolve_daemon_python_exe prefers sibling pythonw.exe on Windows
    py_exe = tmp_path / "python.exe"
    pyw_exe = tmp_path / "pythonw.exe"
    py_exe.write_bytes(b"py")
    pyw_exe.write_bytes(b"pyw")
    resolved_py = hook_daemon._resolve_daemon_python_exe(str(py_exe))
    if os.name == "nt":
        assert Path(resolved_py) == pyw_exe

    # Verify start() passes CREATE_NO_WINDOW to subprocess.Popen on Windows
    captured_popen_kwargs: dict[str, Any] = {}
    status_calls = {"count": 0}

    def _fake_status(**_kwargs: Any) -> dict[str, Any]:
        status_calls["count"] += 1
        if status_calls["count"] == 1:
            return {"ok": False, "running": False}
        return {"ok": True, "running": True, "pid": 12345}

    def _fake_popen(cmd: list[str], **kwargs: Any) -> MagicMock:
        captured_popen_kwargs.update(kwargs)
        proc = MagicMock()
        proc.poll.return_value = None
        proc.returncode = None
        return proc

    monkeypatch.setattr(hook_daemon, "status", _fake_status)
    monkeypatch.setattr(hook_daemon.subprocess, "Popen", _fake_popen)

    res = hook_daemon.start(
        state_path=tmp_path / "daemon.json",
        repo_root=tmp_path,
        startup_timeout_s=1.0,
    )
    assert res["ok"] is True
    if os.name == "nt":
        flags = captured_popen_kwargs.get("creationflags", 0)
        assert flags & CREATE_NO_WINDOW
        assert not (flags & DETACHED_PROCESS)


# ---------------------------------------------------------------------------
# 3. Windowless binary installer & multi-slot mirroring
# ---------------------------------------------------------------------------


def test_installer_installs_and_verifies_nativew_companion_and_fails_on_tamper(
    tmp_path: Path,
) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()

    native_asset = "fractalpus-native-windows-x86_64.exe"
    nativew_asset = "fractalpus-nativew-windows-x86_64.exe"
    native_bytes = b"MZ-fake-native-console-binary"
    nativew_bytes = b"MZ-fake-nativew-windowless-binary"

    (dist_dir / native_asset).write_bytes(native_bytes)
    (dist_dir / nativew_asset).write_bytes(nativew_bytes)
    (dist_dir / SHA256SUMS_FILENAME).write_text(
        f"{_sha256_bytes(native_bytes)}  {native_asset}\n"
        f"{_sha256_bytes(nativew_bytes)}  {nativew_asset}\n",
        encoding="utf-8",
    )

    install_root = tmp_path / "installed"
    inst = installer.NativeBinaryInstaller(install_root=install_root)
    result = inst.install_from_dist(
        dist_dir,
        "1.2.3",
        platform_name="windows-x86_64",
        smoke_test=False,
        check_abi=False,
    )

    assert result.ok is True
    version_dir = Path(result.install_dir)
    assert (version_dir / "fractalpus-native.exe").is_file()
    assert (version_dir / "fractalpus-nativew.exe").is_file()
    assert "native" in result.installed_binaries
    assert "nativew" in result.installed_binaries
    assert result.verified_hashes["native"] == _sha256_bytes(native_bytes)
    assert result.verified_hashes["nativew"] == _sha256_bytes(nativew_bytes)

    installed_sums = parse_sha256sums(version_dir / SHA256SUMS_FILENAME)
    assert installed_sums["fractalpus-nativew.exe"] == _sha256_bytes(nativew_bytes)
    assert installed_sums[nativew_asset] == _sha256_bytes(nativew_bytes)

    # Tampered nativew binary must fail closed on SHA-256 verification
    (dist_dir / nativew_asset).write_bytes(b"TAMPERED-PAYLOAD")
    tampered_inst = installer.NativeBinaryInstaller(install_root=tmp_path / "installed_tampered")
    tampered_res = tampered_inst.install_from_dist(
        dist_dir,
        "1.2.3",
        platform_name="windows-x86_64",
        smoke_test=False,
        check_abi=False,
    )
    assert tampered_res.ok is False
    assert "nativew" in tampered_res.reason
    assert not (Path(tampered_res.install_dir) / "fractalpus-nativew.exe").exists()


def test_mirror_installed_native_binary_mirrors_nativew_and_dual_sha256sums(
    tmp_path: Path,
) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    native_src = src_dir / "fractalpus-native.exe"
    nativew_src = src_dir / "fractalpus-nativew.exe"
    native_bytes = b"MZ-mirror-native"
    nativew_bytes = b"MZ-mirror-nativew"
    native_src.write_bytes(native_bytes)
    nativew_src.write_bytes(nativew_bytes)

    slot_a = tmp_path / "slot_a"
    slot_b = tmp_path / "slot_b"

    receipt = installer.mirror_installed_native_binary(
        native_src,
        target="native",
        platform_name="windows-x86_64",
        slots=[slot_a, slot_b],
        include_ambient=False,
    )

    assert receipt["ok"] is True
    expected_nativew_sha = _sha256_bytes(nativew_bytes)
    for slot in (slot_a, slot_b):
        assert (slot / "fractalpus-native.exe").read_bytes() == native_bytes
        assert (slot / "fractalpus-nativew.exe").read_bytes() == nativew_bytes

        for sums_name in (SHA256SUMS_FILENAME, MAIN_RELEASE_SHA256SUMS_FILENAME):
            sums = parse_sha256sums(slot / sums_name)
            assert sums["fractalpus-nativew.exe"] == expected_nativew_sha
            assert sums["fractalpus-nativew-windows-x86_64.exe"] == expected_nativew_sha
